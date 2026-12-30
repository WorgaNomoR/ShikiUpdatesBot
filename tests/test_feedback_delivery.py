# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Очередь сводок сохраняет сроки и редактирует известный адрес."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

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
async def test_restore_during_send_cannot_acknowledge_new_generation(monkeypatch):
    event = _event()
    now = event["due"]
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    generation = 0

    async def send(*args, **kwargs):
        nonlocal generation
        generation += 1
        storage.save_feedback_state(state)
        return SimpleNamespace(message_id=77)

    monkeypatch.setattr(delivery, "restorable_restore_generation", lambda: generation)
    await delivery.deliver_summary(SimpleNamespace(send_message=send), now=now)
    assert storage.load_feedback_state()["events"][KEY] == event
