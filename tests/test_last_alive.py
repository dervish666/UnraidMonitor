"""data/last_alive.json: gap detection, the carried census, and the record itself."""

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.utils.last_alive import LastAlive, OfflineGap, fetch_boot_time, format_clock

UTC = timezone.utc
START = datetime(2026, 11, 29, 3, 20, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")


def _record(path, at, containers=("plex", "sonarr"), version="0.23.0", census=None):
    data = {"timestamp": at.isoformat(), "version": version, "containers": list(containers)}
    if census is not None:
        data["census"] = census
    path.write_text(json.dumps(data))


def _store(path, now=START, version="0.24.0"):
    return LastAlive(path=str(path), version=version, clock=lambda: now)


# ---------------------------------------------------------------------------
# Gap detection
# ---------------------------------------------------------------------------


def test_no_file_means_no_gap(tmp_path):
    store = _store(tmp_path / "last_alive.json")
    assert store.gap() is None
    assert store.census is None


def test_short_gap_is_an_ordinary_restart(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(minutes=5))
    assert _store(path).gap() is None


def test_long_gap_is_reported_as_offline_not_a_crash(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, datetime(2026, 11, 29, 2, 14, tzinfo=UTC), version="0.24.0")
    gap = _store(path).gap()
    assert isinstance(gap, OfflineGap)
    text = gap.describe("0.24.0")
    assert text == "Bot was offline 02:14 to 03:20."
    assert "crash" not in text.lower()


def test_boot_inside_the_gap_is_named(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, datetime(2026, 11, 29, 2, 14, tzinfo=UTC), version="0.24.0")
    boot = datetime(2026, 11, 29, 3, 12, tzinfo=UTC)
    gap = _store(path).gap(boot_time=boot)
    assert gap is not None
    assert gap.describe("0.24.0") == "Bot was offline 02:14 to 03:20; server booted 03:12."


def test_boot_before_the_gap_means_the_server_stayed_up(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, datetime(2026, 11, 29, 2, 14, tzinfo=UTC), version="0.24.0")
    boot = datetime(2026, 10, 24, 14, 33, tzinfo=UTC)  # live shape: weeks of uptime
    gap = _store(path).gap(boot_time=boot)
    assert gap is not None and gap.boot_time is None
    assert "booted" not in gap.describe("0.24.0")


def test_boot_after_this_start_is_ignored(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(hours=1))
    gap = _store(path).gap(boot_time=START + timedelta(minutes=5))
    assert gap is not None and gap.boot_time is None


def test_a_quick_reboot_counts_even_under_the_threshold(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(minutes=7))
    gap = _store(path).gap(boot_time=START - timedelta(minutes=3))
    assert gap is not None and gap.boot_time == START - timedelta(minutes=3)


def test_clock_moved_back_reports_nothing(tmp_path, caplog):
    path = tmp_path / "last_alive.json"
    _record(path, START + timedelta(hours=3))  # record "from the future"
    with caplog.at_level(logging.WARNING):
        assert _store(path).gap(boot_time=START - timedelta(minutes=1)) is None
    assert "clock moved back" in caplog.text


def test_naive_timestamp_is_read_as_utc(tmp_path):
    path = tmp_path / "last_alive.json"
    path.write_text(json.dumps({"timestamp": "2026-11-29T01:00:00", "containers": []}))
    gap = _store(path).gap()
    assert gap is not None and gap.since == datetime(2026, 11, 29, 1, 0, tzinfo=UTC)


def test_unreadable_timestamp_reports_nothing(tmp_path):
    path = tmp_path / "last_alive.json"
    path.write_text(json.dumps({"timestamp": "yesterday-ish", "containers": ["plex"]}))
    assert _store(path).gap() is None


def test_corrupt_file_is_set_aside_not_trusted(tmp_path):
    path = tmp_path / "last_alive.json"
    path.write_text("{not json")
    store = _store(path)
    assert store.gap() is None
    assert any(p.name.startswith("last_alive.json.corrupt-") for p in tmp_path.iterdir())


def test_overnight_gap_and_version_change(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, datetime(2026, 11, 28, 23, 40, tzinfo=UTC), version="0.23.0")
    gap = _store(path, version="0.24.0").gap()
    assert gap is not None
    assert gap.describe("0.24.0") == "Bot was offline yesterday 23:40 to 03:20; updated from v0.23.0."


def test_format_clock_older_dates():
    now = START
    assert format_clock(datetime(2026, 11, 3, 8, 0, tzinfo=UTC), now) == "Nov 3 08:00"
    assert format_clock(datetime(2025, 11, 3, 8, 0, tzinfo=UTC), now) == "Nov 3 2025 08:00"


def test_format_clock_uses_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    summer = datetime(2026, 7, 1, 1, 14, tzinfo=UTC)
    assert format_clock(summer, summer) == "02:14"  # BST


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


def _read(path):
    return json.loads(path.read_text())


def test_write_records_time_version_and_running_containers(tmp_path):
    path = tmp_path / "last_alive.json"
    store = _store(path)
    store.attach(lambda: ["sonarr", "plex", "plex"])
    assert store.write()
    data = _read(path)
    assert data["timestamp"] == START.isoformat()
    assert data["version"] == "0.24.0"
    assert data["containers"] == ["plex", "sonarr"]


def test_docker_down_keeps_the_last_known_list(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(hours=2), containers=["plex", "vpn"])
    store = _store(path)
    store.attach(lambda: None)  # Docker not answering
    store.write()
    assert _read(path)["containers"] == ["plex", "vpn"]


def test_clean_exit_keeps_containers_from_the_last_beat(tmp_path):
    path = tmp_path / "last_alive.json"
    running = {"names": ["plex", "sonarr"]}
    store = _store(path)
    store.arm()
    store.attach(lambda: running["names"])
    store.write()
    running["names"] = []  # Docker stopped them first during host shutdown
    store.write_on_exit()
    assert _read(path)["containers"] == ["plex", "sonarr"]


async def test_beat_writes_once_per_interval(tmp_path):
    path = tmp_path / "last_alive.json"
    store = LastAlive(path=str(path), version="0.24.0", clock=lambda: START, write_every=300)
    store.arm()
    calls = []
    store.attach(lambda: calls.append(1) or ["plex"])
    await store.beat()
    await store.beat()
    await store.beat()
    assert len(calls) == 1
    assert _read(path)["containers"] == ["plex"]


async def test_a_start_that_dies_before_the_report_keeps_the_previous_record(tmp_path):
    path = tmp_path / "last_alive.json"
    before = START - timedelta(hours=2)
    _record(path, before, containers=["plex", "vpn"])
    store = _store(path)
    store.attach(lambda: [])
    await store.beat()       # the heartbeat starts before startup reports the gap
    store.write_on_exit()    # and the process stops before it does
    again = _store(path, now=START + timedelta(minutes=3))
    assert again.previous_at == before
    gap = again.gap()
    assert gap is not None and gap.since == before
    assert again.previous_containers == ["plex", "vpn"]


def test_write_failure_is_logged_once_per_streak(tmp_path, caplog):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    store = _store(blocker / "last_alive.json")
    with caplog.at_level(logging.WARNING):
        assert not store.write()
        assert not store.write()
        assert not store.write()
    assert caplog.text.count("Could not write") == 1


# ---------------------------------------------------------------------------
# Census across restarts
# ---------------------------------------------------------------------------


async def test_census_survives_a_restart_inside_the_grace_period(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(hours=1), containers=["plex", "sonarr", "vpn"])

    first = _store(path)
    gap = first.gap()
    assert gap is not None
    first.attach(lambda: ["plex"])  # only plex back so far
    census = first.open_census(gap)
    assert census is not None and census.containers == ["plex", "sonarr", "vpn"]
    first.write()

    # Restart two minutes later: no new gap, but the open census comes back.
    second = _store(path, now=START + timedelta(minutes=2))
    assert second.gap() is None
    assert second.census is not None
    assert second.census.containers == ["plex", "sonarr", "vpn"]
    assert second.census.since == START - timedelta(hours=1)

    await second.close_census()
    third = _store(path, now=START + timedelta(minutes=10))
    assert third.census is None


def test_new_gap_merges_with_an_undelivered_census(tmp_path):
    path = tmp_path / "last_alive.json"
    old_since = START - timedelta(days=1)
    _record(
        path, START - timedelta(hours=1), containers=["plex"],
        census={"since": old_since.isoformat(), "containers": ["vpn"]},
    )
    store = _store(path)
    gap = store.gap()
    assert gap is not None
    census = store.open_census(gap)
    assert census is not None
    assert census.containers == ["plex", "vpn"]
    assert census.since == old_since


def test_nothing_running_before_opens_no_census(tmp_path):
    path = tmp_path / "last_alive.json"
    _record(path, START - timedelta(hours=1), containers=[])
    store = _store(path)
    gap = store.gap()
    assert gap is not None
    assert store.open_census(gap) is None


# ---------------------------------------------------------------------------
# Boot time from the Unraid API
# ---------------------------------------------------------------------------


async def test_boot_time_from_live_shape():
    client = SimpleNamespace(
        is_connected=True,
        get_system_metrics=AsyncMock(return_value={"uptime": "2026-10-24T14:33:00.449Z"}),
    )
    boot = await fetch_boot_time(client, timeout=1)
    assert boot == datetime(2026, 10, 24, 14, 33, 0, 449000, tzinfo=UTC)


async def test_boot_time_needs_a_connected_client():
    client = SimpleNamespace(is_connected=False, get_system_metrics=AsyncMock())
    assert await fetch_boot_time(client, timeout=1) is None
    client.get_system_metrics.assert_not_awaited()
    assert await fetch_boot_time(None, timeout=1) is None


async def test_boot_time_failure_or_garbage_is_none():
    failing = SimpleNamespace(
        is_connected=True, get_system_metrics=AsyncMock(side_effect=RuntimeError("down")),
    )
    assert await fetch_boot_time(failing, timeout=1) is None
    garbage = SimpleNamespace(
        is_connected=True, get_system_metrics=AsyncMock(return_value={"uptime": "3 days"}),
    )
    assert await fetch_boot_time(garbage, timeout=1) is None
