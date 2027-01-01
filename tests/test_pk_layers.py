"""PK图层：分数格式、座位、宫格切换与上下层次。"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from test_gift_dynamic import font_path  # noqa: F401
from test_gift_queue import pixels
from test_gift_render import media_fixture  # noqa: F401

from bilibili_live_monitor import gift_render, pk_bar, pk_layers

START = datetime(2030, 1, 1, tzinfo=timezone.utc)


def members(count, own=123, votes=0):
    return [{'room_id': n, 'uname': f'主播{n}', 'votes': votes} for n in [*range(1, count), own]]


@pytest.mark.parametrize('votes,text', [(0, '0'), (9999, '9999'), (17999, '1.7W'), (999999, '99.9W'),
                                       (1000000, '100W'), (3000000, '100W')])
def test_score_text(votes, text):
    assert pk_layers.score_text(votes) == text


def test_layout_and_seats():
    assert [pk_layers.columns(n) for n in (4, 5, 6, 8, 9)] == [2, 3, 3, 3, 3]
    with pytest.raises(ValueError, match='4至9'):
        pk_layers.columns(3)
    assert [m['room_id'] for m in pk_layers.seated(members(4), 123)] == [123, 1, 2, 3]
    with pytest.raises(ValueError, match='唯一'):
        pk_layers.seated(members(4), 999)


def test_grid_track_changes_and_hides():
    layer = {'room': '123', 'duration': 4, 'snapshots': [
        {'at': -2, 'status': 201, 'members': members(4)},
        {'at': 1, 'status': 201, 'members': members(4)},
        {'at': 2, 'status': 201, 'members': members(4, votes=10000)},
        {'at': 3, 'status': 1001, 'members': members(4)}]}
    track = pk_layers.grid_track(layer)
    assert [frame for frame, _ in track] == [0, 60, 90]
    assert track[1][1][0] == ('1.0W', '主播123') and track[-1][1] is None


@pytest.fixture
def raw(tmp_path):
    path = tmp_path/'raw.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE raw_events (id INTEGER PRIMARY KEY,room_id TEXT,received_utc TEXT,'
                   'command TEXT,data TEXT)')

    def add(count, pk_id=7, at=-5):
        origin = START.timestamp()
        body = {'data': {'pk_basic': {'pk_id': pk_id, 'status': 201, 'pk_start_time': origin-60,
                                      'pk_end_time': origin+300}, 'members': members(count)}}
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO raw_events (room_id,received_utc,command,data) VALUES ('123',?,'PK_INFO',?)",
                       ((START+timedelta(seconds=at)).isoformat(), json.dumps(body)))
    return path, add


@pytest.mark.parametrize('count', [2, 6])
def test_visible_pk_without_style_is_refused(raw, count):
    path, add = raw
    assert pk_layers.scene_layers(path, '123', START.isoformat(), 4) == []
    add(count)
    with pytest.raises(ValueError, match='pk-profile'):
        pk_layers.scene_layers(path, '123', START.isoformat(), 4)


def test_unsupported_size_fails_at_planning_and_real_grid_draws(raw, tmp_path, font_path):  # noqa: F811
    path, add = raw
    add(3)
    with pytest.raises(ValueError, match='4至9'):
        pk_layers.scene_layers(path, '123', START.isoformat(), 4)
    layer = {'room': '123', 'duration': 2, 'font': str(font_path), 'snapshots': [
        {'at': 0, 'status': 201, 'members': members(6)},
        {'at': 1, 'status': 201, 'members': members(6, votes=12345)}]}
    frames = pk_layers.write_grid(layer, [0, 0, 600, 480], tmp_path, 'g')
    assert [(a, b) for _, a, b in frames] == [(0, 29), (30, 59)]
    with Image.open(frames[1][0]) as image:
        assert image.size == (600, 480) and image.getpixel((100, 100))[3] == 0
        assert image.crop((0, 215, 100, 238)).getextrema()[3][1] == 255


def test_effect_covers_grid_and_bar_covers_effect(tmp_path, media_fixture, monkeypatch):  # noqa: F811
    args, _ = media_fixture
    plan = gift_render.make_plan(args)
    plan['pk_layers'] = [{'kind': 'grid', 'duration': plan['duration']}, {'kind': 'bar', 'duration': plan['duration']}]
    monkeypatch.setattr(pk_layers, 'check_profile', lambda layer: None)
    width, height = plan['canvas']

    def grid(layer, rect, directory, prefix):
        path = directory/f'{prefix}.png'
        Image.new('RGBA', tuple(rect[2:]), (0, 255, 0, 255)).save(path)
        return [(path, 0, 10**6)]
    monkeypatch.setattr(pk_layers, 'write_grid', grid)
    monkeypatch.setattr(pk_bar, 'strip', lambda layer, t: Image.new('RGBA', (width, 20), (255, 255, 255, 255)))
    gift_render.render(plan, tmp_path/'out')
    middle = plan['overlay']['at']+plan['overlay']['duration']/2
    before = pixels(tmp_path/'out/video.mp4', 0, (width, height))
    during = pixels(tmp_path/'out/video.mp4', middle, (width, height))
    assert before[5, width//2].min() > 220
    r, g, b = before[height//2, width//2].astype(int)
    assert g > 200 and r < 60 and b < 60
    assert abs(during[height//2, width//2].astype(int)-before[height//2, width//2]).max() > 60
    assert during[5, width//2].min() > 220
