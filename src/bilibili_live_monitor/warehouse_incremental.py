"""页面回填的增量层：每场一个线索包，另有一份跨窗口关联索引。

采集库的礼物与弹幕行只追加。旧算法为已关联数仓的场次读取开播至今的整个房间，
而收播很久之后的事件只能通过同一连击号、订单号或礼物号影响本场。因此：
- 线索包只读本场窗口，窗口内行数或最大 id 变化就重建；
- 关联索引记录每个编号首次出现和最后一次能影响旧礼物的时间，跨出窗口的场次改走完整读取。
两者都不保存最终 UID 或归属，删掉只会多花一次重建时间。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import zlib
from contextlib import closing

from .interactive_gifts import COMMAND as INTERACTIVE_COMMAND
from .interactive_gifts import GUARD_COMMAND
from .session_source import scope_source
from .time_utils import epoch
from .warehouse_freshness import digest, encoded, write_private_bytes
from .warehouse_protocol import (
    WareGift,
    _decode_pb,
    _ts_from_proto_or_json,
    clean_uname,
    extract_raw_gift_clues,
    is_masked_name,
    pos_int,
)

# 收播后仍读这么久，覆盖迟到的礼物包与推断所看的榜单帧（前 120 秒、后 15 秒）。
MARGIN = 600
_PACK_VERSION = 1
_LINK_VERSION = 1
_CHUNK = 200_000
_LINK_COMMANDS = ('COMBO_SEND', 'SEND_GIFT', 'SEND_GIFT_V2', GUARD_COMMAND, INTERACTIVE_COMMAND)
_CLUE_FIELDS = ('tid', 'batch_index', 'event_ts', 'gift_id', 'quantity', 'is_mystery', 'is_blind_box', 'raw_uid',
                'raw_uname', 'clue_md5', 'clue_face_sha1', 'inferred_uid', 'inference_method')


# --- 线索包 -----------------------------------------------------------------

def _clues(raw, wanted):
    clues = extract_raw_gift_clues(raw)

    def slim(clue):
        return {field: clue[field] for field in _CLUE_FIELDS}

    return [[[*key, slim(clue)] for key, clue in clues['by_tid_batch'].items() if key[0] in wanted],
            [slim(clue) for clue in clues['all_gifts'] if not clue['tid']]]


def evidence(packed):
    keyed, fallback = packed
    return {'by_tid_batch': {(tid, index): clue for tid, index, clue in keyed}, 'all_gifts': fallback}


def build_pack(source, start, cutoff, linked):
    """从本场窗口提取汇总所需的全部输入；汇总规则本身仍由回填主流程执行。"""
    items = source['items']
    unresolved = any(item.get('identity_status') == 'unresolved' for _, _, item in items)
    last_named = {}
    full_read = False
    for index, (kind, at, item) in enumerate(items):
        if kind == 'gift' or item.get('sender_hidden'):
            continue
        author = clean_uname(item.get('author'))
        if not author or is_masked_name(author):
            continue
        if item.get('identity_status') == 'unresolved':
            # 带明文昵称的待消解弹幕会先经 CRC32 归属，再给礼物提供昵称；这条链只在完整读取里有。
            full_read |= linked
            continue
        uid = pos_int(item.get('sender_uid')) or pos_int((item.get('gift') or {}).get('sender_uid'))
        if uid:
            last_named[uid, epoch(at) <= cutoff] = index
    keep = set(last_named.values())
    wanted = {str(item['gift'].get('event_id')) for kind, _, item in items
              if kind == 'gift' and isinstance(item.get('gift'), dict)}
    scoped = scope_source(source, start, cutoff)
    return {
        'full_read': full_read,
        'items': [row for index, row in enumerate(items) if row[0] == 'gift' or index in keep],
        'toasts': [row for row in scoped['raw'] if row[1] == GUARD_COMMAND],
        'guard_display_times': source.get('guard_display_times', []),
        'full': _clues(source['raw'], wanted) if linked and unresolved else None,
        'scoped': _clues(scoped['raw'], wanted),
    }


class Pack:
    def __init__(self, tag, full_read, body):
        self.digest = tag.hex()
        self.full_read = full_read
        self._body = body

    def load(self):
        return json.loads(self._body())


def seal_pack(content):
    body = json.dumps(content, ensure_ascii=True, separators=(',', ':')).encode()
    return Pack(hashlib.sha256(body).digest(), content['full_read'], lambda: body)


class PackStore:
    """每场一个文件：32 字节校验码 + 32 字节内容摘要 + 1 字节标志 + 压缩正文。"""

    def __init__(self, freshness):
        self.freshness = freshness
        self.dir = freshness.directory / 'packs-v1'

    def _path(self, workspace):
        return self.dir / (digest([self.freshness.namespace, str(workspace)]) + '.pack')

    def _mac(self, workspace, key, content):
        header = encoded([_PACK_VERSION, os.environ.get('BILI_RELEASE_ID'), self.freshness.namespace,
                          str(workspace), key])
        mac = hmac.new(self.freshness.key, header, 'sha256')
        mac.update(content)
        return mac.digest()

    def read(self, workspace, key):
        if not self.freshness.has_key:
            return None
        try:
            fd = os.open(self._path(workspace), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as handle:
                saved, content = handle.read(32), handle.read()
        except OSError:
            return None
        if len(content) <= 33 or not hmac.compare_digest(saved, self._mac(workspace, key, content)):
            return None
        return Pack(content[:32], content[32] == 1, lambda: zlib.decompress(content[33:]))

    def write(self, workspace, key, pack):
        self.dir.mkdir(mode=0o700, exist_ok=True)
        self.freshness.ensure_key()
        content = bytes.fromhex(pack.digest) + bytes([pack.full_read]) + zlib.compress(pack._body(), 1)
        write_private_bytes(self._path(workspace), self._mac(workspace, key, content) + content)


# --- 跨窗口关联索引 ---------------------------------------------------------

def _keys(command, packet, received):
    """一行里可能把两个时刻的礼物连在一起的编号，及这一行能否反过来改变更早的礼物。

    晚到的连击包、同号礼物包、大航海付款能补充旧礼物的身份或去重；晚到的礼物所带的连击号、
    晚到的展示特效只影响它们自己。没有礼物号的包按时间匹配，以事件时间到接收时间作为跨度。
    """
    data = packet.get('data') if isinstance(packet, dict) else None
    if not isinstance(data, dict):
        return ()
    if command == 'COMBO_SEND':
        return ((data.get('batch_combo_id'), True),)
    if command == 'SEND_GIFT':
        return ((data.get('batch_combo_id'), False),
                _gift_key(data.get('tid'), data.get('giftId'), data.get('timestamp') or data.get('start_time'), received))
    if command == 'SEND_GIFT_V2':
        try:
            message = _decode_pb(WareGift, data)
        except Exception:  # noqa: BLE001 - 与线索提取一致：坏包不产生线索
            return ()
        if message is None:
            return ()
        return ((message.batch_combo_id, False),
                *((item.batch_combo_id, False) for item in message.items),
                *(_gift_key(item.tid, item.gift_id, item.timestamp, received) for item in message.items))
    if command == GUARD_COMMAND:
        pay = data.get('pay_info')
        return ((pay.get('payflow_id'), True),) if isinstance(pay, dict) else ()
    return ((data.get('send_id'), False),)


def _gift_key(tid, gift_id, timestamp, received):
    if str(tid or '0') != '0':
        return tid, True
    at, _ = _ts_from_proto_or_json(timestamp, received)
    return f'untracked:{gift_id}:{at}', True, at


def _token(key):
    # 只需判断相等，存短哈希即可；撞值只会让某场多做一次完整读取。
    key = str(key or '').removeprefix('interactive_pay:')
    return None if key in ('', '0') else hashlib.blake2b(key.encode(), digest_size=8).digest()


def _links_schema(db):
    if db.execute('PRAGMA user_version').fetchone()[0] != _LINK_VERSION:
        db.executescript(f'''
            DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS sources;
            CREATE TABLE sources(id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, ready INTEGER NOT NULL DEFAULT 0,
                                 raw_id INTEGER NOT NULL DEFAULT 0, timeline_id INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE links(source INTEGER, room TEXT, key BLOB, first REAL NOT NULL, last REAL NOT NULL,
                               PRIMARY KEY(source, room, key)) WITHOUT ROWID;
            CREATE INDEX long_links ON links(source, room) WHERE last - first > {MARGIN};
            PRAGMA user_version={_LINK_VERSION};
        ''')


def update_links(path, databases, open_source):
    """只扫上次之后新增的行；返回扫描行数。首次运行会扫完整个采集库。"""
    try:
        return _update_links(path, databases, open_source)
    except _BrokenIndex:
        # 索引可从采集库重建；损坏时重来一次，不拖垮整轮回填。
        for suffix in ('', '-journal'):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        return _update_links(path, databases, open_source)


class _BrokenIndex(Exception):
    pass


def _update_links(path, databases, open_source):
    scanned = 0
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as index:
        try:
            if index.execute('PRAGMA quick_check(1)').fetchone()[0] != 'ok':
                raise _BrokenIndex
            _links_schema(index)
        except sqlite3.DatabaseError as exc:
            raise _BrokenIndex from exc
        for database in sorted({db.resolve() for db in databases}):
            scanned += _index_source(index, database, open_source)
    return scanned


def _index_source(index, database, open_source):
    """单个采集库读不了时标为未就绪，它的场次走完整读取，其余照常。"""
    with index:
        index.execute('INSERT INTO sources(path) VALUES (?) ON CONFLICT(path) DO UPDATE SET ready=0', (str(database),))
    source = index.execute('SELECT id FROM sources WHERE path=?', (str(database),)).fetchone()[0]
    scanned = 0
    try:
        with closing(open_source(database)) as db:
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, cursor in (('raw_events', 'raw_id'), ('timeline', 'timeline_id')):
                if table in tables:
                    scanned += _scan(index, db, source, table, cursor)
    except (sqlite3.Error, OSError):
        logging.getLogger(__name__).warning('关联索引未能读完一个采集库，相关场次改用完整读取', exc_info=True)
        return scanned
    with index:
        index.execute('UPDATE sources SET ready=1 WHERE id=?', (source,))
    return scanned


def _scan(index, db, source, table, cursor):
    top = db.execute(f'SELECT COALESCE(MAX(id), 0) FROM {table}').fetchone()[0]
    low = index.execute(f'SELECT {cursor} FROM sources WHERE id=?', (source,)).fetchone()[0]
    if top < low:
        # 采集库被替换过：旧编号仍保守保留，从头补扫。
        low = 0
    scanned = top - low
    if table == 'raw_events':
        query = ('SELECT room_id, received_utc, command, data FROM raw_events WHERE id>? AND id<=? AND command IN ('
                 + ','.join('?' for _ in _LINK_COMMANDS) + ')')
        extra = _LINK_COMMANDS
    else:
        query = ("SELECT room_id, at_utc, NULL, data ->> '$.gift.event_id' FROM timeline"
                 " WHERE id>? AND id<=? AND kind='gift'")
        extra = ()
    while low < top:
        high = min(low + _CHUNK, top)
        spans = {}
        for room, at, command, data in db.execute(query, (low, high, *extra)):
            stamp = epoch(at)
            if command is None:
                keys = ((data, True),)
            else:
                try:
                    keys = _keys(command, json.loads(data), stamp)
                except ValueError:
                    continue
            for key, influences, *event_at in keys:
                key = _token(key)
                if key is None:
                    continue
                first, last = spans.get((room, key), (stamp, 0))
                spans[room, key] = (min(first, stamp, *event_at), max(last, stamp) if influences else last)
        with index:
            index.executemany('''
                INSERT INTO links VALUES (?,?,?,?,?) ON CONFLICT(source, room, key)
                DO UPDATE SET first=MIN(first, excluded.first), last=MAX(last, excluded.last)
            ''', [(source, room, key, *span) for (room, key), span in spans.items()])
            index.execute(f'UPDATE sources SET {cursor}=? WHERE id=?', (high, source))
        low = high
    return scanned


def has_late_link(index, database, room, cutoff):
    """本场期间出现过的编号，在窗口之后是否又出现；采集库尚未建好索引时按“是”处理。"""
    ready = index.execute('SELECT ready FROM sources WHERE path=?', (str(database),)).fetchone()
    if not ready or not ready[0]:
        return True
    return index.execute(f'''
        SELECT 1 FROM links JOIN sources ON sources.id=links.source
        WHERE path=? AND room=? AND last - first > {MARGIN} AND first<=? AND last>? LIMIT 1
    ''', (str(database), str(room), cutoff, cutoff + MARGIN)).fetchone() is not None
