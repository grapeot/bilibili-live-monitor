import fcntl
import json
import sqlite3
import subprocess
import urllib.error
from contextlib import suppress
from pathlib import Path

import pytest
from test_warehouse import (
    _create_completed_session,
    _create_source_db,
    _insert_raw,
    _insert_timeline_gift,
    _pb_gift_packet,
)

from bilibili_live_monitor import warehouse_backfill as bf
from bilibili_live_monitor import warehouse_freshness as freshness
from bilibili_live_monitor.time_utils import iso
from bilibili_live_monitor.warehouse import sync_warehouse

START = 1795000000.0
CLUE = 'f1f2' + '0' * 28


@pytest.fixture
def archive(tmp_path):
    db_path = tmp_path / 'source.sqlite3'
    warehouse = tmp_path / 'warehouse.sqlite3'
    root = tmp_path / 'sessions'
    cache = tmp_path / 'freshness'
    cache.mkdir(mode=0o700)
    _create_source_db(db_path)
    with sqlite3.connect(db_path) as db:
        _insert_raw(db, '123', START + 20, _pb_gift_packet(
            uid=0, uname='甲***', combo_seg=CLUE, price=1000, total_coin=1000, tid='one', timestamp=int(START + 20),
        ))
        _insert_timeline_gift(db, '123', START + 20, author='甲***', event_id='one', price=1000, total_coin=1000)
    page = _create_completed_session(root, 'synthetic', db_path, '123', START, START + 120)
    sync_warehouse(warehouse, sources=[('test', db_path)], session_roots=[root])

    def run(**kwargs):
        return bf.backfill_local_pages(warehouse, [root], freshness_dir=cache, summary_only=True, **kwargs)

    return db_path, warehouse, page, cache, run


def _insert_identity(warehouse, uid, md5, crc, name):
    with sqlite3.connect(warehouse) as db:
        db.execute('''INSERT INTO dim_users(uid,uid_md5,uid_crc32,latest_uname,first_seen_ts,last_seen_ts)
                      VALUES (?,?,?,?,?,?)''', (uid, md5, crc, name, START, START))


def test_repeatable_dry_run_and_exact_invalidation(archive, monkeypatch):
    source, warehouse, page, cache, run = archive
    original_source = source.read_bytes()
    original_page = (page / 'public/snapshot.json').read_bytes()
    cold = run()
    assert cold['counts']['would_update'] == cold['progress']['recomputed'] == 1
    assert list(cache.iterdir()) == []
    assert (page / 'public/snapshot.json').read_bytes() == original_page
    assert run(execute=True)['counts']['updated'] == 1
    assert source.read_bytes() == original_source
    private_before = {p.name: p.read_bytes() for p in page.glob('annotation*')}
    saved = {p.name: p.read_bytes() for p in cache.rglob('*') if p.is_file()}
    assert all(CLUE.encode() not in value for value in saved.values())
    assert all(p.stat().st_mode & 0o077 == 0 for p in cache.rglob('*'))

    def no_recompute(*args, **kwargs):
        pytest.fail('fresh page decoded its source or recomputed its summaries')

    with monkeypatch.context() as m:
        # warm 路径只做字节哈希指纹；任何 json 解码或汇总重算都算失效。
        m.setattr(bf, 'json_loads', no_recompute)
        m.setattr(bf, '_recompute_summaries', no_recompute)
        for _ in range(2):
            warm = run()
            assert warm['counts']['fresh'] == 1 and warm['progress']['recomputed'] == 0
            assert 'changed_sessions' not in warm and 'warehouse' not in warm
        _insert_identity(warehouse, 456, '0' * 32, 'abcdef12', '无关身份')
        with sqlite3.connect(source) as db:
            # 无旧数仓叠加时，同房冻结截点后的数据和其他房间都不失效。
            _insert_timeline_gift(db, '123', START + 125, author='迟到', event_id='late')
            _insert_timeline_gift(db, '999', START + 22, author='旁房', event_id='other')
        assert run()['counts']['fresh'] == 1
    assert {p.name: p.read_bytes() for p in cache.rglob('*') if p.is_file()} == saved

    _insert_identity(warehouse, 789, CLUE, '1234abcd', '新消解者')
    assert run()['counts']['would_update'] == 1
    assert run(execute=True)['counts']['updated'] == 1
    assert run()['counts']['fresh'] == 1
    assert {p.name: p.read_bytes() for p in page.glob('annotation*')} == private_before

    with sqlite3.connect(source) as db:
        # 窗口内补入的行让线索包重建；内容与汇总无关时收据仍有效。
        _insert_raw(db, '123', START + 30, {'cmd': 'SEND_GIFT', 'data': {'tid': 'other', 'giftId': 1}})
    assert run(execute=True)['counts']['fresh'] == 1
    assert run()['counts']['fresh'] == 1
    html = page / 'public/index.html'
    html.write_bytes(html.read_bytes() + b'\n<!-- edit -->')
    assert run(execute=True)['counts']['unchanged'] == 1
    assert run()['counts']['fresh'] == 1
    monkeypatch.setattr(freshness, 'POLICY_VERSION', freshness.POLICY_VERSION + 1)
    assert run()['progress']['recomputed'] == 1


def test_upgrade_recomputes_old_accounting_receipt(archive, monkeypatch):
    _, _, _, _, run = archive
    assert freshness.POLICY_VERSION > 1
    with monkeypatch.context() as m:
        m.setattr(freshness, 'POLICY_VERSION', 1)
        run(execute=True)
        assert run()['counts']['fresh'] == 1
    assert run()['progress']['recomputed'] == 1


def test_failed_verify_and_corrupt_receipt_never_skip(archive, monkeypatch):
    _, _, page, cache, run = archive
    before = (page / 'public/snapshot.json').read_bytes()
    with monkeypatch.context() as m:
        m.setattr(bf, 'verify_snapshot', lambda _: {'valid': False, 'errors': ['simulated']})
        with pytest.raises(ValueError, match='已自动回滚'):
            run(execute=True)
    assert [p.name for p in cache.glob('*.json')] == ['key.json']
    assert (page / 'public/snapshot.json').read_bytes() == before
    assert run(execute=True)['counts']['updated'] == 1
    record, = (p for p in cache.glob('*.json') if p.name != 'key.json')
    record.write_text('{}')
    assert run()['counts']['fresh'] == 0
    assert run()['progress']['recomputed'] == 1
    record.write_text('{')
    (page / 'public/index.html').write_text('broken')
    assert run(execute=True)['counts']['skipped_unverified'] == 1
    assert record.read_text() == '{'


def _link(page, warehouse):
    config = json.loads((page / 'config.json').read_text())
    config['warehouse_database'] = str(warehouse)
    (page / 'config.json').write_text(json.dumps(config))
    return config


def test_linked_session_matches_full_source_and_ignores_unrelated_changes(archive):
    from bilibili_live_monitor.live_share_control import source_at_cutoff
    from bilibili_live_monitor.warehouse import open_readonly_sqlite

    source, warehouse, page, cache, run = archive
    config = _link(page, warehouse)
    crc = '1234abcd'
    with sqlite3.connect(source) as db:
        info = [[0, 0, 0, 0, START + 21, 0, 0, crc], 'fixture', [0]]
        _insert_raw(db, '123', START + 21, {'cmd': 'DANMU_MSG:4:0:2:2:2:0', 'info': info})
        db.execute('INSERT INTO timeline(room_id,kind,source_key,at_utc,data) VALUES (?,?,?,?,?)',
                   ('123', 'danmaku', 'm1', iso(START + 21), json.dumps({
                       'identity_status': 'unresolved', 'text': 'fixture', 'author': '****',
                   })))
    assert run(execute=True)['counts']['updated'] == 1
    # 弹幕归属不进礼物汇总；同房很久以后的无关事件也不触发重算。
    _insert_identity(warehouse, 1234, '1' * 32, crc, '甲')
    with sqlite3.connect(source) as db:
        _insert_timeline_gift(db, '123', START + 5000, author='未来', event_id='later', sender_uid='1234')
    assert run()['counts']['fresh'] == 1
    # 真正相关的身份出现后仍会更新。
    _insert_identity(warehouse, 789, CLUE, '89abcdef', '新消解者')
    assert run(execute=True)['counts']['updated'] == 1
    assert json.loads((page / 'public/snapshot.json').read_text())['gift_summary'][0]['name'] == '新消解者'

    _, cutoff, full = source_at_cutoff(config)
    with sqlite3.connect(warehouse) as db:
        names, md5, faces, _ = bf._read_identity_dictionary(db)
    with open_readonly_sqlite(source) as db:
        projected = bf._SummaryInput(db, config, cutoff, True).fingerprint_and_source()[1]
    projected, _ = bf.overlay_session_identities_from_warehouse(projected, warehouse)
    projected = bf.scope_source(projected, config['start_utc'], cutoff)
    snapshot = json.loads((page / 'public/snapshot.json').read_text())
    expected, _ = bf.overlay_session_gift_identities(full, names, md5, faces)
    actual, _ = bf.overlay_session_gift_identities(projected, names, md5, faces)
    assert bf._recompute_summaries(snapshot, expected, cutoff) == bf._recompute_summaries(snapshot, actual, cutoff)


def test_parallel_workers_match_serial_and_precreate_key(archive):
    source, warehouse, page, cache, run = archive
    assert run(execute=True, workers=2)['counts']['updated'] == 1
    # 父进程必须在派生 worker 前写好 key.json，避免并发竞争。
    assert (cache / 'key.json').is_file()
    assert run(workers=2)['counts']['fresh'] == 1
    assert run()['counts']['fresh'] == 1


def test_same_worker_reuses_reader_and_freshness(archive, monkeypatch):
    source, warehouse, page, cache, _run = archive
    other = _create_completed_session(page.parent, 'synthetic-b', source, '123', START, START + 120)
    constructed = {'run': 0, 'fresh': 0, 'dict': 0}
    warehouse_opens = 0
    orig_run, orig_fresh, orig_dict = bf._ReadRun.__init__, freshness.Freshness.__init__, bf._read_identity_dictionary
    orig_open = bf.open_readonly_sqlite

    def wrap_run(self, *args, **kwargs):
        constructed['run'] += 1
        return orig_run(self, *args, **kwargs)

    def wrap_fresh(self, *args, **kwargs):
        constructed['fresh'] += 1
        return orig_fresh(self, *args, **kwargs)

    def wrap_dict(*args, **kwargs):
        constructed['dict'] += 1
        return orig_dict(*args, **kwargs)

    def wrap_open(path):
        nonlocal warehouse_opens
        if Path(path).resolve() == warehouse.resolve():
            warehouse_opens += 1
        return orig_open(path)

    monkeypatch.setattr(bf._ReadRun, '__init__', wrap_run)
    monkeypatch.setattr(freshness.Freshness, '__init__', wrap_fresh)
    monkeypatch.setattr(bf, '_read_identity_dictionary', wrap_dict)
    monkeypatch.setattr(bf, 'open_readonly_sqlite', wrap_open)
    try:
        bf._pool_init(str(warehouse), str(cache))
        assert constructed == {'run': 1, 'fresh': 1, 'dict': 1}
        assert warehouse_opens == 1
        run, receipt = bf._POOL['run'], bf._POOL['freshness']
        dictionary = bf._identity_dictionary(run)
        _, maps, linked = run.reader(run.warehouse_path)
        assert dictionary[1] is maps[1] is run.maps[1]
        assert dictionary[3] is linked[3]
        assert dictionary[1] is not linked[1]
        assert constructed == {'run': 1, 'fresh': 1, 'dict': 1}
        assert warehouse_opens == 1
        for entry in (page, other):
            assert bf._run_session_task(('local', str(entry), None, True))['status'] == 'updated'
        assert bf._POOL['run'] is run and bf._POOL['freshness'] is receipt
        assert constructed == {'run': 1, 'fresh': 1, 'dict': 1}
        assert warehouse_opens == 1
        for entry in (page, other):
            assert bf._run_session_task(('local', str(entry), None, False))['status'] == 'fresh'
        assert constructed == {'run': 1, 'fresh': 1, 'dict': 1}
        index_ids = {id(item) for item in receipt.indexes.values()}
        assert index_ids
        for entry in (page, other):
            assert bf._run_session_task(('local', str(entry), None, False))['status'] == 'fresh'
        assert {id(item) for item in receipt.indexes.values()} == index_ids
        assert constructed == {'run': 1, 'fresh': 1, 'dict': 1}
        assert warehouse_opens == 1
        wh = run.wh
        bf._POOL['finalizer']()
        with pytest.raises(sqlite3.ProgrammingError):
            wh.execute('SELECT 1')
    finally:
        bf._release_pool()


def test_blind_box_assignment_add_change_and_remove(tmp_path):
    source, warehouse, root, cache = (tmp_path / name for name in ('source.db', 'wh.db', 'sessions', 'cache'))
    cache.mkdir(mode=0o700)
    _create_source_db(source)
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 20, _pb_gift_packet(
            uid=0, uname='甲***', price=1000, total_coin=1000, tid='box', timestamp=int(START + 20),
            blind_orig_name='测试盲盒', blind_orig_price=100,
        ))
        _insert_timeline_gift(db, '123', START + 20, author='甲***', event_id='box', price=1000, total_coin=1000,
                              blind_gift={'original_gift_name': '测试盲盒', 'original_gift_price': 100})
    page = _create_completed_session(root, 'blind', source, '123', START, START + 120)
    sync_warehouse(warehouse, sources=[('test', source)], session_roots=[root])

    def run():
        return bf.backfill_local_pages(warehouse, [root], execute=True, freshness_dir=cache)['counts']

    run()
    assert run()['fresh'] == 1
    for uid, name in [(1234, '测试甲'), (1235, '测试乙')]:
        _insert_identity(warehouse, uid, str(uid) * 8, '1234abcd', name)
        with sqlite3.connect(warehouse) as db:
            db.execute("UPDATE fact_events SET inferred_uid=?, inference_method='blind_box_rank_window'", (uid,))
        assert run()['updated'] == 1
        assert json.loads((page / 'public/snapshot.json').read_text())['gift_summary'][0]['name'] == name
        assert run()['fresh'] == 1
    with sqlite3.connect(warehouse) as db:
        db.execute('UPDATE fact_events SET inferred_uid=NULL, inference_method=NULL')
    assert run()['updated'] == 1
    assert run()['fresh'] == 1


def test_face_missing_and_ambiguous_transitions(tmp_path):
    store = tmp_path / 'cache'
    store.mkdir(mode=0o700)
    receipt = freshness.Freshness(store, tmp_path / 'warehouse')
    path, basis = tmp_path / 'session', {'input': 'same'}
    # 头像索引中的缺失和多候选都表现为无唯一值，变为唯一时必须命中失效。
    maps = ({}, {}, {})
    (_, _, faces), keys = freshness.trace(maps)
    assert faces.get('face') is None
    receipt.remember(path, basis, maps, keys)
    assert receipt.matches(path, basis, ({123: '旁人'}, {}, {'other': 123}))
    assert not receipt.matches(path, basis, ({123: '旁人'}, {}, {'face': 123}))


def _interactive_packet(order: str, *, uid: int = 9001, name: str = '互动观众', price: int = 99900) -> dict:
    return {
        'cmd': 'REVENUE_DISPLAY_EFFECT',
        'data': {
            'send_id': order,
            'sender_uinfo': {'uid': uid, 'base': {'name': name, 'is_mystery': False}},
            'revenue_display_effect': [{
                'tid': f'interactive_pay:{order}',
                'danmaku': {'gift_num': 1, 'combo_num': 1, 'total_num': 1},
                'combo_bar': {
                    'combo_id': order, 'is_blind_gift': 0, 'batch': 0, 'count': 1, 'gift_num': 1,
                    'gift_id': 42, 'gift_name': '互动礼', 'price': price, 'total_coin': price,
                    'real_single_price': price,
                },
            }],
        },
    }


def test_interactive_gift_session_backfills_and_handles_corrupt_packet(tmp_path):
    source, warehouse, root, cache = (tmp_path / name for name in ('source.db', 'wh.db', 'sessions', 'cache'))
    cache.mkdir(mode=0o700)
    _create_source_db(source)
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 20, _pb_gift_packet(
            uid=0, uname='甲***', combo_seg=CLUE, price=1000, total_coin=1000, tid='ord1', timestamp=int(START + 20),
        ))
        _insert_timeline_gift(db, '123', START + 20, author='甲***', event_id='ord1', price=1000, total_coin=1000)
        _insert_raw(db, '123', START + 30, _interactive_packet('88001', uid=9001, name='互动甲', price=99900))
        # 仅含互动礼、无 timeline 礼物的场次也必须被 has_gift 发现并正常回填。
        _insert_raw(db, '124', START + 40, _interactive_packet('88002', uid=9002, name='旧名乙', price=50000))
    mixed = _create_completed_session(root, 'mixed', source, '123', START, START + 120)
    only_interactive = _create_completed_session(root, 'only-interactive', source, '124', START, START + 120)
    with sqlite3.connect(source) as db:
        db.execute(
            'INSERT INTO raw_events(room_id, session_id, received_utc, command, data) VALUES (?, ?, ?, ?, ?)',
            ('123', 'sess1', iso(START + 35), 'REVENUE_DISPLAY_EFFECT', '{corrupt-json'),
        )
    sync_warehouse(warehouse, sources=[('test', source)], session_roots=[root])
    _insert_identity(warehouse, 789, CLUE, '1234abcd', '解出甲')
    _insert_identity(warehouse, 9002, 'a' * 32, '5678abcd', '新名乙')

    def run(**kwargs):
        return bf.backfill_local_pages(warehouse, [root], freshness_dir=cache, summary_only=True, **kwargs)

    first = run(execute=True)
    assert first['counts']['updated'] == 2
    mixed_snap = json.loads((mixed / 'public/snapshot.json').read_text())
    assert sum(row['gift_count'] for row in mixed_snap['gift_summary']) == 2
    assert {row['name'] for row in mixed_snap['gift_summary']} == {'解出甲', '互动甲'}
    only_snap = json.loads((only_interactive / 'public/snapshot.json').read_text())
    assert only_snap['gift_summary'][0]['name'] == '新名乙'
    assert only_snap['gift_summary'][0]['gift_count'] == 1
    assert run()['counts']['fresh'] == 2


def test_pre_interactive_snapshot_caches_accounting_mismatch_and_keeps_guard(archive, monkeypatch):
    source, warehouse, page, cache, run = archive
    before = (page / 'public/snapshot.json').read_bytes()
    # 模拟 PR 引入互动礼统计前生成的旧快照：快照未计入互动礼，但源库 raw_events 中存在该事件。
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 30, _interactive_packet('88003', uid=9003, name='互动丙', price=99900))
    assert run()['counts']['skipped_accounting_mismatch'] == 1
    assert not list(cache.iterdir())
    res = run(execute=True)
    assert res['counts']['skipped_accounting_mismatch'] == 1
    assert res['progress']['recomputed'] == 1 and res['progress']['accounting_mismatch_cached'] == 0
    with monkeypatch.context() as m:
        def no_recompute(*_args, **_kwargs):
            pytest.fail('cached mismatch recomputed its gift summary')

        m.setattr(bf, '_recompute_summaries', no_recompute)
        warm = run(execute=True)
    assert warm['counts']['skipped_accounting_mismatch'] == 1 and warm['counts']['fresh'] == 0
    assert warm['progress']['recomputed'] == 0 and warm['progress']['accounting_mismatch_cached'] == 1
    assert (page / 'public/snapshot.json').read_bytes() == before

    _insert_identity(warehouse, 789, CLUE, '1234abcd', '测试身份')
    changed = run(execute=True)
    assert changed['counts']['skipped_accounting_mismatch'] == changed['progress']['recomputed'] == 1
    assert run()['progress']['accounting_mismatch_cached'] == 1

    # 若件数偏差无法由互动礼完全解释，必须继续抛错而非静默跳过。
    snap = json.loads(before)
    snap['session_summary']['gift_count'] = 99
    (page / 'public/snapshot.json').write_text(json.dumps(snap, ensure_ascii=False))
    with pytest.raises(ValueError, match='回填后礼物件数不守恒'):
        run(execute=False)


def test_interactive_gift_invalidates_old_receipt_without_bumping_policy(archive):
    source, _warehouse, _page, _cache, run = archive
    assert run(execute=True)['counts']['updated'] == 1
    assert run()['counts']['fresh'] == 1
    # 源库出现 REVENUE_DISPLAY_EFFECT 时，指纹自动变化并触发重算，无需全局作废无互动礼场次的收据。
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 30, _interactive_packet('88004', uid=9004, name='互动丁', price=99900))
    res = run(execute=False)
    assert res['counts']['fresh'] == 0
    assert res['counts']['skipped_accounting_mismatch'] == 1


def test_snapshot_with_double_counted_guard_is_skipped_without_aborting(archive):
    source, _warehouse, page, _cache, run = archive
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 30, _interactive_packet('88005', name='舰长甲', price=198000))
        _insert_raw(db, '123', START + 31, {'cmd': 'USER_TOAST_MSG_V2', 'data': {
            'sender_uinfo': {'uid': 9001}, 'guard_info': {'guard_level': 3, 'start_time': int(START + 30)},
            'pay_info': {'payflow_id': '88005', 'price': 198000, 'num': 1, 'unit': '月'}}})
    path = page / 'public/snapshot.json'
    snap = json.loads(path.read_text())
    snap['session_summary']['gift_count'] = 2
    path.write_text(json.dumps(snap, ensure_ascii=False))
    before = path.read_bytes()
    assert run(execute=True)['counts']['skipped_accounting_mismatch'] == 1
    assert path.read_bytes() == before
    snap['session_summary']['gift_count'] = 3
    path.write_text(json.dumps(snap, ensure_ascii=False))
    with pytest.raises(ValueError, match='回填后礼物件数不守恒'):
        run(execute=False)


def test_guard_display_dedup_matches_between_source_readers(archive):
    from bilibili_live_monitor.session_source import read_source

    source = archive[0]
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 30, _interactive_packet('88006'))
        _insert_raw(db, '123', START + 31, _interactive_packet('88007'))
        _insert_raw(db, '123', START + 32, {'cmd': 'USER_TOAST_MSG_V2', 'data': {'pay_info': {'payflow_id': '88006'}}})
    config = {'room_id': '123', 'start_utc': iso(START)}
    with sqlite3.connect(source) as db:
        fast = bf._SummaryInput(db, config, START + 120, False).fingerprint_and_source()[1]
    slow = read_source(source, '123', iso(START))

    def effects(data):
        return [item['gift']['event_id'] for kind, _, item in data['items']
                if kind == 'gift' and item['gift']['event_type'] == 'REVENUE_DISPLAY_EFFECT']

    assert effects(fast) == effects(slow) == ['interactive_pay:88007']


def _named_gift(db, at, *, uid, tid, combo=None):
    _insert_raw(db, '123', at, _pb_gift_packet(
        uid=uid, uname='乙***', combo_seg=combo, price=1000, total_coin=1000, tid=tid, timestamp=int(at)))


@pytest.mark.parametrize('event', ['late_row', 'combo', 'tid', 'toast'])
def test_late_events_reach_the_same_result_as_a_full_read(archive, event):
    """收播后很久才到、但与本场礼物同号的事件必须计入；结果与不用增量层的完整读取相同。"""
    source, warehouse, page, cache, run = archive
    _link(page, warehouse)
    _insert_identity(warehouse, 9001, '9' * 32, '1234abcd', '迟到甲')
    combo = 'batch:gift:combo_id:0:1:31039:1795000000.1'
    with sqlite3.connect(source) as db:
        if event == 'combo':
            _insert_raw(db, '123', START + 40, {'cmd': 'SEND_GIFT', 'data': {
                'tid': 'two', 'batch_combo_id': combo, 'giftId': 31039, 'num': 1, 'price': 1000, 'total_coin': 1000,
                'coin_type': 'gold', 'uname': '乙***', 'timestamp': int(START + 40)}})
        if event in ('combo', 'tid'):
            _insert_timeline_gift(db, '123', START + 40, author='乙***', event_id='two', event_type='SEND_GIFT',
                                  price=1000, total_coin=1000)
        if event == 'toast':
            _insert_raw(db, '123', START + 40, _interactive_packet('88010', uid=9001, price=1000))
    # 构造的礼物与旧页件数不符，写页会按守恒检查回滚；这里只需要先留下线索包和索引。
    with suppress(ValueError):
        run(execute=True)
    assert list((cache / 'packs-v1').glob('*.pack'))

    late = START + 120 + 5000
    with sqlite3.connect(source) as db:
        if event == 'late_row':
            _insert_timeline_gift(db, '123', START + 60, author='乙***', event_id='three', sender_uid='9001',
                                  price=1000, total_coin=1000)
        elif event == 'combo':
            _insert_raw(db, '123', late, {'cmd': 'COMBO_SEND', 'data': {'batch_combo_id': combo, 'uid': 9001}})
        elif event == 'tid':
            _named_gift(db, late, uid=9001, tid='two')
        else:
            _insert_raw(db, '123', late, {'cmd': 'USER_TOAST_MSG_V2', 'data': {'pay_info': {'payflow_id': '88010'}}})

    def summary(**kwargs):
        seen = {}
        original = bf._recompute_summaries
        with pytest.MonkeyPatch.context() as m:
            m.setattr(bf, '_recompute_summaries', lambda *a: seen.setdefault('out', original(*a)))
            with suppress(ValueError):
                bf.backfill_local_pages(warehouse, [page.parent], **kwargs)
        return seen['out']

    incremental, full = summary(freshness_dir=cache), summary()
    assert incremental == full
    names = [row['name'] for row in incremental[0]]
    assert ('迟到甲' in names) is (event != 'toast')


def test_source_rows_are_scanned_once_for_links(archive, monkeypatch):
    source, _warehouse, _page, _cache, run = archive
    scanned = []
    original = bf.update_links
    monkeypatch.setattr(bf, 'update_links', lambda *a: scanned.append(original(*a)))
    run(execute=True)
    run(execute=True)
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 9000, {'cmd': 'COMBO_SEND', 'data': {'batch_combo_id': 'x'}})
    run(execute=True)
    assert scanned[0] > 0 and scanned[1:] == [0, 1]


def test_manual_override_change_invalidates_receipt(archive):
    _source, _warehouse, page, _cache, run = archive
    run(execute=True)
    assert run()['counts']['fresh'] == 1
    (page / 'gift_identity_overrides.json').write_text('{}')
    assert run()['progress']['recomputed'] == 1


def test_missing_or_corrupt_pack_is_rebuilt(archive):
    _source, warehouse, _page, cache, run = archive
    run(execute=True)
    pack, = (cache / 'packs-v1').glob('*.pack')
    good = pack.read_bytes()
    for content in (b'', good[:-1], good[:80] + bytes([good[80] ^ 1]) + good[81:]):
        pack.write_bytes(content)
        assert run(execute=True)['counts']['fresh'] == 1
        assert pack.read_bytes() == good


def _captured_summary(warehouse, root, **kwargs):
    seen = []
    original = bf._recompute_summaries
    with pytest.MonkeyPatch.context() as m, suppress(ValueError):
        m.setattr(bf, '_recompute_summaries', lambda *a: seen.append(original(*a)) or seen[-1])
        bf.backfill_local_pages(warehouse, [root], **kwargs)
    return seen[-1]


@pytest.mark.parametrize('case', ['plain_unresolved_chat', 'nameless_account', 'missing_status', 'untracked_gift'])
def test_unusual_inputs_reach_the_same_result_as_a_full_read(archive, case):
    source, warehouse, page, cache, run = archive
    _link(page, warehouse)
    with sqlite3.connect(source) as db:
        if case == 'plain_unresolved_chat':
            # 弹幕先经 CRC32 归属，再给同一账号的礼物提供场内昵称。
            _insert_identity(warehouse, 789, CLUE, '1234abcd', None)
            info = [[0, 0, 0, 0, START + 21, 0, 0, '1234abcd'], 'hi', [0]]
            _insert_raw(db, '123', START + 21, {'cmd': 'DANMU_MSG', 'info': info})
            db.execute('INSERT INTO timeline(room_id,kind,source_key,at_utc,data) VALUES (?,?,?,?,?)',
                       ('123', 'danmaku', 'm1', iso(START + 21), json.dumps(
                           {'identity_status': 'unresolved', 'text': 'hi', 'author': '场内昵称'})))
        elif case == 'nameless_account':
            # 只有窗口之后的弹幕露出过昵称，且尚未进入全局字典。
            _insert_identity(warehouse, 789, CLUE, '1234abcd', None)
            db.execute('INSERT INTO timeline(room_id,kind,source_key,at_utc,data) VALUES (?,?,?,?,?)',
                       ('123', 'danmaku', 'm1', iso(START + 9000), json.dumps(
                           {'identity_status': 'uid', 'sender_uid': '789', 'text': 'hi', 'author': '场内昵称'})))
        elif case == 'missing_status':
            _insert_identity(warehouse, 789, CLUE, '1234abcd', '全局昵称')
            db.execute("UPDATE timeline SET data=json_remove(data, '$.identity_status')")
            db.execute('INSERT INTO timeline(room_id,kind,source_key,at_utc,data) VALUES (?,?,?,?,?)',
                       ('123', 'danmaku', 'm1', iso(START + 21), json.dumps(
                           {'identity_status': 'unresolved', 'text': 'hi', 'author': '***'})))
        else:
            _insert_identity(warehouse, 789, '7' * 32, '1234abcd', '全局昵称')
            _insert_timeline_gift(db, '123', START + 40, author='乙***', event_type='SEND_GIFT', price=1000,
                                  total_coin=1000)
            _insert_raw(db, '123', START + 9000, {'cmd': 'SEND_GIFT', 'data': {
                'uid': 789, 'giftId': 31039, 'num': 1, 'price': 1000, 'total_coin': 1000, 'coin_type': 'gold',
                'timestamp': int(START + 40)}})
    incremental = _captured_summary(warehouse, page.parent, freshness_dir=cache)
    assert incremental == _captured_summary(warehouse, page.parent)
    expected = '全局昵称' if case in ('missing_status', 'untracked_gift') else '场内昵称'
    assert expected in [row['name'] for row in incremental[0]]


def test_corrupt_index_rebuilds_and_unreadable_source_only_affects_itself(archive, tmp_path):
    from bilibili_live_monitor.warehouse import open_readonly_sqlite
    from bilibili_live_monitor.warehouse_incremental import has_late_link, update_links

    source, _warehouse, _page, cache, run = archive
    run(execute=True)
    index = cache / 'links-v1.sqlite3'
    index.write_bytes(b'broken' * 1000)
    assert run(execute=True)['counts']['fresh'] == 1
    broken = tmp_path / 'broken.sqlite3'
    broken.write_bytes(b'broken' * 1000)
    update_links(index, [source, broken], open_readonly_sqlite)
    with sqlite3.connect(index) as db:
        assert has_late_link(db, broken.resolve(), '123', START) is True
        assert has_late_link(db, source.resolve(), '123', START + 120) is False


def test_unapplied_override_never_leaves_a_receipt(archive):
    _source, _warehouse, page, _cache, run = archive
    (page / 'gift_identity_overrides.json').write_text('{}')
    run(execute=True)
    assert run()['progress']['recomputed'] == 1


@pytest.fixture
def published(tmp_path):
    source, warehouse, root, cache = (tmp_path / name for name in ('source.db', 'wh.db', 'sessions', 'cache'))
    cache.mkdir(mode=0o700)
    _create_source_db(source)
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 20, _pb_gift_packet(
            uid=0, uname='甲***', combo_seg=CLUE, price=1000, total_coin=1000, tid='one', timestamp=int(START + 20)))
        _insert_timeline_gift(db, '123', START + 20, author='甲***', event_id='one', price=1000, total_coin=1000)
    page = _create_completed_session(root, 'published', source, '123', START, START + 120, local_only=False)
    sync_warehouse(warehouse, sources=[('test', source)], session_roots=[root])
    _insert_identity(warehouse, 789, CLUE, '1234abcd', '全局昵称')
    return source, warehouse, page, cache


def test_published_session_uses_packs_and_receipts(published, monkeypatch):
    from bilibili_live_monitor import warehouse_remote_backfill as remote

    source, warehouse, page, cache = published
    uploads = []
    monkeypatch.setattr(remote, 'read_remote_artifact', lambda _c, name: (page / 'public' / name).read_bytes())
    monkeypatch.setattr(remote, '_publish', lambda _c, tx: uploads.append(tx['files']))
    monkeypatch.setattr(remote, 'verify_remote', lambda _c: None)

    def run(**kwargs):
        return bf.backfill_local_pages(warehouse, [page.parent], freshness_dir=cache, summary_only=True, **kwargs)

    assert run()['counts']['would_publish'] == 1 and not uploads
    assert run(execute=True)['counts']['published'] == 1
    assert '全局昵称' in uploads[0]['snapshot.json']
    assert run(execute=True)['counts']['fresh'] == 1 and len(uploads) == 1
    with sqlite3.connect(warehouse) as db:
        db.execute("UPDATE dim_users SET latest_uname='改名后' WHERE uid=789")

    def publish_while_override_is_saved(_config, tx):
        uploads.append(tx['files'])
        (page / 'gift_identity_overrides.json').write_text(json.dumps({
            'schema_version': 1, 'room_id': '123', 'session_start': iso(START), 'cutoff': iso(START + 120),
            'assignments': [{'uid': '789', 'name': '人工昵称', 'transactions': [['one', 0]]}]}))

    with monkeypatch.context() as m:
        m.setattr(remote, '_publish', publish_while_override_is_saved)
        assert run(execute=True)['counts']['published'] == 1
    assert '改名后' in uploads[1]['snapshot.json']
    # 发布途中保存的人工归属不能被本轮收据盖住。
    assert run(execute=True)['counts']['published'] == 1
    assert '人工昵称' in uploads[2]['snapshot.json']

    def refuse(_config, _tx):
        raise subprocess.CalledProcessError(255, ['ssh', 'secret-script'], stderr=b'connection refused')

    (page / 'gift_identity_overrides.json').unlink()
    monkeypatch.setattr(remote, '_publish', refuse)
    failure, = run(execute=True)['failures']
    assert failure == {'session': 'published', 'status': 'remote_failed',
                       'error': 'CalledProcessError: exit 255 | connection refused'}


@pytest.mark.parametrize('delay', [1, 9000])
def test_published_session_sees_guard_payment_after_cutoff(published, delay):
    source, warehouse, page, cache = published
    with sqlite3.connect(source) as db:
        _insert_raw(db, '123', START + 119, _interactive_packet('88020', price=198000))
        _insert_raw(db, '123', START + 120 + delay, {'cmd': 'USER_TOAST_MSG_V2', 'data': {
            'pay_info': {'payflow_id': '88020'}}})
    from bilibili_live_monitor.warehouse_remote_backfill import backfill_remote_pages

    assert backfill_remote_pages(warehouse, [page.parent])['counts'] == {'would_publish': 1}
    result = bf.backfill_local_pages(warehouse, [page.parent], freshness_dir=cache)
    assert result['counts']['would_publish'] == 1


@pytest.mark.parametrize('ready, media, codes, expected', [
    (None, 'no_media', (404, 404), 'skipped_never_published'),
    (True, 'no_media', (404, 404), 'remote_failed'),
    (None, None, (404, 404), 'remote_failed'),
    (None, 'no_media', (503, 503), 'remote_failed'),
    (None, 'no_media', (404, 503), 'remote_failed'),
    (None, 'no_media', (None, 404), 'remote_failed'),
    (None, 'no_media', (404, None), 'remote_failed'),
])
def test_only_never_published_empty_session_may_be_missing_remotely(published, monkeypatch, ready, media, codes,
                                                                    expected):
    from bilibili_live_monitor import warehouse_remote_backfill as remote

    _, warehouse, page, cache = published
    (page / 'workflow.json').write_text(json.dumps({'stage': 'attention', 'media_status': media, 'ready': ready}))
    before = {p: p.read_bytes() for p in page.rglob('*') if p.is_file()}

    def read(config, name):
        code = codes[remote.FILES.index(name)]
        if code:
            raise urllib.error.HTTPError(config['url'] + name, code, 'error', None, None)
        return (page / 'public' / name).read_bytes()

    monkeypatch.setattr(remote, 'read_remote_artifact', read)
    monkeypatch.setattr(remote, '_publish', lambda *_: pytest.fail('不应发布'))
    result = bf.backfill_local_pages(warehouse, [page.parent], freshness_dir=cache, execute=True)
    assert result['counts'][expected] == 1
    assert len(result['failures']) == (expected == 'remote_failed')
    assert all(p.read_bytes() == data for p, data in before.items())


def test_attempted_upload_keeps_missing_page_a_failure(published, monkeypatch):
    from bilibili_live_monitor import warehouse_remote_backfill as remote

    _, warehouse, page, cache = published
    (page / 'workflow.json').write_text(json.dumps({'stage': 'attention', 'media_status': 'no_media'}))
    (page / 'last_verified_snapshot.json').write_text('{}')

    def missing(config, name):
        raise urllib.error.HTTPError(config['url'] + name, 404, 'error', None, None)

    monkeypatch.setattr(remote, 'read_remote_artifact', missing)
    result = bf.backfill_local_pages(warehouse, [page.parent], freshness_dir=cache, execute=True)
    assert result['counts']['remote_failed'] == 1


@pytest.mark.parametrize('stage, expected', [
    ('offline_review', 'skipped_not_completed'), ('completed', 'skipped_locked'), ('attention', 'skipped_locked')])
def test_held_lock_only_counts_after_the_session_is_finished(published, stage, expected):
    _, warehouse, page, cache = published
    (page / 'workflow.json').write_text(json.dumps({'stage': stage}))
    with (page / 'workflow.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = bf.backfill_local_pages(warehouse, [page.parent], freshness_dir=cache, execute=True)
    assert result['counts'][expected] == 1
