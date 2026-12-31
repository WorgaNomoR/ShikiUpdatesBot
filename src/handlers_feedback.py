# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Личные реакции, ответы на приглашение и просмотр комментариев владельцем."""

import asyncio
import re
import time
from functools import wraps
from html import escape

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import feedback_state as feedback
from config import OWNER_ID
from feedback_delivery import (
    CALLBACK_PREFIX,
    comment_button,
    reaction_keyboard,
)
from report_model import (
    TELEGRAM_TEXT_LIMIT,
    telegram_text_length,
)
from storage import (
    feedback_accepts_text,
    load_blocked_users,
    load_feedback_state,
    notification_memberships,
    restorable_restore_generation,
    restorable_state_transaction,
    save_feedback_state,
)
from telegram_delivery import (
    SendOutcome,
    classify_send_error,
)
from utils import _subscriber_link

_PROMPT = "Напиши комментарий одним сообщением."
_DISABLED = "Владелец выключил приём откликов."
_UNAVAILABLE = "Этот отклик недоступен."
_EXPIRED = "Срок для отклика истёк."
_PAGE_SIZE = 3
_opening_prompts: set[str] = set()
_VIEW = re.compile(r"[0-9a-f]{32}:[0-9]{1,6}")
_REACTION = re.compile(r"[rx][012]")


def _personal(message, user_id: int, bot_id: int) -> bool:
    return (
        isinstance(message, Message)
        and message.chat.type == "private"
        and message.chat.id == user_id
        and message.from_user is not None
        and message.from_user.id == bot_id
    )


def _safe_feedback(handler):
    """Сообщить о локальной ошибке без содержимого отклика."""
    @wraps(handler)
    async def wrapped(update, *args, **kwargs):
        try:
            return await handler(update, *args, **kwargs)
        except (ValueError, OSError):
            if isinstance(update, CallbackQuery):
                await update.answer("Отклики временно недоступны.", show_alert=True)
            else:
                await update.answer("Отклики временно недоступны.")
    return wrapped


def _membership(user_id: int) -> str | None:
    if user_id == OWNER_ID or user_id in load_blocked_users():
        return None
    return notification_memberships().get(user_id)


@_safe_feedback
async def feedback_callback(callback: CallbackQuery) -> None:
    """Применить явную установку/снятие, чтобы повтор одного запроса был безопасен."""
    actor = callback.from_user
    message = callback.message
    if not _personal(message, actor.id, callback.bot.id):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    action, _, token = (callback.data or "").removeprefix(CALLBACK_PREFIX).partition(":")
    if action == "v":
        await _show_comments(callback, token)
        return
    if action not in {"c", "k"} and not _REACTION.fullmatch(action):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return

    cid = str(actor.id)
    notice = _UNAVAILABLE
    discarded_prompt = None
    async with restorable_state_transaction():
        now = int(time.time())
        membership = _membership(actor.id)
        claim = feedback.read_token(token, membership, actor.id, now) if membership else None
        state = load_feedback_state() if claim else None
        event = state["events"].get(claim[0]) if state else None
        if not event or event["until"] < claim[1]:
            available = False
        elif not state["enabled"] and action != "k":
            available = False
            notice = _DISABLED
        else:
            key, until = claim
            feedback.prune(state, now)
            current = event["responses"].get(cid)
            if current is not None:
                until = min(until, current["until"])
            input_cutoff = until - feedback.DELIVERY_RESERVE
            own_response = current is not None and current["membership"] == membership
            if action != "k" and now >= input_cutoff:
                available = False
                notice = _EXPIRED
            else:
                available = action not in {"c", "k"} or own_response
            if available and action == "k":
                available = current["prompt"] == message.message_id
                if available:
                    feedback.release_input(event, current, now)
                    save_feedback_state(state)
            elif available and action == "c":
                snapshot = current.copy()
                generation = restorable_restore_generation()
            elif available:
                selected = current["emoji"] if current else None
                index = int(action[1])
                if action[0] == "x":
                    if selected == index:
                        discarded_prompt = current["prompt"]
                        del event["responses"][cid]
                        selected = None
                        feedback.mark_changed(event, now)
                        save_feedback_state(state)
                elif current is None or selected != index or current["membership"] != membership:
                    selected = index
                    if current is None or current["membership"] != membership:
                        current = {
                            "emoji": index,
                            "name": actor.full_name.strip()[:feedback.NAME_LIMIT] or "Подписчик",
                            "text": None,
                            "ready": min(now + feedback.REACTION_WAIT, input_cutoff),
                            "until": until,
                            "prompt": None,
                            "membership": membership,
                        }
                        event["responses"][cid] = current
                    else:
                        current["emoji"] = index
                        current["ready"] = min(current["ready"], input_cutoff)
                    feedback.mark_changed(event, now, pending_until=current["ready"])
                    save_feedback_state(state, admission=True)

    if not available:
        await callback.answer(notice, show_alert=True)
        return
    await callback.answer()
    if action == "c":
        if cid not in _opening_prompts:
            _opening_prompts.add(cid)
            try:
                await _open_prompt(message, key, cid, token, snapshot, generation)
            finally:
                _opening_prompts.remove(cid)
    elif action == "k":
        await _remove_prompt(callback.bot, actor.id, message.message_id)
    else:
        if discarded_prompt is not None:
            await _remove_prompt(callback.bot, actor.id, discarded_prompt)
        try:
            await message.edit_reply_markup(reply_markup=reaction_keyboard(token, selected))
        except TelegramAPIError:
            pass


async def _remove_prompt(bot, user_id: int, prompt_id: int) -> None:
    """Убрать приглашение после завершения ввода."""
    try:
        await bot.delete_message(user_id, prompt_id)
    except TelegramAPIError:
        try:
            await bot.edit_message_reply_markup(chat_id=user_id, message_id=prompt_id, reply_markup=None)
        except TelegramAPIError:
            pass


async def _open_prompt(
    message: Message, key: str, cid: str, token: str, snapshot: dict, generation: int,
) -> None:
    """Открыть ограниченный по времени ввод сообщения для одного отклика."""
    user_id = int(cid)
    previous_ready = None
    async with restorable_state_transaction():
        now = int(time.time())
        state = load_feedback_state()
        event = state["events"].get(key)
        current = event["responses"].get(cid) if event else None
        if (
            current != snapshot
            or not state["enabled"]
            or current["until"] - feedback.DELIVERY_RESERVE <= now
            or (current.get("input_until") or 0) > now
            or restorable_restore_generation() != generation
            or _membership(user_id) != current["membership"]
        ):
            return
        input_until = min(now + feedback.COMMENT_WAIT, current["until"] - feedback.DELIVERY_RESERVE)
        if now < current["ready"] < input_until and current["text"] is None:
            previous_ready = current["ready"]
            current["ready"] = input_until
            feedback.mark_changed(event, now)
            save_feedback_state(state)

    try:
        prompt = await asyncio.wait_for(
            message.answer(
                _PROMPT,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="❌ Отмена", callback_data=f"{CALLBACK_PREFIX}k:{token}"),
                ]]),
            ),
            timeout=10,
        )
    except (TimeoutError, TelegramAPIError) as error:
        if previous_ready is None or classify_send_error(error) is not SendOutcome.CONFIRMED_REJECTION:
            return
        prompt = None

    discarded = prompt.message_id if prompt is not None else None
    async with restorable_state_transaction():
        now = int(time.time())
        if restorable_restore_generation() == generation:
            state = load_feedback_state()
            event = state["events"].get(key)
            row = event["responses"].get(cid) if event else None
            # Смена эмодзи сохраняет тот же отклик и его окно комментария.
            if row is not None and row == {**current, "emoji": row["emoji"]}:
                if prompt is None:
                    row["ready"] = previous_ready
                    feedback.mark_changed(event, now, pending_until=previous_ready)
                    save_feedback_state(state)
                elif state["enabled"] and now < input_until and _membership(user_id) == row["membership"]:
                    previous_key = feedback.active_input(state, cid, now)
                    discarded = row["prompt"]
                    if previous_key is not None:
                        previous = state["events"][previous_key]
                        discarded = feedback.release_input(previous, previous["responses"][cid], now)
                    row.update(prompt=prompt.message_id, input_until=input_until)
                    save_feedback_state(state)
    if discarded is not None:
        await _remove_prompt(message.bot, user_id, discarded)


async def pending_feedback_text(message: Message) -> bool:
    """Пропустить обычный текст только в рамках открытого ввода."""
    actor = message.from_user
    if actor is None or actor.id == OWNER_ID or message.chat.id != actor.id:
        return False
    try:
        return feedback_accepts_text(actor.id, int(time.time()))
    except feedback.FeedbackStateError:
        return False


async def cancel_feedback_input(message: Message) -> bool:
    """Поддержать /cancel и закрытие ввода при возврате в главное меню."""
    actor = message.from_user
    if (
        actor is None or actor.id == OWNER_ID
        or message.chat.type != "private" or message.chat.id != actor.id
    ):
        return False
    now = int(time.time())
    cid = str(actor.id)
    try:
        async with restorable_state_transaction():
            state = load_feedback_state()
            key = feedback.active_input(state, cid, now)
            if key is None:
                return False
            event = state["events"][key]
            prompt = feedback.release_input(event, event["responses"][cid], now)
            save_feedback_state(state)
    except feedback.FeedbackStateError:
        return False
    await _remove_prompt(message.bot, actor.id, prompt)
    return True


@_safe_feedback
async def feedback_comment(message: Message) -> None:
    """Сохранить следующее личное текстовое сообщение в открытый отклик."""
    actor = message.from_user
    if actor is None or message.chat.type != "private" or message.chat.id != actor.id:
        return
    text = (message.text or "").strip()
    notice = _UNAVAILABLE
    prompt = None
    cid = str(actor.id)
    async with restorable_state_transaction():
        now = int(time.time())
        membership = _membership(actor.id)
        if membership:
            state = load_feedback_state()
            key = feedback.active_input(state, cid, now)
            if not state["enabled"]:
                notice = _DISABLED
            elif key is not None:
                event = state["events"][key]
                row = event["responses"][cid]
                if row["membership"] == membership and row["prompt"] < message.message_id:
                    if not 0 < len(text) <= feedback.COMMENT_LIMIT:
                        notice = f"Напиши от 1 до {feedback.COMMENT_LIMIT} символов."
                    else:
                        row.update(text=text, ready=min(row["ready"], now))
                        prompt = feedback.release_input(event, row, now)
                        feedback.mark_changed(event, now)
                        save_feedback_state(state, admission=True)
                        notice = "Комментарий сохранён."
    if prompt is not None:
        await _remove_prompt(message.bot, actor.id, prompt)
    await message.answer(notice)


def _comment_pages(heading: str, rows: list[tuple[int, str, str]]) -> list[str]:
    """Уложить до трёх целых комментариев в фактический лимит Telegram."""
    budget = TELEGRAM_TEXT_LIMIT - telegram_text_length(heading) - 2 * len(str(len(rows))) - 3
    pages: list[str] = []
    entries: list[str] = []
    size = 0
    for user_id, name, text in rows:
        entry = f"{_subscriber_link(user_id, name)}\n<blockquote>{escape(text)}</blockquote>"
        length = telegram_text_length(f"{name} ({user_id})\n{text}")
        if entries and (len(entries) == _PAGE_SIZE or size + 2 + length > budget):
            pages.append("\n\n".join(entries))
            entries = []
            size = 0
        size += length + (2 if entries else 0)
        entries.append(entry)
    if entries:
        pages.append("\n\n".join(entries))
    return pages


async def _show_comments(callback: CallbackQuery, token: str) -> None:
    if callback.from_user.id != OWNER_ID or not _VIEW.fullmatch(token):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    key, page_string = token.split(":")
    page = int(page_string)
    now = int(time.time())
    async with restorable_state_transaction():
        event = load_feedback_state()["events"].get(key)
        if event is None or event["until"] <= now:
            awaitable = None
        else:
            rows = [
                (int(cid), row["name"], row["text"])
                for cid, row in event["responses"].items()
                if row["text"] is not None and now < row["until"]
            ]
            heading = (
                "Комментарии к рассылке\n"
                if event["kind"] == "broadcast"
                else f"Комментарии к «{event['title']}»\n"
            )
            pages = _comment_pages(heading, rows)
            total = len(pages)
            if page >= total:
                awaitable = None
            else:
                page_label = f"{page + 1}/{total}\n" if total > 1 else ""
                text = f"<b>{escape(heading.rstrip())}</b>\n{page_label}\n{pages[page]}"
                buttons = [
                    comment_button(key, adjacent, label)
                    for adjacent, label in ((page - 1, "← Назад"), (page + 1, "Дальше →"))
                    if 0 <= adjacent < total
                ]
                markup = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
                awaitable = (text, markup, event["message"] == callback.message.message_id)
    if awaitable is None:
        await callback.answer("Комментарии недоступны.", show_alert=True)
        return
    text, markup, from_summary = awaitable
    await callback.answer()
    if from_summary:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except TelegramAPIError:
            pass
