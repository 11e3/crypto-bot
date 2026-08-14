"""Utility functions."""

import asyncio
import html
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import Lock

from .config import get_config

log = logging.getLogger("vbo")

_last_error_times: dict[str, float] = {}
_last_error_lock = Lock()

# Buffer for the notification batch currently open on this task, if any.
_batch: ContextVar[list[str] | None] = ContextVar("telegram_batch", default=None)

MAX_MESSAGE_UNITS = 4096  # Telegram's limit, counted in UTF-16 code units


def _tg_len(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units, so emoji count as 2.

    Python's `len` undercounts — a 4096-character emoji-heavy message can be
    ~4800 units and get rejected by a check that looked like it passed.
    """
    return len(text.encode("utf-16-le")) // 2


def _split(message: str) -> list[str]:
    """Break one over-long message on line boundaries so every part fits.

    Nothing may be dropped for being long: Telegram rejects an over-limit send
    outright, and a plain-text retry of the same body fails identically.
    """
    if _tg_len(message) <= MAX_MESSAGE_UNITS:
        return [message]

    parts: list[str] = []
    current: list[str] = []
    size = 0
    for line in message.split("\n"):
        # A single line past the limit can only be trimmed
        while _tg_len(line) > MAX_MESSAGE_UNITS:
            head, line = line[: MAX_MESSAGE_UNITS // 2], line[MAX_MESSAGE_UNITS // 2 :]
            parts.append(head)
        cost = _tg_len(line) + (1 if current else 0)  # 1 = the "\n" separator
        if current and size + cost > MAX_MESSAGE_UNITS:
            parts.append("\n".join(current))
            current, size, cost = [], 0, _tg_len(line)
        current.append(line)
        size += cost
    if current:
        parts.append("\n".join(current))
    return parts


def _pack(parts: list[str]) -> Iterator[str]:
    """Join parts into as few messages as Telegram's length limit allows."""
    current: list[str] = []
    size = 0
    for part in parts:
        cost = _tg_len(part) + (2 if current else 0)  # 2 = the "\n\n" separator
        if current and size + cost > MAX_MESSAGE_UNITS:
            yield "\n\n".join(current)
            current, size, cost = [], 0, _tg_len(part)
        current.append(part)
        size += cost
    if current:
        yield "\n\n".join(current)


@contextmanager
def _claim_batch() -> Iterator[list[str] | None]:
    """Own the notification buffer for this scope, or None if an outer block does.

    A ContextVar rather than a thread-local: `asyncio.to_thread` copies the
    calling context into its worker, so a block opened in a coroutine still
    captures the sends that happen inside its worker threads. Each account task
    gets its own context copy, so accounts never share a buffer.
    """
    if _batch.get() is not None:
        yield None  # already batching on this task — let the outer block flush
        return

    buffer: list[str] = []
    token = _batch.set(buffer)
    try:
        yield buffer
    finally:
        _batch.reset(token)


@contextmanager
def batch_notifications() -> Iterator[None]:
    """Collapse every notification sent inside this block into one message.

    One trading pass can fill several orders (per symbol, per account), and a
    bot start emits a banner plus the opening report — that used to arrive as a
    burst of separate Telegrams. Sends inside the block are buffered and flushed
    as a single message on exit (split only if it would exceed Telegram's length
    limit); nothing is sent if nothing was notified. Nested blocks join the outer.

    The flush is blocking HTTP, so on the event loop use `abatch_notifications`.
    """
    buffer = None
    try:
        with _claim_batch() as buffer:
            yield
    finally:
        for message in _pack(buffer or []):
            send_telegram(message)


@asynccontextmanager
async def abatch_notifications() -> AsyncIterator[None]:
    """`batch_notifications` for coroutines: the flush runs off the event loop.

    Flushing inline in a coroutine would freeze every other account loop, the
    heartbeat, and the report scheduler for the duration of the POST.
    """
    buffer = None
    try:
        with _claim_batch() as buffer:
            yield
    finally:
        for message in _pack(buffer or []):
            await asyncio.to_thread(send_telegram, message)


def _post(token: str, chat_id: str, message: str, *, use_html: bool) -> None:
    """POST one message to Telegram. Raises on any transport or API error."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": message}
    if use_html:
        payload["parse_mode"] = "HTML"
    data = urllib.parse.urlencode(payload).encode()
    urllib.request.urlopen(urllib.request.Request(url, data), timeout=10)


def send_telegram(message: str) -> bool:
    """Send telegram notification. Returns success status.

    Inside `batch_notifications()` the message is buffered instead of sent.
    Over-long messages are split here rather than at the batcher, so the daily
    report — which is sent directly — is covered by the same limit.

    Telegram answers 400 when the HTML doesn't parse — a single stray "<" from
    an interpolated exception string would otherwise take a whole batch of fill
    notifications with it, so the message is resent unformatted instead.
    """
    buffer = _batch.get()
    if buffer is not None:
        buffer.append(message)
        return True

    cfg = get_config()
    if not cfg.telegram_token or not cfg.telegram_chat_id:
        return False

    return all(
        _send_one(cfg.telegram_token, cfg.telegram_chat_id, part) for part in _split(message)
    )


def _send_one(token: str, chat_id: str, message: str) -> bool:
    try:
        _post(token, chat_id, message, use_html=True)
        return True
    except urllib.error.HTTPError as e:
        if e.code != 400:
            log.warning(f"Telegram failed: {e}")
            return False
        log.warning(f"Telegram rejected the markup ({e}); resending as plain text")
    except Exception as e:
        log.warning(f"Telegram failed: {e}")
        return False

    try:
        _post(token, chat_id, message, use_html=False)
        return True
    except Exception as e:
        log.warning(f"Telegram plain-text retry failed: {e}")
        return False


def send_telegram_error(message: str, cooldown: float = 300.0, key: str = "global") -> bool:
    """Send error notification via Telegram (keyed throttle).

    `message` is escaped: it carries exception text, which routinely contains
    angle brackets (`<class '...'>`, HTML error bodies) that are not markup.
    """
    now = time.time()
    with _last_error_lock:
        last = _last_error_times.get(key, 0.0)
        if now - last < cooldown:
            return False
        _last_error_times[key] = now
    return send_telegram(f"\u26a0\ufe0f <b>ERROR</b>\n{html.escape(message)}")
