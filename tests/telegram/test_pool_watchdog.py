"""Pool-wedge watchdog and cooperative task-retirement coverage.

Background loops that talk to Telegram are retired by bumping a per-chat epoch
instead of `Task.cancel()`: cancelling an in-flight request strands its pooled
httpx connection for good, and enough stranded connections wedge the API pool.
The watchdog probes `getMe` so a wedged pool triggers a process restart instead
of answering every chat with silence.
"""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

import asyncio
from types import SimpleNamespace
from typing import cast

from telegram.error import TimedOut
from telegram.ext import Application

from telegram_acp_bot.telegram.activity import _VerboseActivityModeHandler
from telegram_acp_bot.telegram.models import _QueuedVerboseBlock
from tests.telegram.support import *

POOL_TIMEOUT_TEXT = "Pool timeout: All connections in the connection pool are occupied."
STRIKES = 3


class _PoolTimeoutBot(DummyBot):
    def __init__(self, outcomes: list[object]) -> None:
        super().__init__()
        self._outcomes = outcomes
        self.probes = 0

    async def get_me(self) -> SimpleNamespace:
        self.probes += 1
        outcome = self._outcomes[min(self.probes - 1, len(self._outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(username="echo_bot")


def _install_bot(bridge: TelegramBridge, bot: DummyBot, *, running: bool = True) -> None:
    bridge._app = cast(Application, SimpleNamespace(bot=bot, running=running))


def _arm_watchdog(bridge: TelegramBridge, monkeypatch: pytest.MonkeyPatch) -> asyncio.Task[None]:
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.POOL_WATCHDOG_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.POOL_WATCHDOG_STRIKES", 3)
    return asyncio.create_task(bridge._pool_watchdog())


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def test_watchdog_requests_restart_after_consecutive_pool_timeouts(monkeypatch):
    stops: list[bool] = []
    bridge = make_compact_bridge()
    bridge._stop_request = lambda: stops.append(True)
    bot = _PoolTimeoutBot([TimedOut(POOL_TIMEOUT_TEXT)])
    _install_bot(bridge, bot)

    task = _arm_watchdog(bridge, monkeypatch)
    await _sleep(0.15)
    task.cancel()

    assert bot.probes >= STRIKES
    assert bridge.restart_requested
    assert stops


async def test_watchdog_ignores_non_pool_timeouts(monkeypatch):
    stops: list[bool] = []
    bridge = make_compact_bridge()
    bridge._stop_request = lambda: stops.append(True)
    bot = _PoolTimeoutBot([TimedOut("Read timed out")])
    _install_bot(bridge, bot)

    task = _arm_watchdog(bridge, monkeypatch)
    await _sleep(0.15)
    task.cancel()

    assert bot.probes > STRIKES
    assert not bridge.restart_requested
    assert not stops


async def test_watchdog_ignores_non_telegram_errors(monkeypatch):
    stops: list[bool] = []
    bridge = make_compact_bridge()
    bridge._stop_request = lambda: stops.append(True)
    bot = _PoolTimeoutBot([RuntimeError("boom")])
    _install_bot(bridge, bot)

    task = _arm_watchdog(bridge, monkeypatch)
    await _sleep(0.1)
    task.cancel()

    assert bot.probes > STRIKES
    assert not bridge.restart_requested
    assert not stops


async def test_watchdog_resets_strikes_on_success(monkeypatch):
    stops: list[bool] = []
    bridge = make_compact_bridge()
    bridge._stop_request = lambda: stops.append(True)
    bot = _PoolTimeoutBot(
        [
            TimedOut(POOL_TIMEOUT_TEXT),
            TimedOut(POOL_TIMEOUT_TEXT),
            "ok",
            TimedOut(POOL_TIMEOUT_TEXT),
            TimedOut(POOL_TIMEOUT_TEXT),
            "ok",
        ]
    )
    _install_bot(bridge, bot)

    task = _arm_watchdog(bridge, monkeypatch)
    await _sleep(0.15)
    task.cancel()

    assert bot.probes >= 2 * STRIKES
    assert not bridge.restart_requested
    assert not stops


async def test_watchdog_stops_when_the_app_is_not_running(monkeypatch):
    bridge = make_compact_bridge()
    bot = _PoolTimeoutBot([TimedOut(POOL_TIMEOUT_TEXT)])
    _install_bot(bridge, bot, running=False)

    task = _arm_watchdog(bridge, monkeypatch)
    await asyncio.wait_for(task, timeout=1.0)

    assert task.done()
    assert bot.probes == 0


def test_install_without_a_running_loop_skips_the_watchdog(mocker):
    bridge = make_compact_bridge()
    app = SimpleNamespace(add_handler=lambda handler: None)
    mocker.patch("telegram_acp_bot.telegram.bridge.asyncio.get_running_loop", side_effect=RuntimeError)

    bridge.install(cast(Application, app))

    assert bridge._pool_watchdog_task is None


async def test_compact_refresher_retires_on_epoch_bump(monkeypatch):
    """A stopped refresher exits by itself — it is never cancelled."""
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.COMPACT_STATUS_TICK_SECONDS", 0.05)
    bridge = make_compact_bridge()
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    bridge._compact_status_label[TEST_CHAT_ID] = "💡 Thinking"
    bridge._compact_status_msg_id[TEST_CHAT_ID] = COMPACT_STATUS_MSG_ID
    bridge._ensure_compact_status_refresher(chat_id=TEST_CHAT_ID)
    task = bridge._compact_status_tasks[TEST_CHAT_ID]

    await _sleep(0.02)
    bridge._stop_compact_status(TEST_CHAT_ID)

    await asyncio.wait_for(task, timeout=1.0)
    assert task.done()
    assert not task.cancelled()


async def test_compact_refresher_notices_epoch_bump_while_waiting_on_the_lock(monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.COMPACT_STATUS_TICK_SECONDS", 0.05)
    bridge = make_compact_bridge()
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    bridge._compact_status_label[TEST_CHAT_ID] = "💡 Thinking"
    bridge._compact_status_msg_id[TEST_CHAT_ID] = COMPACT_STATUS_MSG_ID
    lock = bridge._compact_status_locks.setdefault(TEST_CHAT_ID, asyncio.Lock())
    await lock.acquire()
    bridge._ensure_compact_status_refresher(chat_id=TEST_CHAT_ID)
    task = bridge._compact_status_tasks[TEST_CHAT_ID]

    await _sleep(0.1)
    bridge._stop_compact_status(TEST_CHAT_ID)
    lock.release()

    await asyncio.wait_for(task, timeout=1.0)
    assert task.done()
    assert not task.cancelled()


async def test_verbose_flush_loop_retires_on_epoch_bump(monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.activity.VERBOSE_STREAM_TICK_SECONDS", 0.05)
    bridge = make_verbose_bridge()
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    handler = cast(_VerboseActivityModeHandler, bridge._activity_handlers["verbose"])
    handler._pending_by_chat[TEST_CHAT_ID] = {
        "activity:t1": _QueuedVerboseBlock(
            chat_id=TEST_CHAT_ID,
            slot_key="activity:t1",
            block=AgentActivityBlock(kind="exec", title="Ran ls", status="in_progress", activity_id="t1"),
        )
    }
    handler._ensure_flush_task(chat_id=TEST_CHAT_ID)
    task = handler._flush_tasks_by_chat[TEST_CHAT_ID]

    await _sleep(0.02)
    handler._cancel_flush_task(TEST_CHAT_ID)

    await asyncio.wait_for(task, timeout=1.0)
    assert task.done()
    assert not task.cancelled()


async def test_verbose_flush_loop_notices_epoch_bump_while_waiting_on_the_lock(monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.activity.VERBOSE_STREAM_TICK_SECONDS", 0.05)
    bridge = make_verbose_bridge()
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    handler = cast(_VerboseActivityModeHandler, bridge._activity_handlers["verbose"])
    handler._pending_by_chat[TEST_CHAT_ID] = {
        "activity:t1": _QueuedVerboseBlock(
            chat_id=TEST_CHAT_ID,
            slot_key="activity:t1",
            block=AgentActivityBlock(kind="exec", title="Ran ls", status="in_progress", activity_id="t1"),
        )
    }
    lock = handler._locks.setdefault(TEST_CHAT_ID, asyncio.Lock())
    await lock.acquire()
    handler._ensure_flush_task(chat_id=TEST_CHAT_ID)
    task = handler._flush_tasks_by_chat[TEST_CHAT_ID]

    await _sleep(0.1)
    handler._cancel_flush_task(TEST_CHAT_ID)
    lock.release()

    await asyncio.wait_for(task, timeout=1.0)
    assert task.done()
    assert not task.cancelled()
