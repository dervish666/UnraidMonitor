"""Tests for formatting utility functions (F43)."""

import pytest
from unittest.mock import AsyncMock, MagicMock
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramBadRequest

from src.utils.formatting import (
    validate_container_name,
    safe_reply,
    safe_edit,
    escape_markdown,
    truncate_message,
    format_mute_expiry,
    extract_container_from_alert,
    fit_callback,
    fit_name_and_text,
    resolve_cut_name,
    format_bytes,
    format_uptime,
    _plain_fallback,
)


class TestValidateContainerName:
    """Tests for validate_container_name."""

    def test_valid_simple_name(self):
        assert validate_container_name("plex") is True

    def test_valid_name_with_dashes(self):
        assert validate_container_name("my-container") is True

    def test_valid_name_with_underscores(self):
        assert validate_container_name("my_container_1") is True

    def test_valid_name_with_dots(self):
        assert validate_container_name("app.service.v2") is True

    def test_valid_name_with_colons(self):
        assert validate_container_name("compose:service:name") is True

    def test_empty_string_rejected(self):
        assert validate_container_name("") is False

    def test_too_long_rejected(self):
        assert validate_container_name("a" * 257) is False

    def test_max_length_accepted(self):
        assert validate_container_name("a" * 256) is True

    def test_starts_with_dash_rejected(self):
        assert validate_container_name("-invalid") is False

    def test_starts_with_dot_rejected(self):
        assert validate_container_name(".invalid") is False

    def test_slash_rejected(self):
        """F2: Forward slash should not be allowed."""
        assert validate_container_name("path/container") is False

    def test_space_rejected(self):
        assert validate_container_name("has space") is False

    def test_special_chars_rejected(self):
        assert validate_container_name("name@host") is False
        assert validate_container_name("name#1") is False


class TestSafeReply:
    """Tests for safe_reply."""

    @pytest.mark.asyncio
    async def test_sends_with_markdown(self):
        message = AsyncMock()
        message.answer = AsyncMock(return_value=AsyncMock())

        await safe_reply(message, "*bold text*")

        message.answer.assert_called_once_with("*bold text*", parse_mode="Markdown")

    @pytest.mark.asyncio
    async def test_falls_back_on_parse_error(self):
        message = AsyncMock()
        message.answer = AsyncMock(
            side_effect=[
                TelegramBadRequest(method=MagicMock(), message="can't parse entities"),
                AsyncMock(),
            ]
        )

        await safe_reply(message, "*bad markdown[")

        # Second call should strip markdown and send plain
        assert message.answer.call_count == 2
        second_call = message.answer.call_args_list[1]
        assert second_call.kwargs.get("parse_mode") is None

    @pytest.mark.asyncio
    async def test_reraises_other_errors(self):
        message = AsyncMock()
        message.answer = AsyncMock(
            side_effect=TelegramBadRequest(method=MagicMock(), message="message too long")
        )

        with pytest.raises(TelegramBadRequest):
            await safe_reply(message, "text")


class TestSafeEdit:
    """Tests for safe_edit."""

    @pytest.mark.asyncio
    async def test_edits_with_markdown(self):
        message = AsyncMock()
        message.edit_text = AsyncMock(return_value=AsyncMock())

        await safe_edit(message, "*edited*")

        message.edit_text.assert_called_once_with("*edited*", parse_mode="Markdown")

    @pytest.mark.asyncio
    async def test_falls_back_on_parse_error(self):
        message = AsyncMock()
        message.edit_text = AsyncMock(
            side_effect=[
                TelegramBadRequest(method=MagicMock(), message="can't parse entities"),
                AsyncMock(),
            ]
        )

        await safe_edit(message, "*bad markdown[")

        assert message.edit_text.call_count == 2

    @pytest.mark.asyncio
    async def test_passes_kwargs(self):
        message = AsyncMock()
        message.edit_text = AsyncMock(return_value=AsyncMock())
        keyboard = MagicMock()

        await safe_edit(message, "text", reply_markup=keyboard)

        message.edit_text.assert_called_once_with(
            "text", parse_mode="Markdown", reply_markup=keyboard
        )

    @pytest.mark.asyncio
    async def test_unchanged_content_is_not_an_error(self):
        """A Refresh that found nothing new must not surface as a failure."""
        message = AsyncMock()
        message.edit_text = AsyncMock(
            side_effect=TelegramBadRequest(
                method=MagicMock(), message="message is not modified"
            )
        )

        assert await safe_edit(message, "same text") is False

    @pytest.mark.asyncio
    async def test_other_bad_requests_still_raise(self):
        message = AsyncMock()
        message.edit_text = AsyncMock(
            side_effect=TelegramBadRequest(method=MagicMock(), message="message to edit not found")
        )

        with pytest.raises(TelegramBadRequest):
            await safe_edit(message, "text")


class TestSafeEditInaccessible:
    """callback.message can be an InaccessibleMessage, which has no edit_text."""

    @pytest.mark.asyncio
    async def test_sends_a_new_message_instead_of_raising(self):
        from unittest.mock import patch

        from aiogram.types import Chat, InaccessibleMessage

        message = InaccessibleMessage(chat=Chat(id=1, type="private"), message_id=7)
        sent = MagicMock()
        with patch.object(InaccessibleMessage, "answer", AsyncMock(return_value=sent)) as answer:
            result = await safe_edit(message, "*x*", reply_markup=None)
        assert result is sent
        answer.assert_awaited_once_with("*x*", parse_mode="Markdown", reply_markup=None)

    @pytest.mark.asyncio
    async def test_parse_failure_on_the_new_message_falls_back_to_plain(self):
        from unittest.mock import patch

        from aiogram.types import Chat, InaccessibleMessage

        message = InaccessibleMessage(chat=Chat(id=1, type="private"), message_id=7)
        bad = TelegramBadRequest(method=MagicMock(), message="can't parse entities")
        with patch.object(InaccessibleMessage, "answer", AsyncMock(side_effect=[bad, MagicMock()])) as answer:
            await safe_edit(message, "*home\\_assistant*")
        assert answer.await_args_list[1].args[0] == "home_assistant"


class TestEscapeMarkdown:
    """Tests for escape_markdown."""

    def test_escapes_asterisks(self):
        assert escape_markdown("*bold*") == "\\*bold\\*"

    def test_escapes_underscores(self):
        assert escape_markdown("_italic_") == "\\_italic\\_"

    def test_escapes_backticks(self):
        assert escape_markdown("`code`") == "\\`code\\`"

    def test_escapes_brackets(self):
        assert escape_markdown("[link]") == "\\[link]"

    def test_escapes_backslashes(self):
        assert escape_markdown("a\\b") == "a\\\\b"

    def test_plain_text_unchanged(self):
        assert escape_markdown("hello world") == "hello world"

    def test_container_name_with_special_chars(self):
        result = escape_markdown("my_container*v2")
        assert "\\_" in result
        assert "\\*" in result

    def test_empty_string(self):
        assert escape_markdown("") == ""


class TestPlainFallback:
    """The text sent when Telegram refuses the markup."""

    def test_unescapes_inside_bold(self):
        # Deleting "_" and keeping "\\" used to give "home\\assistant".
        assert _plain_fallback("*home\\_assistant*", "Markdown") == "home_assistant"

    def test_strips_bold_and_code_markers(self):
        assert _plain_fallback("*bold* and `code`", "Markdown") == "bold and code"

    def test_keeps_bare_underscores_in_names(self):
        # An unescaped name is the usual reason a parse failed.
        assert _plain_fallback("Muted Unraid_Disk_4", "Markdown") == "Muted Unraid_Disk_4"

    def test_html_tags_are_stripped(self):
        assert _plain_fallback("<b>a &amp; b</b>", "HTML") == "a & b"


class TestTruncateMessage:
    """Tests for truncate_message."""

    def test_short_message_unchanged(self):
        text = "short message"
        assert truncate_message(text) == text

    def test_exact_limit_unchanged(self):
        text = "x" * 4096
        assert truncate_message(text) == text

    def test_over_limit_truncated(self):
        text = "x" * 5000
        result = truncate_message(text)
        assert len(result) <= 4096
        assert "_(truncated)_" in result

    def test_custom_limit(self):
        text = "x" * 200
        result = truncate_message(text, max_length=100)
        assert len(result) <= 100

    def test_custom_suffix(self):
        text = "x" * 200
        result = truncate_message(text, max_length=100, suffix="...")
        assert result.endswith("...")


class TestFormatMuteExpiry:
    """Tests for format_mute_expiry."""

    def test_same_day(self):
        from unittest.mock import patch
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/London")
        # Pin "now" to midday so expiry (+1h) cannot roll into tomorrow.
        # Using the real clock made this flaky in the last hour before midnight.
        fixed_now = datetime(2026, 6, 2, 12, 0, tzinfo=tz)
        with patch("src.utils.formatting.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            expiry = fixed_now + timedelta(hours=1)
            result = format_mute_expiry(expiry)
        assert result.startswith("until ")
        assert "tomorrow" not in result

    def test_tomorrow(self):
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/London")
        now = datetime.now(tz)
        # Set expiry to tomorrow same time
        expiry = now + timedelta(days=1)
        result = format_mute_expiry(expiry)
        assert "tomorrow" in result

    def test_further_future(self):
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Europe/London")
        now = datetime.now(tz)
        expiry = now + timedelta(days=5)
        result = format_mute_expiry(expiry)
        assert "until" in result
        # Should include month abbreviation
        assert any(month in result for month in [
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        ])

    def test_naive_datetime_converted(self):
        """Naive datetimes should be treated as Europe/London."""
        future = datetime.now() + timedelta(hours=2)
        result = format_mute_expiry(future)
        assert result.startswith("until ")


class TestFormatMuteExpiryTimezone:
    """/mutes used to crash on a TZ that names no zone."""

    @pytest.mark.parametrize("tz", ["", "Not/A_Zone"])
    def test_unusable_tz_falls_back(self, monkeypatch, tz):
        monkeypatch.setenv("TZ", tz)
        result = format_mute_expiry(datetime.now() + timedelta(hours=2))
        assert result.startswith("until ")

    @pytest.mark.parametrize("tz", ["", "Not/A_Zone"])
    def test_offline_report_clock_uses_the_same_fallback(self, monkeypatch, tz):
        """last_alive fell back to UTC alone, an hour off every other time in summer."""
        from datetime import timezone

        from src.utils.last_alive import format_clock

        monkeypatch.setenv("TZ", tz)
        moment = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        assert format_clock(moment, moment) == "13:00"  # Europe/London, BST


class TestExtractContainerFromAlert:
    """Tests for extract_container_from_alert.

    Inputs here are the *rendered* text Telegram hands back on a reply, with
    formatting stripped. End-to-end coverage against what AlertManager really
    sends lives in test_alert_reply_extraction.py.
    """

    def test_errors_in_pattern(self):
        assert extract_container_from_alert("⚠️ ERRORS IN: plex") == "plex"

    def test_crashed_pattern(self):
        assert extract_container_from_alert("🔴 CONTAINER CRASHED: radarr") == "radarr"

    def test_high_usage_pattern(self):
        assert extract_container_from_alert("⚠️ HIGH CPU USAGE: sonarr") == "sonarr"

    def test_unhealthy_pattern(self):
        assert extract_container_from_alert("🏥 UNHEALTHY: jellyfin") == "jellyfin"

    def test_autoheal_pattern(self):
        text = "🔧 Auto-restarted: sabnzbd\n\nContainer was unhealthy - auto-restarted (attempt 1/3)."
        assert extract_container_from_alert(text) == "sabnzbd"

    def test_container_pattern(self):
        assert extract_container_from_alert("Container: jellyfin") == "jellyfin"

    def test_no_match(self):
        assert extract_container_from_alert("Random text") is None

    def test_empty_string(self):
        assert extract_container_from_alert("") is None

    def test_container_with_dashes(self):
        assert extract_container_from_alert("CRASHED: my-app-v2") == "my-app-v2"

    def test_restart_loop_beats_the_crash_count_in_the_body(self):
        """Regression: "Crashed 4 times" used to be extracted as container "4"."""
        text = "🔄🔴 RESTART LOOP: plex\n\nCrashed 4 times in the last 10 minutes!\nExit code: 1"
        assert extract_container_from_alert(text) == "plex"

    def test_autoheal_body_is_not_mistaken_for_a_name(self):
        """Regression: "Container was unhealthy" used to be extracted as "was"."""
        assert extract_container_from_alert("Container was unhealthy - auto-restarted.") is None

    def test_server_alert_yields_nothing(self):
        assert extract_container_from_alert("🖥️ SERVER ALERT: Memory Critical\n\nAt 96%") is None


class TestFitCallback:
    """fit_callback keeps every button within Telegram's 64-byte limit."""

    def test_short_data_unchanged(self):
        assert fit_callback("restart:", "plex") == "restart:plex"

    def test_suffix_kept_when_the_name_is_cut(self):
        result = fit_callback("res_limit:", "a" * 100, ":memory:85")
        assert len(result.encode("utf-8")) <= 64
        assert result.endswith("…:memory:85")

    def test_unicode_name_cut_on_a_character_boundary(self):
        result = fit_callback("r:", "\U0001f600" * 20)  # 80 bytes of emoji
        assert len(result.encode("utf-8")) <= 64
        result.encode("utf-8").decode("utf-8")

    def test_exact_64_bytes(self):
        data = "a" * 62
        assert fit_callback("x:", data) == "x:" + data

    def test_one_over_64_bytes(self):
        result = fit_callback("x:", "a" * 63)
        assert len(result.encode("utf-8")) <= 64
        assert result.endswith("…")

    def test_oversized_fixed_part_still_fits(self):
        """The old helper let the slice go negative and kept most of the data."""
        result = fit_callback("p" * 70 + ":", "plex")
        assert len(result.encode("utf-8")) <= 64


class TestFitNameAndText:
    """The Ignore Similar layout: the preview is cut before the name."""

    PREFIX = "ignore_similar:"

    def test_fits_whole(self):
        assert fit_name_and_text(self.PREFIX, "plex", "boom") == "ignore_similar:plex:boom"

    def test_short_name_keeps_whole_name(self):
        result = fit_name_and_text(self.PREFIX, "sonarr", "E" * 200)
        assert result.startswith("ignore_similar:sonarr:")
        assert result.endswith("…")
        assert len(result.encode("utf-8")) <= 64

    def test_long_name_is_cut_and_still_resolves(self):
        name = "n" * 60
        result = fit_name_and_text(self.PREFIX, name, "ERROR: disk on fire, please help")
        assert len(result.encode("utf-8")) <= 64
        _, cut_name, preview = result.split(":", 2)
        assert resolve_cut_name(cut_name, [name, "plex"]) == name
        # The preview keeps enough to mean something.
        assert len(preview.removesuffix("…").encode("utf-8")) >= 20

    def test_multibyte_text_cut_on_a_character_boundary(self):
        result = fit_name_and_text(self.PREFIX, "n" * 40, "é" * 60)
        assert len(result.encode("utf-8")) <= 64
        result.encode("utf-8").decode("utf-8")


class TestFormatBytes:
    """Tests for format_bytes."""

    def test_gigabytes(self):
        assert format_bytes(2 * 1024**3) == "2.0GB"

    def test_megabytes(self):
        assert format_bytes(512 * 1024**2) == "512MB"

    def test_fractional_gigabytes(self):
        assert format_bytes(int(1.5 * 1024**3)) == "1.5GB"


class TestFormatUptime:
    """Tests for format_uptime."""

    def test_days_hours_minutes(self):
        assert format_uptime(3 * 86400 + 14 * 3600 + 22 * 60) == "3d 14h 22m"

    def test_hours_minutes(self):
        assert format_uptime(2 * 3600 + 15 * 60) == "2h 15m"

    def test_minutes_only(self):
        assert format_uptime(45 * 60) == "45m"

    def test_zero(self):
        assert format_uptime(0) == "0m"

    def test_negative(self):
        assert format_uptime(-100) == "0m"
