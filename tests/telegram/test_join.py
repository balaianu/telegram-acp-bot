from __future__ import annotations

# ruff: noqa: F403, F405, I001

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from telegram import InlineKeyboardMarkup

from tests.telegram.support import *


def make_join_bridge(service) -> tuple[TelegramBridge, DummyBot]:
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, service),
    )
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    return bridge, bot


async def test_join_with_index_arg_loads_candidate_and_labels_joined():
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["1"]))

    assert service.loaded == (TEST_CHAT_ID, "s-resume-2", Path("/tmp/ws2"))
    assert update.message is not None
    assert update.message.replies == ["Session joined: s-resume-2 in /tmp/ws2"]


async def test_join_without_index_sends_picker_with_join_prefix():
    service = ResumeService()
    bridge, bot = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context())

    assert bot.sent_messages
    payload = bot.sent_messages[-1]
    assert "Pick a session to join" in cast(str, payload["text"])
    keyboard = cast(InlineKeyboardMarkup, payload["reply_markup"])
    callback_data = keyboard.inline_keyboard[0][0].callback_data
    assert callback_data == "join|0"


async def test_join_with_invalid_index_reports_error():
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["9"]))

    assert update.message is not None
    assert update.message.replies == ["Invalid join index 9. Choose 0..1."]


async def test_join_starts_catchup_window():
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["0"]))

    assert TEST_CHAT_ID in bridge._join_catchup_by_chat
    bridge._cancel_join_catchup(chat_id=TEST_CHAT_ID)
    assert TEST_CHAT_ID not in bridge._join_catchup_by_chat


async def test_resume_does_not_start_catchup_window():
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.resume_session(update, make_context(args=["0"]))

    assert TEST_CHAT_ID not in bridge._join_catchup_by_chat


async def test_catchup_suppresses_activity_then_summarizes(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_QUIET_SECONDS", 0.15)
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_POLL_SECONDS", 0.05)
    service = ResumeService()
    bridge, bot = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["0"]))
    bot.sent_messages.clear()

    block = AgentActivityBlock(kind="exec", title=" Ran ls", status="completed", activity_id="t1")
    event_count = 3
    for _ in range(event_count):
        await bridge.on_activity_event(TEST_CHAT_ID, block)

    assert bridge._join_catchup_by_chat[TEST_CHAT_ID].suppressed == event_count
    assert bot.sent_messages == []

    await asyncio.sleep(0.5)

    assert TEST_CHAT_ID not in bridge._join_catchup_by_chat
    assert len(bot.sent_messages) == 1
    assert f"Caught up on session history ({event_count} events skipped)" in cast(str, bot.sent_messages[0]["text"])


async def test_catchup_quiet_session_summary(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_QUIET_SECONDS", 0.15)
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_POLL_SECONDS", 0.05)
    service = ResumeService()
    bridge, bot = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["0"]))
    bot.sent_messages.clear()

    await asyncio.sleep(0.5)

    assert TEST_CHAT_ID not in bridge._join_catchup_by_chat
    assert len(bot.sent_messages) == 1
    assert "Joined a quiet session" in cast(str, bot.sent_messages[0]["text"])


async def test_stop_cancels_catchup():
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["0"]))
    assert TEST_CHAT_ID in bridge._join_catchup_by_chat

    await bridge.stop(update, make_context())

    assert TEST_CHAT_ID not in bridge._join_catchup_by_chat


def make_callback_update(callback) -> Update:
    return cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )


async def test_join_callback_loads_and_starts_catchup():
    service = ResumeService()
    bridge, _bot = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)
    await bridge.join_session(update, make_context())

    callback = DummyCallbackQuery("join|1")
    await bridge.on_join_callback(make_callback_update(callback), make_context())

    assert service.loaded == (TEST_CHAT_ID, "s-resume-2", Path("/tmp/ws2"))
    assert callback.answers[-1] == "Session joined."
    assert "Joined session: s-resume-2" in cast(str, callback.edited_text)
    assert TEST_CHAT_ID in bridge._join_catchup_by_chat
    assert TEST_CHAT_ID not in bridge._pending_join_choices_by_chat
    bridge._cancel_join_catchup(chat_id=TEST_CHAT_ID)


async def test_catchup_watchdog_exits_when_state_gone(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_POLL_SECONDS", 0.05)
    service = ResumeService()
    bridge, _ = make_join_bridge(service)
    update = make_update(chat_id=TEST_CHAT_ID)

    await bridge.join_session(update, make_context(args=["0"]))
    state = bridge._join_catchup_by_chat[TEST_CHAT_ID]
    # Drop the state without cancelling: the watchdog must notice and exit by itself.
    bridge._join_catchup_by_chat.pop(TEST_CHAT_ID)

    assert state.task is not None
    await asyncio.wait_for(state.task, timeout=1.0)
    assert state.task.done()


async def test_catchup_watchdog_exits_when_superseded(monkeypatch: pytest.MonkeyPatch):
    """A replaced catchup window retires the old watchdog instead of running two."""
    monkeypatch.setattr("telegram_acp_bot.telegram.bridge.JOIN_CATCHUP_POLL_SECONDS", 0.05)
    service = ResumeService()
    bridge, _ = make_join_bridge(service)

    bridge._start_join_catchup(chat_id=TEST_CHAT_ID)
    old_state = bridge._join_catchup_by_chat[TEST_CHAT_ID]
    await asyncio.sleep(0.02)
    bridge._start_join_catchup(chat_id=TEST_CHAT_ID)
    new_state = bridge._join_catchup_by_chat[TEST_CHAT_ID]

    assert new_state is not old_state
    assert old_state.task is not None
    await asyncio.wait_for(old_state.task, timeout=1.0)
    assert old_state.task.done()
    assert not old_state.task.cancelled()
    assert new_state.task is not None
    assert not new_state.task.done()


async def test_catchup_summary_without_app_is_a_noop():
    service = ResumeService()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, service),
    )

    # No `_app` wired: the summary send must degrade silently instead of raising.
    await bridge._send_join_catchup_summary(chat_id=TEST_CHAT_ID, suppressed=5)
