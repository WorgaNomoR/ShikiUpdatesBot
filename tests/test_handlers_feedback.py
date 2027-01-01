# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Отклик и ответ в личке через настоящие границы хранения."""

import asyncio
import re
from functools import partial
from html import (
    escape,
    unescape,
)
from itertools import count
from types import SimpleNamespace
from unittest.mock import (
    AsyncMock,
    Mock,
)

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    SendMessage,
)
from aiogram.types import (
    InlineKeyboardMarkup,
    Message,
    Update,
)

import feedback_delivery as delivery
import feedback_state as feedback
import handlers_feedback as handlers
import storage
from backup import (
    _build_backup_zip,
    restore_backup_zip,
)

NOW = 1_800_000_000
USER = 99
BOT = 321


def _message(message_id=5, *, chat_type="private", chat_id=USER):
    message = Mock(spec=Message)
    message.chat = SimpleNamespace(id=chat_id, type=chat_type)
    message.message_id = message_id
    message.from_user = SimpleNamespace(id=BOT)
    message.bot = SimpleNamespace(id=BOT, delete_message=AsyncMock(), edit_message_reply_markup=AsyncMock())
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=42))
    message.edit_reply_markup = AsyncMock()
    message.edit_text = AsyncMock()
    return message


@pytest.fixture
def feedback_flow(backup_env, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(handlers.time, "time", lambda: clock[0])
    storage.save_subscribers({USER: "Лена"})
    membership = storage.notification_memberships()[USER]
    key = feedback.event_key("journal", 1)
    source = {
        "seq": 1, "history_id": 1, "event_type": "completed", "score": 9,
        "title": {"russian": "Фрирен", "name": "Frieren"},
    }
    keypad = delivery.prepare_keyboard("journal", source, {"membership": membership, "attempts": []}, USER, NOW)
    token = keypad.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    actor = SimpleNamespace(id=USER, full_name="Лена")
    message = _message()
    update_ids = count(1)

    def callback(action, *, source=message, user=actor, claim=token, data=None):
        return SimpleNamespace(
            message=source, bot=message.bot, from_user=user,
            data=data or f"feedback:{action}:{claim}", answer=AsyncMock(),
        )

    async def dispatch(handler, payload, *, update_id=None):
        return await handler(payload, Update(update_id=next(update_ids) if update_id is None else update_id))

    def row():
        return storage.load_feedback_state()["events"][key]["responses"].get(str(USER))

    return SimpleNamespace(
        clock=clock, key=key, membership=membership, token=token,
        callback=callback, row=row, message=message, actor=actor,
        click=partial(dispatch, handlers.feedback_callback),
        pending=partial(dispatch, handlers.pending_feedback_text),
        comment=partial(dispatch, handlers.feedback_comment),
    )


@pytest.mark.asyncio
async def test_prompt_extends_silent_wait_and_accepts_plain_text(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("r1"))
    assert flow.row()["ready"] == NOW + 60
    assert flow.row()["emoji"] == 1
    keyboard = flow.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.style for button in keyboard[0]] == [None, "primary", None]
    assert keyboard[0][1].text == "🤨 ✓"
    assert "Добавить комментарий" in keyboard[1][0].text

    flow.clock[0] += 45
    await flow.click(flow.callback("c"))
    assert flow.row()["ready"] == NOW + 45 + 900
    assert flow.row()["prompt"] == 42
    reply = _message(43)
    reply.from_user = flow.actor
    reply.text = "Почему девять?"
    assert await flow.pending(reply)
    assert flow.message.answer.await_args.args[0] == "Напиши комментарий одним сообщением."

    flow.clock[0] += 200
    await flow.comment(reply)
    reply.bot.delete_message.assert_awaited_once_with(USER, 42)
    assert not await flow.pending(reply)
    assert flow.row()["text"] == "Почему девять?"
    assert flow.row()["ready"] == flow.clock[0]
    assert flow.row()["prompt"] is None

    await flow.click(flow.callback("r2"))
    assert flow.row()["emoji"] == 2 and flow.row()["text"] == "Почему девять?"
    keyboard = flow.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.style for button in keyboard[0]] == [None, None, "primary"]
    await flow.click(flow.callback("x2"))
    assert flow.row() is None
    keyboard = flow.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.style for button in keyboard[0]] == [None, None, None]


@pytest.mark.asyncio
async def test_expired_callback_answer_does_not_interrupt_feedback_controls(feedback_flow):
    flow = feedback_flow
    error = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="test"), message="Bad Request: query is too old",
    )

    reaction = flow.callback("r1")
    reaction.answer.side_effect = error
    await flow.click(reaction)
    keyboard = flow.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert keyboard[0][1].style == "primary"
    assert "Добавить комментарий" in keyboard[1][0].text

    comment = flow.callback("c")
    comment.answer.side_effect = error
    await flow.click(comment)
    assert flow.row()["prompt"] == 42

    button = flow.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    cancel = flow.callback("k", source=_message(42), data=button.callback_data)
    cancel.answer.side_effect = error
    await flow.click(cancel)
    assert flow.row()["prompt"] is None
    flow.message.bot.delete_message.assert_awaited_once_with(USER, 42)

    flow.message.answer.return_value = SimpleNamespace(message_id=43)
    await flow.click(flow.callback("c"))
    assert flow.row()["prompt"] == 43
    remove = flow.callback("x1")
    remove.answer.side_effect = error
    await flow.click(remove)
    assert flow.row() is None
    keyboard = flow.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert len(keyboard) == 1
    assert all(button.style is None for button in keyboard[0])
    assert flow.message.bot.delete_message.await_args.args == (USER, 43)


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", ["answer", "edit"])
async def test_concurrent_reactions_leave_the_latest_keyboard(feedback_flow, delay):
    flow = feedback_flow
    blocked = asyncio.Event()
    resume = asyncio.Event()
    displayed = None

    async def pause():
        blocked.set()
        await resume.wait()

    first = flow.callback("r1")
    if delay == "answer":
        first.answer.side_effect = pause

    async def edit(*, reply_markup):
        nonlocal displayed
        buttons = reply_markup.inline_keyboard[0]
        if delay == "edit" and buttons[1].style == "primary":
            await pause()
        displayed = buttons

    flow.message.edit_reply_markup.side_effect = edit
    first_click = asyncio.create_task(flow.click(first))
    await blocked.wait()
    second_answered = asyncio.Event()
    second = flow.callback("r2")
    second.answer.side_effect = second_answered.set
    second_click = asyncio.create_task(flow.click(second))
    await second_answered.wait()
    resume.set()
    await asyncio.gather(first_click, second_click)
    assert flow.row()["emoji"] == 2
    assert [button.style for button in displayed] == [None, None, "primary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sent", "timeout", "rejected"])
async def test_text_during_prompt_send_waits_for_the_outcome(feedback_flow, outcome):
    flow = feedback_flow
    sent = asyncio.Event()
    respond = asyncio.Event()

    async def send_prompt(*args, **kwargs):
        sent.set()
        await respond.wait()
        if outcome == "rejected":
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=USER, text="x"), message="Forbidden",
            )
        if outcome == "timeout":
            raise TimeoutError
        return SimpleNamespace(message_id=42)

    await flow.click(flow.callback("r1"))
    flow.message.answer.side_effect = send_prompt
    opening = asyncio.create_task(flow.click(flow.callback("c"), update_id=30))
    await sent.wait()
    reply = _message(43)
    reply.from_user = flow.actor
    reply.text = "Ранний комментарий"
    pending = asyncio.create_task(flow.pending(reply, update_id=31))
    await asyncio.sleep(0)
    was_waiting = not pending.done()
    respond.set()
    await opening

    assert was_waiting
    assert await pending is (outcome != "rejected")
    assert not await flow.pending(reply, update_id=29)
    if outcome != "rejected":
        await flow.comment(reply, update_id=31)
        assert flow.row()["text"] == reply.text
        assert flow.row().get("input_until") is None
    else:
        assert flow.row()["text"] is None
        assert flow.row()["ready"] == NOW + 60


@pytest.mark.asyncio
async def test_cancel_after_uncertain_prompt_send_closes_only_its_window(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    flow.message.answer.side_effect = TimeoutError
    await flow.click(flow.callback("c"))
    cancel = flow.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    reply = _message(43)
    reply.from_user = flow.actor
    assert await flow.pending(reply)

    await flow.click(flow.callback("k", source=_message(42), data=cancel.callback_data))
    assert not await flow.pending(reply)
    flow.message.bot.delete_message.assert_awaited_once_with(USER, 42)


@pytest.mark.asyncio
async def test_restoring_feedback_does_not_reopen_a_cancelled_prompt(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    archive, _ = await _build_backup_zip()
    flow.clock[0] += 5
    cancel = flow.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await flow.click(flow.callback("k", source=_message(42), data=cancel.callback_data))

    await restore_backup_zip(archive)

    row = flow.row()
    assert row["emoji"] == 1
    assert row["ready"] == flow.clock[0]
    assert row["prompt"] is None and row.get("input_until") is None
    message = _message(43)
    message.from_user = flow.actor
    assert not await flow.pending(message)
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=185)
    await delivery.deliver_summary(bot, now=flow.clock[0])
    assert "🤨 1" in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_final_minute_shortens_wait_and_leaves_time_for_delivery(feedback_flow):
    flow = feedback_flow
    until = NOW + feedback.WINDOW
    flow.clock[0] = until - 30
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    assert flow.row()["ready"] == until - 25
    assert flow.row()["input_until"] == until - 25
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=185)
    await delivery.deliver_summary(bot, now=until - 1)
    assert "🤨 1" in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_reaction_too_close_to_expiry_is_not_confirmed(feedback_flow):
    flow = feedback_flow
    flow.clock[0] = NOW + feedback.WINDOW - 5
    reaction = flow.callback("r1")
    await flow.click(reaction)

    reaction.answer.assert_awaited_once_with("Срок для отклика истёк.", show_alert=True)
    assert flow.row() is None
    flow.message.edit_reply_markup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_reaction", [True, False])
async def test_rejected_prompt_restores_reaction_deadline(feedback_flow, replace_reaction):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    flow.clock[0] += 45

    async def reject_prompt(*args, **kwargs):
        if replace_reaction:
            await flow.click(flow.callback("r2"))
        raise TelegramForbiddenError(
            method=SendMessage(chat_id=USER, text="x"), message="Forbidden: bot was blocked by the user",
        )

    flow.message.answer.side_effect = reject_prompt
    await flow.click(flow.callback("c"))

    row = flow.row()
    assert row["ready"] == NOW + 60
    assert row["prompt"] is None and row.get("input_until") is None
    assert row["emoji"] == (2 if replace_reaction else 1)
    event = storage.load_feedback_state()["events"][flow.key]
    assert event["due"] == NOW + 60


@pytest.mark.asyncio
async def test_group_foreign_token_unsubscribe_and_expiry_do_not_mutate(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r0", source=_message(chat_type="group")))
    assert flow.row() is None
    foreign = feedback.make_token(flow.key, NOW + feedback.WINDOW, flow.membership, USER + 1)
    await flow.click(flow.callback("r0", claim=foreign))
    assert flow.row() is None
    storage.save_subscribers({})
    await flow.click(flow.callback("r0"))
    assert flow.row() is None
    storage.save_subscribers({USER: "Лена"})
    token = feedback.make_token(
        flow.key, NOW + feedback.WINDOW, storage.notification_memberships()[USER], USER,
    )
    flow.clock[0] += feedback.WINDOW
    await flow.click(flow.callback("r0", claim=token))
    assert flow.row() is None


@pytest.mark.asyncio
async def test_cancel_comment_releases_wait_and_invalidates_only_that_prompt(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    button = flow.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "❌ Отмена"
    assert button.callback_data == f"feedback:k:{flow.key}:{flow.row()['input_update']}"

    flow.clock[0] += 20
    await flow.click(flow.callback("k", source=_message(41), data=button.callback_data))
    assert flow.row()["ready"] == NOW + 900
    prompt = _message(42)
    await flow.click(flow.callback("k", source=prompt, data=button.callback_data))
    assert flow.row()["prompt"] is None
    assert flow.row()["emoji"] == 1
    assert flow.row()["ready"] == NOW + 20
    flow.message.bot.delete_message.assert_awaited_once_with(USER, 42)
    prompt.edit_text.assert_not_awaited()
    prompt.answer.assert_not_awaited()

    flow.message.answer.return_value = SimpleNamespace(message_id=43)
    await flow.click(flow.callback("c"))
    await flow.click(flow.callback("k", source=prompt, data=button.callback_data))
    assert flow.row()["prompt"] == 43
    assert flow.row()["ready"] == NOW + 20


@pytest.mark.asyncio
async def test_disabled_feedback_refuses_old_controls_and_keeps_accepted_reaction(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    state = storage.load_feedback_state()
    state["enabled"] = False
    storage.save_feedback_state(state)
    assert delivery.prepare_keyboard(
        "journal",
        {
            "seq": 1, "history_id": 1, "event_type": "completed", "score": 9,
            "title": {"russian": "Фрирен", "name": "Frieren"},
        },
        {"attempts": [], "membership": flow.membership},
        USER,
        NOW,
    ) is None

    flow.clock[0] += 600
    attempt = flow.callback("r2")
    await flow.click(attempt)
    attempt.answer.assert_awaited_once_with("Владелец выключил приём откликов.", show_alert=True)
    reply = _message(43)
    reply.from_user = flow.actor
    reply.text = "Отклик"
    await flow.comment(reply)
    assert flow.row()["text"] is None and flow.row()["emoji"] == 1

    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=79)
    await delivery.deliver_summary(bot, now=NOW + 900)
    assert "🤨 1" in bot.send_message.await_args.args[1]
    state = storage.load_feedback_state()
    state["enabled"] = True
    storage.save_feedback_state(state)
    await flow.click(flow.callback("r2"))
    assert flow.row()["emoji"] == 2


@pytest.mark.asyncio
async def test_thousand_characters_fit_and_over_limit_keeps_prompt(feedback_flow):
    flow = feedback_flow
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    reply = _message(43)
    reply.from_user = flow.actor
    reply.text = "🎬" * 1001
    await flow.comment(reply)
    assert flow.row()["text"] is None and flow.row()["prompt"] == 42
    reply.text = "🎬" * 1000
    await flow.comment(reply)
    assert flow.row()["text"] == reply.text


@pytest.mark.asyncio
@pytest.mark.parametrize("can_delete", [True, False])
async def test_owner_can_page_through_all_ready_reactions_and_return_to_summary(feedback_flow, can_delete):
    flow = feedback_flow
    owner = SimpleNamespace(id=handlers.OWNER_ID)
    await flow.click(flow.callback("r1"))
    flow.clock[0] += 60
    row = flow.row()
    state = storage.load_feedback_state()
    event = state["events"][flow.key]
    event.update(message=185, kind="broadcast", score=None)
    event["responses"] = {
        str(cid): {**row, "name": f"Подписчик {cid}", "text": "Хороший <тайтл>" if cid == 1 else None}
        for cid in range(1, 7)
    }
    event["responses"]["7"] = {**row, "name": "Ждём", "ready": flow.clock[0] + 1}
    event["responses"]["8"] = {**row, "name": "Просрочен", "until": flow.clock[0]}
    storage.save_feedback_state(state)
    summary = _message(185, chat_id=owner.id)
    open_data = f"feedback:v:{flow.key}:0"
    expected_entries = [
        f'🤨 <a href="tg://user?id={cid}">Подписчик {cid}</a> (<code>{cid}</code>)'
        for cid in range(1, 7)
    ]
    expected_entries[0] += "\n<blockquote>Хороший &lt;тайтл&gt;</blockquote>"

    subscriber = flow.callback("v", data=open_data)
    await flow.click(subscriber)
    subscriber.answer.assert_awaited_once_with("Этот отклик недоступен.", show_alert=True)
    flow.message.answer.assert_not_awaited()

    summary.reply_markup = InlineKeyboardMarkup(inline_keyboard=[[delivery.responses_button(flow.key)]])
    await flow.click(flow.callback("v", source=summary, user=owner, data=open_data))
    first = summary.answer.await_args
    assert first.args[0].startswith("<b>Отклики на рассылку · 1/2</b>")
    assert first.args[0].split("\n\n")[1:] == expected_entries[:5]
    assert first.kwargs["reply_parameters"].message_id == summary.message_id

    details = _message(42, chat_id=owner.id)
    details.reply_markup = first.kwargs["reply_markup"]
    next_page = details.reply_markup.inline_keyboard[0][0]
    await flow.click(flow.callback("v", source=details, user=owner, data=next_page.callback_data))
    last = details.edit_text.await_args
    assert last.args[0].startswith("<b>Отклики на рассылку · 2/2</b>")
    assert last.args[0].split("\n\n")[1:] == expected_entries[5:]

    details.reply_markup = last.kwargs["reply_markup"]
    back = details.reply_markup.inline_keyboard[-1][0]
    assert back.text == "← К сводке"
    wrong_message = flow.callback("b", source=summary, user=owner, data=back.callback_data)
    await flow.click(wrong_message)
    wrong_message.answer.assert_awaited_once_with("Этот отклик недоступен.", show_alert=True)
    wrong_message.bot.delete_message.assert_not_awaited()
    close = flow.callback("b", source=details, user=owner, data=back.callback_data)
    if not can_delete:
        close.bot.delete_message.side_effect = TelegramBadRequest(
            method=DeleteMessage(chat_id=owner.id, message_id=details.message_id),
            message="Bad Request: message can't be deleted",
        )
    await flow.click(close)
    close.answer.assert_awaited_once_with()
    close.bot.delete_message.assert_awaited_once_with(owner.id, details.message_id)
    if not can_delete:
        assert details.edit_text.await_args.args == ("Список откликов закрыт.",)
        assert details.edit_text.await_args.kwargs["reply_markup"] is None
    summary.edit_text.assert_not_awaited()


def test_response_pages_preserve_whole_unicode_rows_and_stay_under_telegram_limit():
    from report_model import telegram_text_length

    heading = "Отклики на «" + "🎬" * 200 + "»"
    rows = [
        (str(i), {"emoji": 0, "name": "🎬" * 100, "text": emoji * 1000})
        for i, emoji in enumerate(("😀", "🔥", "📕", "🌠"), 1)
    ]
    rows.extend((str(i), {"emoji": 2, "name": "<Лена>", "text": "Хороший <тайтл>"}) for i in range(99, 104))
    pages = handlers._response_pages(heading, rows)
    assert len(pages) == 5
    for index, page in enumerate(pages, start=1):
        visible = unescape(re.sub(r"<[^>]*>", "", page))
        assert telegram_text_length(f"{heading} · {index}/{len(pages)}\n\n{visible}") <= 4096
    rendered = "\n\n".join(pages)
    assert re.findall(r"\(<code>(\d+)</code>\)", rendered) == [cid for cid, _ in rows]
    assert '<a href="tg://user?id=99">&lt;Лена&gt;</a> (<code>99</code>)' in rendered
    for cid, row in rows:
        entry = f"(<code>{cid}</code>)\n<blockquote>{escape(row['text'])}</blockquote>"
        assert any(entry in page for page in pages)


@pytest.mark.asyncio
async def test_plain_input_expires_and_can_be_reopened_within_feedback_window(feedback_flow):
    flow = feedback_flow
    message = _message(50)
    message.from_user = flow.actor
    await flow.click(flow.callback("r1"))
    await flow.click(flow.callback("c"))
    assert await flow.pending(message)

    flow.clock[0] += 901
    assert not await flow.pending(message)
    flow.message.answer.return_value = SimpleNamespace(message_id=48)
    await flow.click(flow.callback("c"))
    assert await flow.pending(message)
    assert flow.row()["ready"] == NOW + 900
    assert await handlers.cancel_feedback_input(message)
    assert not await flow.pending(message)
    assert flow.row()["emoji"] == 1
