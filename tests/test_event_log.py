"""Durable, bounded event history without changing rotation or dry-run."""
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap.autoswitch import ErrorEvent, SwitchEvent, TickOutcome
from claude_swap.exceptions import ConfigError
from claude_swap.logging_config import AutoSwitchEventLog
from claude_swap.settings import load_settings, save_settings, set_setting, settings_path
from tests.test_consumption_ladders import ladder_fleet, readings


def read_records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def all_records(path):
    files = sorted(path.parent.glob(path.name + '.*')) + ([path] if path.exists() else [])
    return [record for file in files for record in read_records(file)]


def append_worker(path, worker):
    writer = AutoSwitchEventLog(path, max_bytes=3000, backups=20)
    for index in range(20):
        writer.append({"schemaVersion": 1, "event": "poll", "worker": worker, "index": index})


def test_setting_roundtrip_and_bad_path_leaves_store_unchanged(tmp_path):
    path = str(tmp_path / "events with spaces.jsonl")
    set_setting(tmp_path, "autoswitch.eventLogPath", path)
    set_setting(tmp_path, "autoswitch.eventLogMaxBytes", "4096")
    set_setting(tmp_path, "autoswitch.eventLogBackups", "3")
    loaded = load_settings(tmp_path)
    assert loaded.event_log_path == path
    assert loaded.event_log_max_bytes == 4096
    assert loaded.event_log_backups == 3
    save_settings(tmp_path, loaded)
    assert load_settings(tmp_path) == loaded
    before = settings_path(tmp_path).read_bytes()
    with pytest.raises(ConfigError):
        set_setting(tmp_path, "autoswitch.eventLogPath", "relative/events.jsonl")
    assert settings_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("key,value", [("eventLogMaxBytes", "0"), ("eventLogMaxBytes", "1000000000"),
                                       ("eventLogBackups", "0"), ("eventLogBackups", "31")])
def test_invalid_retention_writes_nothing(tmp_path, key, value):
    with pytest.raises(ConfigError):
        set_setting(tmp_path, "autoswitch." + key, value)
    assert not settings_path(tmp_path).exists()


def test_invalid_file_configuration_disables_path_and_clamps_retention(tmp_path):
    settings_path(tmp_path).write_text(json.dumps({"autoswitch": {
        "eventLogPath": "relative/file", "eventLogMaxBytes": -1, "eventLogBackups": 100,
    }}))
    loaded = load_settings(tmp_path)
    assert loaded.event_log_path is None
    assert loaded.event_log_max_bytes == 1024
    assert loaded.event_log_backups == 30


def test_writer_is_lazy_and_roundtrips_unicode_and_newlines_as_one_record(tmp_path):
    path = tmp_path / 'new' / 'events.jsonl'
    writer = AutoSwitchEventLog(path, max_bytes=1024, backups=2)
    assert not path.parent.exists()
    event = {"schemaVersion": 1, "event": "switch", "detail": "rung 1 → 0\nnext line"}
    writer.append(event)
    assert len(path.read_text().splitlines()) == 1
    record = read_records(path)[0]
    assert event.items() <= record.items()
    assert record['monitorId'] == writer.monitor_id
    assert record['pid'] == os.getpid()
    assert record['host']
    if os.name == 'posix':
        assert path.stat().st_mode & 0o777 == 0o600
        assert (path.parent / '.events.jsonl.lock').stat().st_mode & 0o777 == 0o600


def test_rotation_preserves_complete_records_and_bounds_retention(tmp_path):
    path = tmp_path / 'events.jsonl'
    writer = AutoSwitchEventLog(path, max_bytes=380, backups=2)
    for index in range(12):
        writer.append({"schemaVersion": 1, "event": "poll", "index": index, "padding": "x" * 80})
    files = list(tmp_path.glob('events.jsonl*'))
    assert len(files) == 3
    assert read_records(path)[-1]['index'] == 11
    assert read_records(path.with_name('events.jsonl.1'))[-1]['index'] == 10
    assert read_records(path.with_name('events.jsonl.2'))[-1]['index'] == 9
    assert all(file.stat().st_size <= 380 for file in files)
    if os.name == 'posix':
        assert all(file.stat().st_mode & 0o777 == 0o600 for file in files)


def test_one_oversized_record_is_preserved_instead_of_truncated(tmp_path):
    path = tmp_path / 'events.jsonl'
    writer = AutoSwitchEventLog(path, max_bytes=200, backups=2)
    writer.append({"event": "switch", "detail": "x" * 1000})
    assert read_records(path)[0]['detail'] == 'x' * 1000
    assert not path.with_name('events.jsonl.1').exists()
    writer.append({"event": "poll"})
    assert read_records(path.with_name('events.jsonl.1'))[0]['event'] == 'switch'
    assert read_records(path)[0]['event'] == 'poll'


def test_partial_write_failure_does_not_corrupt_following_jsonl_records(tmp_path):
    path = tmp_path / 'events.jsonl'
    writer = AutoSwitchEventLog(path, max_bytes=4096, backups=2)
    writer.append({"event": "poll", "index": 1})
    before = path.read_bytes()
    real_write = os.write
    writes = 0
    def fail_after_prefix(fd, data):
        nonlocal writes
        writes += 1
        if writes == 1:
            return real_write(fd, data[:8])
        raise OSError('disk full')
    with patch('claude_swap.logging_config.os.write', side_effect=fail_after_prefix):
        with pytest.raises(OSError, match='disk full'):
            writer.append({"event": "poll", "index": 2})
    assert path.read_bytes() == before
    writer.append({"event": "poll", "index": 3})
    assert [record['index'] for record in read_records(path)] == [1, 3]


def test_directory_is_never_rotated_or_replaced_as_a_log_file(tmp_path):
    path = tmp_path / 'is-a-directory'
    path.mkdir()
    writer = AutoSwitchEventLog(path, max_bytes=1, backups=2)
    with pytest.raises(OSError, match='not a regular file'):
        writer.append({"event": "poll"})
    assert path.is_dir()
    assert not path.with_name(path.name + '.1').exists()


@pytest.mark.skipif(os.name != 'posix', reason='symlink creation may require privileges')
def test_symlink_alias_uses_target_for_append_rotation_and_lock(tmp_path):
    target = tmp_path / 'actual' / 'events.jsonl'
    alias = tmp_path / 'alias.jsonl'
    alias.symlink_to(target)
    writer = AutoSwitchEventLog(alias, max_bytes=200, backups=2)
    writer.append({"event": "poll", "detail": "x" * 300})
    writer.append({"event": "switch"})
    assert alias.is_symlink()
    assert read_records(target)[0]['event'] == 'switch'
    assert target.with_name('events.jsonl.1').exists()
    assert not tmp_path.joinpath('alias.jsonl.1').exists()


def test_concurrent_processes_do_not_interleave_or_lose_events_during_rotation(tmp_path):
    path = tmp_path / 'events.jsonl'
    ctx = multiprocessing.get_context('spawn')
    children = [ctx.Process(target=append_worker, args=(str(path), worker)) for worker in range(3)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(timeout=30)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
    records = all_records(path)
    assert len(records) == 60
    assert {(record['worker'], record['index']) for record in records} == {
        (worker, index) for worker in range(3) for index in range(20)
    }
    assert len({record['monitorId'] for record in records}) == 3


def test_engine_persists_exact_event_fields_including_final_decision(temp_home):
    path = temp_home / 'audit' / 'events.jsonl'
    h = ladder_fleet(temp_home, event_log_path=str(path))
    assert not path.parent.exists()
    assert h.tick_with_usage(readings(h, pcts=(20, 20, 0, 0))) is TickOutcome.SWITCHED
    records = read_records(path)
    assert [record['event'] for record in records] == [event.kind for event in h.events]
    for event, record in zip(h.events, records):
        assert event.to_json().items() <= record.items()
    switch = next(record for record in records if record['event'] == 'switch')
    assert switch['decision']['reason'] == 'lower-five-hour-rung'
    assert switch['decision']['toConsumption']['fiveHour']['rung'] == 0
    # Synthetic credential canaries from EngineHarness must never enter events.
    assert 'sk-live' not in path.read_text()
    assert 'refreshToken' not in path.read_text()


def test_dry_run_never_creates_event_directory_even_if_enabled_after_construction(temp_home):
    path = temp_home / 'audit' / 'events.jsonl'
    h = ladder_fleet(temp_home, event_log_path=str(path))
    h.engine.dry_run = True
    assert h.tick_with_usage(readings(h, pcts=(20, 20, 0, 0))) is TickOutcome.SWITCHED
    assert not path.parent.exists()
    assert next(event for event in h.events if isinstance(event, SwitchEvent)).dry_run


def test_logging_failure_warns_once_retries_and_never_blocks_rotation(temp_home):
    path = temp_home / 'audit' / 'events.jsonl'
    h = ladder_fleet(temp_home, event_log_path=str(path))
    with patch.object(h.engine._event_log, 'append', side_effect=OSError('disk unavailable')):
        assert h.tick_with_usage(readings(h, pcts=(20, 20, 0, 0))) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    warnings = [event for event in h.events if isinstance(event, ErrorEvent)]
    assert len(warnings) == 1
    assert 'event log' in warnings[0].message
    assert h.tick_with_usage(readings(h, pcts=(20, 20, 0, 0))) is TickOutcome.NO_ACTION
    assert path.exists()
    with patch.object(h.engine._event_log, 'append', side_effect=OSError('disk unavailable again')):
        assert h.tick_with_usage(readings(h, pcts=(20, 20, 0, 0))) is TickOutcome.NO_ACTION
    assert len([event for event in h.events if isinstance(event, ErrorEvent)]) == 2
