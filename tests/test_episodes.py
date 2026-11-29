"""EpisodeTracker: one alert per episode, a reminder, one recovery.

Every test runs a sequence, because each rule is about what happens next:
the hold after an alert, the reminder six hours on, the band where nothing
is said, the recovery, and a failed send at each of those steps.
"""

from src.alerts.episodes import EpisodeTracker, Notice, recovery_line
from src.constants import ALERT_REMINDER_SECONDS

THRESHOLD = 80  # recovery line at 72 with the default 0.9 ratio


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Sends:
    """Records alert and recovery sends; each answer comes from a queue."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.notices: list[Notice] = []
        self.results: list[bool] = []

    def _result(self) -> bool:
        return self.results.pop(0) if self.results else True

    async def alert(self, notice: Notice) -> bool:
        self.notices.append(notice)
        self.log.append("reminder" if notice.reminder else "alert")
        return self._result()

    async def recover(self) -> bool:
        self.log.append("recovered")
        return self._result()


def _tracker() -> tuple[EpisodeTracker, Clock, Sends]:
    clock = Clock()
    return EpisodeTracker(clock=clock), clock, Sends()


async def _read(tracker: EpisodeTracker, sends: Sends, value: float, **kw) -> bool | None:
    return await tracker.observe(
        "k", value, THRESHOLD, alert=sends.alert, recover=sends.recover, **kw,
    )


async def test_alert_hold_reminder_band_recovery():
    tracker, clock, sends = _tracker()
    assert await _read(tracker, sends, 90) is True
    for _ in range(50):
        clock.now += 30
        assert await _read(tracker, sends, 95) is None
    assert sends.log == ["alert"]

    clock.now += ALERT_REMINDER_SECONDS
    assert await _read(tracker, sends, 90) is True
    assert sends.log == ["alert", "reminder"]
    assert sends.notices[-1].open_seconds >= ALERT_REMINDER_SECONDS

    # Under the threshold but above the recovery line: the band says nothing,
    # and dipping into it does not reset the episode.
    for value in (79, 75, 72.5, 85, 73):
        await _read(tracker, sends, value)
    assert sends.log == ["alert", "reminder"]
    assert tracker.is_open("k")

    assert await _read(tracker, sends, 72) is True
    assert sends.log == ["alert", "reminder", "recovered"]
    assert not tracker.is_open("k")

    # Past the line with nothing open: no second recovery.
    assert await _read(tracker, sends, 10) is None
    assert sends.log == ["alert", "reminder", "recovered"]


async def test_a_new_episode_after_recovery_starts_its_own_timer():
    tracker, clock, sends = _tracker()
    await _read(tracker, sends, 90)
    await _read(tracker, sends, 50)
    clock.now += 60
    await _read(tracker, sends, 90)
    assert sends.log == ["alert", "recovered", "alert"]
    assert sends.notices[-1] == Notice(reminder=False, open_seconds=0.0)


async def test_no_recovery_without_an_alert_first():
    tracker, _, sends = _tracker()
    await _read(tracker, sends, 10)
    assert sends.log == []


async def test_failed_opening_alert_is_retried_and_opens_nothing():
    tracker, clock, sends = _tracker()
    sends.results = [False]
    assert await _read(tracker, sends, 90) is False
    assert not tracker.is_open("k")
    # A recovery reading now has no episode to close: nothing was delivered.
    assert await _read(tracker, sends, 10) is None

    clock.now += 30
    assert await _read(tracker, sends, 90) is True
    assert sends.log == ["alert", "alert"]
    assert tracker.is_open("k")


async def test_failed_reminder_is_retried_next_poll():
    tracker, clock, sends = _tracker()
    await _read(tracker, sends, 90)
    clock.now += ALERT_REMINDER_SECONDS + 1
    sends.results = [False]
    assert await _read(tracker, sends, 90) is False
    clock.now += 30
    assert await _read(tracker, sends, 90) is True
    clock.now += 30
    assert await _read(tracker, sends, 90) is None
    assert sends.log == ["alert", "reminder", "reminder"]


async def test_failed_recovery_keeps_the_episode_open_and_retries():
    tracker, _, sends = _tracker()
    await _read(tracker, sends, 90)
    sends.results = [False]
    assert await _read(tracker, sends, 50) is False
    assert tracker.is_open("k")
    assert await _read(tracker, sends, 50) is True
    assert not tracker.is_open("k")
    assert sends.log == ["alert", "recovered", "recovered"]


async def test_rearm_alerts_at_once_and_keeps_the_episode():
    tracker, clock, sends = _tracker()
    await _read(tracker, sends, 90)
    clock.now += 600
    tracker.rearm("k")
    assert await _read(tracker, sends, 90) is True
    assert sends.notices[-1].reminder is True
    assert sends.notices[-1].open_seconds == 600
    # Once delivered, the normal reminder timer applies again.
    clock.now += 30
    assert await _read(tracker, sends, 90) is None
    assert sends.log == ["alert", "reminder"]


async def test_rearm_survives_a_failed_send_and_a_reading_in_the_band():
    tracker, _, sends = _tracker()
    await _read(tracker, sends, 90)
    tracker.rearm_all()
    sends.results = [False]
    assert await _read(tracker, sends, 90) is False
    assert await _read(tracker, sends, 75) is None
    assert await _read(tracker, sends, 90) is True
    assert sends.log == ["alert", "reminder", "reminder"]


async def test_a_rearmed_episode_that_ended_still_gets_its_recovery():
    tracker, _, sends = _tracker()
    await _read(tracker, sends, 90)
    tracker.rearm_all()
    await _read(tracker, sends, 10)
    assert sends.log == ["alert", "recovered"]


async def test_rearm_of_a_closed_key_does_nothing():
    tracker, _, sends = _tracker()
    tracker.rearm("k")
    tracker.rearm_all()
    await _read(tracker, sends, 75)
    assert sends.log == []


async def test_keys_are_independent():
    tracker, _, sends = _tracker()
    await tracker.observe("a", 90, THRESHOLD, alert=sends.alert, recover=sends.recover)
    await tracker.observe("b", 90, THRESHOLD, alert=sends.alert, recover=sends.recover)
    await tracker.observe("a", 10, THRESHOLD, alert=sends.alert, recover=sends.recover)
    assert sends.log == ["alert", "alert", "recovered"]
    assert tracker.open_keys() == ["b"]


async def test_low_is_bad_reading():
    """Battery charge: under the threshold is the problem, and the episode
    closes the same gap above it (50 -> 55)."""
    tracker, _, sends = _tracker()
    kw = {"low_is_bad": True}
    await tracker.observe("c", 60, 50, alert=sends.alert, recover=sends.recover, **kw)
    await tracker.observe("c", 45, 50, alert=sends.alert, recover=sends.recover, **kw)
    await tracker.observe("c", 52, 50, alert=sends.alert, recover=sends.recover, **kw)
    await tracker.observe("c", 30, 50, alert=sends.alert, recover=sends.recover, **kw)
    assert sends.log == ["alert"]
    await tracker.observe("c", 55, 50, alert=sends.alert, recover=sends.recover, **kw)
    assert sends.log == ["alert", "recovered"]


async def test_absolute_margin():
    """Capacity closes 5 points under an 85% threshold, not at 76.5%."""
    tracker, _, sends = _tracker()
    for value in (86, 81, 80.5):
        await tracker.observe("k", value, 85, alert=sends.alert, recover=sends.recover, margin=5)
    assert sends.log == ["alert"]
    await tracker.observe("k", 80, 85, alert=sends.alert, recover=sends.recover, margin=5)
    assert sends.log == ["alert", "recovered"]


async def test_silent_close_and_forget():
    tracker, _, sends = _tracker()
    await tracker.observe("k", 90, THRESHOLD, alert=sends.alert)
    assert await tracker.observe("k", 10, THRESHOLD, alert=sends.alert) is True
    assert not tracker.is_open("k")
    await tracker.observe("k", 90, THRESHOLD, alert=sends.alert)
    tracker.forget("k")
    assert not tracker.is_open("k")
    assert sends.log == ["alert", "alert"]


async def test_problem_without_a_reading_for_sustained_conditions():
    """problem()/clear() let a caller decide what "present" means (two CPU polls)."""
    tracker, clock, sends = _tracker()
    assert await tracker.problem("cpu", sends.alert) is True
    clock.now += 30
    assert await tracker.problem("cpu", sends.alert) is None
    assert await tracker.clear("cpu", sends.recover) is True
    assert await tracker.clear("cpu", sends.recover) is None
    assert sends.log == ["alert", "recovered"]


def test_recovery_line_shapes():
    assert recovery_line(80) == 72
    assert recovery_line(50, low_is_bad=True) == 55
    assert recovery_line(85, margin=5) == 80
    assert recovery_line(50, low_is_bad=True, margin=5) == 55
