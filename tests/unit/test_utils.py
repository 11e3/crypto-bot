"""Tests for bot.utils module."""

import asyncio
import threading
import urllib.error
import urllib.parse
from unittest.mock import patch

import pytest

import bot.utils as utils_module
from bot.utils import (
    abatch_notifications,
    batch_notifications,
    send_telegram,
    send_telegram_error,
)


class TestSendTelegramError:
    """Tests for send_telegram_error function."""

    @pytest.fixture(autouse=True)
    def reset_throttle(self) -> None:
        """Reset throttle state before each test."""
        utils_module._last_error_times.clear()

    def test_sends_error_with_prefix(self) -> None:
        """Should send message with error prefix."""
        with patch("bot.utils.send_telegram", return_value=True) as mock_send:
            result = send_telegram_error("Test error")

            assert result is True
            mock_send.assert_called_once()
            msg = mock_send.call_args[0][0]
            assert "ERROR" in msg
            assert "Test error" in msg

    def test_throttle_blocks_rapid_calls(self) -> None:
        """Should block messages within cooldown period."""
        with (
            patch("bot.utils.send_telegram", return_value=True) as mock_send,
            patch("bot.utils.time") as mock_time,
        ):
            mock_time.time.return_value = 1000.0
            send_telegram_error("First error")

            mock_time.time.return_value = 1100.0  # 100s later (< 300s cooldown)
            result = send_telegram_error("Second error")

            assert result is False
            assert mock_send.call_count == 1

    def test_throttle_allows_after_cooldown(self) -> None:
        """Should allow messages after cooldown expires."""
        with (
            patch("bot.utils.send_telegram", return_value=True) as mock_send,
            patch("bot.utils.time") as mock_time,
        ):
            mock_time.time.return_value = 1000.0
            send_telegram_error("First error")

            mock_time.time.return_value = 1400.0  # 400s later (> 300s cooldown)
            result = send_telegram_error("Second error")

            assert result is True
            assert mock_send.call_count == 2

    def test_custom_cooldown(self) -> None:
        """Should respect custom cooldown value."""
        with (
            patch("bot.utils.send_telegram", return_value=True) as mock_send,
            patch("bot.utils.time") as mock_time,
        ):
            mock_time.time.return_value = 1000.0
            send_telegram_error("First", cooldown=10.0)

            mock_time.time.return_value = 1005.0  # 5s later (< 10s cooldown)
            result = send_telegram_error("Second", cooldown=10.0)
            assert result is False

            mock_time.time.return_value = 1015.0  # 15s later (> 10s cooldown)
            result = send_telegram_error("Third", cooldown=10.0)
            assert result is True
            assert mock_send.call_count == 2

    def test_different_keys_do_not_block_each_other(self) -> None:
        """Should throttle independently per key."""
        with (
            patch("bot.utils.send_telegram", return_value=True) as mock_send,
            patch("bot.utils.time") as mock_time,
        ):
            mock_time.time.return_value = 1000.0
            send_telegram_error("First", key="a")

            mock_time.time.return_value = 1001.0
            result = send_telegram_error("Second", key="b")

            assert result is True
            assert mock_send.call_count == 2


class TestSendTelegram:
    """Tests for send_telegram function."""

    def test_returns_false_without_token_or_chat_id(self) -> None:
        with patch("bot.utils.get_config") as mock_cfg:
            mock_cfg.return_value = type(
                "Cfg", (), {"telegram_token": "", "telegram_chat_id": ""}
            )()
            assert send_telegram("hello") is False

    def test_send_success(self) -> None:
        with (
            patch("bot.utils.get_config") as mock_cfg,
            patch("bot.utils.urllib.request.urlopen") as mock_urlopen,
        ):
            mock_cfg.return_value = type(
                "Cfg",
                (),
                {"telegram_token": "token", "telegram_chat_id": "chat"},
            )()
            mock_urlopen.return_value = object()
            assert send_telegram("hello") is True

    def test_send_handles_exception(self) -> None:
        with (
            patch("bot.utils.get_config") as mock_cfg,
            patch("bot.utils.urllib.request.urlopen", side_effect=RuntimeError("boom")),
        ):
            mock_cfg.return_value = type(
                "Cfg",
                (),
                {"telegram_token": "token", "telegram_chat_id": "chat"},
            )()
            assert send_telegram("hello") is False


class TestBatchNotifications:
    """Tests for the notification batcher."""

    @pytest.fixture(autouse=True)
    def _no_real_sends(self):
        """Stop the transport at the HTTP boundary so only flushes are counted."""
        with (
            patch("bot.utils.get_config") as mock_cfg,
            patch("bot.utils.urllib.request.urlopen") as mock_urlopen,
        ):
            mock_cfg.return_value = type(
                "Cfg", (), {"telegram_token": "token", "telegram_chat_id": "chat"}
            )()
            yield mock_urlopen

    def _sent_messages(self, mock_urlopen) -> list[str]:
        """The `text` field of every message that actually hit the transport."""
        return [
            urllib.parse.parse_qs(call.args[0].data.decode())["text"][0]
            for call in mock_urlopen.call_args_list
        ]

    def test_collapses_sends_into_one_message(self, _no_real_sends) -> None:
        with batch_notifications():
            send_telegram("first")
            send_telegram("second")
            assert _no_real_sends.call_count == 0  # nothing leaves until the block ends

        assert _no_real_sends.call_count == 1
        assert self._sent_messages(_no_real_sends) == ["first\n\nsecond"]

    def test_sends_nothing_when_block_is_quiet(self, _no_real_sends) -> None:
        with batch_notifications():
            pass

        _no_real_sends.assert_not_called()

    def test_errors_join_the_batch(self, _no_real_sends) -> None:
        with batch_notifications():
            send_telegram("trade")
            send_telegram_error("boom", key="test-batch")

        assert _no_real_sends.call_count == 1

    def test_nested_blocks_flush_once(self, _no_real_sends) -> None:
        with batch_notifications():
            send_telegram("outer")
            with batch_notifications():
                send_telegram("inner")
            assert _no_real_sends.call_count == 0  # inner block must not flush early

        assert _no_real_sends.call_count == 1

    def test_flushes_even_when_the_block_raises(self, _no_real_sends) -> None:
        with pytest.raises(RuntimeError), batch_notifications():
            send_telegram("before the failure")
            raise RuntimeError("boom")

        assert _no_real_sends.call_count == 1

    def test_splits_batches_that_exceed_the_length_limit(self, _no_real_sends) -> None:
        """Over-limit sends are rejected by Telegram — split rather than lose the batch."""
        part = "x" * 2000
        with batch_notifications():
            for _ in range(3):
                send_telegram(part)

        messages = self._sent_messages(_no_real_sends)
        assert len(messages) == 2
        assert all(utils_module._tg_len(m) <= utils_module.MAX_MESSAGE_UNITS for m in messages)
        assert sum(m.count(part) for m in messages) == 3

    def test_splits_a_single_oversized_message(self, _no_real_sends) -> None:
        """Applies to direct sends too — the daily report doesn't go through the batcher."""
        body = "\n".join(f"line {i} " + "y" * 100 for i in range(60))
        assert utils_module._tg_len(body) > utils_module.MAX_MESSAGE_UNITS

        send_telegram(body)

        messages = self._sent_messages(_no_real_sends)
        assert len(messages) > 1
        assert all(utils_module._tg_len(m) <= utils_module.MAX_MESSAGE_UNITS for m in messages)
        assert "\n".join(messages) == body  # split on line boundaries, nothing dropped

    def test_length_is_measured_the_way_telegram_counts(self, _no_real_sends) -> None:
        """Telegram counts UTF-16 units, so emoji cost 2 — `len` would undercount."""
        assert utils_module._tg_len("🟢") == 2
        assert utils_module._tg_len("BTC") == 3

        emoji_line = "🟢" * 40  # 40 chars, 80 units
        body = "\n".join([emoji_line] * 60)  # under 4096 chars, over 4096 units
        assert len(body) < utils_module.MAX_MESSAGE_UNITS

        send_telegram(body)

        messages = self._sent_messages(_no_real_sends)
        assert len(messages) > 1
        assert all(utils_module._tg_len(m) <= utils_module.MAX_MESSAGE_UNITS for m in messages)

    def test_bad_markup_does_not_take_the_batch_down(self, _no_real_sends) -> None:
        """Telegram 400s on unparseable HTML — resend plain rather than lose the fills."""
        _no_real_sends.side_effect = [
            urllib.error.HTTPError("url", 400, "Bad Request", {}, None),
            object(),
        ]

        with batch_notifications():
            send_telegram("🟢 BUY BTC")
            send_telegram_error("boom: <class 'ValueError'>", key="test-markup")

        assert _no_real_sends.call_count == 2  # HTML attempt, then plain-text retry
        plain = self._sent_messages(_no_real_sends)[1]
        assert "BUY BTC" in plain
        assert "parse_mode" not in _no_real_sends.call_args.args[0].data.decode()

    def test_error_text_is_escaped(self, _no_real_sends) -> None:
        send_telegram_error("failed on <class 'ValueError'>", key="test-escape")

        (message,) = self._sent_messages(_no_real_sends)
        assert "&lt;class" in message
        assert "<b>ERROR</b>" in message  # our own markup survives

    def test_sends_immediately_outside_a_block(self, _no_real_sends) -> None:
        send_telegram("standalone")

        assert _no_real_sends.call_count == 1

    def test_batch_spans_asyncio_to_thread_workers(self, _no_real_sends) -> None:
        """Account work runs in to_thread workers — the context must carry the buffer."""

        async def scenario() -> None:
            with batch_notifications():
                await asyncio.to_thread(send_telegram, "from worker A")
                await asyncio.to_thread(send_telegram, "from worker B")

        asyncio.run(scenario())

        assert _no_real_sends.call_count == 1
        assert self._sent_messages(_no_real_sends) == ["from worker A\n\nfrom worker B"]

    def test_async_batch_flushes_off_the_event_loop(self, _no_real_sends) -> None:
        """Flushing inline would freeze every account loop and the heartbeat."""
        send_threads: list[int] = []
        _no_real_sends.side_effect = lambda *a, **k: send_threads.append(threading.get_ident())

        async def scenario() -> int:
            async with abatch_notifications():
                send_telegram("fill")
            return threading.get_ident()

        loop_thread = asyncio.run(scenario())

        assert send_threads
        assert all(t != loop_thread for t in send_threads)

    def test_concurrent_tasks_keep_separate_batches(self, _no_real_sends) -> None:
        """Two account loops batching at once must not merge into one message."""

        async def scenario() -> None:
            async def one(name: str) -> None:
                with batch_notifications():
                    await asyncio.to_thread(send_telegram, f"{name}-1")
                    await asyncio.sleep(0)  # interleave the two tasks
                    await asyncio.to_thread(send_telegram, f"{name}-2")

            await asyncio.gather(one("acc1"), one("acc2"))

        asyncio.run(scenario())

        assert set(self._sent_messages(_no_real_sends)) == {
            "acc1-1\n\nacc1-2",
            "acc2-1\n\nacc2-2",
        }
