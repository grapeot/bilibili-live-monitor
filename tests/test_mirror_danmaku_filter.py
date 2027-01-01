"""回归测试：跨房镜像弹幕 DANMU_MSG_MIRROR 与 is_mirror=true 绝不污染本房时间线、欢迎逻辑、数仓与回填。"""
import json
import sqlite3
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bilibili_live_monitor.danmaku import (
    chat_message,
    is_danmu_msg_command,
    is_mirror_danmaku_info,
    messages,
)
from bilibili_live_monitor.finalize_context import _extract_danmu_clues
from bilibili_live_monitor.warehouse import sync_warehouse
from bilibili_live_monitor.warehouse_backfill import _danmaku_evidence
from bilibili_live_monitor.warehouse_protocol import (
    extract_raw_gift_clues,
    extract_raw_identities,
    extract_session_events,
)
from bilibili_live_monitor.welcome import observations

START = 1798380000.0
CUTOFF = 1798387200.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _frame(packet: dict) -> bytes:
    body = json.dumps(packet, ensure_ascii=False).encode('utf-8')
    return struct.pack('>IHHII', 16 + len(body), 16, 0, 5, 1) + body


def _make_danmu_info(
    *,
    ts_ms: int,
    text: str,
    uid: int,
    uname: str,
    crc32: str = 'a4bc9d8e',
    guard_level: int = 0,
    wealth_level: int = 30,
    medal: list | None = None,
    is_mirror=False,
    extra_as_dict: bool = False,
    meta_as_str: bool = False,
    top_level_mirror: bool = False,
) -> list:
    extra_obj = {'content': text}
    if is_mirror is not None:
        extra_obj['is_mirror'] = is_mirror
    meta_obj = {
        'extra': extra_obj if extra_as_dict else json.dumps(extra_obj, ensure_ascii=False),
        'user': {
            'uid': uid,
            'base': {
                'name': uname,
                'face': 'https://i2.hdslb.com/bfs/face/' + ('a' * 40) + '.jpg',
                'is_mystery': False,
            },
            'wealth': {'level': wealth_level},
        },
    }
    if top_level_mirror:
        meta_obj['is_mirror'] = True
    slot0 = [0, 4, 25, 14893055, ts_ms, 0, 0, crc32, 0, 0, 0, '', 0, '{}', '{}',
             json.dumps(meta_obj, ensure_ascii=False) if meta_as_str else meta_obj]
    info = [
        slot0,
        text,
        [uid, uname, 0, 0, 0, 10000, 1, ''],
        medal if medal is not None else [],
        [1, 0, 0, 0],
        ['', ''],
        0,
        guard_level,
    ]
    return info


def test_is_danmu_msg_command_and_mirror_detection():
    assert is_danmu_msg_command('DANMU_MSG') is True
    assert is_danmu_msg_command('DANMU_MSG:4:0:2:2:2:0') is True
    assert is_danmu_msg_command('DANMU_MSG_MIRROR') is False
    assert is_danmu_msg_command('DANMU_AGGREGATION') is False
    assert is_danmu_msg_command('') is False
    assert is_danmu_msg_command(None) is False

    normal = _make_danmu_info(ts_ms=int((START + 10) * 1000), text='普通弹幕', uid=1001, uname='观众甲', is_mirror=False)
    mirror_bool = _make_danmu_info(ts_ms=int((START + 11) * 1000), text='镜像弹幕', uid=2002, uname='对面观众', is_mirror=True)
    mirror_int = _make_danmu_info(ts_ms=int((START + 12) * 1000), text='镜像整数', uid=2003, uname='对面观众2', is_mirror=1)
    mirror_dict = _make_danmu_info(
        ts_ms=int((START + 13) * 1000), text='字典镜像', uid=2004, uname='对面观众3', is_mirror=True, extra_as_dict=True
    )
    mirror_str_meta = _make_danmu_info(
        ts_ms=int((START + 14) * 1000), text='字符串元镜像', uid=2005, uname='对面观众4', is_mirror=True, meta_as_str=True
    )
    mirror_top = _make_danmu_info(
        ts_ms=int((START + 15) * 1000), text='顶层镜像', uid=2006, uname='对面观众5', is_mirror=None, top_level_mirror=True
    )
    non_mirror_num = _make_danmu_info(ts_ms=int((START + 16) * 1000), text='非镜像数字', uid=1002, uname='观众乙', is_mirror=123)
    non_mirror_float = _make_danmu_info(ts_ms=int((START + 17) * 1000), text='非镜像浮点', uid=1003, uname='观众丙', is_mirror=1.0)
    non_mirror_str1 = _make_danmu_info(ts_ms=int((START + 18) * 1000), text='非镜像串1', uid=1004, uname='观众丁', is_mirror='1')
    non_mirror_str_true = _make_danmu_info(ts_ms=int((START + 19) * 1000), text='非镜像串真', uid=1005, uname='观众戊', is_mirror='true')

    # JSON 换行/制表符空白与畸形 JSON 边界
    ws_mirror_info = _make_danmu_info(ts_ms=int((START + 20) * 1000), text='空白镜像', uid=2007, uname='对面观众6', is_mirror=False)
    ws_mirror_info[0][15]['extra'] = '{"content": "空白镜像",\n\t"is_mirror":\n\ttrue}'
    ws_mirror_int_info = _make_danmu_info(ts_ms=int((START + 21) * 1000), text='空白整型', uid=2008, uname='对面观众7', is_mirror=False)
    ws_mirror_int_info[0][15]['extra'] = '{"is_mirror":\t1}'
    malformed_meta_info = _make_danmu_info(ts_ms=int((START + 22) * 1000), text='畸形元', uid=1006, uname='观众己', is_mirror=False)
    malformed_meta_info[0][15] = '{"is_mirror": true'
    malformed_extra_info = _make_danmu_info(ts_ms=int((START + 23) * 1000), text='畸形扩展', uid=1007, uname='观众庚', is_mirror=False)
    malformed_extra_info[0][15]['extra'] = '{"is_mirror": true'

    assert is_mirror_danmaku_info(normal) is False
    assert is_mirror_danmaku_info(non_mirror_num) is False
    assert is_mirror_danmaku_info(non_mirror_float) is False
    assert is_mirror_danmaku_info(non_mirror_str1) is False
    assert is_mirror_danmaku_info(non_mirror_str_true) is False
    assert is_mirror_danmaku_info(malformed_meta_info) is False
    assert is_mirror_danmaku_info(malformed_extra_info) is False
    assert is_mirror_danmaku_info(mirror_bool) is True
    assert is_mirror_danmaku_info(mirror_int) is True
    assert is_mirror_danmaku_info(mirror_dict) is True
    assert is_mirror_danmaku_info(mirror_str_meta) is True
    assert is_mirror_danmaku_info(mirror_top) is True
    assert is_mirror_danmaku_info(ws_mirror_info) is True
    assert is_mirror_danmaku_info(ws_mirror_int_info) is True


def test_danmaku_and_welcome_ignore_mirror_packets():
    normal_info = _make_danmu_info(ts_ms=int((START + 10) * 1000), text='本房弹幕', uid=1001, uname='本房观众')
    colon_info = _make_danmu_info(ts_ms=int((START + 15) * 1000), text='冒号变体', uid=1002, uname='变体观众')
    mirror_cmd_info = _make_danmu_info(
        ts_ms=int((START + 20) * 1000), text='跨房镜像弹幕', uid=999001, uname='外部观众', guard_level=2, is_mirror=True
    )
    mirror_flag_only_info = _make_danmu_info(
        ts_ms=int((START + 25) * 1000), text='带标记的镜像', uid=999002, uname='外部观众2', is_mirror=True
    )

    pkt_normal = {'cmd': 'DANMU_MSG', 'info': normal_info}
    pkt_colon = {'cmd': 'DANMU_MSG:4:0:2:2:2:0', 'info': colon_info}
    pkt_mirror_cmd = {'cmd': 'DANMU_MSG_MIRROR', 'info': mirror_cmd_info}
    pkt_mirror_flag = {'cmd': 'DANMU_MSG', 'info': mirror_flag_only_info}

    assert chat_message(normal_info)['text'] == '本房弹幕'
    assert chat_message(mirror_cmd_info) is None

    decoded = (
        messages(_frame(pkt_normal))
        + messages(_frame(pkt_colon))
        + messages(_frame(pkt_mirror_cmd))
        + messages(_frame(pkt_mirror_flag))
    )
    assert [m['text'] for m in decoded] == ['本房弹幕', '冒号变体']

    assert len(observations(pkt_normal, _iso(START + 10))) == 1
    assert len(observations(pkt_colon, _iso(START + 15))) == 1
    assert observations(pkt_mirror_cmd, _iso(START + 20)) == []
    assert observations(pkt_mirror_flag, _iso(START + 25)) == []


def test_warehouse_protocol_backfill_and_finalize_ignore_mirror_danmaku():
    normal_info = _make_danmu_info(ts_ms=int((START + 10) * 1000), text='本房发言', uid=1001, uname='本房观众')
    colon_info = _make_danmu_info(ts_ms=int((START + 12) * 1000), text='本房变体', uid=1002, uname='变体观众')
    mirror_info = _make_danmu_info(
        ts_ms=int((START + 20) * 1000),
        text='跨房镜像弹幕',
        uid=999001,
        uname='对面提督',
        crc32='11223344',
        guard_level=2,
        wealth_level=79,
        medal=[45, '对面牌', '对面主播', 888888, 0, '', 0, 0, 0, 0, 2, 1, 777777],
        is_mirror=True,
    )
    mirror_cmd_without_flag = _make_danmu_info(
        ts_ms=int((START + 22) * 1000),
        text='仅命令名镜像',
        uid=999002,
        uname='对面舰长',
        crc32='55667788',
        guard_level=3,
        is_mirror=False,
    )
    mirror_flag_on_danmu_msg = _make_danmu_info(
        ts_ms=int((START + 24) * 1000),
        text='普通命令但带镜像标记',
        uid=999003,
        uname='对面总督',
        crc32='99aabbcc',
        guard_level=1,
        is_mirror=True,
    )

    pkt_normal = {'cmd': 'DANMU_MSG', 'info': normal_info}
    pkt_colon = {'cmd': 'DANMU_MSG:4:0:2:2:2:0', 'info': colon_info}
    pkt_mirror = {'cmd': 'DANMU_MSG_MIRROR', 'info': mirror_info}
    pkt_mirror_noflag = {'cmd': 'DANMU_MSG_MIRROR', 'info': mirror_cmd_without_flag}
    pkt_flag_only = {'cmd': 'DANMU_MSG', 'info': mirror_flag_on_danmu_msg}

    # 1. extract_raw_identities
    assert extract_raw_identities('DANMU_MSG', pkt_normal)[0][0][0] == 1001
    assert extract_raw_identities('DANMU_MSG:4:0:2:2:2:0', pkt_colon)[0][0][0] == 1002
    assert extract_raw_identities('DANMU_MSG_MIRROR', pkt_mirror) == ([], None)
    assert extract_raw_identities('DANMU_MSG_MIRROR', pkt_mirror_noflag) == ([], None)
    assert extract_raw_identities('DANMU_MSG', pkt_flag_only) == ([], None)

    raw_rows = [
        (1, _iso(START + 10), 'DANMU_MSG', pkt_normal),
        (2, _iso(START + 12), 'DANMU_MSG:4:0:2:2:2:0', pkt_colon),
        (3, _iso(START + 20), 'DANMU_MSG_MIRROR', pkt_mirror),
        (4, _iso(START + 22), 'DANMU_MSG_MIRROR', pkt_mirror_noflag),
        (5, _iso(START + 24), 'DANMU_MSG', pkt_flag_only),
    ]

    # 2. extract_raw_gift_clues：镜像弹幕的明文 UID/昵称/大航海等级不得作为本房盲盒线索来源
    blind_pkt = {
        'cmd': 'SEND_GIFT',
        'data': {
            'uid': 0,
            'uname': '对***',
            'giftId': 32251,
            'giftName': '心动盲盒',
            'num': 1,
            'price': 15000,
            'total_coin': 15000,
            'coin_type': 'gold',
            'timestamp': int(START + 21),
            'tid': 'tid_blind_mirror_test',
            'blind_gift': {'original_gift_name': '心动盲盒', 'original_gift_price': 15000},
            'medal_info': {
                'target_id': 555555,
                'medal_level': 21,
                'medal_name': '本房牌',
                'guard_level': 2,
            },
            'guard_level': 2,
        },
    }
    clues = extract_raw_gift_clues(
        [*raw_rows, (6, _iso(START + 21), 'SEND_GIFT', blind_pkt)],
        session_bounds=(START, CUTOFF),
        anchor_uid=555555,
    )
    assert clues['all_gifts'][0]['inferred_uid'] is None

    # 3. extract_session_events：镜像弹幕不得进入 fact_events
    events = extract_session_events('10086', START, CUTOFF, raw_rows, anchor_uid=555555)
    assert [e['content_text'] for e in events] == ['本房发言', '本房变体']
    assert [e['raw_uid'] for e in events] == [1001, 1002]

    # 4. warehouse_backfill._danmaku_evidence 与 finalize_context._extract_danmu_clues
    source = {
        'raw': [
            (_iso(START + 10), 'DANMU_MSG', pkt_normal),
            (_iso(START + 20), 'DANMU_MSG_MIRROR', pkt_mirror),
            (_iso(START + 24), 'DANMU_MSG', pkt_flag_only),
        ],
        'items': [],
    }
    clues_by_key, _ = _danmaku_evidence(source)
    assert len(clues_by_key) == 1

    pool, _ = _extract_danmu_clues(source)
    assert 1001 in pool.uname_by_uid
    assert 999001 not in pool.uname_by_uid
    assert 999003 not in pool.uname_by_uid


def test_sync_warehouse_excludes_danmu_msg_mirror(tmp_path: Path):
    src_db = tmp_path / 'monitor.sqlite3'
    with sqlite3.connect(src_db) as conn:
        conn.execute(
            'CREATE TABLE raw_events (id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'room_id TEXT, session_id TEXT, received_utc TEXT, command TEXT, data TEXT)'
        )
        normal_pkt = {
            'cmd': 'DANMU_MSG',
            'info': _make_danmu_info(ts_ms=int((START + 30) * 1000), text='真弹幕', uid=1001, uname='本房观众'),
        }
        colon_pkt = {
            'cmd': 'DANMU_MSG:4:0:2:2:2:0',
            'info': _make_danmu_info(ts_ms=int((START + 40) * 1000), text='变体弹幕', uid=1002, uname='变体观众'),
        }
        mirror_pkt = {
            'cmd': 'DANMU_MSG_MIRROR',
            'info': _make_danmu_info(
                ts_ms=int((START + 50) * 1000),
                text='跨房镜像弹幕',
                uid=999001,
                uname='对面观众',
                guard_level=2,
                wealth_level=79,
                is_mirror=True,
            ),
        }
        conn.executemany(
            'INSERT INTO raw_events (room_id, session_id, received_utc, command, data) VALUES (?, ?, ?, ?, ?)',
            [
                ('6001', 's1', _iso(START + 30), 'DANMU_MSG', json.dumps(normal_pkt, ensure_ascii=False)),
                ('6001', 's1', _iso(START + 40), 'DANMU_MSG:4:0:2:2:2:0', json.dumps(colon_pkt, ensure_ascii=False)),
                ('6001', 's1', _iso(START + 50), 'DANMU_MSG_MIRROR', json.dumps(mirror_pkt, ensure_ascii=False)),
            ],
        )

    sessions_root = tmp_path / 'live_sessions'
    sdir = sessions_root / 'sess_mirror_test'
    sdir.mkdir(parents=True)
    (sdir / 'workflow.json').write_text(json.dumps({'stage': 'completed', 'session_key': 'sess_mirror_test'}))
    live_start_bjt = datetime.fromtimestamp(START, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    (sdir / 'config.json').write_text(json.dumps({
        'workspace': str(sdir),
        'room_id': '6001',
        'label': '测试房',
        'database': str(src_db),
        'start_utc': _iso(START),
        'live_start': live_start_bjt,
        'deadline': CUTOFF,
        'local_only': True,
    }))
    (sdir / 'state.json').write_text(json.dumps({'cutoff': CUTOFF, 'last_live_at': CUTOFF}))

    wh_path = tmp_path / 'warehouse.sqlite3'
    sync_warehouse(
        wh_path,
        sources=[('anonymous', src_db)],
        session_roots=[sessions_root],
    )

    with sqlite3.connect(wh_path) as wh:
        ev_rows = wh.execute(
            'SELECT raw_uid, content_text FROM fact_events ORDER BY event_ts'
        ).fetchall()
        assert ev_rows == [(1001, '真弹幕'), (1002, '变体弹幕')]

        pres_uids = [r[0] for r in wh.execute('SELECT resolved_uid FROM fact_session_presence ORDER BY resolved_uid')]
        assert pres_uids == [1001, 1002]

        dim_uids = [r[0] for r in wh.execute('SELECT uid FROM dim_users ORDER BY uid')]
        assert dim_uids == [1001, 1002]
