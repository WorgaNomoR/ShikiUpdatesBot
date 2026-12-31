# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Очередь сводок сохраняет сроки и редактирует известный адрес."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import (
    EditMessageText,
    SendMessage,
)

import feedback_delivery as delivery
import feedback_state as feedback
import storage

NOW = 1_800_000_000
KEY = "a" * 32
MEMBERSHIP = "b" * 32


def _event():
    return {
        "title": "Фрирен",
        "kind": "completed",
        "score": 9,
        "until": NOW + feedback.WINDOW,
        "message": None,
        "due": NOW + feedback.REACTION_WAIT,
        "attempts": 0,
        "uncertain": False,
        "revision": 1,
        "responses": {},
    }


def _row(ready, text=None):
    return {
        "emoji": 0,
        "name": "Лена",
        "text": text,
        "until": NOW + feedback.WINDOW,
        "ready": ready,
        "prompt": None,
        "membership": MEMBERSHIP,
    }


@pytest.mark.asyncio
async def test_multiple_subscribers_one_summary_and_late_comment_edit():
    event = _event()
    ready = event["due"]
    event["responses"] = {str(user): _row(ready) for user in range(1, 501)}
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=185)

    await delivery.deliver_summary(bot, now=ready - 1)
    bot.send_message.assert_not_awaited()
    await delivery.deliver_summary(bot, now=ready)
    bot.send_message.assert_awaited_once()
    assert "🔥 500" in bot.send_message.await_args.args[1]

    state = storage.load_feedback_state()
    event = state["events"][KEY]
    event["responses"]["5"]["text"] = "После таймера"
    feedback.mark_changed(event, ready + 1)
    storage.save_feedback_state(state)
    await delivery.deliver_summary(bot, now=ready + feedback.COALESCE + 1)
    bot.send_message.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 185
    assert bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "💬 Комментарии · 1"


@pytest.mark.asyncio
async def test_rate_limit_and_retry_deadline_are_restorable():
    event = _event()
    now = event["due"]
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=9, text="x"), message="retry", retry_after=120,
    )
    assert await delivery.deliver_summary(bot, now=now) == 120
    event = storage.load_feedback_state()["events"][KEY]
    assert event["due"] == now + 120
    assert event["attempts"] == 1
    await delivery.deliver_summary(bot, now=now + 119)
    bot.send_message.assert_awaited_once()
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=321)
    await delivery.deliver_summary(bot, now=now + 120)
    assert storage.load_feedback_state()["events"][KEY]["message"] == 321


@pytest.mark.asyncio
async def test_last_attempt_reuses_the_longest_backoff():
    event = _event()
    now = event["due"]
    event["responses"]["9"] = _row(now)
    event["attempts"] = delivery.MAX_ATTEMPTS - 1
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)

    async def send(*args, **kwargs):
        persisted = storage.load_feedback_state()["events"][KEY]
        assert persisted["attempts"] == delivery.MAX_ATTEMPTS
        assert persisted["due"] == now + delivery.BACKOFF[-1]
        return SimpleNamespace(message_id=321)

    await delivery.deliver_summary(SimpleNamespace(send_message=send), now=now)
    assert storage.load_feedback_state()["events"][KEY]["message"] == 321


@pytest.mark.asyncio
@pytest.mark.parametrize("new_comment, legacy_state", [(True, False), (False, False), (True, True)])
async def test_exhausted_summary_retries_only_after_a_change_and_its_backoff(new_comment, legacy_state):
    event = _event()
    now = event["due"]
    event.update(message=185, attempts=delivery.MAX_ATTEMPTS - 1)
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)

    bot = AsyncMock()
    bot.edit_message_text.side_effect = TelegramNetworkError(
        method=EditMessageText(chat_id=9, message_id=185, text="x"), message="connection lost",
    )
    await delivery.deliver_summary(bot, now=now)
    state = storage.load_feedback_state()
    event = state["events"][KEY]
    deadline = event["due"]
    assert deadline == now + delivery.BACKOFF[-1]
    if legacy_state:
        del event["attempt_revision"]
        storage.save_feedback_state(state)
        state = storage.load_feedback_state()
        event = state["events"][KEY]
    if new_comment:
        event["responses"]["9"]["text"] = "Новый комментарий"
        feedback.mark_changed(event, now + 1)
        storage.save_feedback_state(state)
        assert storage.load_feedback_state()["events"][KEY]["due"] == deadline

    async def edit(*args, **kwargs):
        persisted = storage.load_feedback_state()["events"][KEY]
        assert persisted["attempts"] == 1
        assert persisted["attempt_revision"] == event["revision"]

    bot.edit_message_text.side_effect = edit
    await delivery.deliver_summary(bot, now=deadline - 1)
    bot.edit_message_text.assert_awaited_once()
    await delivery.deliver_summary(bot, now=deadline)

    if new_comment:
        assert bot.edit_message_text.await_count == 2
        markup = bot.edit_message_text.await_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].text == "💬 Комментарии · 1"
    else:
        bot.edit_message_text.assert_awaited_once()
    event = storage.load_feedback_state()["events"][KEY]
    assert event["due"] is None
    assert event["attempts"] == 0


@pytest.mark.asyncio
async def test_rate_limit_does_not_reschedule_a_removed_reaction():
    event = _event()
    now = event["due"]
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)

    async def send(*args, **kwargs):
        async with storage.restorable_state_transaction():
            state = storage.load_feedback_state()
            current = state["events"][KEY]
            del current["responses"]["9"]
            feedback.mark_changed(current, now)
            storage.save_feedback_state(state)
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=9, text="x"), message="retry", retry_after=120,
        )

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
    assert await delivery.deliver_summary(bot, now=now) == 120
    assert storage.load_feedback_state()["events"][KEY]["due"] is None
    await delivery.deliver_summary(bot, now=now + 120)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_responses", [True, False])
async def test_deleted_summary_is_replaced_only_with_current_responses(has_responses):
    event = _event()
    now = event["due"]
    event["message"] = 185
    if has_responses:
        event["responses"]["9"] = _row(now, text="После удаления")
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)

    bot = AsyncMock()
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=9, message_id=185, text="x"),
        message="Bad Request: message to edit not found",
    )
    bot.send_message.return_value = SimpleNamespace(message_id=321)
    await delivery.deliver_summary(bot, now=now)
    bot.send_message.assert_not_awaited()
    assert storage.load_feedback_state()["events"][KEY]["message"] is None
    await delivery.deliver_summary(bot, now=now + 1)

    bot.edit_message_text.assert_awaited_once()
    if has_responses:
        bot.send_message.assert_awaited_once()
        assert storage.load_feedback_state()["events"][KEY]["message"] == 321
    else:
        bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_restore_during_send_cannot_acknowledge_new_generation(monkeypatch):
    event = _event()
    now = event["due"]
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    generation = 0
    restored = None

    async def send(*args, **kwargs):
        nonlocal generation, restored
        async with storage.restorable_state_transaction():
            restored = storage.load_feedback_state()
            generation += 1
            storage.save_feedback_state(restored)
        return SimpleNamespace(message_id=77)

    monkeypatch.setattr(delivery, "restorable_restore_generation", lambda: generation)
    await delivery.deliver_summary(SimpleNamespace(send_message=send), now=now)
    assert restored is not None
    assert restored["events"][KEY]["attempts"] == 1
    assert storage.load_feedback_state() == restored
