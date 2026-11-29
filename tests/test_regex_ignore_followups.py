"""0.23.1 follow-ups: regex ignores off the event loop, the worker across an
exec, the fail-open window on /health, and the Unraid availability race.

Each test starts from the state that went wrong: a search in flight when the
bot re-execs, a regex that overruns ahead of a substring that would have hidden
the line, a worker that will not start, two pollers deciding while a send is
still going out.
"""

import asyncio
import json
import re
import threading
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.alerts.ignore_manager as im
import src.alerts.regex_worker as rw
from src.alerts.ignore_manager import IgnoreManager, search_form
from src.alerts.server_mute_manager import ServerMuteManager
from src.monitors.log_watcher import LogWatcher
from src.restart import restart_bot
from src.unraid.monitors.availability import UnraidAvailability


def _regex_file(tmp_path, entries):
    path = tmp_path / "ignored_errors.json"
    path.write_text(json.dumps({"sonarr": entries}))
    return str(path)


def _entry(pattern, match_type="regex"):
    return {"pattern": pattern, "match_type": match_type, "explanation": None, "added": None}


class FakeWorker:
    """Stands in for the worker: a blocking search with a fixed answer."""

    def __init__(self, answer, delay=0.0):
        self.answer = answer
        self.delay = delay
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.threads: set[str] = set()
        self._lock = threading.Lock()

    def search(self, pattern, texts):
        with self._lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.threads.add(threading.current_thread().name)
        try:
            time.sleep(self.delay)
            return self.answer
        finally:
            with self._lock:
                self.active -= 1


# -- 1. The worker does not outlive an in-place restart ----------------------


def _restart_deps():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    store = MagicMock()
    store.get_all_chat_ids.return_value = []
    return bot, store


async def test_restart_kills_and_reaps_the_worker_before_exec():
    worker = rw.regex_worker()
    assert worker.search("ok", ("ok",)) is True
    child = worker._proc
    assert child is not None and child.poll() is None
    seen = {}

    def fake_execv(*args):
        seen["reaped"] = child.returncode is not None  # waited for: no zombie
        with pytest.raises(rw.RegexWorkerError):  # a racing search starts nothing
            rw.regex_worker().search("ok", ("ok",))
        seen["proc"] = rw.regex_worker()._proc

    bot, store = _restart_deps()
    with patch("src.restart.os.execv", side_effect=fake_execv):
        await restart_bot(bot, store)

    assert seen == {"reaped": True, "proc": None}
    # The exec "failed" (patched): regex ignores must work again.
    fresh = rw.regex_worker()
    try:
        assert fresh is not worker and fresh.search("ok", ("all ok",)) is True
    finally:
        fresh.close()
        rw.reopen_regex_worker()


async def test_restart_does_not_strand_a_search_in_flight(monkeypatch):
    """A search on the regex thread holds the worker when the exec comes.

    close() stops waiting for it, kills the child under it and reaps it, and
    the search fails open instead of starting a replacement child.
    """
    monkeypatch.setattr("src.restart._REGEX_WORKER_CLOSE_TIMEOUT_SECONDS", 0.05)
    worker = rw.regex_worker()
    assert worker.search("ok", ("ok",)) is True
    child = worker._proc
    outcome = {}

    def slow_search():
        try:
            outcome["result"] = worker.search(r"(?:.*error|.*fail).*timeout", ("error" * 800,))
        except rw.RegexWorkerError as e:
            outcome["error"] = str(e)

    searcher = threading.Thread(target=slow_search)
    searcher.start()
    time.sleep(0.1)  # the search holds the worker's lock now
    seen = {}

    def fake_execv(*args):
        seen["reaped"] = child.returncode is not None

    bot, store = _restart_deps()
    started = time.monotonic()
    with patch("src.restart.os.execv", side_effect=fake_execv):
        await restart_bot(bot, store)
    waited = time.monotonic() - started
    searcher.join(timeout=5)

    try:
        assert seen == {"reaped": True}
        assert waited < 0.4  # did not sit out the search's 0.5s limit
        assert outcome == {"error": "regex worker closed"}
        assert worker._proc is None  # no replacement child was started
    finally:
        rw.reopen_regex_worker()


# -- 2. search_form keeps leading flags and drops the .* after them ----------


@pytest.mark.parametrize(("pattern", "expected"), [
    ("(?i).*foo", "(?i)foo"),
    ("(?i).*?foo", "(?i)foo"),
    ("(?i)(?s).*.*foo", "(?i)(?s)foo"),
    ("(?is).*(GET|POST) /api/.*", "(?is)(GET|POST) /api/.*"),
    ("(?i).*", "(?i).*"),              # nothing left to search for
    ("(?i).*+foo", "(?i).*+foo"),      # possessive: a different pattern
    ("(?x).*foo", "(?x).*foo"),        # verbose: not cut by text
    ("(?i:.*)foo", "(?i:.*)foo"),      # a scoped flag is a group
    ("(?i).*|x", "(?i).*|x"),          # top-level alternation
    ("(?i)^.*error.*$", "(?i)^.*error.*$"),
])
def test_search_form_drops_a_dot_star_after_inline_flags(pattern, expected):
    assert search_form(pattern) == expected


@pytest.mark.parametrize("pattern", [
    "(?i).*foo", "(?s).*foo\\d", "(?m).*^bar", "(?is).*?(a|b)c", "(?i).*\\bword",
    "(?i).*(?<=x)y", "(?i)(?s).*(z)\\1", "(?a).*\\w+@",
])
def test_search_form_never_changes_whether_a_line_matches(pattern):
    texts = [
        "", "foo", "xx FOO", "a\nfoo1", "line\nbar", "bar", "zz", "xyz", "word",
        "a sword", "xy", "ac bc", "Éé@", "plain text", "foo\n", "\nbar\nbaz",
    ]
    cut = search_form(pattern)
    assert cut != pattern
    for text in texts:
        assert bool(re.search(pattern, text, re.I)) == bool(re.search(cut, text, re.I)), text


# -- 3. Regex ignores wait off the event loop --------------------------------


def _watcher(lines, ignore_manager, errors):
    watcher = LogWatcher(
        containers=["sonarr"], error_patterns=["ERROR"], ignore_patterns=[],
        ignore_manager=ignore_manager,
    )
    container = MagicMock()
    container.logs.return_value = iter(lines)
    client = MagicMock()
    client.containers.get.return_value = container
    watcher._client = client
    watcher._running = True

    async def on_error(name, line):
        errors.append(line)

    watcher.on_error = on_error
    return watcher


async def _max_loop_gap(coro) -> float:
    gaps = [0.0]

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.005)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    try:
        await coro
    finally:
        beat.cancel()
    return max(gaps)


async def test_a_slow_regex_search_does_not_hold_the_event_loop(tmp_path, monkeypatch):
    """Each search here blocks for 0.2s, as one near the 0.5s limit does.

    On the loop every line froze the bot for its search; on the regex thread
    the loop keeps turning.
    """
    manager = IgnoreManager({}, _regex_file(tmp_path, [_entry(r"upstream \w+ timeout")]))
    fake = FakeWorker(answer=True, delay=0.2)  # after the load: it probes too
    monkeypatch.setattr(im, "regex_worker", lambda: fake)
    errors: list[str] = []
    lines = [b"ERROR: upstream api timeout\n"] * 5
    watcher = _watcher(lines, manager, errors)

    gap = await _max_loop_gap(asyncio.wait_for(watcher._stream_logs("sonarr"), timeout=10))

    assert fake.calls == 5 and errors == []  # every line searched and ignored
    assert gap < 0.1, gap
    assert fake.threads == {next(iter(fake.threads))}  # one thread for all of it
    assert next(iter(fake.threads)).startswith("regex-ignore")


async def test_two_containers_never_search_at_once(tmp_path, monkeypatch):
    path = tmp_path / "ignored_errors.json"
    path.write_text(json.dumps({
        name: [_entry(r"never \d+ here")] for name in ("sonarr", "radarr")
    }))
    manager = IgnoreManager({}, str(path))
    fake = FakeWorker(answer=False, delay=0.02)
    monkeypatch.setattr(im, "regex_worker", lambda: fake)

    await asyncio.gather(*(
        manager.is_ignored_async(name, f"ERROR {i}")
        for i in range(10) for name in ("sonarr", "radarr")
    ))
    assert fake.calls == 20 and fake.max_active == 1


async def test_concurrent_callers_get_their_own_answers():
    """Startup validation runs on the loop while the regex thread searches.

    One child, one pipe: without the worker's lock a reply could reach the
    wrong caller.
    """
    worker = rw.RegexWorker()
    wrong: list[str] = []

    def hammer(pattern, hit, miss):
        for i in range(150):
            text = hit if i % 2 else miss
            if worker.search(pattern, (text,)) is not (i % 2 == 1):
                wrong.append(f"{pattern} {text}")

    try:
        threads = [
            threading.Thread(target=hammer, args=("alpha", "x alpha", "beta")),
            threading.Thread(target=hammer, args=("beta", "beta y", "alpha")),
        ]
        for t in threads:
            t.start()
        hammer("gamma", "gamma", "delta")
        for t in threads:
            t.join(timeout=30)
    finally:
        worker.close()
    assert wrong == []


async def test_substring_only_ignores_need_no_thread(tmp_path, monkeypatch):
    def no_thread():
        raise AssertionError("a substring check went to the regex thread")

    monkeypatch.setattr(im, "_regex_thread", no_thread)
    manager = IgnoreManager(
        {"sonarr": ["cfg noise"]},
        _regex_file(tmp_path, [_entry("disk quota", "substring")]),
    )
    assert await manager.is_ignored_async("sonarr", "ERROR disk quota exceeded")
    assert await manager.is_ignored_async("sonarr", "ERROR cfg noise")
    assert not await manager.is_ignored_async("sonarr", "ERROR other")


# -- 4. An overrun does not skip substring ignores ---------------------------


@pytest.mark.parametrize("use_async", [False, True])
async def test_overrun_regex_still_lets_a_substring_ignore_hide_the_line(
    tmp_path, monkeypatch, use_async,
):
    """The regex comes first in the file and overruns on this line; the
    substring after it matches. 0.23.0 returned early and alerted."""
    manager = IgnoreManager({}, _regex_file(tmp_path, [
        _entry(r"^ERROR z+z+z+Q"),
        _entry("disk quota", "substring"),
    ]))
    fake = FakeWorker(answer=None)  # None: the search ran out of time
    monkeypatch.setattr(im, "regex_worker", lambda: fake)
    line = "ERROR " + "z" * 200 + " disk quota exceeded"

    if use_async:
        ignored = await manager.is_ignored_async("sonarr", line)
    else:
        ignored = manager.is_ignored("sonarr", line)

    assert ignored is True
    # The substring hid it before the regex was searched at all.
    assert fake.calls == 0
    # A line only the regex could hide: it overruns, is disabled, line through.
    assert manager.is_ignored("sonarr", "ERROR " + "z" * 200) is False
    assert fake.calls == 1
    assert manager._runtime_ignores["sonarr"][0].disabled is True


# -- 5. A worker that will not start costs seconds, not 20 -------------------


def test_start_timeout_has_headroom_over_a_real_start():
    assert rw._START_TIMEOUT_SECONDS <= 2.0
    for _ in range(3):
        worker = rw.RegexWorker()
        try:
            started = time.monotonic()
            assert worker.search("ok", ("ok",)) is True
            assert time.monotonic() - started < rw._START_TIMEOUT_SECONDS / 4
        finally:
            worker.close()


# -- 6. search_form is parsed once per pattern -------------------------------


def test_search_form_is_cached_per_pattern(tmp_path, monkeypatch):
    manager = IgnoreManager({}, _regex_file(tmp_path, [_entry(r".*cache-probe-\d+")]))
    fake = FakeWorker(answer=False)
    monkeypatch.setattr(im, "regex_worker", lambda: fake)
    search_form.cache_clear()
    for i in range(50):
        manager.is_ignored("sonarr", f"2026-11-29 10:00:{i:02d} ERROR something {i}")
    info = search_form.cache_info()
    assert fake.calls == 100  # the line and its timestamp-stripped copy
    assert info.misses == 1 and info.hits == 99


# -- 7. /health shows the fail-open window -----------------------------------


def test_health_shows_regex_ignores_off_after_two_failed_starts(monkeypatch):
    from src.bot.health_command import BROKEN, build_startup_lines, collect_status

    monkeypatch.setattr(rw, "_CHILD", "import time; time.sleep(60)")
    monkeypatch.setattr(rw, "_START_TIMEOUT_SECONDS", 0.2)
    broken = rw.RegexWorker()
    monkeypatch.setattr(rw, "_worker", broken)
    try:
        assert not [i for i in collect_status() if i.name == "regex ignores"]
        with pytest.raises(rw.RegexWorkerError):
            broken.search("x", ("x",))
        until = rw.regex_ignores_skipped_until()
        assert until is not None and abs(until - (time.time() + 300)) < 5

        items = [i for i in collect_status() if i.name == "regex ignores"]
        assert len(items) == 1 and items[0].state == BROKEN
        assert items[0].health[0].startswith("  Regex ignores: ⚠️ Off until ")
        startup = "\n".join(build_startup_lines(
            collect_status(), version="0.23.1", ai_lines=[], ai_problems=[],
        ))
        assert "🔴 Regex ignores: off until " in startup

        broken._broken_until = time.monotonic() - 1  # the backoff ran out
        assert rw.regex_ignores_skipped_until() is None
        assert not [i for i in collect_status() if i.name == "regex ignores"]
    finally:
        broken.close()


def test_health_never_starts_a_worker_to_report_on_it(monkeypatch):
    from src.bot.health_command import collect_status

    monkeypatch.setattr(rw, "_worker", None)
    collect_status()
    assert rw._worker is None


# -- 8. One availability announcement at a time ------------------------------


class GatedAlert:
    """on_alert that waits for a release, as a send in Telegram retries does."""

    def __init__(self, results=None):
        self.calls: list[str] = []
        self.gate = asyncio.Event()
        self.results = list(results or [])

    async def __call__(self, title, message, alert_type, loudness=None, severity=None):
        self.calls.append(title)
        await self.gate.wait()
        return self.results.pop(0) if self.results else True


def _ladder(tmp_path, on_alert):
    mute = ServerMuteManager(str(tmp_path / "m.json"))
    return UnraidAvailability(on_alert, mute, threshold=3), mute


async def _fail(ladder, poller, n):
    for _ in range(n):
        await ladder.record_failure(poller, "connection refused")


async def test_both_pollers_crossing_during_one_send_alert_once(tmp_path):
    alert = GatedAlert()
    ladder, _ = _ladder(tmp_path, alert)
    await _fail(ladder, "system", 2)
    await _fail(ladder, "array", 2)

    first = asyncio.create_task(ladder.record_failure("system", "refused"))
    await asyncio.sleep(0)  # the system outage send is now going out
    # Crosses during it. 0.23.0 sent a second alert here (and, with the gate
    # shut, waited on it forever).
    await asyncio.wait_for(ladder.record_failure("array", "refused"), timeout=2)
    alert.gate.set()
    await first
    await _fail(ladder, "array", 2)
    await _fail(ladder, "system", 2)

    assert alert.calls == ["Unraid API unavailable"]


async def test_second_success_during_the_restored_send_sends_one(tmp_path):
    alert = GatedAlert()
    ladder, _ = _ladder(tmp_path, alert)
    alert.gate.set()
    await _fail(ladder, "system", 3)
    await _fail(ladder, "array", 3)
    assert alert.calls == ["Unraid API unavailable"]
    alert.gate.clear()

    await ladder.record_success("system")  # array still failing: nothing yet
    restored = asyncio.create_task(ladder.record_success("array"))
    await asyncio.sleep(0)
    for _ in range(3):  # 30s system polls while Telegram retries the recovery
        await asyncio.wait_for(ladder.record_success("system"), timeout=2)
    alert.gate.set()
    await restored
    await ladder.record_success("array")

    assert alert.calls == ["Unraid API unavailable", "Unraid API restored"]


async def test_an_outage_skipped_during_a_recovery_send_is_announced_next_poll(tmp_path):
    alert = GatedAlert()
    ladder, _ = _ladder(tmp_path, alert)
    alert.gate.set()
    await _fail(ladder, "array", 3)
    alert.gate.clear()

    restored = asyncio.create_task(ladder.record_success("array"))
    await asyncio.sleep(0)
    await _fail(ladder, "system", 3)  # crosses while "Restored" is going out
    alert.gate.set()
    await restored
    assert alert.calls == ["Unraid API unavailable", "Unraid API restored"]

    await ladder.record_failure("system", "refused")
    assert alert.calls == [
        "Unraid API unavailable", "Unraid API restored", "Unraid API unavailable",
    ]
    assert ladder.available is False


async def test_an_outage_send_that_failed_is_retried_by_either_poller(tmp_path):
    alert = GatedAlert(results=[False, True])
    alert.gate.set()
    ladder, _ = _ladder(tmp_path, alert)
    await _fail(ladder, "system", 3)  # send fails: not announced
    await ladder.record_success("system")  # never announced, so no "Restored"
    await _fail(ladder, "array", 3)
    await _fail(ladder, "array", 2)

    assert alert.calls == ["Unraid API unavailable", "Unraid API unavailable"]


async def test_no_recovery_before_the_outage_is_delivered(tmp_path):
    """The outage send is still going out when the poller recovers."""
    alert = GatedAlert()
    ladder, mute = _ladder(tmp_path, alert)
    await _fail(ladder, "system", 2)
    outage = asyncio.create_task(ladder.record_failure("system", "refused"))
    await asyncio.sleep(0)
    # Another poller succeeding meanwhile.
    await asyncio.wait_for(ladder.record_success("array"), timeout=2)
    alert.gate.set()
    await outage
    await ladder.record_success("system")
    assert alert.calls == ["Unraid API unavailable", "Unraid API restored"]

    mute.mute_server(timedelta(hours=1))
    await _fail(ladder, "array", 5)
    assert alert.calls == ["Unraid API unavailable", "Unraid API restored"]
