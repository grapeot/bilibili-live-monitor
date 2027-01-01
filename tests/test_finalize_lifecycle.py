import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from bilibili_live_monitor import finalize_lifecycle as lifecycle
from bilibili_live_monitor import session_finalize, session_runner
from bilibili_live_monitor.audience_finalize import CURSOR_AUTHOR, actionable_work
from bilibili_live_monitor.session_budget import BudgetPaused, check_budget
from bilibili_live_monitor.session_offline import NoMediaError, exclude_empty, run_offline


def test_grace_survives_restart_and_never_stops_early(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(session_runner, 'stop_ai', lambda *a, **kw: calls.append(kw) or True)
    state = {}
    assert not lifecycle.drain({}, state, 'coordinator', 100)
    restored = json.loads(json.dumps(state))
    assert not lifecycle.drain({}, restored, 'coordinator', 219)
    assert not calls
    assert lifecycle.drain({}, restored, 'coordinator', 220)
    assert calls == [{'children': True}]


def test_idle_wake_uses_fixed_cwd_model_and_verifies_delivery(tmp_path, monkeypatch):
    calls = []
    config = {'workspace': str(tmp_path), 'model': 'synthetic/live', 'final_model': 'synthetic/final',
              'opencode_python': '/synthetic/python', 'opencode_cwd': '/synthetic/client'}
    control = {'status': {'type': 'idle'}, 'submitted': False}
    monkeypatch.setattr(lifecycle, 'ai_control', lambda c, op, **kw: control[op])
    monkeypatch.setattr(lifecycle.subprocess, 'run', lambda argv, **kw:
                        calls.append((argv, kw)) or SimpleNamespace(returncode=0, stdout='{}', stderr=''))
    state = {}
    lifecycle.supervise(config, state, 'same-session', tmp_path, 0)
    lifecycle.supervise(config, state, 'same-session', tmp_path, 300)
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert kwargs['cwd'] == config['opencode_cwd']
    assert argv[argv.index('--model') + 1] == 'synthetic/final'
    # ACK并非送达；丢失回执不重发，进程重启也从journal恢复。
    lifecycle.supervise(config, {}, 'same-session', tmp_path, 1000)
    assert len(calls) == 1
    assert json.loads((tmp_path / 'supervision.json').read_text())['delivery'] == 'unknown'
    control.update(submitted=True, status={'type': 'busy'})
    lifecycle.supervise(config, {}, 'same-session', tmp_path, 1001)
    assert len(calls) == 1
    assert json.loads((tmp_path / 'supervision.json').read_text())['delivery'] == 'verified_in_session'


def test_verified_completion_gets_bounded_publish_only_reserve(tmp_path, monkeypatch):
    config = {'workspace': str(tmp_path), 'finalize_parallel': True}
    state = {'stage': 'offline_review', 'finish_deadline': 1}
    monkeypatch.setattr(session_finalize, 'complete', lambda c: True)
    session_runner.publication_ready(config, state, 10)
    assert state['stage'] == 'finalizing' and state['publication_deadline'] == 610
    check_budget(config, state, now=609, publication=True)
    with pytest.raises(BudgetPaused):
        check_budget(config, state, now=11)  # 新派发仍不可用。
    session_runner.publication_ready(config, state, 609)
    assert state['publication_deadline'] == 610
    with pytest.raises(BudgetPaused):
        check_budget(config, state, now=610, publication=True)


@pytest.mark.parametrize('kind,key', [('talk_finalize', 'coordinator_watch'),
                                      ('audience_finalize', 'audience_watch')])
def test_resume_preserves_nonmusic_completion_contract(tmp_path, monkeypatch, kind, key):
    root = tmp_path / kind
    root.mkdir()
    config = {'workspace': str(tmp_path), 'model': 'synthetic/model',
              'opencode_python': '/synthetic/python', 'opencode_cwd': '/synthetic/client'}
    monkeypatch.setattr(lifecycle, 'ai_control', lambda *a, **kw: {'type': 'idle'})
    monkeypatch.setattr(lifecycle.subprocess, 'run', lambda *a, **kw:
                        SimpleNamespace(returncode=0, stdout='{}', stderr=''))
    state = {}
    lifecycle.supervise(config, state, 'same-session', root, 0, key=key)
    lifecycle.supervise(config, state, 'same-session', root, 600, key=key, actionable=lambda: (['work'], [], 0))
    prompt = (root / 'resume_prompt.md').read_text()
    assert '禁止音乐merge/corrections' in prompt
    assert ('talk_finalize finish' if kind == 'talk_finalize' else 'audience_crm finish') in prompt


def test_crm_waiting_result_gets_wake_and_only_one_retry(tmp_path, monkeypatch):
    calls = []
    config = {'workspace': str(tmp_path), 'model': 'synthetic/model',
              'opencode_python': 'python', 'opencode_cwd': str(tmp_path)}
    monkeypatch.setattr(lifecycle, 'ai_control', lambda c, op, **kw:
                        True if op == 'submitted' else {'type': 'idle'})
    monkeypatch.setattr(lifecycle.subprocess, 'run', lambda *a, **kw:
                        calls.append(a) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    state = {}
    lifecycle.supervise(config, state, 'same', tmp_path, 0, key='audience_watch')
    for now in (600, 1200, 1800, 2400):
        lifecycle.supervise(config, state, 'same', tmp_path, now, key='audience_watch', actionable=lambda: ([], [], 0))
    assert not calls
    for now in (3000, 3600, 4200, 4800):
        lifecycle.supervise(config, {}, 'same', tmp_path, now, key='audience_watch', actionable=lambda: (['review'], [], 0))
    assert len(calls) == 2
    assert json.loads((tmp_path / 'supervision.json').read_text())['decision'] == 'action_retry_exhausted'
    lifecycle.supervise(config, {}, 'same', tmp_path, 5400, key='audience_watch',
                        actionable=lambda: ([], ['review', 'start:2'], 1))
    assert len(calls) == 3
    journal = json.loads((tmp_path / 'supervision.json').read_text())
    assert journal['action_wakes']['review'] == [3000, 4200]
    assert journal['action_wakes']['start:2'] == [5400]


def test_crm_full_concurrency_waits_until_a_candidate_is_ready(tmp_path):
    tasks = [{'result': str(tmp_path / f'{i}.result.json')} for i in range(3)]
    (tmp_path / 'plan.json').write_text(json.dumps({'id': 'plan', 'concurrency': 2, 'tasks': tasks}))
    workers = tmp_path / 'cursor_workers'
    workers.mkdir()
    for index in range(2):
        (workers / f'{index:03d}.json').write_text(json.dumps({
            'plan_id': 'plan', 'shard': f'{index:03d}', 'state': 'running'}))
    assert actionable_work(tmp_path, 'plan', CURSOR_AUTHOR) == ([], ['start:2'], 0)
    (workers / '001.json').write_text(json.dumps({
        'plan_id': 'plan', 'shard': '001', 'state': 'awaiting_coordinator_review', 'exit_code': 0}))
    assert actionable_work(tmp_path, 'plan', CURSOR_AUTHOR) == (['review:1:None'], ['start:2'], 1)
    (tmp_path / '0.result.json').write_text('{}')
    (workers / '000.json').write_text(json.dumps({
        'plan_id': 'plan', 'backend': 'legacy_result', 'state': 'accepted'}))
    assert actionable_work(tmp_path, 'plan', CURSOR_AUTHOR) == (['review:1:None'], ['start:2'], 2)
    assert actionable_work(tmp_path, 'plan', 'native_worker') == ([], [], 2)
    assert actionable_work(tmp_path, 'plan', 'grok') == ([], ['start:1', 'start:2'], 2)


def test_native_wake_waits_for_child_sessions(tmp_path, monkeypatch):
    calls = []
    control = {'status': {'type': 'idle'}, 'tree_idle': False}
    config = {'workspace': str(tmp_path), 'author_agent': 'grok', 'model': 'synthetic/model',
              'opencode_python': 'python', 'opencode_cwd': str(tmp_path)}
    monkeypatch.setattr(lifecycle, 'ai_control', lambda c, op, **kw: control[op])
    monkeypatch.setattr(lifecycle.subprocess, 'run', lambda *a, **kw:
                        calls.append(a) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    state = {}
    for now in (0, 600):
        lifecycle.supervise(config, state, 'same', tmp_path, now, key='audience_watch',
                            actionable=lambda: ([], ['start:2'], 1))
    assert not calls
    control['tree_idle'] = True
    lifecycle.supervise(config, state, 'same', tmp_path, 1200, key='audience_watch',
                        actionable=lambda: ([], ['start:2'], 1))
    assert len(calls) == 1
    assert '原生task的grok' in (tmp_path / 'resume_prompt.md').read_text()


def test_music_wakes_only_when_candidate_arrives_and_survives_old_limit(tmp_path, monkeypatch):
    root = tmp_path / 'finalize'
    workers = root / 'cursor_workers'
    workers.mkdir(parents=True)
    result = root / '000.result.json'
    receipt = workers / '000.json'
    (root / 'plan.json').write_text(json.dumps({'id': 'plan', 'concurrency': 1, 'shards': [
        {'input': str(root / '000.input.json'), 'result': str(result)}]}))
    receipt.write_text(json.dumps({'state': 'running', 'plan_id': 'plan', 'token': 'original'}))
    (root / 'supervision.json').write_text(json.dumps({'attempts': 3, 'last_wake_at': 0}))
    config = {'workspace': str(tmp_path), 'final_subagent': 'grok_build_cli', 'model': 'synthetic/model',
              'opencode_python': 'python', 'opencode_cwd': str(tmp_path)}
    calls = []
    monkeypatch.setattr(lifecycle, 'ai_control', lambda c, op, **kw: True if op == 'submitted' else {'type': 'idle'})
    monkeypatch.setattr(lifecycle.subprocess, 'run', lambda *a, **kw:
                        calls.append(a) or SimpleNamespace(returncode=0, stdout='', stderr=''))
    for now in (300, 600, 900, 1200):
        lifecycle.supervise(config, {}, 'same', root, now, actionable=lambda: lifecycle.music_work(root))
    assert not calls
    receipt.write_text(json.dumps({'state': 'awaiting_coordinator_review', 'plan_id': 'plan', 'token': 'original'}))
    (workers / '000.result.json').write_text('{}')
    lifecycle.supervise(config, {}, 'same', root, 1500, actionable=lambda: lifecycle.music_work(root))
    assert len(calls) == 1
    assert 'review:000:original' in (root / 'resume_prompt.md').read_text()
    result.write_text('{}')
    receipt.write_text(json.dumps({'state': 'accepted', 'plan_id': 'plan', 'token': 'original'}))
    lifecycle.supervise(config, {}, 'same', root, 1800, actionable=lambda: lifecycle.music_work(root))
    assert len(calls) == 2
    assert 'finish:plan' in (root / 'resume_prompt.md').read_text()


def test_manual_publication_reserve_preserves_expired_dispatch_budget(tmp_path, monkeypatch):
    config = {'workspace': str(tmp_path), 'finalize_parallel': True}
    state = {'stage': 'offline_review', 'finish_deadline': 1}
    session_runner.pause_budget(state, 10)
    monkeypatch.setattr(session_finalize, 'complete', lambda c: False)
    with pytest.raises(ValueError, match='完成凭证'):
        session_runner.resume_paused_music_publication(config, state, 11)
    assert state['stage'] == 'attention'
    monkeypatch.setattr(session_finalize, 'complete', lambda c: True)
    (tmp_path / 'finalize').mkdir()
    (tmp_path / 'finalize/completed.json').write_text('{}')
    session_runner.resume_paused_music_publication(config, state, 12)
    assert state['publication_resume']['previous_pause']['stage'] == 'offline_review'
    assert state['stage'] == 'finalizing' and state['publication_deadline'] == 612
    with pytest.raises(BudgetPaused):
        check_budget(config, state, now=13)
    check_budget(config, state, now=611, publication=True)
    with pytest.raises(BudgetPaused):
        check_budget(config, state, now=612, publication=True)
    session_runner.pause_budget(state, 612)
    with pytest.raises(ValueError):
        session_runner.resume_paused_music_publication(config, state, 613)


def test_publication_refuses_receipt_invalidated_during_drain(tmp_path, monkeypatch):
    config = {'workspace': str(tmp_path), 'finalize_parallel': True, 'ai_enabled': True}
    state = {'stage': 'offline_review', 'finish_deadline': 1, 'final_session': 'coordinator'}
    session_runner.pause_budget(state, 10)
    (tmp_path / 'finalize').mkdir()
    (tmp_path / 'finalize/completed.json').write_text('{}')
    valid = [True]
    monkeypatch.setattr(session_finalize, 'complete', lambda c: valid[0])
    session_runner.resume_paused_music_publication(config, state, 12)
    monkeypatch.setattr(lifecycle, 'drain', lambda *a, **kw: valid.__setitem__(0, False) or True)
    monkeypatch.setattr(session_finalize, 'finish', lambda c: pytest.fail('不得重建凭证'))
    with pytest.raises(ValueError, match='终审凭证已变更'):
        session_runner.advance(config, state, 132)


def test_publication_restart_refuses_changed_destination(tmp_path, monkeypatch):
    config = {'workspace': str(tmp_path), 'remote': 'synthetic:/original'}
    state = {'stage': 'finalizing', 'publication_resume': {
        'config_sha256': session_runner.publication_config_digest(config)}}
    path = tmp_path / 'workflow.json'
    path.write_text(json.dumps(state))
    versions = iter([config, dict(config, remote='synthetic:/changed')])
    monkeypatch.setattr(session_runner, 'load_config', lambda p: next(versions))
    monkeypatch.setattr(session_runner, 'advance', lambda *a: pytest.fail('不得推进发布'))
    assert session_runner.run(tmp_path / 'config.json') == 1
    assert json.loads(path.read_text())['last_error'] == '发布恢复配置已变更'


def test_reserve_reaches_advance_without_reopening_dispatch(tmp_path, monkeypatch):
    config = {'workspace': str(tmp_path), 'finalize_parallel': True}
    state = {'stage': 'offline_review', 'finish_deadline': 1, 'final_session': 'coordinator'}
    monkeypatch.setattr(session_finalize, 'complete', lambda c: True)
    session_runner.publication_ready(config, state, 10)
    session_runner.advance(config, state, 10)
    assert state['stage'] == 'finalizing' and state['final_cleanup']['observed_complete_at'] == 10
    with pytest.raises(BudgetPaused):
        session_runner.ensure_ai(config, 'finalize')


def test_empty_source_preserved_gap_keeps_next_timestamp(tmp_path):
    empty = tmp_path / 'empty.mkv'
    empty.touch()
    os.utime(empty, (0, 0))
    row = {'path': str(empty), 'size': 0, 'mtime_ns': empty.stat().st_mtime_ns,
           'sha256': hashlib.sha256(b'').hexdigest(), 'wall_start': 100}
    valid = {'wall_start': 155, 'size': 42}
    manifest = {'cutoff': 1000, 'rows': [row, valid]}
    config = {'workspace': str(tmp_path), 'recording_segment_seconds': 300}
    exclude_empty(manifest, config)
    assert manifest['rows'] == [valid] and valid['wall_start'] == 155
    assert manifest['excluded_empty_sources'][0]['gap_end_utc'].endswith('02:35+00:00')
    assert empty.exists() and empty.stat().st_size == 0
    empty.write_bytes(b'changed')
    with pytest.raises(ValueError):
        exclude_empty(manifest, config)


def test_zero_duration_without_media_is_explicit_not_success(tmp_path):
    config = {'workspace': str(tmp_path), 'recording_root': str(tmp_path),
              'start_utc': '2030-01-01T00:00:00+00:00'}
    with pytest.raises(NoMediaError):
        run_offline(config, {'cutoff': 1})
    assert not (tmp_path / 'offline/completed.json').exists()
    assert (tmp_path / 'offline/manifest.json').exists()


def _ogg_page(body, *, header_type, granule, serial, seq):
    from bilibili_live_monitor.session_offline import _ogg_crc32

    lacing = []
    remaining = len(body)
    while remaining >= 255:
        lacing.append(255)
        remaining -= 255
    lacing.append(remaining)
    header = (
        b'OggS'
        + bytes([0, header_type])
        + int(granule).to_bytes(8, 'little', signed=True)
        + int(serial).to_bytes(4, 'little')
        + int(seq).to_bytes(4, 'little')
        + b'\x00\x00\x00\x00'
        + bytes([len(lacing)])
        + bytes(lacing)
    )
    page = header + body
    crc = _ogg_crc32(page).to_bytes(4, 'little')
    return page[:22] + crc + page[26:]


def _opus_header_only_bytes(*, extra_audio_page=False, corrupt_crc=False, trailing=b''):
    opus_head = b'OpusHead' + bytes([1, 1]) + (312).to_bytes(2, 'little') + (48000).to_bytes(4, 'little') + b'\x00\x00\x00'
    vendor = b'synthetic'
    opus_tags = b'OpusTags' + len(vendor).to_bytes(4, 'little') + vendor + (0).to_bytes(4, 'little')
    page0 = _ogg_page(opus_head, header_type=0x02, granule=0, serial=42, seq=0)
    page1 = _ogg_page(opus_tags, header_type=0x00, granule=0, serial=42, seq=1)
    if corrupt_crc:
        page1 = page1[:22] + bytes([page1[22] ^ 0xFF]) + page1[23:]
    data = page0 + page1
    if extra_audio_page:
        data += _ogg_page(b'\xf8\xff\xfe', header_type=0x04, granule=960, serial=42, seq=2)
    return data + trailing


def _row_for_file(path, *, sealed='probe_failed', wall_start=100):
    stat = path.stat()
    return {
        'path': str(path),
        'size': stat.st_size,
        'mtime_ns': stat.st_mtime_ns,
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
        'sealed': sealed,
        'wall_start': wall_start,
    }


def test_header_only_ogg_opus_stub_excluded_and_original_preserved(tmp_path):
    stub = tmp_path / 'stub.opus'
    payload = _opus_header_only_bytes()
    stub.write_bytes(payload)
    os.utime(stub, (0, 0))
    row = _row_for_file(stub, sealed='probe_failed', wall_start=100)
    valid = {'wall_start': 155, 'size': 42, 'sealed': 'sealed_readable'}
    manifest = {'cutoff': 1000, 'rows': [row, valid]}
    config = {'workspace': str(tmp_path), 'recording_segment_seconds': 300}
    exclude_empty(manifest, config)
    assert manifest['rows'] == [valid] and valid['wall_start'] == 155
    excluded = manifest['excluded_empty_sources']
    assert len(excluded) == 1
    assert excluded[0]['reason'] == 'verified_header_only_ogg_opus_no_media'
    assert excluded[0]['gap_end_utc'].endswith('02:35+00:00')
    assert stub.exists() and stub.read_bytes() == payload
    stub.write_bytes(payload + b'x')
    with pytest.raises(ValueError):
        exclude_empty(manifest, config)


def test_header_only_ogg_opus_stub_guards_against_unsafe_exclusion(tmp_path):
    config = {'workspace': str(tmp_path), 'recording_segment_seconds': 300, 'seal_seconds': 300}

    # 1. Unstable stub (recent mtime) must raise instead of excluding.
    fresh = tmp_path / 'fresh.opus'
    fresh.write_bytes(_opus_header_only_bytes())
    manifest = {'cutoff': 1000, 'rows': [_row_for_file(fresh, sealed='probe_failed')]}
    with pytest.raises(RuntimeError, match='尚未稳定'):
        exclude_empty(manifest, config)

    # 2. probe_timeout must NOT be excluded even on a stable header-only stub.
    timeout_stub = tmp_path / 'timeout.opus'
    timeout_stub.write_bytes(_opus_header_only_bytes())
    os.utime(timeout_stub, (0, 0))
    row_timeout = _row_for_file(timeout_stub, sealed='probe_timeout')
    manifest = {'cutoff': 1000, 'rows': [row_timeout]}
    exclude_empty(manifest, config)
    assert manifest['rows'] == [row_timeout] and manifest['excluded_empty_sources'] == []

    # 3. Any audio packet page, corrupt CRC, truncated page, chained stream, or trailing bytes must NOT be excluded.
    header_only = _opus_header_only_bytes()
    for name, content in (
        ('with_audio.opus', _opus_header_only_bytes(extra_audio_page=True)),
        ('bad_crc.opus', _opus_header_only_bytes(corrupt_crc=True)),
        ('truncated.opus', header_only[:-3]),
        ('chained.opus', header_only + header_only),
        ('trailing.opus', _opus_header_only_bytes(trailing=b'\x00')),
        ('not_opus.mkv', header_only),
    ):
        candidate = tmp_path / name
        candidate.write_bytes(content)
        os.utime(candidate, (0, 0))
        row = _row_for_file(candidate, sealed='probe_failed')
        manifest = {'cutoff': 1000, 'rows': [row]}
        exclude_empty(manifest, config)
        assert manifest['rows'] == [row] and manifest['excluded_empty_sources'] == []

    # 3b. Independent RFC 3533 Ogg CRC-32 check vector (poly 0x04C11DB7, MSB-first, init 0, no final XOR).
    from bilibili_live_monitor.session_offline import _ogg_crc32

    assert _ogg_crc32(b'123456789') == 0x89A1897F

    # 4. Frozen finalization plan must refuse exclusion.
    frozen_stub = tmp_path / 'frozen.opus'
    frozen_stub.write_bytes(_opus_header_only_bytes())
    os.utime(frozen_stub, (0, 0))
    (tmp_path / 'talk_finalize').mkdir()
    (tmp_path / 'talk_finalize/plan.json').write_text('{}')
    manifest = {'cutoff': 1000, 'rows': [_row_for_file(frozen_stub, sealed='probe_failed')]}
    with pytest.raises(ValueError, match='终审已冻结'):
        exclude_empty(manifest, config)


def test_run_offline_only_header_only_opus_stub_raises_no_media(tmp_path, monkeypatch):
    from bilibili_live_monitor import offline_asr

    root = tmp_path / 'media'
    root.mkdir()
    stub = root / 'a-20300101T000005Z-b-00000.opus'
    stub.write_bytes(_opus_header_only_bytes())
    os.utime(stub, (0, 0))

    def fake_probe(recording_root, path):
        stat = path.stat()
        return {
            'path': str(path), 'room_id': '123456', 'name': path.name,
            'suffix': path.suffix.lower(), 'size': stat.st_size,
            'mtime_ns': stat.st_mtime_ns,
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'sealed': 'probe_failed', 'probe_ok': False, 'duration_sec': None,
            'error': 'synthetic: End of file\n',
        }

    monkeypatch.setattr(offline_asr, 'probe', fake_probe)
    config = {
        'workspace': str(tmp_path),
        'recording_root': str(root),
        'start_utc': '2030-01-01T00:00:00+00:00',
        'recording_segment_seconds': 300,
        'room_id': '123456',
    }
    with pytest.raises(NoMediaError, match='无音频空录制文件'):
        run_offline(config, {'cutoff': 1893456100})
    manifest = json.loads((tmp_path / 'offline/manifest.json').read_text())
    assert manifest['rows'] == []
    assert len(manifest['excluded_empty_sources']) == 1
    assert manifest['excluded_empty_sources'][0]['reason'] == 'verified_header_only_ogg_opus_no_media'


def test_run_offline_excludes_header_only_stub_and_verifies_remaining_segments(tmp_path, monkeypatch):
    import struct

    from bilibili_live_monitor import offline_asr
    from bilibili_live_monitor.session_offline import verify_offline

    root = tmp_path / 'media'
    root.mkdir()
    stub = root / 'a-20300101T000005Z-aa-00000.opus'
    valid = root / 'a-20300101T000010Z-bb-00000.opus'
    stub.write_bytes(_opus_header_only_bytes())
    valid.write_bytes(b'synthetic-valid-opus')
    os.utime(stub, (0, 0))
    os.utime(valid, (0, 0))

    def fake_probe(recording_root, path):
        stat = path.stat()
        is_stub = path == stub
        return {
            'path': str(path), 'room_id': '123456', 'name': path.name,
            'suffix': path.suffix.lower(), 'size': stat.st_size,
            'mtime_ns': stat.st_mtime_ns,
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'sealed': 'probe_failed' if is_stub else 'sealed_readable',
            'probe_ok': not is_stub,
            'duration_sec': None if is_stub else 2.0,
            'error': 'synthetic: End of file\n' if is_stub else None,
        }

    class Worker:
        def __init__(self, *a):
            self.model = 'synthetic'
        def start(self):
            pass
        def close(self):
            pass
        def request(self, *a):
            return {'text': 'synthetic line'}

    monkeypatch.setattr(offline_asr, 'probe', fake_probe)
    monkeypatch.setattr(offline_asr, 'Worker', Worker)
    monkeypatch.setattr(offline_asr, 'decode_pcm', lambda *a: struct.pack('<f', 0.1) * 32000)
    start_utc = '2030-01-01T00:00:00+00:00'
    cutoff = 1893456020
    config = {
        'workspace': str(tmp_path),
        'recording_root': str(root),
        'start_utc': start_utc,
        'recording_segment_seconds': 300,
        'room_id': '123456',
        'asr_python': 'synthetic',
        'asr_model': 'synthetic',
    }
    destination = run_offline(config, {'cutoff': cutoff})
    config['offline_segments'] = destination
    marker = verify_offline(config, cutoff)
    assert marker['files'] == 1 and marker['segments'] == 1
    manifest = json.loads((tmp_path / 'offline/manifest.json').read_text())
    assert [r['name'] for r in manifest['rows']] == [valid.name]
    assert [r['name'] for r in manifest['excluded_empty_sources']] == [stub.name]
    assert manifest['excluded_empty_sources'][0]['reason'] == 'verified_header_only_ogg_opus_no_media'
