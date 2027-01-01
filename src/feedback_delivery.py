# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Подготовка кнопок и независимая доставка личных сводок владельцу."""

import asyncio
import time

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramRetryAfter,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

import feedback_state as feedback
from config import (
    OWNER_ID,
    log,
)
from notification_outbox import (
    BACKOFF,
    MAX_ATTEMPTS,
    REQUEST_SECONDS,
)
from storage import (
    feedback_enabled,
    feedback_event_expiry,
    load_feedback_state,
    notification_memberships,
    restorable_restore_generation,
    restorable_state_transaction,
    save_feedback_state,
)
from telegram_delivery import (
    RetryPolicy,
    SendOutcome,
    send_with_retry,
)

CALLBACK_PREFIX = "feedback:"
_WORKER_INTERVAL = 5
_CLEANUP_INTERVAL = 60
_prepare_warning_at = 0.0


def reaction_keyboard(token: str, selected: int | None = None) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=f"{emoji} ✓" if index == selected else emoji,
            style="primary" if index == selected else None,
            callback_data=f"{CALLBACK_PREFIX}{'x' if index == selected else 'r'}{index}:{token}",
        )
        for index, emoji in enumerate(feedback.REACTIONS)
    ]
    rows = [buttons]
    if selected is not None:
        rows.append([InlineKeyboardButton(text="💬 Добавить комментарий", callback_data=f"{CALLBACK_PREFIX}c:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def prepare_keyboard(journal_id: str, event: dict, recipient: dict, user_id: int, now: int) -> InlineKeyboardMarkup | None:
    """Сохранить описание до запроса Telegram, без отдельной записи на получателя."""
    if event["event_type"] not in feedback.EVENT_LABELS or event["event_type"] == "broadcast":
        return None
    key = feedback.event_key(journal_id, event["history_id"])
    first_possible = next(
        (
            int(attempt["at"]) for attempt in recipient["attempts"]
            if attempt["outcome"] in {"uncertain", "confirmed_success"}
        ),
        now,
    )
    title = event["title"]["russian"] or event["title"]["name"]
    return _prepare_personal_keyboard(
        key, title, event["event_type"], event["score"], recipient["membership"],
        user_id, now, first_possible,
    )


async def prepare_broadcast_keyboard(broadcast_id: str, user_id: int) -> InlineKeyboardMarkup | None:
    """Одна рассылка владеет одной сводкой для всех личных получателей."""
    if user_id <= 0 or user_id == OWNER_ID:
        return None
    async with restorable_state_transaction():
        try:
            if not feedback_enabled():
                return None
            membership = notification_memberships().get(user_id)
        except (ValueError, OSError):
            _warn_keyboard_failure()
            return None
        if not membership:
            return None
        now = int(time.time())
        return _prepare_personal_keyboard(broadcast_id, "Рассылка", "broadcast", None, membership, user_id, now, now)


def _warn_keyboard_failure() -> None:
    global _prepare_warning_at
    clock = time.monotonic()
    if clock >= _prepare_warning_at:
        _prepare_warning_at = clock + _CLEANUP_INTERVAL
        log.warning("Не удалось подготовить кнопки отклика.")


def _prepare_personal_keyboard(
    key: str, title: str, kind: str, score: int | None, membership: str,
    user_id: int, now: int, first_possible: int,
) -> InlineKeyboardMarkup | None:
    until = min(first_possible, now) + feedback.WINDOW
    try:
        if until <= now or not feedback_enabled():
            return None
        if feedback_event_expiry(key) >= until:
            return reaction_keyboard(feedback.make_token(key, until, membership, user_id))
        state = load_feedback_state()
        feedback.prune(state, now)
        current = state["events"].get(key)
        # Округляем только срок общего описания. Срок в кнопке и отклике точный.
        retain_until = min(until + (-until % 60), 2**32 - 1)
        if current is None:
            current = {
                "title": title.strip()[:feedback.TITLE_LIMIT] or "Тайтл",
                "kind": kind,
                "score": score if score in range(1, 11) else None,
                "until": retain_until,
                "message": None,
                "due": None,
                "attempts": 0,
                "uncertain": False,
                "revision": 0,
                "responses": {},
            }
            state["events"][key] = current
            save_feedback_state(state, admission=True)
        else:
            current["until"] = retain_until
            save_feedback_state(state)
        return reaction_keyboard(feedback.make_token(key, until, membership, user_id))
    except feedback.FeedbackStateError:
        _warn_keyboard_failure()
        return None


def responses_button(key: str, page: int = 0, label: str = "👥 Кто откликнулся") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=f"{CALLBACK_PREFIX}v:{key}:{page}")


async def deliver_summary(bot, *, now: int | None = None, cleanup: bool = False) -> float:
    """Ограниченная попытка доставки, с публикацией lease перед Telegram."""
    now = int(time.time()) if now is None else now
    async with restorable_state_transaction():
        state = load_feedback_state()
        candidates = [
            (event["due"], key, event)
            for key, event in state["events"].items()
            if event["until"] > now and event["due"] is not None and event["due"] <= now
        ]
        if cleanup and feedback.prune(state, now):
            save_feedback_state(state)
        if not candidates:
            return _WORKER_INTERVAL
        _, key, event = min(candidates)
        future = min(
            (row["ready"] for row in event["responses"].values() if now < row["ready"] < row["until"]),
            default=None,
        )
        has_ready = any(row["ready"] <= now < row["until"] for row in event["responses"].values())
        version = event["revision"]
        exhausted = event["attempts"] >= MAX_ATTEMPTS
        if (event["message"] is None and not has_ready) or (
            exhausted and event.get("attempt_revision", version) == version
        ):
            event.update(due=future, attempts=0)
            save_feedback_state(state)
            return 1

        target = event["message"]
        prior_uncertainty = event["uncertain"]
        attempt = 1 if exhausted else event["attempts"] + 1
        event.update(
            attempts=attempt,
            attempt_revision=version,
            uncertain=target is None,
            due=min(now + BACKOFF[min(attempt, len(BACKOFF)) - 1], event["until"]),
        )
        save_feedback_state(state)
        generation = restorable_restore_generation()
        message, count, comments = feedback.summary(event, now)

    label = None
    if count > feedback.SUMMARY_PREVIEW_LIMIT:
        label = "👥 Кто откликнулся"
        if comments:
            label += f" · 💬 {comments}"
    elif comments:
        label = f"💬 Комментарии · {comments}"
    markup = InlineKeyboardMarkup(inline_keyboard=[[responses_button(key, label=label)]]) if label else None

    async def send():
        if target is None:
            request = bot.send_message(OWNER_ID, message, parse_mode="HTML", reply_markup=markup)
        else:
            request = bot.edit_message_text(message, chat_id=OWNER_ID, message_id=target, parse_mode="HTML", reply_markup=markup)
        return await asyncio.wait_for(request, timeout=REQUEST_SECONDS)

    async def guard():
        async with restorable_state_transaction():
            if restorable_restore_generation() != generation:
                raise feedback.FeedbackStateError("restored")

    result = await send_with_retry(
        send, policy=RetryPolicy.AT_LEAST_ONCE, before_attempt=guard, max_attempts=1,
    )
    already_applied = (
        target is not None
        and isinstance(result.error, TelegramBadRequest)
        and "message is not modified" in result.error.message.casefold()
    )
    pause = 1
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            return 1
        state = load_feedback_state()
        event = state["events"].get(key)
        if (
            event is None or event["message"] != target
            or event["attempts"] != attempt or event.get("attempt_revision") != version
        ):
            return 1

        event["uncertain"] = target is None and (prior_uncertainty or result.uncertain)
        if result.delivered or already_applied:
            if target is None:
                event.update(message=result.value.message_id, uncertain=False)
                if prior_uncertainty:
                    log.warning("Сводка доставлена после неподтверждённой отправки; возможен дубль.")
            if event["revision"] != version:
                future = min(future or event["until"], now + feedback.COALESCE, event["until"])
            event.update(due=future, attempts=0)
        elif isinstance(result.error, TelegramRetryAfter):
            pause = min(max(1, result.error.retry_after), BACKOFF[-1])
            if event["due"] is not None:
                event["due"] = min(max(event["due"], now + pause), event["until"])
        elif result.outcome is SendOutcome.CONFIRMED_REJECTION:
            if (
                target is not None
                and isinstance(result.error, TelegramBadRequest)
                and result.error.message.casefold().removeprefix("bad request: ") == "message to edit not found"
            ):
                event["message"] = None
                future = min(
                    (row["ready"] for row in event["responses"].values() if max(row["ready"], now) < row["until"]),
                    default=None,
                )
            elif event["revision"] != version:
                future = event["due"]
            event.update(due=future, attempts=0)
            log.warning("Telegram отклонил сводку откликов (%s).", type(result.error).__name__)
        save_feedback_state(state)
    return pause


async def run_feedback_delivery(bot) -> None:
    """Обслуживать сохранённые сроки независимо от задач Shikimori."""
    cleanup_at = 0.0
    warning_at = 0.0
    while True:
        clock = time.monotonic()
        cleanup = clock >= cleanup_at
        if cleanup:
            cleanup_at = clock + _CLEANUP_INTERVAL
        try:
            pause = await deliver_summary(bot, cleanup=cleanup)
        except feedback.FeedbackStateError as exc:
            if clock >= warning_at:
                log.warning("Очередь откликов временно недоступна (%s).", type(exc).__name__)
                warning_at = clock + _CLEANUP_INTERVAL
            pause = _WORKER_INTERVAL
        await asyncio.sleep(pause)
