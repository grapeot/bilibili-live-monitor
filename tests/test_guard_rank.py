import http.client
import json
import sys
from urllib.parse import parse_qs, urlparse
from urllib.request import Request

import pytest

from bilibili_live_monitor import guard_rank
from bilibili_live_monitor.__main__ import main


def _member(rank: int, uid: int, name: str, *, guard_level: int = 3, medal_level: int = 30, accompany: int = 10, score: int = 0):
    return {
        'ruid': 789012,
        'rank': rank,
        'accompany': accompany,
        'score': score,
        'uinfo': {
            'uid': uid,
            'base': {'name': name},
            'guard': {'level': guard_level},
            'medal': {'name': '示例牌', 'level': medal_level},
        },
    }


def _top_list_payload(
    *,
    num: int,
    page: int,
    pages: int,
    top3: list[dict],
    items: list[dict],
    my_rank: int = 0,
    my_accompany: int = 0,
    typ: int = 3,
    remind_msg: str = '榜单每月更新，统计月大航海亲密度',
):
    return {
        'code': 0,
        'message': 'OK',
        'data': {
            'info': {'num': num, 'page': pages, 'now': page},
            'top3': top3,
            'list': items,
            'my_follow_info': {'rank': my_rank, 'accompany_days': my_accompany},
            'typ': typ,
            'remind_msg': remind_msg,
        },
    }


def test_room_anonymous_masks_scores_to_none(monkeypatch, capsys):
    calls = []

    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        assert cookie is None
        assert referer == 'https://live.bilibili.com/123456'
        calls.append(url)
        qs = parse_qs(urlparse(url).query)
        assert qs['roomid'] == ['123456']
        assert qs['ruid'] == ['789012']
        typ = int(qs['typ'][0])
        return _top_list_payload(
            num=4,
            page=1,
            pages=1,
            top3=[
                _member(1, 1001, '甲', guard_level=2, score=0),
                _member(2, 1002, '乙', score=0),
                _member(3, 1003, '丙', score=0),
            ],
            items=[_member(4, 1004, '丁', score=0)],
            typ=typ,
        )

    monkeypatch.setattr(guard_rank, '_default_fetch_json', fake_fetch)
    monkeypatch.setattr(guard_rank.time, 'sleep', lambda _: None)
    monkeypatch.setattr(
        sys,
        'argv',
        ['bili-live', 'guard-rank', 'room', '--room-id', '123456', '--anchor-uid', '789012', '--types', 'month,week'],
    )

    code = main()
    out = capsys.readouterr()
    assert code == 0
    assert not out.err
    assert len(calls) == 2

    result = json.loads(out.out)
    assert result['authenticated'] is False
    assert result['ranks']['month']['guard_total'] == 4
    assert result['ranks']['month']['my_rank'] is None
    assert all(e['score'] is None for e in result['ranks']['month']['entries'])


def test_room_authenticated_fetches_primary_est_first_and_skips_redundant_pages():
    pages_called = []

    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        assert cookie == 'SESSDATA=secret_token; DedeUserID=5555'
        qs = parse_qs(urlparse(url).query)
        page = int(qs['page'][0])
        pages_called.append(page)
        if page == 1:
            return _top_list_payload(
                num=95,
                page=1,
                pages=4,
                top3=[_member(r, 1000 + r, f'u{r}', score=0) for r in range(1, 4)],
                items=[_member(r, 1000 + r, f'u{r}', score=0) for r in range(4, 31)],
                my_rank=65,
                my_accompany=22,
                typ=3,
            )
        if page == 3:
            items = []
            for r in range(61, 91):
                sc = {64: 12000, 65: 10500, 66: 0}.get(r, 0)
                uid = 5555 if r == 65 else 1000 + r
                items.append(_member(r, uid, f'u{r}', score=sc))
            return _top_list_payload(
                num=95,
                page=3,
                pages=4,
                top3=[],
                items=items,
                my_rank=65,
                my_accompany=22,
                typ=3,
            )
        raise AssertionError(f'Unexpected extra page fetched: {page}')

    res = guard_rank.fetch_room_rank(
        room_id=123456,
        anchor_uid=789012,
        rank_type='month',
        cookie='SESSDATA=secret_token; DedeUserID=5555',
        fetcher=fake_fetch,
        sleep=lambda _: None,
    )
    assert pages_called == [1, 3]
    assert res['my_rank'] == 65
    assert res['my_accompany'] == 22
    assert res['prev']['rank'] == 64 and res['prev']['score'] == 12000
    assert res['me']['rank'] == 65 and res['me']['score'] == 10500
    # Genuine score=0 on neighbor rank 66 is preserved as 0 (not None)
    assert res['next']['rank'] == 66 and res['next']['score'] == 0
    # Non-neighbor rows must remain None, not 0
    by_rank = {e['rank']: e for e in res['entries']}
    assert by_rank[1]['score'] is None
    assert by_rank[63]['score'] is None
    assert by_rank[67]['score'] is None


def test_room_authenticated_adaptive_hop_when_server_page_size_is_smaller():
    pages_called = []

    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        qs = parse_qs(urlparse(url).query)
        page = int(qs['page'][0])
        pages_called.append(page)
        # Simulate server returning only 20 items per page despite page_size=30
        if page == 1:
            return _top_list_payload(
                num=120, page=1, pages=6,
                top3=[_member(r, 1000 + r, f'u{r}') for r in range(1, 4)],
                items=[_member(r, 1000 + r, f'u{r}') for r in range(4, 21)],
                my_rank=95, my_accompany=5, typ=3,
            )
        start = (page - 1) * 20 + 1
        items = [_member(r, 5555 if r == 95 else 1000 + r, f'u{r}', score=(888 if r in (94, 95, 96) else 0))
                 for r in range(start, start + 20)]
        return _top_list_payload(
            num=120, page=page, pages=6, top3=[], items=items, my_rank=95, my_accompany=5, typ=3,
        )

    res = guard_rank.fetch_room_rank(
        room_id=123456,
        anchor_uid=789012,
        rank_type='month',
        cookie='SESSDATA=ok; DedeUserID=5555',
        fetcher=fake_fetch,
        sleep=lambda _: None,
    )
    assert res['me']['rank'] == 95 and res['me']['score'] == 888
    assert res['prev']['rank'] == 94 and res['prev']['score'] == 888
    assert res['next']['rank'] == 96 and res['next']['score'] == 888
    assert 5 in pages_called


def test_room_all_pages_stops_on_33_item_page1_and_empty_trailing_page():
    calls_33 = []

    def fetch_33(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        page = int(parse_qs(urlparse(url).query)['page'][0])
        calls_33.append(page)
        return _top_list_payload(
            num=33, page=1, pages=1,
            top3=[_member(r, 1000 + r, f'u{r}') for r in range(1, 4)],
            items=[_member(r, 1000 + r, f'u{r}') for r in range(4, 34)],
            typ=3,
        )

    res33 = guard_rank.fetch_room_rank(
        room_id=123456, anchor_uid=789012, rank_type='month',
        all_pages=True, fetcher=fetch_33, sleep=lambda _: None,
    )
    assert calls_33 == [1]
    assert len(res33['entries']) == 33

    calls_empty = []

    def fetch_empty_tail(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        page = int(parse_qs(urlparse(url).query)['page'][0])
        calls_empty.append(page)
        if page == 1:
            return _top_list_payload(
                num=90, page=1, pages=3,
                top3=[_member(r, 1000 + r, f'u{r}') for r in range(1, 4)],
                items=[_member(r, 1000 + r, f'u{r}') for r in range(4, 31)],
                typ=3,
            )
        return _top_list_payload(num=90, page=page, pages=3, top3=[], items=[], typ=3)

    guard_rank.fetch_room_rank(
        room_id=123456, anchor_uid=789012, rank_type='month',
        all_pages=True, fetcher=fetch_empty_tail, sleep=lambda _: None,
    )
    assert calls_empty == [1, 2]


def test_mine_discovers_union_prefers_canonical_panel_room_id_and_degrades_gracefully(monkeypatch, tmp_path, capsys):
    secret = 'SESSDATA=super_secret_cookie_value; DedeUserID=5555'

    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        assert cookie == secret
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if parsed.path.endswith('/MedalWall'):
            return {
                'code': 0,
                'data': {
                    'count': 2,
                    'list': [
                        {
                            'target_id': 800001,
                            'target_name': '主播甲',
                            # Short room ID in MedalWall link should be overridden by fansMedal/panel canonical ID
                            'link': 'https://live.bilibili.com/111',
                            'medal_info': {'target_id': 800001, 'medal_name': '甲牌', 'level': 40, 'guard_level': 2, 'intimacy': 9000},
                        },
                        {
                            'target_id': 800099,
                            'target_name': '普通非舰房',
                            'link': 'https://live.bilibili.com/999999',
                            'medal_info': {'target_id': 800099, 'medal_name': '普牌', 'level': 10, 'guard_level': 0, 'intimacy': 100},
                        },
                    ],
                },
            }
        if parsed.path.endswith('/fansMedal/panel'):
            return {
                'code': 0,
                'data': {
                    'special_list': [],
                    'list': [
                        {
                            'medal': {'target_id': 800001, 'medal_name': '甲牌', 'level': 40, 'guard_level': 2, 'intimacy': 9000},
                            'anchor_info': {'nick_name': '主播甲'},
                            'room_info': {'room_id': 111111},
                        },
                        {
                            'medal': {'target_id': 800002, 'medal_name': '乙牌', 'level': 35, 'guard_level': 3, 'intimacy': 5000},
                            'anchor_info': {'nick_name': '主播乙'},
                            'room_info': {'room_id': 0},
                        },
                        {
                            'medal': {'target_id': 800003, 'medal_name': '丙牌', 'level': 25, 'guard_level': 3, 'intimacy': 1000},
                            'anchor_info': {'nick_name': '主播丙'},
                            'room_info': {'room_id': 0},
                        },
                    ],
                    'page_info': {'has_more': False},
                },
            }
        if parsed.path.endswith('/room_id_by_uid'):
            if qs['uid'] == ['800002']:
                return {'code': 0, 'data': {'room_id': 222222}}
            # Simulate single-anchor lookup error for 800003; must not abort 800001/800002
            raise RuntimeError('temporary lookup error')
        if parsed.path.endswith('/topListNew'):
            rid = int(qs['roomid'][0])
            typ = int(qs['typ'][0])
            if rid == 111111:
                return _top_list_payload(
                    num=20, page=1, pages=1,
                    top3=[_member(1, 5555, '测试号', guard_level=2, score=50000), _member(2, 2002, '榜二', score=12000)],
                    items=[], my_rank=1, my_accompany=30, typ=typ,
                )
            return _top_list_payload(
                num=10, page=1, pages=1,
                top3=[_member(1, 3001, '榜一', score=30000), _member(2, 5555, '测试号', score=20000), _member(3, 3003, '榜三', score=5000)],
                items=[], my_rank=2, my_accompany=5, typ=typ,
            )
        raise AssertionError(f'Unexpected URL: {url}')

    monkeypatch.setattr(guard_rank, 'read_cdp_cookies', lambda cdp, timeout=10.0: (secret, 5555))
    monkeypatch.setattr(guard_rank, '_default_fetch_json', fake_fetch)
    monkeypatch.setattr(guard_rank.time, 'sleep', lambda _: None)

    out_file = tmp_path / 'ranks.json'
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'bili-live', 'guard-rank', 'mine',
            '--cdp-url', 'http://127.0.0.1:9222',
            '--types', 'month,total',
            '--format', 'table',
            '--output', str(out_file),
        ],
    )
    code = main()
    captured = capsys.readouterr()
    assert code == 0
    assert '主播甲' in captured.out and '主播乙' in captured.out
    assert 'super_secret_cookie_value' not in captured.out
    assert 'super_secret_cookie_value' not in captured.err
    saved_text = out_file.read_text(encoding='utf-8')
    assert 'super_secret_cookie_value' not in saved_text
    saved = json.loads(saved_text)
    assert saved['rooms_discovered'] == 3
    assert saved['rooms_targeted'] == 2
    assert saved['rooms_completed'] == 2
    assert len(saved['room_errors']) == 1 and saved['room_errors'][0]['anchor_uid'] == 800003
    assert saved['rooms'][0]['room_id'] == 111111
    assert saved['rooms'][0]['ranks']['month']['me']['score'] == 50000
    assert saved['rooms'][0]['ranks']['total']['me']['score'] is None
    assert saved['rooms'][1]['room_id'] == 222222
    assert saved['rooms'][1]['ranks']['month']['prev']['score'] == 30000


def test_mine_trips_circuit_breaker_on_refusal_preserving_partial_results(monkeypatch, tmp_path, capsys):
    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if parsed.path.endswith('/MedalWall'):
            return {
                'code': 0,
                'data': {
                    'list': [
                        {'target_id': 800001, 'target_name': '主播甲', 'link': 'https://live.bilibili.com/111111',
                         'medal_info': {'target_id': 800001, 'medal_name': '甲', 'level': 40, 'guard_level': 2, 'intimacy': 1}},
                        {'target_id': 800002, 'target_name': '主播乙', 'link': 'https://live.bilibili.com/222222',
                         'medal_info': {'target_id': 800002, 'medal_name': '乙', 'level': 35, 'guard_level': 3, 'intimacy': 1}},
                    ],
                },
            }
        if parsed.path.endswith('/fansMedal/panel'):
            return {'code': 0, 'data': {'special_list': [], 'list': [], 'page_info': {'has_more': False}}}
        if parsed.path.endswith('/topListNew'):
            if qs['roomid'] == ['111111']:
                return _top_list_payload(
                    num=5, page=1, pages=1,
                    top3=[_member(1, 5555, '测试号', score=1000)],
                    items=[], my_rank=1, my_accompany=10, typ=3,
                )
            raise guard_rank.GuardRankRefusedError('HTTP 412 风控或拒绝访问', status=412)
        raise AssertionError(url)

    monkeypatch.setattr(guard_rank, 'read_cdp_cookies', lambda cdp, timeout=10.0: ('SESSDATA=x; DedeUserID=5555', 5555))
    monkeypatch.setattr(guard_rank, '_default_fetch_json', fake_fetch)
    monkeypatch.setattr(guard_rank.time, 'sleep', lambda _: None)

    out_file = tmp_path / 'partial.json'
    monkeypatch.setattr(
        sys,
        'argv',
        ['bili-live', 'guard-rank', 'mine', '--cdp-url', 'http://127.0.0.1:9222', '--types', 'month', '--output', str(out_file)],
    )
    code = main()
    captured = capsys.readouterr()
    assert code == 2
    assert '412' in captured.err
    saved = json.loads(out_file.read_text(encoding='utf-8'))
    assert saved['status'] == 'refused'
    assert saved['rooms_completed'] == 1
    assert saved['rooms'][0]['room_id'] == 111111


def test_mine_discovery_auth_error_writes_output_and_exits_2(monkeypatch, tmp_path, capsys):
    def fake_fetch(url, *, referer='https://live.bilibili.com/', cookie=None, timeout=10.0):
        raise guard_rank.GuardRankAuthError('B 站登录态无效 (code=-101)', code=-101)

    monkeypatch.setattr(guard_rank, 'read_cdp_cookies', lambda cdp, timeout=10.0: ('SESSDATA=x; DedeUserID=5555', 5555))
    monkeypatch.setattr(guard_rank, '_default_fetch_json', fake_fetch)

    out_file = tmp_path / 'auth_err.json'
    monkeypatch.setattr(
        sys,
        'argv',
        ['bili-live', 'guard-rank', 'mine', '--cdp-url', 'http://127.0.0.1:9222', '--types', 'month', '--output', str(out_file)],
    )
    code = main()
    captured = capsys.readouterr()
    assert code == 2
    assert '-101' in captured.err
    saved = json.loads(out_file.read_text(encoding='utf-8'))
    assert saved['status'] == 'auth_error'
    assert saved['rooms_completed'] == 0


def test_default_fetch_wraps_http_exception(monkeypatch):
    class _BrokenOpener:
        def open(self, req, timeout=10.0):
            raise http.client.IncompleteRead(b'partial')

    monkeypatch.setattr(guard_rank, '_HTTP_OPENER', _BrokenOpener())
    with pytest.raises(RuntimeError, match='IncompleteRead'):
        guard_rank._default_fetch_json('https://api.live.bilibili.com/test')


def test_redirect_handler_strips_cookie_cross_host():
    handler = guard_rank._SameHostCookieRedirectHandler()
    req = Request(
        'https://api.live.bilibili.com/xlive/test',
        headers={'Cookie': 'SESSDATA=secret', 'User-Agent': 'test'},
    )
    cross = handler.redirect_request(req, None, 302, 'Found', {}, 'https://other.example.com/landing')
    assert cross is not None
    assert not any(k.lower() == 'cookie' for k in cross.headers)
    assert not any(k.lower() == 'cookie' for k in cross.unredirected_hdrs)

    same = handler.redirect_request(req, None, 302, 'Found', {}, 'https://api.live.bilibili.com/xlive/next')
    assert same is not None
    assert same.get_header('Cookie') == 'SESSDATA=secret'


@pytest.mark.parametrize('bad_url', [
    'http://example.com:9222',
    'http://192.168.1.5:9222',
    'http://127.0.0.1',
    'ftp://127.0.0.1:9222',
])
def test_rejects_non_loopback_cdp_url(bad_url):
    with pytest.raises(ValueError):
        guard_rank.validate_loopback_cdp_url(bad_url)
