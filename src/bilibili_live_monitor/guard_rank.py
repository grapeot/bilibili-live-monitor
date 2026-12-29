"""Read-only Bilibili guard rank (monthly/weekly/total) lookup without entering live rooms."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import random
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

TOP_LIST_URL = 'https://api.live.bilibili.com/xlive/app-room/v2/guardTab/topListNew'
MEDAL_WALL_URL = 'https://api.live.bilibili.com/xlive/web-ucenter/user/MedalWall'
MEDAL_PANEL_URL = 'https://api.live.bilibili.com/xlive/app-ucenter/v1/fansMedal/panel'
ROOM_BY_UID_URL = 'https://api.live.bilibili.com/room/v2/Room/room_id_by_uid'

RANK_TYPES: dict[str, int] = {
    'month': 3,
    'week': 4,
    'total': 5,
    'accompany': 1,
}
DEFAULT_RANK_TYPES: tuple[str, ...] = ('month', 'week', 'total')
GUARD_LEVEL_NAMES: dict[int, str] = {1: '总督', 2: '提督', 3: '舰长'}
SCORE_RANK_TYPES = frozenset({'month', 'week'})
REFUSED_HTTP = frozenset({401, 403, 412, 429})
REFUSED_CODES = frozenset({-101, -352, -401, -403, -412, -509, -799})
AUTH_CODES = frozenset({-101, -401})
PAGE_SIZE = 30
MAX_PAGES = 100
MAX_MEDAL_PAGES = 30


class GuardRankRefusedError(RuntimeError):
    """Raised when Bilibili returns a rate-limit, risk-control, or auth refusal."""

    def __init__(self, message: str, *, status: int | None = None, code: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class GuardRankAuthError(GuardRankRefusedError):
    """Raised when authenticated lookup lacks a valid logged-in session."""


class _SameHostCookieRedirectHandler(HTTPRedirectHandler):
    """Strip Cookie headers when an HTTP 3xx redirect crosses hosts or downgrades scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        old_parsed = urlparse(req.full_url)
        new_parsed = urlparse(redirected.full_url)
        if new_parsed.scheme != 'https' or new_parsed.hostname != old_parsed.hostname:
            for key in list(redirected.headers):
                if key.lower() == 'cookie':
                    del redirected.headers[key]
            for key in list(redirected.unredirected_hdrs):
                if key.lower() == 'cookie':
                    del redirected.unredirected_hdrs[key]
        return redirected


_HTTP_OPENER = build_opener(_SameHostCookieRedirectHandler())


def _positive_id(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError('必须提供正整数 ID')
    return result


def _non_negative_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0 or result > 60:
        raise argparse.ArgumentTypeError('延迟必须在 [0, 60] 秒之间')
    return result


def _positive_timeout(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0 or result > 60:
        raise argparse.ArgumentTypeError('超时必须在 (0, 60] 秒之间')
    return result


def parse_rank_types(raw: str) -> tuple[str, ...]:
    items = [part.strip().lower() for part in raw.split(',') if part.strip()]
    if not items:
        raise argparse.ArgumentTypeError('榜单类型不能为空')
    seen: list[str] = []
    for item in items:
        if item not in RANK_TYPES:
            allowed = ','.join(RANK_TYPES)
            raise argparse.ArgumentTypeError(f'不支持的榜单类型 {item!r}，可选: {allowed}')
        if item not in seen:
            seen.append(item)
    return tuple(seen)


def validate_loopback_cdp_url(cdp_url: str) -> str:
    parsed = urlparse(cdp_url)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('仅允许连接本机回环地址的 CDP 服务（127.0.0.1 / localhost）')
    if parsed.port is None:
        raise ValueError('CDP 地址必须包含显式端口')
    return cdp_url


def read_cdp_cookies(cdp_url: str, *, timeout: float = 10.0) -> tuple[str, int]:
    """Read Bilibili session cookies in memory via CDP without creating tabs or entering rooms."""
    url = validate_loopback_cdp_url(cdp_url)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise GuardRankAuthError('缺少 playwright 依赖，无法从 CDP 读取登录态') from exc

    timeout_ms = max(1000, int(timeout * 1000))
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(url, timeout=timeout_ms)
            if not browser.contexts:
                raise GuardRankAuthError('CDP 浏览器缺少活动上下文')
            cookies = browser.contexts[0].cookies([
                'https://api.live.bilibili.com',
                'https://live.bilibili.com',
                'https://www.bilibili.com',
            ])
    except GuardRankAuthError:
        raise
    except Exception as exc:
        raise GuardRankAuthError(f'无法连接本机 CDP 服务: {type(exc).__name__}') from exc

    by_name: dict[str, str] = {}
    for cookie in cookies:
        name = cookie.get('name')
        value = cookie.get('value')
        if isinstance(name, str) and name and isinstance(value, str) and value:
            by_name[name] = value

    if 'SESSDATA' not in by_name or 'DedeUserID' not in by_name:
        raise GuardRankAuthError('CDP 浏览器未登录 B 站（缺少 SESSDATA 或 DedeUserID）')
    try:
        viewer_uid = int(by_name['DedeUserID'])
    except ValueError as exc:
        raise GuardRankAuthError('DedeUserID 格式异常') from exc
    if viewer_uid <= 0:
        raise GuardRankAuthError('DedeUserID 无效')

    cookie_header = '; '.join(f'{k}={v}' for k, v in by_name.items())
    return cookie_header, viewer_uid


def _default_fetch_json(
    url: str,
    *,
    referer: str = 'https://live.bilibili.com/',
    cookie: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    headers = {
        'User-Agent': USER_AGENT,
        'Referer': referer,
        'Origin': 'https://live.bilibili.com',
    }
    if cookie:
        headers['Cookie'] = cookie
    request = Request(url, headers=headers)
    try:
        with _HTTP_OPENER.open(request, timeout=timeout) as response:
            status = getattr(response, 'status', 200)
            raw = response.read().decode('utf-8')
    except HTTPError as exc:
        if exc.code == 401:
            raise GuardRankAuthError(f'HTTP {exc.code}', status=exc.code) from exc
        if exc.code in REFUSED_HTTP:
            raise GuardRankRefusedError(f'HTTP {exc.code} 风控或拒绝访问', status=exc.code) from exc
        raise RuntimeError(f'HTTP {exc.code}') from exc
    except (URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise RuntimeError(f'网络请求失败: {type(exc).__name__}') from exc

    if status in REFUSED_HTTP:
        cls = GuardRankAuthError if status == 401 else GuardRankRefusedError
        raise cls(f'HTTP {status}', status=status)

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError('上游返回非 JSON 响应') from exc
    if not isinstance(payload, dict) or type(payload.get('code')) is not int:
        raise RuntimeError('上游 JSON 结构异常')
    code = payload['code']
    if code in AUTH_CODES:
        raise GuardRankAuthError(f'B 站登录态无效 (code={code})', code=code)
    if code in REFUSED_CODES:
        raise GuardRankRefusedError(f'B 站风控拒绝 (code={code})', code=code)
    if code != 0:
        raise RuntimeError(f'B 站业务码 {code}: {payload.get("message", "")}')
    return payload


def _extract_entry(row: dict[str, Any]) -> dict[str, Any]:
    uinfo = row.get('uinfo') if isinstance(row.get('uinfo'), dict) else {}
    base = uinfo.get('base') if isinstance(uinfo.get('base'), dict) else {}
    guard = uinfo.get('guard') if isinstance(uinfo.get('guard'), dict) else {}
    medal = uinfo.get('medal') if isinstance(uinfo.get('medal'), dict) else {}

    rank = row.get('rank')
    if type(rank) is not int or rank <= 0:
        raise ValueError('榜单条目缺少有效名次')
    uid = uinfo.get('uid') if type(uinfo.get('uid')) is int else row.get('uid')
    name = base.get('name') if isinstance(base.get('name'), str) else row.get('username')
    guard_level = guard.get('level') if type(guard.get('level')) is int else row.get('guard_level')
    medal_level = medal.get('level') if type(medal.get('level')) is int else None
    medal_name = medal.get('name') if isinstance(medal.get('name'), str) else None
    accompany = row.get('accompany') if type(row.get('accompany')) is int else None
    raw_score = row.get('score') if type(row.get('score')) is int else None
    return {
        'rank': rank,
        'uid': uid if type(uid) is int and uid > 0 else None,
        'name': name if isinstance(name, str) else None,
        'guard_level': guard_level if type(guard_level) is int else None,
        'medal_name': medal_name,
        'medal_level': medal_level,
        'accompany': accompany,
        'raw_score': raw_score,
    }


def _apply_score_visibility(
    entries: dict[int, dict[str, Any]],
    *,
    authenticated: bool,
    rank_type: str,
    my_rank: int | None,
) -> list[dict[str, Any]]:
    visible_ranks: set[int] = set()
    if authenticated and rank_type in SCORE_RANK_TYPES and my_rank and my_rank > 0:
        visible_ranks = {my_rank - 1, my_rank, my_rank + 1}

    ordered: list[dict[str, Any]] = []
    for rank in sorted(entries):
        item = dict(entries[rank])
        raw_score = item.pop('raw_score', None)
        item['score'] = raw_score if rank in visible_ranks else None
        ordered.append(item)
    return ordered


def _pause(delay: float, sleep: Callable[[float], None], *, jitter: bool = True) -> None:
    if delay <= 0:
        return
    extra = random.uniform(0.0, min(0.15, delay * 0.3)) if jitter else 0.0
    sleep(delay + extra)


def _fetch_target_pages(
    *,
    needed: set[int],
    raw_entries: dict[int, dict[str, Any]],
    page1_max: int,
    total_pages: int,
    load_page: Callable[[int], dict[str, Any]],
    pages_fetched: list[int],
    delay: float,
    sleep: Callable[[float], None],
    jitter: bool,
) -> None:
    """Fetch only the page(s) containing `needed` ranks, trying primary estimates first with one adaptive hop."""
    if not needed:
        return
    primary_list: list[int] = []
    fallback_list: list[int] = []
    for target_rank in sorted(needed):
        if target_rank <= page1_max:
            continue
        est = 2 + (target_rank - page1_max - 1) // PAGE_SIZE
        clamped = max(2, min(total_pages, est))
        if clamped not in primary_list:
            primary_list.append(clamped)
        for neighbor in (clamped - 1, clamped + 1):
            if 2 <= neighbor <= total_pages and neighbor not in fallback_list:
                fallback_list.append(neighbor)

    tried: set[int] = set(pages_fetched)

    def fetch_one(page: int) -> list[int]:
        if page in tried or page < 2 or page > total_pages:
            return []
        tried.add(page)
        _pause(delay, sleep, jitter=jitter)
        dp = load_page(page)
        pages_fetched.append(page)
        found_ranks: list[int] = []
        for row in dp['list']:
            if isinstance(row, dict):
                entry = _extract_entry(row)
                raw_entries[entry['rank']] = entry
                found_ranks.append(entry['rank'])
        return found_ranks

    # Pass 1: try primary estimated page(s) first, adapting once if server page_size differs from PAGE_SIZE
    for est_page in primary_list:
        missing = [r for r in needed if r not in raw_entries]
        if not missing:
            return
        got_ranks = fetch_one(est_page)
        missing = [r for r in needed if r not in raw_entries]
        if missing and got_ranks:
            span = max(1, len(got_ranks))
            min_got, max_got = min(got_ranks), max(got_ranks)
            for target in missing:
                if target < min_got:
                    hop = est_page - max(1, math.ceil((min_got - target) / span))
                elif target > max_got:
                    hop = est_page + max(1, math.ceil((target - max_got) / span))
                else:
                    continue
                if 2 <= hop <= total_pages and hop not in tried:
                    fetch_one(hop)

    # Pass 2: fallback adjacent pages if any boundary rank is still missing
    for fb_page in fallback_list:
        if not any(r not in raw_entries for r in needed):
            return
        fetch_one(fb_page)


def fetch_room_rank(
    *,
    room_id: int,
    anchor_uid: int,
    rank_type: str = 'month',
    cookie: str | None = None,
    all_pages: bool = False,
    delay: float = 0.25,
    timeout: float = 10.0,
    fetcher: Callable[..., dict[str, Any]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch a single room's guard rank list (month/week/total/accompany) via topListNew."""
    if rank_type not in RANK_TYPES:
        raise ValueError(f'不支持的榜单类型: {rank_type}')
    typ = RANK_TYPES[rank_type]
    fetch = fetcher or _default_fetch_json
    referer = f'https://live.bilibili.com/{room_id}'
    authenticated = bool(cookie)

    def load_page(page: int) -> dict[str, Any]:
        query = urlencode({
            'roomid': room_id,
            'ruid': anchor_uid,
            'page': page,
            'page_size': PAGE_SIZE,
            'typ': typ,
        })
        payload = fetch(f'{TOP_LIST_URL}?{query}', referer=referer, cookie=cookie, timeout=timeout)
        data = payload.get('data')
        if not isinstance(data, dict):
            raise ValueError('榜单响应缺少 data 对象')
        info = data.get('info')
        if not isinstance(info, dict) or type(info.get('num')) is not int or info['num'] < 0:
            raise ValueError('榜单响应缺少有效 info.num')
        if not isinstance(data.get('top3'), list) or not isinstance(data.get('list'), list):
            raise ValueError('榜单响应缺少有效 top3/list')
        return data

    d1 = load_page(1)
    observed_at = datetime.now(UTC).isoformat(timespec='milliseconds')
    info = d1['info']
    guard_total = int(info['num'])
    declared_pages = info.get('page') if type(info.get('page')) is int else 1

    my_info = d1.get('my_follow_info') if isinstance(d1.get('my_follow_info'), dict) else {}
    my_rank_raw = my_info.get('rank') if type(my_info.get('rank')) is int else 0
    my_rank = my_rank_raw if (authenticated and my_rank_raw > 0) else None
    my_accompany = my_info.get('accompany_days') if (authenticated and type(my_info.get('accompany_days')) is int) else None

    raw_entries: dict[int, dict[str, Any]] = {}
    for row in d1['top3'] + d1['list']:
        if isinstance(row, dict):
            entry = _extract_entry(row)
            raw_entries[entry['rank']] = entry
    pages_fetched = [1]

    effective_upper = max(guard_total, my_rank or 0)
    total_pages = min(
        MAX_PAGES,
        max(1, declared_pages, math.ceil(effective_upper / PAGE_SIZE) if effective_upper else 1),
    )

    if all_pages and len(raw_entries) < guard_total:
        for page in range(2, total_pages + 1):
            _pause(delay, sleep, jitter=fetcher is None)
            dp = load_page(page)
            pages_fetched.append(page)
            if not dp['list']:
                break
            for row in dp['list']:
                if isinstance(row, dict):
                    entry = _extract_entry(row)
                    raw_entries[entry['rank']] = entry
            if len(raw_entries) >= guard_total:
                break
    elif authenticated and my_rank and effective_upper > 0:
        needed = {
            r for r in (my_rank - 1, my_rank, my_rank + 1)
            if 1 <= r <= effective_upper and r not in raw_entries
        }
        if needed:
            page1_max = max(raw_entries) if raw_entries else PAGE_SIZE
            _fetch_target_pages(
                needed=needed,
                raw_entries=raw_entries,
                page1_max=page1_max,
                total_pages=total_pages,
                load_page=load_page,
                pages_fetched=pages_fetched,
                delay=delay,
                sleep=sleep,
                jitter=fetcher is None,
            )

    entries = _apply_score_visibility(
        raw_entries,
        authenticated=authenticated,
        rank_type=rank_type,
        my_rank=my_rank,
    )
    by_rank = {entry['rank']: entry for entry in entries}

    return {
        'observed_at': observed_at,
        'room_id': room_id,
        'anchor_uid': anchor_uid,
        'rank_type': rank_type,
        'typ': typ,
        'authenticated': authenticated,
        'remind_msg': d1.get('remind_msg') if isinstance(d1.get('remind_msg'), str) else None,
        'guard_total': guard_total,
        'pages_fetched': pages_fetched,
        'complete': len(entries) >= guard_total,
        'my_rank': my_rank,
        'my_accompany': my_accompany,
        'top1': by_rank.get(1),
        'prev': by_rank.get(my_rank - 1) if (my_rank and my_rank > 1) else None,
        'me': by_rank.get(my_rank) if my_rank else None,
        'next': by_rank.get(my_rank + 1) if my_rank else None,
        'entries': entries,
    }


def discover_my_guard_rooms(
    *,
    cookie: str,
    viewer_uid: int,
    delay: float = 0.2,
    timeout: float = 10.0,
    fetcher: Callable[..., dict[str, Any]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    errors_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Discover all active guard rooms for the logged-in user via MedalWall + fansMedal/panel."""
    fetch = fetcher or _default_fetch_json
    rooms: dict[int, dict[str, Any]] = {}
    sources_ok = 0
    first_source_err: Exception | None = None

    try:
        mw = fetch(f'{MEDAL_WALL_URL}?{urlencode({"target_id": viewer_uid})}', cookie=cookie, timeout=timeout)
        sources_ok += 1
        mw_list = (mw.get('data') or {}).get('list') or []
        for item in mw_list if isinstance(mw_list, list) else []:
            if not isinstance(item, dict):
                continue
            mi = item.get('medal_info') if isinstance(item.get('medal_info'), dict) else {}
            guard_level = mi.get('guard_level') if type(mi.get('guard_level')) is int else item.get('guard_level')
            if type(guard_level) is not int or guard_level <= 0:
                continue
            ruid = mi.get('target_id') if type(mi.get('target_id')) is int else item.get('target_id')
            if type(ruid) is not int or ruid <= 0:
                continue
            room_id: int | None = None
            link = item.get('link')
            if isinstance(link, str) and '/' in link:
                tail = link.rstrip('/').split('/')[-1].split('?')[0]
                if tail.isdigit() and int(tail) > 0:
                    room_id = int(tail)
            rooms[ruid] = {
                'room_id': room_id,
                'anchor_uid': ruid,
                'anchor_name': item.get('target_name') if isinstance(item.get('target_name'), str) else '',
                'medal_name': mi.get('medal_name') if isinstance(mi.get('medal_name'), str) else None,
                'medal_level': mi.get('level') if type(mi.get('level')) is int else None,
                'guard_level': guard_level,
                'intimacy': mi.get('intimacy') if type(mi.get('intimacy')) is int else None,
            }
    except GuardRankRefusedError:
        raise
    except Exception as exc:
        first_source_err = exc
        if errors_out is not None:
            errors_out.append({'stage': 'discover_medal_wall', 'error': str(exc)})

    try:
        for page in range(1, MAX_MEDAL_PAGES + 1):
            _pause(delay, sleep, jitter=fetcher is None)
            query = urlencode({'page': page, 'page_size': 50})
            panel = fetch(f'{MEDAL_PANEL_URL}?{query}', cookie=cookie, timeout=timeout)
            if page == 1:
                sources_ok += 1
            pdata = panel.get('data') if isinstance(panel.get('data'), dict) else {}
            combined = []
            if isinstance(pdata.get('special_list'), list):
                combined.extend(pdata['special_list'])
            if isinstance(pdata.get('list'), list):
                combined.extend(pdata['list'])
            for item in combined:
                if not isinstance(item, dict):
                    continue
                medal = item.get('medal') if isinstance(item.get('medal'), dict) else {}
                guard_level = medal.get('guard_level')
                if type(guard_level) is not int or guard_level <= 0:
                    continue
                ruid = medal.get('target_id')
                if type(ruid) is not int or ruid <= 0:
                    continue
                anchor = item.get('anchor_info') if isinstance(item.get('anchor_info'), dict) else {}
                room_info = item.get('room_info') if isinstance(item.get('room_info'), dict) else {}
                rid = (
                    room_info.get('room_id')
                    if type(room_info.get('room_id')) is int and room_info.get('room_id', 0) > 0
                    else None
                )
                if ruid not in rooms:
                    rooms[ruid] = {
                        'room_id': rid,
                        'anchor_uid': ruid,
                        'anchor_name': anchor.get('nick_name') if isinstance(anchor.get('nick_name'), str) else '',
                        'medal_name': medal.get('medal_name') if isinstance(medal.get('medal_name'), str) else None,
                        'medal_level': medal.get('level') if type(medal.get('level')) is int else None,
                        'guard_level': guard_level,
                        'intimacy': medal.get('intimacy') if type(medal.get('intimacy')) is int else None,
                    }
                else:
                    # Prefer canonical room_id from fansMedal/panel over MedalWall link (which may be a short room ID)
                    if rid:
                        rooms[ruid]['room_id'] = rid
                    if isinstance(anchor.get('nick_name'), str) and anchor['nick_name']:
                        rooms[ruid]['anchor_name'] = anchor['nick_name']
            page_info = pdata.get('page_info') if isinstance(pdata.get('page_info'), dict) else {}
            if not page_info.get('has_more'):
                break
    except GuardRankRefusedError:
        raise
    except Exception as exc:
        if errors_out is not None:
            errors_out.append({'stage': 'discover_medal_panel', 'error': str(exc)})
        if sources_ok == 0:
            raise RuntimeError(f'无法发现任何在船房间: {first_source_err or exc}') from exc

    if sources_ok == 0 and first_source_err is not None:
        raise RuntimeError(f'无法发现任何在船房间: {first_source_err}') from first_source_err

    for ruid, info in rooms.items():
        if not info['room_id']:
            _pause(delay, sleep, jitter=fetcher is None)
            try:
                resp = fetch(f'{ROOM_BY_UID_URL}?{urlencode({"uid": ruid})}', cookie=cookie, timeout=timeout)
                rid = (resp.get('data') or {}).get('room_id')
                if type(rid) is int and rid > 0:
                    info['room_id'] = rid
            except GuardRankRefusedError:
                raise
            except Exception as exc:
                if errors_out is not None:
                    errors_out.append({
                        'stage': 'resolve_room_id',
                        'anchor_uid': ruid,
                        'anchor_name': info.get('anchor_name'),
                        'error': str(exc),
                    })

    return sorted(
        rooms.values(),
        key=lambda r: (r['guard_level'], -(r['medal_level'] or 0), r['anchor_uid']),
    )


def fetch_my_guard_ranks(
    *,
    cdp_url: str | None = None,
    cookie: str | None = None,
    viewer_uid: int | None = None,
    types: tuple[str, ...] = DEFAULT_RANK_TYPES,
    room_ids: set[int] | None = None,
    delay: float = 0.35,
    timeout: float = 10.0,
    fetcher: Callable[..., dict[str, Any]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Scan all active guard rooms for the logged-in user and fetch requested rank tables."""
    if cookie is None or viewer_uid is None:
        if not cdp_url:
            raise GuardRankAuthError('必须提供 --cdp-url 以读取本机登录态')
        cookie, viewer_uid = read_cdp_cookies(cdp_url, timeout=timeout)

    started_at = datetime.now(UTC).isoformat(timespec='milliseconds')
    room_errors: list[dict[str, Any]] = []
    try:
        discovered = discover_my_guard_rooms(
            cookie=cookie,
            viewer_uid=viewer_uid,
            delay=min(delay, 0.2),
            timeout=timeout,
            fetcher=fetcher,
            sleep=sleep,
            errors_out=room_errors,
        )
    except GuardRankAuthError as exc:
        return {
            'observed_at': started_at,
            'completed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
            'status': 'auth_error',
            'error': str(exc),
            'viewer_uid': viewer_uid,
            'types': list(types),
            'rooms_discovered': 0,
            'rooms_targeted': 0,
            'rooms_completed': 0,
            'rooms': [],
            'room_errors': room_errors,
        }
    except GuardRankRefusedError as exc:
        return {
            'observed_at': started_at,
            'completed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
            'status': 'refused',
            'error': str(exc),
            'viewer_uid': viewer_uid,
            'types': list(types),
            'rooms_discovered': 0,
            'rooms_targeted': 0,
            'rooms_completed': 0,
            'rooms': [],
            'room_errors': room_errors,
        }

    targets = [r for r in discovered if r['room_id'] and (not room_ids or r['room_id'] in room_ids)]

    rooms_out: list[dict[str, Any]] = []
    status = 'ok'
    stop_error: str | None = None

    for room in targets:
        rid = room['room_id']
        ruid = room['anchor_uid']
        ranks_map: dict[str, dict[str, Any]] = {}
        refused = False
        for rank_type in types:
            _pause(delay, sleep, jitter=fetcher is None)
            try:
                ranks_map[rank_type] = fetch_room_rank(
                    room_id=rid,
                    anchor_uid=ruid,
                    rank_type=rank_type,
                    cookie=cookie,
                    all_pages=False,
                    delay=delay,
                    timeout=timeout,
                    fetcher=fetcher,
                    sleep=sleep,
                )
            except GuardRankAuthError as exc:
                status = 'auth_error'
                stop_error = str(exc)
                refused = True
                break
            except GuardRankRefusedError as exc:
                status = 'refused'
                stop_error = str(exc)
                refused = True
                break
            except Exception as exc:
                room_errors.append({
                    'room_id': rid,
                    'anchor_uid': ruid,
                    'anchor_name': room['anchor_name'],
                    'rank_type': rank_type,
                    'error': str(exc),
                })
        if ranks_map:
            rooms_out.append({**room, 'ranks': ranks_map})
        if refused:
            break

    return {
        'observed_at': started_at,
        'completed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
        'status': status,
        'error': stop_error,
        'viewer_uid': viewer_uid,
        'types': list(types),
        'rooms_discovered': len(discovered),
        'rooms_targeted': len(targets),
        'rooms_completed': len(rooms_out),
        'rooms': rooms_out,
        'room_errors': room_errors,
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def format_mine_table(payload: dict[str, Any]) -> str:
    def _fmt_neighbor(entry: dict[str, Any] | None) -> str:
        if not entry:
            return '-'
        name = (entry.get('name') or '')[:8]
        if entry.get('score') is not None:
            return f'{name}({entry["score"]})'
        return name or '-'

    def sort_key(row: dict[str, Any]) -> tuple[int, int]:
        m = row.get('ranks', {}).get('month') or {}
        score = (m.get('me') or {}).get('score')
        rank = m.get('my_rank') or 999999
        return (-(score if isinstance(score, int) else -1), rank)

    header = f"{'主播':16s} | {'舰等':2s} | {'月榜':7s} | {'月榜分':9s} | {'前一名(分)':20s} | {'后一名(分)':20s} | {'周榜':7s} | {'总榜':7s}"
    lines = [header, '-' * len(header)]
    for row in sorted(payload.get('rooms', []), key=sort_key):
        ranks = row.get('ranks', {})
        m = ranks.get('month') or {}
        w = ranks.get('week') or {}
        t = ranks.get('total') or {}
        a = ranks.get('accompany') or {}
        num = m.get('guard_total') or w.get('guard_total') or t.get('guard_total') or a.get('guard_total') or 0
        lvl = GUARD_LEVEL_NAMES.get(row.get('guard_level'), '?')
        mr = f"{m['my_rank']}/{num}" if m.get('my_rank') else '-'
        ms_val = (m.get('me') or {}).get('score')
        ms = str(ms_val) if ms_val is not None else '-'
        wr = f"{w['my_rank']}/{num}" if w.get('my_rank') else '-'
        tr = f"{t['my_rank']}/{num}" if t.get('my_rank') else '-'
        lines.append(
            f"{(row.get('anchor_name') or str(row.get('room_id')))[:16]:16s} | {lvl} | {mr:>7s} | {ms:>9s} | "
            f"{_fmt_neighbor(m.get('prev')):20s} | {_fmt_neighbor(m.get('next')):20s} | {wr:>7s} | {tr:>7s}"
        )
    return '\n'.join(lines)


def format_room_table(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for rtype, data in payload.get('ranks', {}).items():
        lines.append(
            f"=== room={data['room_id']} type={rtype} total={data['guard_total']} "
            f"my_rank={data.get('my_rank')} auth={data.get('authenticated')} ==="
        )
        for entry in data.get('entries', []):
            lvl = GUARD_LEVEL_NAMES.get(entry.get('guard_level'), '?')
            score_s = str(entry['score']) if entry.get('score') is not None else '-'
            lines.append(
                f"  #{entry['rank']:3d} | {(entry.get('name') or ''):18s} | {lvl} | "
                f"Lv{entry.get('medal_level') or 0:<2d} | acc={entry.get('accompany') or 0:<4d} | score={score_s}"
            )
    return '\n'.join(lines)


def configure_parser(commands) -> None:
    parser = commands.add_parser(
        'guard-rank',
        help='只读查询大航海月榜/周榜/总榜（纯 HTTP，不进直播间）',
    )
    sub = parser.add_subparsers(dest='guard_rank_command', required=True)

    room_p = sub.add_parser('room', help='查询单个直播间的大航海月榜/周榜/总榜')
    room_p.add_argument('--room-id', required=True, type=_positive_id, help='公开直播间房号')
    room_p.add_argument('--anchor-uid', required=True, type=_positive_id, help='同一直播间主播 UID')
    room_p.add_argument('--types', type=parse_rank_types, default=DEFAULT_RANK_TYPES,
                        help='逗号分隔榜单类型：month,week,total,accompany（默认 month,week,total）')
    room_p.add_argument('--cdp-url', default=None, help='可选：本机已登录 Chrome CDP 地址以读取本人与前后名 score')
    room_p.add_argument('--all-pages', action='store_true', help='翻取全部页（默认仅第 1 页及本人邻近页）')
    room_p.add_argument('--delay', type=_non_negative_float, default=0.25, help='请求间隔秒数（默认 0.25）')
    room_p.add_argument('--timeout', type=_positive_timeout, default=10.0, help='单请求超时秒数（默认 10）')
    room_p.add_argument('--format', choices=('json', 'table'), default='json', help='输出格式')
    room_p.add_argument('--output', type=Path, default=None, help='可选：原子写出 JSON 文件路径')

    mine_p = sub.add_parser('mine', help='查询登录账号全站在船房间的月榜/周榜/总榜位置与邻近 score')
    mine_p.add_argument('--cdp-url', required=True, help='本机已登录 Chrome CDP 地址（仅限回环地址）')
    mine_p.add_argument('--types', type=parse_rank_types, default=DEFAULT_RANK_TYPES,
                        help='逗号分隔榜单类型：month,week,total,accompany（默认 month,week,total）')
    mine_p.add_argument('--room-id', action='append', type=_positive_id, default=None,
                        help='可选，可重复：仅查询指定的在船房号')
    mine_p.add_argument('--delay', type=_non_negative_float, default=0.35, help='请求间隔秒数（默认 0.35）')
    mine_p.add_argument('--timeout', type=_positive_timeout, default=10.0, help='单请求超时秒数（默认 10）')
    mine_p.add_argument('--format', choices=('json', 'table'), default='json', help='输出格式')
    mine_p.add_argument('--output', type=Path, default=None, help='可选：原子写出 JSON 文件路径')


def main(args: argparse.Namespace) -> int:
    try:
        if args.guard_rank_command == 'room':
            cookie = None
            viewer_uid = None
            if args.cdp_url:
                cookie, viewer_uid = read_cdp_cookies(args.cdp_url, timeout=args.timeout)
            ranks: dict[str, dict[str, Any]] = {}
            for idx, rank_type in enumerate(args.types):
                if idx > 0:
                    _pause(args.delay, time.sleep)
                ranks[rank_type] = fetch_room_rank(
                    room_id=args.room_id,
                    anchor_uid=args.anchor_uid,
                    rank_type=rank_type,
                    cookie=cookie,
                    all_pages=args.all_pages,
                    delay=args.delay,
                    timeout=args.timeout,
                )
            payload: dict[str, Any] = {
                'observed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
                'status': 'ok',
                'room_id': args.room_id,
                'anchor_uid': args.anchor_uid,
                'authenticated': bool(cookie),
                'viewer_uid': viewer_uid,
                'types': list(args.types),
                'ranks': ranks,
            }
            if args.output:
                _atomic_write_json(args.output, payload)
            if args.format == 'table':
                print(format_room_table(payload))
            else:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.guard_rank_command == 'mine':
            room_ids = set(args.room_id) if args.room_id else None
            payload = fetch_my_guard_ranks(
                cdp_url=args.cdp_url,
                types=args.types,
                room_ids=room_ids,
                delay=args.delay,
                timeout=args.timeout,
            )
            if args.output:
                _atomic_write_json(args.output, payload)
            if args.format == 'table':
                print(format_mine_table(payload))
            else:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            if payload['status'] != 'ok':
                print(f"大航海榜单扫描提前中止 ({payload['status']}): {payload['error']}", file=sys.stderr)
                return 2
            return 0

        raise ValueError(f'未知子命令: {args.guard_rank_command}')
    except GuardRankRefusedError as exc:
        print(f'大航海榜单请求被拒绝或登录失效: {exc}', file=sys.stderr)
        return 2
    except (ValueError, RuntimeError, OSError) as exc:
        print(f'大航海榜单查询失败: {exc}', file=sys.stderr)
        return 1
