"""礼物场景里的PK图层：双人比分条压在特效上方，多人宫格垫在特效下方。"""
import json
import math
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw

from . import pk_bar
from .gift_assets import sha_file

FPS = 30
FONT_KEYS = ('font', 'score_font', 'timer_font')
HIDDEN = (0, 1001, 1201)


def load_profile(path):
    """已认可样式的固定入口：纹理目录与三种字体一起登记，避免漏传后退回基础条。"""
    path = Path(path).resolve(strict=True)
    data = json.loads(path.read_text())
    if set(data) != {'style_assets', *FONT_KEYS}:
        raise ValueError('PK样式档案须且仅须包含style_assets、font、score_font、timer_font')
    result = {key: str((path.parent/value).resolve(strict=True)) for key, value in data.items()}
    result['style_sha256'] = pk_bar.style_digest(result['style_assets'])
    for key in FONT_KEYS:
        result[key+'_sha256'] = sha_file(result[key])
    return result


def check_profile(profile):
    if pk_bar.style_digest(profile['style_assets']) != profile['style_sha256'] or any(
            sha_file(profile[key]) != profile[key+'_sha256'] for key in FONT_KEYS):
        raise ValueError('PK样式素材或字体已改变')


def active_pks(database, room, origin, duration):
    lower, upper = (datetime.fromtimestamp(t, timezone.utc).isoformat()
                    for t in (origin-900, origin+duration))
    with sqlite3.connect(Path(database).as_uri()+'?mode=ro', uri=True) as db:
        rows = db.execute('SELECT data FROM raw_events WHERE room_id=? AND received_utc>=? AND received_utc<? '
                          "AND command='PK_INFO' ORDER BY received_utc,id", (str(room), lower, upper)).fetchall()
    found = {}
    for body, in rows:
        data = json.loads(body).get('data', {})
        ident = (data.get('pk_basic') or {}).get('pk_id')
        if ident is not None and data.get('members'):
            found[str(ident)] = len(data['members'])
    return found


def scene_layers(database, room, source_at, duration, profile=None):
    """返回场景内实际可见的PK；人数不支持或缺少样式时明确拒绝，不静默漏画。"""
    database = Path(database).resolve(strict=True)
    origin = pk_bar.epoch(source_at)
    layers = []
    for pk_id, count in active_pks(database, room, origin, duration).items():
        layer = {'room': str(room), 'pk_id': pk_id, 'video_start': source_at, 'duration': duration,
                 'connection': None, 'snapshots': [s for s in pk_bar.read_snapshots(database, room, pk_id, origin, duration)
                               if s['at'] < duration]}
        if count == 2:
            layer['kind'] = 'bar'
            pk_bar.require_pair(layer['snapshots'], room)
            points = [0, *(s['at'] for s in layer['snapshots'] if 0 < s['at'] < duration)]
            if all(pk_bar.display_state(layer, t)['stage'] == 'hidden' for t in points):
                continue
            if profile is None:
                raise ValueError('场景含双人PK；须以--pk-profile指定已认可样式，或用--no-pk明确不画')
        else:
            layer['kind'] = 'grid'
            states = [state for _, state in grid_track(layer) if state]
            if not states:
                continue
            for state in states:
                columns(len(state))
            if profile is None:
                raise ValueError('场景含多人PK；须以--pk-profile指定字体，或用--no-pk明确不画')
        layers.append({**layer, **profile})
    return layers


def score_text(votes):
    if votes >= 1_000_000:
        return '100W'
    # 平台的1.7w为向下截断，不四舍五入。
    return f'{votes//1000/10:.1f}W' if votes >= 10000 else str(votes)


def columns(count):
    if count == 4:
        return 2
    if 5 <= count <= 9:
        return 3
    raise ValueError('多人PK宫格目前支持4至9人')


def seated(members, room):
    """观看方自己在左上，其余沿用平台名单顺序。"""
    own = [m for m in members if str(m['room_id']) == str(room)]
    if len(own) != 1:
        raise ValueError('PK名单中不能唯一定位目标房间')
    return own+[m for m in members if str(m['room_id']) != str(room)]


def grid_track(layer):
    """[(起始帧, [(分数, 昵称)...]或None)]，只保留画面发生变化的时刻。"""
    limit = round(layer['duration']*FPS)
    states = {}
    for snapshot in layer['snapshots']:
        frame = max(0, math.ceil(snapshot['at']*FPS-1e-6))
        if frame >= limit:
            break
        members = snapshot.get('members') or []
        states[frame] = (None if snapshot['status'] in HIDDEN or not members else
                         [(score_text(m.get('votes', 0)), m['uname']) for m in seated(members, layer['room'])])
    result = []
    for frame, state in sorted(states.items()):
        if not result or result[-1][1] != state:
            result.append((frame, state))
    return result


def fitted(draw, text, font, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text+'…', font=font) > width:
        text = text[:-1]
    return text+'…'


def grid_image(size, members, font_path):
    width, height = size
    image = Image.new('RGBA', size)
    draw = ImageDraw.Draw(image)
    across = columns(len(members))
    # 8人也是3×3，空位保留；每格高度按行数均分。
    down = math.ceil(len(members)/across)
    scale = width/1600
    font = pk_bar.load_font(font_path, max(12, round(28*scale)))
    pad = round(15*scale)
    for index, (score, name) in enumerate(members):
        col, row = index % across, index//across
        x0, x1 = round(col*width/across), round((col+1)*width/across)
        y0, y1 = round(row*height/down), round((row+1)*height/down)
        draw.rectangle((x0+1, y0+1, x1-2, y1-2), outline=(216, 225, 255, 125), width=max(1, round(2*scale)))
        y = y1-round(29*scale)
        style = {'font': font, 'fill': 'white', 'stroke_width': 1, 'stroke_fill': (17, 13, 36, 255)}
        draw.text((x0+pad, y), score, anchor='lm', **style)
        room = x1-x0-3*pad-draw.textlength(score, font=font)
        draw.text((x1-pad, y), fitted(draw, name, font, room), anchor='rm', **style)
    return image


def write_grid(layer, rect, directory, prefix):
    """每次比分变化一张PNG；返回(路径, 起帧, 止帧)。"""
    track = grid_track(layer)
    limit = round(layer['duration']*FPS)
    result = []
    for index, (frame, state) in enumerate(track):
        if state is None:
            continue
        path = Path(directory)/f'{prefix}-{index:03d}.png'
        grid_image(tuple(rect[2:]), state, layer['font']).save(path)
        result.append((path, frame, (track[index+1][0] if index+1 < len(track) else limit)-1))
    return result


def write_bar(layer, rect, path):
    """逐帧生成透明比分条，供同一次编码压在特效上方。"""
    plan = {**layer, 'width': rect[2]}
    width, height = pk_bar.strip(plan, 0).size
    process = subprocess.Popen(
        ['ffmpeg', '-nostdin', '-v', 'error', '-n', '-f', 'rawvideo', '-pixel_format', 'rgba',
         '-video_size', f'{width}x{height}', '-framerate', str(FPS), '-i', 'pipe:0',
         '-c:v', 'qtrle', '-pix_fmt', 'argb', str(path)], stdin=subprocess.PIPE)
    try:
        for frame in range(math.ceil(layer['duration']*FPS-1e-6)):
            process.stdin.write(pk_bar.strip(plan, frame/FPS).tobytes())
        process.stdin.close()
        if process.wait(timeout=180):
            raise ValueError('PK比分条图层渲染失败')
    except BaseException:
        process.kill()
        process.wait()
        raise
    return path
