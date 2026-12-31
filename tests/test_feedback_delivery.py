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


def test_feedback_identity_survives_replay_without_reusing_a_journal_position():
    recipient = {"membership": MEMBERSHIP, "attempts": []}
    old = {
        "seq": 1, "history_id": 100, "event_type": "completed", "score": None,
        "title": {"russian": "Первый тайтл", "name": ""},
    }
    new = {**old, "history_id": 101, "title": {"russian": "Другой тайтл", "name": ""}}
    first = delivery.prepare_keyboard("journal", old, recipient, 9, NOW)
    replay = delivery.prepare_keyboard("journal", {**old, "seq": 3}, recipient, 9, NOW)
    replacement = delivery.prepare_keyboard("journal", new, recipient, 9, NOW)

    assert first == replay
    assert first != replacement
    assert sorted(event["title"] for event in storage.load_feedback_state()["events"].values()) == [
        "Другой тайтл", "Первый тайтл",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "label"), [
    ("planned", "Добавление в планы"),
    ("watching", "Начало просмотра или чтения"),
])
async def test_planned_and_started_feedback_delivers_labelled_summary(kind, label):
    event = _event()
    ready = event["due"]
    event.update(kind=kind, score=None, responses={"9": _row(ready)})
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=185)

    await delivery.deliver_summary(bot, now=ready)

    bot.send_message.assert_awaited_once()
    assert f"\n{label}\n\n🔥 1" in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("response_count", [3, 4])
async def test_summary_lists_subscribers_only_for_small_totals(response_count):
    event = _event()
    ready = event["due"]
    event.update(kind="broadcast", score=None)
    event["responses"] = {
        str(user): {**_row(ready), "name": f"<Подписчик {user}>", "emoji": (user - 1) % 3}
        for user in range(1, response_count + 1)
    }
    event["responses"]["98"] = _row(ready + 1)
    event["responses"]["99"] = {**_row(ready - 1), "until": ready}
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=185)

    await delivery.deliver_summary(bot, now=ready)

    sent = bot.send_message.await_args
    text = sent.args[1]
    markup = sent.kwargs["reply_markup"]
    if response_count == 3:
        assert text.endswith(
            '\n\n🔥 1 · <a href="tg://user?id=1">&lt;Подписчик 1&gt;</a> (<code>1</code>)'
            '\n🤨 1 · <a href="tg://user?id=2">&lt;Подписчик 2&gt;</a> (<code>2</code>)'
            '\n👎 1 · <a href="tg://user?id=3">&lt;Подписчик 3&gt;</a> (<code>3</code>)'
        )
        assert markup is None
    else:
        assert text.endswith("\n\n🔥 2 · 🤨 1 · 👎 1")
        button = markup.inline_keyboard[0][0]
        assert button.text == "👥 Кто откликнулся"
        assert button.callback_data == f"feedback:v:{KEY}:0"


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
    assert bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "👥 Кто откликнулся · 💬 1"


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
@pytest.mark.parametrize("target, new_reaction", [(None, True), (185, True), (185, False)])
async def test_confirmed_rejection_keeps_only_the_schedule_for_a_new_reaction(target, new_reaction):
    event = _event()
    now = event["due"]
    new_ready = now + feedback.REACTION_WAIT
    event["message"] = target
    event["responses"]["9"] = _row(now)
    state = storage.load_feedback_state()
    state["events"][KEY] = event
    storage.save_feedback_state(state)

    bot = AsyncMock()
    request = bot.send_message if target is None else bot.edit_message_text
    method = (
        SendMessage(chat_id=9, text="x") if target is None
        else EditMessageText(chat_id=9, message_id=target, text="x")
    )

    async def reject(*args, **kwargs):
        if new_reaction:
            async with storage.restorable_state_transaction():
                state = storage.load_feedback_state()
                current = state["events"][KEY]
                current["responses"]["10"] = _row(new_ready)
                feedback.mark_changed(current, now, pending_until=new_ready)
                storage.save_feedback_state(state)
        raise TelegramBadRequest(method=method, message="Bad Request: message text is empty")

    request.side_effect = reject
    await delivery.deliver_summary(bot, now=now)
    current = storage.load_feedback_state()["events"][KEY]
    assert current["attempts"] == 0
    assert current["due"] == (new_ready if new_reaction else None)

    request.side_effect = None
    request.return_value = SimpleNamespace(message_id=321)
    await delivery.deliver_summary(bot, now=new_ready - 1)
    request.assert_awaited_once()
    await delivery.deliver_summary(bot, now=new_ready)
    if new_reaction:
        assert request.await_count == 2
        assert "🔥 2" in request.await_args.args[-1]
    else:
        request.assert_awaited_once()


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
