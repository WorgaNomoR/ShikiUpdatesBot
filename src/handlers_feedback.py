# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Личные реакции, ответы на приглашение и просмотр откликов владельцем."""

import asyncio
import re
import time
from functools import wraps
from html import escape
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    Update,
)

import feedback_state as feedback
from config import OWNER_ID
from feedback_delivery import (
    CALLBACK_PREFIX,
    reaction_keyboard,
    responses_button,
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
_PAGE_SIZE = 5
_opening_prompts: dict[str, asyncio.Event] = {}
_reaction_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
_VIEW = re.compile(r"[0-9a-f]{32}:[0-9]{1,6}")
_REACTION = re.compile(r"[rx][012]")
_CANCEL = re.compile(r"([0-9a-f]{32}):([0-9]{1,16})")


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


async def _acknowledge_callback(callback: CallbackQuery) -> None:
    """По возможности снять индикатор нажатия кнопки."""
    try:
        await callback.answer()
    except TelegramAPIError:
        pass


@_safe_feedback
async def feedback_callback(callback: CallbackQuery, event_update: Update) -> None:
    """Применить явную установку/снятие, чтобы повтор одного запроса был безопасен."""
    actor = callback.from_user
    message = callback.message
    if not _personal(message, actor.id, callback.bot.id):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    action, _, token = (callback.data or "").removeprefix(CALLBACK_PREFIX).partition(":")
    if action == "v":
        await _show_responses(callback, token)
        return
    if action == "b":
        await _close_responses(callback)
        return
    cancellation = _CANCEL.fullmatch(token) if action == "k" else None
    if cancellation:
        await _cancel_registered_prompt(callback, cancellation[1], int(cancellation[2]))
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
                available = current.get("input_update") is None and current["prompt"] == message.message_id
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
                        feedback.mark_changed(event, now)
                        save_feedback_state(state)
                elif current is None or selected != index or current["membership"] != membership:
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
    await _acknowledge_callback(callback)
    if action == "c":
        if cid not in _opening_prompts:
            settled = asyncio.Event()
            _opening_prompts[cid] = settled
            try:
                discarded = await _open_prompt(message, key, cid, event_update.update_id, snapshot, generation)
            finally:
                del _opening_prompts[cid]
                settled.set()
            for prompt_id in discarded:
                await _remove_prompt(callback.bot, actor.id, prompt_id)
    elif action == "k":
        await _remove_prompt(callback.bot, actor.id, message.message_id)
    else:
        if discarded_prompt is not None:
            await _remove_prompt(callback.bot, actor.id, discarded_prompt)
        await _refresh_reaction_keyboard(message, key, cid, token, membership)


async def _refresh_reaction_keyboard(message: Message, key: str, cid: str, token: str, membership: str) -> None:
    """По очереди отрисовать актуальную реакцию одного сообщения."""
    lock = _reaction_locks.setdefault((message.chat.id, message.message_id), asyncio.Lock())
    async with lock:
        async with restorable_state_transaction():
            state = load_feedback_state()
            event = state["events"].get(key)
            if not event or not state["enabled"] or _membership(int(cid)) != membership:
                return
            row = event["responses"].get(cid)
            selected = (
                row["emoji"] if row and row["membership"] == membership and row["until"] > int(time.time()) else None
            )
        try:
            await message.edit_reply_markup(reply_markup=reaction_keyboard(token, selected))
        except TelegramAPIError:
            pass


async def _cancel_registered_prompt(callback: CallbackQuery, key: str, input_update: int) -> None:
    """Отменить именно тот ввод, которому принадлежит приглашение."""
    message = callback.message
    user_id = callback.from_user.id
    async with restorable_state_transaction():
        state = load_feedback_state()
        event = state["events"].get(key)
        row = event["responses"].get(str(user_id)) if event else None
        available = (
            row is not None and row.get("input_update") == input_update
            and row["membership"] == _membership(user_id)
            and row["until"] > int(time.time())
            and row["prompt"] in {None, message.message_id}
        )
        if available:
            feedback.release_input(event, row, int(time.time()))
            save_feedback_state(state)
    if not available:
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    await _acknowledge_callback(callback)
    await _remove_prompt(callback.bot, user_id, message.message_id)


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
    message: Message, key: str, cid: str, input_update: int, snapshot: dict, generation: int,
) -> set[int]:
    """Записать явное разрешение на ввод до отправки приглашения."""
    user_id = int(cid)
    discarded: set[int] = set()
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
            return discarded
        input_until = min(now + feedback.COMMENT_WAIT, current["until"] - feedback.DELIVERY_RESERVE)
        if current["prompt"] is not None:
            discarded.add(current["prompt"])
        previous_key = feedback.active_input(state, cid, now)
        if previous_key is not None:
            previous = state["events"][previous_key]
            previous_row = previous["responses"][cid]
            if previous_row.get("input_update", 0) >= input_update:
                return set()
            replaced = feedback.release_input(previous, previous_row, now)
            if replaced is not None:
                discarded.add(replaced)
        previous_ready = current["ready"]
        if now < current["ready"] < input_until and current["text"] is None:
            current["ready"] = input_until
            feedback.mark_changed(event, now)
        current.update(prompt=None, input_until=input_until, input_update=input_update)
        save_feedback_state(state)

    prompt_id = None
    try:
        prompt = await asyncio.wait_for(
            message.answer(
                _PROMPT,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="❌ Отмена", callback_data=f"{CALLBACK_PREFIX}k:{key}:{input_update}"),
                ]]),
            ),
            timeout=10,
        )
        prompt_id = prompt.message_id
        discarded.add(prompt_id)
    except (TimeoutError, TelegramAPIError) as error:
        if classify_send_error(error) not in {SendOutcome.CONFIRMED_REJECTION, SendOutcome.NOT_DISPATCHED}:
            return discarded

    async with restorable_state_transaction():
        now = int(time.time())
        if restorable_restore_generation() == generation:
            state = load_feedback_state()
            event = state["events"].get(key)
            row = event["responses"].get(cid) if event else None
            if row is not None and row.get("input_update") == input_update:
                if prompt_id is not None and state["enabled"] and now < input_until and _membership(user_id) == row["membership"]:
                    row["prompt"] = prompt_id
                    discarded.remove(prompt_id)
                else:
                    feedback.release_input(event, row, now, previous_ready=previous_ready)
                save_feedback_state(state)
    return discarded


async def pending_feedback_text(message: Message, event_update: Update) -> bool:
    """Пропустить обычный текст только в рамках открытого ввода."""
    actor = message.from_user
    if actor is None or actor.id == OWNER_ID or message.chat.id != actor.id:
        return False
    opening = _opening_prompts.get(str(actor.id))
    if opening is not None:
        await opening.wait()
    try:
        return feedback_accepts_text(actor.id, int(time.time()), event_update.update_id, message.message_id)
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
    if prompt is not None:
        await _remove_prompt(message.bot, actor.id, prompt)
    return True


@_safe_feedback
async def feedback_comment(message: Message, event_update: Update) -> None:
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
                if row["membership"] == membership and feedback.input_matches(
                    row, event_update.update_id, message.message_id,
                ):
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


def _response_pages(heading: str, rows: list[tuple[str, dict]]) -> list[str]:
    """Посчитать запас на заголовок, номер страницы и два перевода строки."""
    largest_page = len(rows)
    budget = TELEGRAM_TEXT_LIMIT - telegram_text_length(f"{heading} · {largest_page}/{largest_page}\n\n")
    pages: list[str] = []
    entries: list[str] = []
    size = 0
    for cid, row in rows:
        emoji = feedback.REACTIONS[row["emoji"]]
        name, text = row["name"], row["text"]
        entry = f"{emoji} {_subscriber_link(int(cid), name)}"
        visible = f"{emoji} {name} ({cid})"
        if text is not None:
            entry += f"\n<blockquote>{escape(text)}</blockquote>"
            visible += f"\n{text}"
        length = telegram_text_length(visible)
        if entries and (len(entries) == _PAGE_SIZE or size + 2 + length > budget):
            pages.append("\n\n".join(entries))
            entries = []
            size = 0
        size += length + (2 if entries else 0)
        entries.append(entry)
    if entries:
        pages.append("\n\n".join(entries))
    return pages


async def _show_responses(callback: CallbackQuery, token: str) -> None:
    if callback.from_user.id != OWNER_ID or not _VIEW.fullmatch(token):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    key, page_string = token.split(":")
    page = int(page_string)
    now = int(time.time())
    async with restorable_state_transaction():
        event = load_feedback_state()["events"].get(key)
    rows = feedback.ready_responses(event, now) if event else []
    if not rows:
        await callback.answer("Отклики недоступны.", show_alert=True)
        return

    heading = "Отклики на рассылку" if event["kind"] == "broadcast" else f"Отклики на «{event['title']}»"
    pages = _response_pages(heading, rows)
    total = len(pages)
    page = min(page, total - 1)
    page_label = f" · {page + 1}/{total}" if total > 1 else ""
    text = f"<b>{escape(heading)}{page_label}</b>\n\n{pages[page]}"
    navigation = [
        responses_button(key, adjacent, label)
        for adjacent, label in ((page - 1, "← Предыдущая"), (page + 1, "Следующая →"))
        if 0 <= adjacent < total
    ]
    buttons = [navigation] if navigation else []
    buttons.append([InlineKeyboardButton(text="← К сводке", callback_data=f"{CALLBACK_PREFIX}b:{key}")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    await _acknowledge_callback(callback)
    if event["message"] == callback.message.message_id:
        await callback.message.answer(
            text, parse_mode="HTML", reply_markup=markup,
            reply_parameters=ReplyParameters(message_id=callback.message.message_id, allow_sending_without_reply=True),
        )
    else:
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except TelegramAPIError:
            pass


async def _close_responses(callback: CallbackQuery) -> None:
    markup = callback.message.reply_markup
    if callback.from_user.id != OWNER_ID or not markup or not any(
        button.callback_data == callback.data for row in markup.inline_keyboard for button in row
    ):
        await callback.answer(_UNAVAILABLE, show_alert=True)
        return
    await _acknowledge_callback(callback)
    try:
        await callback.bot.delete_message(callback.message.chat.id, callback.message.message_id)
    except TelegramAPIError:
        try:
            await callback.message.edit_text("Список откликов закрыт.", reply_markup=None)
        except TelegramAPIError:
            pass
