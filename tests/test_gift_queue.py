"""批次排队、原片已带特效、价值下限与放大。"""
import copy
import json
import sqlite3
import subprocess

import numpy as np
import pytest
from test_gift_batch import batch_case  # noqa: F401
from test_gift_render import media_fixture  # noqa: F401

from bilibili_live_monitor import gift_batch, gift_media, gift_render


def pixels(path, at, size=(128, 96)):
    data = subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', str(at), '-i', str(path), '-frames:v', '1',
                                    '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
    return np.frombuffer(data, dtype=np.uint8).reshape(size[1], size[0], 3)


def entry(ident, at, length=2., **extra):
    return {'event_id': ident, 'at': at, 'start': at, 'end': at+length, 'plan': {'overlay': {'duration': length}},
            **extra}


def test_schedule_defers_in_order_and_skips_source_effect():
    groups = gift_batch.schedule([entry(2, 1), entry(1, 0), entry(3, 10)], queue=True)
    assert [[(e['event_id'], e['delay']) for e in g['events']] for g in groups] == [[(1, 0), (2, 1)], [(3, 0)]]
    assert groups[0]['end'] == 4
    burned = {'event_id': 9, 'at': 1, 'start': 1, 'end': 5, 'burned_in': True}
    group, = gift_batch.schedule([entry(1, 0), burned], queue=True)
    assert next(e for e in group['events'] if e['event_id'] == 1)['delay'] == 5
    assert group['end'] == 7
    assert all(e['delay'] == 0 for g in gift_batch.schedule([entry(1, 0), entry(2, 1)], queue=False)
               for e in g['events'])


def test_queue_renders_each_once_without_overlap(batch_case, tmp_path):  # noqa: F811
    args, database = batch_case
    with sqlite3.connect(database) as db:
        db.execute('DELETE FROM timeline WHERE id IN (3,4)')
    args.event_region, args.overlap = [], 'queue'
    plan = gift_batch.make_batch(args)
    scene, = plan['scenes']
    first, second = scene['overlays']
    assert first['delay'] == 0 and second['delay'] > 0
    assert second['overlay']['at'] >= first['overlay']['at']+first['overlay']['duration']-1e-6
    broken = copy.deepcopy(plan)
    broken['scenes'][0]['overlays'][1]['overlay']['at'] = second['overlay']['at']-second['delay']
    broken['scenes'][0]['overlays'][1]['delay'] = 0
    with pytest.raises(ValueError, match='时间重叠'):
        gift_batch.validate_batch(broken)
    result = gift_batch.render_batch(plan, tmp_path/'out')
    assert result['rendered_events'] == 2 and result['uncovered_events'] == 2


def test_source_effect_is_cut_not_overlaid(batch_case, tmp_path):  # noqa: F811
    args, _ = batch_case
    args.event_region, args.overlap, args.burned_in = [], 'queue', ['2=-0.2,0.8']
    args.exclude_event = [1, 3, 4, 5]
    plan = gift_batch.make_batch(args)
    scene, = plan['scenes']
    assert scene['overlays'] == [] and [w['event_id'] for w in scene['burned_in']] == [2]
    assert plan['duration'] == pytest.approx(1, abs=.04)
    result = gift_batch.render_batch(plan, tmp_path/'out')
    assert result['source_shown_events'] == 1 and result['rendered_events'] == 0
    coverage = json.loads((tmp_path/'out/coverage.json').read_text())
    assert next(e for e in coverage if e['event_id'] == 2)['status'] == 'shown_in_source'
    plan['scenes'][0]['burned_in'] = []
    with pytest.raises(ValueError):
        gift_batch.validate_batch(plan)
    args.burned_in = ['2=3,1']
    with pytest.raises(ValueError, match='起止'):
        gift_batch.make_batch(args)


def test_min_value_filters_and_keeps_unknown_price_visible(batch_case):  # noqa: F811
    args, database = batch_case
    with sqlite3.connect(database) as db:
        for ident, price in [(1, 2233000), (2, 999000)]:
            body = json.loads(db.execute('SELECT data FROM timeline WHERE id=?', (ident,)).fetchone()[0])
            body['gift'].update(price=price, coin_type='gold')
            db.execute('UPDATE timeline SET data=? WHERE id=?', (json.dumps(body), ident))
    args.min_value = 1000
    plan = gift_batch.make_batch(args)
    status = {e['event_id']: e['status'] for e in plan['inventory']}
    assert status[1] == 'planned' and status[2] == 'below_min_value'
    assert status[3] != 'below_min_value'


def test_scale_is_bounded_by_visible_content():
    info = {'w': 720, 'h': 1280}
    overlay = {'region': [0, 0, 1920, 1080], 'placement': 'center-fit'}
    plain = gift_render.effect_rect(overlay, info, (1920, 1080))
    assert plain[3] == 1080
    loose = gift_render.effect_rect({**overlay, 'scale': 1.3, 'visible': [.2, .8]}, info, (1920, 1080))
    assert loose[3] == 1404 and loose[1]+loose[3]*.2 >= 0 and loose[1]+loose[3]*.8 <= 1080
    full = gift_render.effect_rect({**overlay, 'scale': 1.3, 'visible': [0., 1.]}, info, (1920, 1080))
    assert full[3] <= 1080


@pytest.mark.parametrize('pad,expected', [
    ('scale=300:240,pad=320:240:10:0', [10, 0, 300, 240]),
    ('scale=320:180,pad=320:240:0:30', [0, 30, 320, 180]),
    ('scale=280:240,pad=320:240:20:0', None),
])
def test_only_standard_archive_borders_are_trimmed(tmp_path, pad, expected):
    path = tmp_path/'padded.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=white:s=320x240:d=1', '-vf', pad,
                    '-pix_fmt', 'yuv420p', str(path)], check=True)
    assert gift_media.trimmed_region(path, 0, 1, [320, 240]) == expected


def test_deferred_effect_without_footage_is_reported_not_fatal(batch_case):  # noqa: F811
    args, _ = batch_case
    args.event_region, args.overlap = [], 'queue'
    plan = gift_batch.make_batch(args)
    status = {e['event_id']: e for e in plan['inventory']}
    assert status[1]['status'] == 'planned'
    assert status[4]['status'] == 'uncovered' and '排队顺延' in status[4]['reason']


def test_long_queue_stays_within_scene_limit():
    groups, dropped = gift_batch.arrange([entry(n, n*3, 6.) for n in range(1, 211)], lambda a, b: None,
                                         queue=True, gap=0)
    assert dropped and all('600秒' in reason for reason in dropped.values())
    assert all(g['end']-g['start'] <= 600 for g in groups)
    assert sum(len(g['events']) for g in groups)+len(dropped) == 210


def test_burned_in_rejects_ignored_or_moved_windows(batch_case):  # noqa: F811
    args, database = batch_case
    args.event_region, args.overlap = [], 'queue'
    args.burned_in = ['5=0,1']
    with pytest.raises(ValueError, match='重复投递'):
        gift_batch.make_batch(args)
    args.burned_in, args.exclude_event = ['1=0,1'], [1]
    with pytest.raises(ValueError, match='既登记'):
        gift_batch.make_batch(args)
    args.burned_in, args.exclude_event = ['1=-0.5,0.5'], [3, 4]
    plan = gift_batch.make_batch(args)
    scene, = plan['scenes']
    effect, = scene['overlays']
    assert effect['overlay']['at'] >= scene['burned_in'][0]['end']-1e-6
    effect['overlay']['at'] -= effect['delay']
    effect['delay'] = 0
    with pytest.raises(ValueError, match='原片已带特效的时段重叠'):
        gift_batch.validate_batch(plan)


def test_blind_order_selection_covers_whole_order(monkeypatch):
    from bilibili_live_monitor import gift_blind

    def bind(session, ident, **_):
        if ident == 9:
            raise ValueError('非盲盒')
        return {'event_ids': [1, 2, 3]}
    monkeypatch.setattr(gift_blind, 'bind_event', bind)
    assert gift_batch.expand_blind('x', {2: (0, 1), 9: (2, 3)}, False) == {1: (0, 1), 2: (0, 1), 3: (0, 1), 9: (2, 3)}


def test_wide_effect_stays_inside_canvas():
    left, _, width, _ = gift_render.effect_rect(
        {'region': [0, 0, 1920, 1080], 'placement': 'center-fit', 'scale': 1.3, 'visible': [.2, .8]},
        {'w': 1280, 'h': 720}, (1920, 1080))
    assert left == 0 and width == 1920
