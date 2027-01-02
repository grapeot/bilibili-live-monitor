import asyncio
import gzip
import json
import sqlite3
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from bilibili_live_monitor.dashboard_gateway import create_gateway
from bilibili_live_monitor.message_fleet import (
    ALERT_COOLDOWN,
    ALERT_SEND_TIMEOUT,
    GIB,
    MessageStore,
    collect,
    dashboard,
    export_rows,
    import_rows,
    prune_rows,
    replay,
    shortlist,
)
from bilibili_live_monitor.rotation import RoomStatusRefused
from bilibili_live_monitor.warehouse_protocol import uid_md5


def test_storage_policy_reload_and_alert_cooldown_survive_restart(tmp_path):
    config = tmp_path / 'storage.json'
    config.write_text(json.dumps({'max_gib': 400, 'alert_gib': 390, 'alert_command': ['/fake/mail']}))
    config.chmod(0o600)
    path = tmp_path / 'messages.db'
    now = int(time.time())
    store = MessageStore(path, config)
    with closing(store.db):
        store.used_bytes = 390 * GIB - 1
        assert store.reserve_storage_alert(now) is None
        store.used_bytes += 1
        first = store.reserve_storage_alert(now)
        assert first[0] == '/fake/mail'
        assert '390.00 GiB' in first[-3]
        config.write_text('{')
        store.reload_policy()
        assert store.policy.max_gib == 400
        config.write_text(json.dumps({'max_gib': 420, 'alert_gib': 410, 'alert_command': ['/fake/mail']}))
        store.reload_policy()
        assert store.policy.max_gib == 420
        assert store.reserve_storage_alert(now + ALERT_COOLDOWN) is None
    config.write_text('{')
    reopened = MessageStore(path, config)
    with closing(reopened.db):
        assert reopened.policy.max_gib == 420
        reopened.used_bytes = 410 * GIB
        assert reopened.reserve_storage_alert(now + ALERT_COOLDOWN + ALERT_SEND_TIMEOUT - 1) is None
        assert reopened.reserve_storage_alert(now + ALERT_COOLDOWN + ALERT_SEND_TIMEOUT)[-1] != first[-1]


def test_lowering_storage_limit_discards_pending_batch(tmp_path, monkeypatch):
    monkeypatch.setattr('bilibili_live_monitor.message_fleet.GIB', 4096)
    config = tmp_path / 'storage.json'
    config.write_text('{"max_gib":400,"alert_gib":390}')
    config.chmod(0o600)
    store = MessageStore(tmp_path / 'messages.db', config)
    with closing(store.db):
        store.configure([('123456', 2)])
        store.packet('123456', {'cmd': 'DANMU_MSG'})
        config.write_text('{"max_gib":2,"alert_gib":1}')
        store.flush()
        assert store.storage_full
        assert store.db.execute('SELECT COUNT(*) FROM message_raw').fetchone() == (0,)
        assert store.db.execute('SELECT packets FROM message_rooms').fetchone() == (0,)


def test_split_databases_and_same_room_resolution(tmp_path):
    rank = tmp_path / 'rank.db'
    with closing(sqlite3.connect(rank)) as db, db:
        db.executescript('''CREATE TABLE rounds(slot_utc INTEGER, status TEXT);
            CREATE TABLE entries(slot_utc INTEGER,room_id INTEGER);
            INSERT INTO rounds VALUES(1,'captured'),(2,'captured'),(3,'error');
            INSERT INTO entries VALUES(1,123456),(1,123456),(2,123456),(1,123457),(3,123457);''')
    original = rank.read_bytes()
    rooms = shortlist(rank, 300, set())
    assert rooms == [('123456', 2)]
    messages = tmp_path / 'messages.db'
    warehouse = tmp_path / 'warehouse.db'
    with closing(sqlite3.connect(warehouse)) as db, db:
        db.execute('CREATE TABLE dim_users(uid INTEGER PRIMARY KEY,uid_md5 TEXT)')
        db.execute('INSERT INTO dim_users VALUES(?,?)', (880001, uid_md5(880001)))
    identity_bytes = warehouse.read_bytes()
    store = MessageStore(messages)
    now = int(time.time()) - 15
    gift = {'cmd': 'SEND_GIFT', 'data': {'uid': 0, 'uname': '星***', 'giftId': 3, 'giftName': '测试礼物',
        'num': 1, 'coin_type': 'gold', 'total_coin': 1000, 'timestamp': now, 'tid': 'test-order',
        'batch_combo_id': f'batch:gift:combo_id:{uid_md5(880001)}:999999:3:{now}'}}
    identity = {'cmd': 'LIKE_INFO_V3_CLICK', 'data': {'uid': 880001, 'uname': '星星'}}
    with closing(store.db):
        store.configure(rooms)
        store.packet('123456', gift, now)
        store.packet('123456', gift, now + 1)
        store.packet('123457', identity, now + 2)
        store.flush()
        assert [e['resolved_uid'] for e in replay(messages, '123456', now-1, now+10)] == [None]
        resolved = replay(messages, '123456', now-1, now+10, warehouse)
        assert [(e['resolved_uid'], e['resolution_basis']) for e in resolved] == [(880001, 'global_md5')]
        store.packet('123456', identity, now + 3)
        store.flush()
        gifts = [e for e in replay(messages, '123456', now-1, now+10) if e['kind'] == 'gift']
        assert [(e['resolved_uid'], e['resolution_basis']) for e in gifts] == [(880001, 'same_room_md5')]
    assert rank.read_bytes() == original
    assert warehouse.read_bytes() == identity_bytes
    config = {'instances': [{'id': 'test', 'label': '测试', 'url': 'http://127.0.0.1:8765'}],
              'message_database': str(messages)}
    with TestClient(create_gateway(config)) as http:
        response = http.get('/api/dashboard/message-fleet')
    assert response.status_code == 200
    assert set(response.json()) == {'enabled', 'online', 'rooms', 'paused', 'storage_full'}
    assert response.json()['rooms'][0]['gift_packets'] == 2
    assert '880001' not in response.text and 'test-order' not in response.text


@pytest.mark.asyncio
async def test_collect_has_no_media_or_asr_dependency_and_closes_connection(tmp_path):
    received = asyncio.Event()

    class Source:
        async def acquire_handshake_slot(self):
            pass

        async def room_statuses(self, rows, *, status_only):
            assert status_only
            return {row['url']: {'room_id': row['url'], 'live_status': 1} for row in rows}

        async def stream_danmaku(self, room, callback, *, allow_connect):
            assert allow_connect()
            callback({'kind': 'transport', 'state': 'connected'})
            callback({'kind': 'raw_event', 'packet': {'cmd': 'DANMU_MSG:4:0', 'info': []}})
            received.set()
            await asyncio.Future()

    path = tmp_path / 'messages.db'
    store = MessageStore(path)
    with closing(store.db):
        task = asyncio.create_task(collect(store, [('123456', 2)], Source()))
        await asyncio.wait_for(received.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert dashboard(path)['rooms'][0]['danmaku'] == 1
        assert store.db.execute('SELECT reason FROM message_connections').fetchone() == ('stopped',)


def test_mixed_database_remains_untouched(tmp_path):
    path = tmp_path / 'messages.db'
    store = MessageStore(path)
    with closing(store.db), store.db:
        store.db.execute('CREATE TABLE foreign_data(secret TEXT)')
    before = path.read_bytes()
    with pytest.raises(ValueError, match='拒绝'):
        MessageStore(path)
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_fleet_batch_failure_then_refusal(tmp_path):
    reached = asyncio.Event()
    batch_starts = []
    streams = []

    class Source:
        async def acquire_handshake_slot(self):
            pass

        async def room_statuses(self, rows, *, status_only):
            first = rows[0]['url']
            batch_starts.append(first)
            if first == '100001':
                raise RuntimeError('transient batch failure')
            if first == '100081':
                reached.set()
                raise RoomStatusRefused('rate limited')
            return {r['url']: {'room_id': r['url'], 'live_status': int(r['url'] == '100041')} for r in rows}

        async def stream_danmaku(self, room, callback, *, allow_connect):
            assert allow_connect()
            streams.append(room)
            await asyncio.Future()

    path = tmp_path / 'messages.db'
    store = MessageStore(path)
    with closing(store.db):
        task = asyncio.create_task(collect(store, [(str(i), 2) for i in range(100001, 100301)], Source()))
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert batch_starts == ['100001', '100041', '100081']
        assert streams == ['100041']
        assert dashboard(path)['paused'] is True
        assert len(dashboard(path)['rooms']) == 300
    reopened = MessageStore(path)
    with closing(reopened.db):
        assert reopened.paused_until > time.time()


def test_broadcast_is_kept_as_arrival_marker_only(tmp_path):
    store = MessageStore(tmp_path / 'messages.db')
    with closing(store.db):
        store.configure([('123456', 2)])
        store.packet('123456', {'cmd': 'STOP_LIVE_ROOM_LIST', 'data': {'room_id_list': [1, 2]}})
        store.packet('123456', {'cmd': 'DANMU_MSG'})
        store.packet('123456', {'cmd': 'NOTICE_MSG'})
        store.flush()
        assert store.db.execute('SELECT command,payload FROM message_raw ORDER BY id').fetchall() == [
            ('STOP_LIVE_ROOM_LIST', '{}'), ('DANMU_MSG', '{"cmd":"DANMU_MSG"}')]
        assert store.db.execute('SELECT packets FROM message_rooms').fetchone() == (1,)


def test_incremental_export_import_and_confirmed_prune(tmp_path):
    remote, local = tmp_path / 'remote.db', tmp_path / 'local.db'
    first, second = tmp_path / '1.gz', tmp_path / '2.gz'
    store = MessageStore(remote)
    with closing(store.db):
        store.configure([('123456', 2)])
        connection = store.open_connection('123456')
        for n in range(5):
            store.packet('123456', {'cmd': 'DANMU_MSG', 'n': n}, received=100.0 + n)
        store.flush()
        receipt = export_rows(remote, 0, 3, first)
        assert (receipt['last'], receipt['count']) == (3, 3)
        assert import_rows(local, first) == {'last': 3, 'count': 3, 'added': 3}
        assert import_rows(local, first)['added'] == 0
        store.close_connection(connection, 'disconnected')
        receipt = export_rows(remote, 3, 100, second)
        assert import_rows(local, second) == {'last': 5, 'count': 2, 'added': 2}
        # 只删确认过且足够旧的行；采集进程仍可继续写。
        assert prune_rows(remote, receipt['source'], 4, 103.5, batch=1) == 4
        store.packet('123456', {'cmd': 'DANMU_MSG', 'n': 5})
        store.flush()
        assert [r[0] for r in store.db.execute('SELECT id FROM message_raw ORDER BY id')] == [5, 6]
        assert prune_rows(remote, receipt['source'], 6, 1e12) == 1
        assert store.db.execute('SELECT id FROM message_raw').fetchall() == [(6,)]
        with pytest.raises(ValueError, match='拒绝清理'):
            prune_rows(remote, receipt['source'] + 1, 6, 1e12)
    with closing(sqlite3.connect(local)) as db:
        assert db.execute('SELECT COUNT(*) FROM message_raw').fetchone() == (5,)
        assert db.execute('SELECT reason FROM message_connections').fetchone() == ('disconnected',)


def test_import_rejects_gap_replaced_source_and_truncated_file(tmp_path):
    def build(name):
        store = MessageStore(tmp_path / name)
        with closing(store.db):
            store.configure([('123456', 2)])
            for n in range(4):
                store.packet('123456', {'cmd': 'DANMU_MSG', 'n': n})
            store.flush()
        return tmp_path / name
    remote, other, local, dump = build('a.db'), build('b.db'), tmp_path / 'local.db', tmp_path / 'x.gz'
    export_rows(remote, 0, 1, dump)
    import_rows(local, dump)
    export_rows(remote, 2, 10, dump)
    with pytest.raises(ValueError, match='不连续'):
        import_rows(local, dump)
    export_rows(other, 1, 10, dump)
    with pytest.raises(ValueError, match='新库'):
        import_rows(local, dump)
    export_rows(remote, 1, 10, dump)
    lines = gzip.decompress(dump.read_bytes()).splitlines(keepends=True)
    dump.write_bytes(gzip.compress(b''.join(lines[:-1])))
    with pytest.raises(ValueError, match='不完整'):
        import_rows(local, dump)
    with closing(sqlite3.connect(local)) as db:
        assert db.execute('SELECT COUNT(*) FROM message_raw').fetchone() == (1,)


def test_prune_lookup_uses_time_index(tmp_path):
    path = tmp_path / 'messages.db'
    store = MessageStore(path)
    with closing(store.db):
        detail = store.db.execute('EXPLAIN QUERY PLAN SELECT id FROM message_raw WHERE id<=? AND received<? '
                                  'AND id<(SELECT MAX(id) FROM message_raw) ORDER BY received LIMIT ?',
                                  (10, 1.0, 5)).fetchall()
        assert any('message_expiry' in row[-1] for row in detail)
