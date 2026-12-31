# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""
Хендлеры и фоновый цикл ShikiUpdatesBot.

Верхний слой: команды и FSM (/start, /stop, /subs, /users, /block, /unblock,
/blocklist, /useralerts, /broadcast, /backup, /facts, /pick, /status, /stats, /lists, /favs,
/fact, /info, /version), inline-меню, рассылка, цикл уведомлений (check_and_notify*,
polling_loop) и ротация квартала. Зависит от всех нижних модулей;
main.py лишь регистрирует эти функции в Dispatcher.
"""

import asyncio
import inspect
import io
import math
import re
import time
import weakref
from copy import deepcopy
from datetime import timezone
from urllib.parse import (
    quote,
    urlsplit,
)
from uuid import uuid4

import aiohttp
from aiogram import Bot
from aiogram.enums import (
    ChatType,
    ParseMode,
)
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import (
    State,
    StatesGroup,
)
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultsButton,
    InputMediaPhoto,
    LinkPreviewOptions,
    Message,
    ReplyParameters,
)

import bot_achievement_catalog as bot_catalog
import main_menu
from access_control import (
    INLINE_ACCESS_ALLOWED,
    INLINE_ACCESS_BLOCKED,
    inline_access_status,
)
from achievement_delivery import (
    achievement_diagnostic,
    dispatch_achievements,
    ensure_achievement_profile,
    register_achievement_startup,
    synchronize_achievements,
)
from achievement_state import AchievementStateError
from achievement_view import (
    achievement_summary,
    build_achievement_report,
)
from backup import (
    BACKUP_TAG,
    IMPORT_DOCUMENT_MAX_BYTES,
    BackupLimitError,
    _backup_after_subscription,
    _weekly_backup_if_due,
    automatic_backup_delivery,
    prepare_backup_schedule,
    restore_backup_zip,
    send_backup,
)
from bot_achievement_delivery import (
    bot_achievement_diagnostic,
    dispatch_bot_achievements,
)
from bot_achievement_view import bot_achievement_snapshot
from catchup_digest import (
    render_digest,
    render_ordinary_entries,
)
from config import (
    CHECK_INTERVAL,
    DISPLAY_NAME,
    ERROR_NOTIFY_INTERVAL,
    FULL_SYNC_INTERVAL,
    OWNER_ID,
    SHIKI_BASE_URL,
    SHIKI_USER,
    log,
)
from event_journal_schema import (
    JOURNAL_WARN_BYTES,
    PROJECTION_KEY,
    EventJournalStateError,
    journal_json,
    validate_recovery_set,
)
from event_time_stats import (
    EVENT_TIME_KEY,
    acknowledge_revisions,
    compact_source_history,
    ensure_event_time,
    index_event_periods,
    next_period,
    project_event,
    report_revisions,
    rotate_event_time,
)
from fact_bank import (
    FACT_BANK_MAX_BYTES,
    FACT_FILE_INVALID,
    FACT_FILE_MISSING,
    FactBankSnapshot,
    FactBankValidationError,
    StaleFactBankError,
    canonical_active_fact_bank,
    clear_fact_bank,
    fact_bank_candidate_revision,
    fact_bank_delta,
    parse_fact_bank_bytes,
    publish_fact_bank,
    reload_fact_bank,
    serialize_fact_bank,
)
from favourites import (
    _collect_favourites,
    build_favourites_messages,
)
from feedback_delivery import prepare_broadcast_keyboard
from feedback_state import FILE_NAME as FEEDBACK_FILE_NAME
from feedback_state import FeedbackStateError
from handlers_feedback import cancel_feedback_input
from healthcheck import (
    heartbeat,
    polling_started,
    polling_stopped,
)
from history_catchup import (
    advance_acquisition,
    new_acquisition,
    resume_acquisition,
)
from inline_cards import (
    CARD_KIND_LABELS,
    PHOTO_CAPTION_LIMIT,
    build_fact_keyboard,
    build_fact_result,
    build_fact_text,
    build_inline_result,
    finalize_inline_results,
    parsed_caption_length,
)
from inline_facts import (
    FACT_QUERY_MATCH,
    FACT_QUERY_REJECT,
    build_fact_share_query,
    classify_fact_query,
    fact_from_share_query,
    select_fact,
    select_next_fact,
)
from inline_search import (
    SHIKIMORI_PAGE_SIZE,
    InlineActor,
    InlineSearchLimitExceeded,
    InlineSearchService,
    parse_inline_query,
)
from lists import (
    LIST_MEDIA_BY_KEY,
    LIST_MEDIA_DEFINITIONS,
    LIST_VIEW_BY_KEY,
    LIST_VIEW_DEFINITIONS,
    MEDIA_COMBINED,
    VIEW_ALL,
    build_list_report,
)
from messages import (
    BROADCAST_HEADER,
    build_favourite_message,
    build_history_digest_heading,
    build_message,
    build_startup_snapshot,
    build_status_report,
    history_entry_from_event,
    normalize_history_event,
)
from notification_delivery import dispatch_notifications
from notification_outbox import (
    enqueue,
    event_plan,
    migrate_outbox,
    notification_entries,
    notification_event,
    prepare_digest,
    progress_reserve,
)
from report_delivery import (
    deliver_frozen_report,
    deliver_rendered_report,
    deliver_report,
    freeze_report,
)
from report_model import (
    Report,
    plain_report,
)
from runtime import RESOURCE_ROOT
from runtime_status import (
    RuntimeSnapshot,
    get_runtime_snapshot,
    mark_full_sync_success,
    set_polling_active,
)
from shiki_api import (
    _FAV_CATEGORIES,
    _INDUSTRY_CATEGORIES,
    ANIME_ALLOWED_KINDS,
    HISTORY_PAGE_LIMIT,
    ProfilePrivacyError,
    cached_achievement_metadata,
    fetch_current_rates,
    fetch_favourites,
    fetch_history,
)
from source_history import (
    event_at_seq,
    event_count,
    known_history_ids,
    prefix_seq,
    rebase_source_candidate,
    same_history_authority,
    semantic_hash,
)
from stats import (
    PICK_CATEGORY_ANIME,
    PICK_CATEGORY_MANGA,
    PICK_CATEGORY_RANOBE,
    PickCandidate,
    _load_prev_quarter_summary,
    _save_quarter_snapshot,
    _update_by_quarter,
    build_current_stats_messages,
    build_pick_catalog,
    build_quarterly_report_messages,
    build_stats_all_messages,
    refresh_event_time_by_quarter,
    select_contrast_pick_candidate,
    select_pick_candidate,
    sync_stats_all,
)
from storage import (
    STATS_ALL_INVALID,
    STATS_ALL_MISSING,
    STATS_ALL_VALID,
    BlockedUsersMutationError,
    BlockedUsersStateError,
    QuarterDeliveryStateError,
    UserAlertsStateError,
    _empty_stats_current,
    add_blocked_user,
    compact_event_journal,
    downgrade_quarter_delivery,
    feedback_enabled,
    list_blocked_users,
    load_achievement_state,
    load_blocked_users,
    load_bot_achievement_state,
    load_event_journal,
    load_feedback_state,
    load_legacy_seen_ids,
    load_seen_favourites,
    load_seen_ids,
    load_stats_all,
    load_stats_all_snapshot,
    load_stats_current,
    load_subscriber_state,
    load_subscribers,
    load_subscription_backup_state,
    load_update_state,
    migrate_quarter_delivery,
    mutate_subscription,
    new_quarter_delivery_plan,
    notification_memberships,
    remove_blocked_user,
    restorable_restore_generation,
    restorable_state_transaction,
    save_event_journal,
    save_feedback_state,
    save_seen_favourites,
    save_seen_ids,
    save_stats_all,
    save_stats_current,
    save_subscriber_state,
    save_subscribers,
    set_user_alerts_enabled,
    stats_current_json,
    subscriber_state_json,
    validate_pending_quarter_delivery,
    validate_telegram_user_id,
)
from taste_card_delivery import (
    deliver_current_quarter_cards,
    deliver_taste_card,
    deliver_taste_cards,
    freeze_quarter_card_units,
)
from telegram_delivery import (
    RetryPolicy,
    send_with_retry,
)
from telegram_delivery import is_blocked_error as _is_blocked_error
from updates import (
    build_version_keyboard,
    build_version_text,
    refresh_update_state,
)
from user_directory_delivery import deliver_user_directory
from utils import (
    _parse_iso_utc,
    _rel_url,
    _subscriber_link,
    _utcnow,
    current_quarter,
    h,
    previous_quarter,
    quarter_label,
    russian_count_word,
)

# Фиксированная пауза между фазами стартовых фетчей (анти-429, boot-throttle).
# Без джиттера — предсказуемый ритм (firewall-философия).
BOOT_PHASE_DELAY = 2.0  # секунд
_HISTORY_CATCHUP_MAX_PAGES = 5
_STATUS_CACHE_TTL = 60.0
_TELEGRAM_MESSAGE_LIMIT = 4096
_BLOCKLIST_HINT = (
    "Подсказка: <code>/block 123456789</code> — заблокировать; "
    "<code>/unblock 123456789</code> — разблокировать."
)
_PICK_CALLBACK_PREFIX = "pick:"
_PICK_CATEGORIES: frozenset[str] = frozenset({
    PICK_CATEGORY_ANIME,
    PICK_CATEGORY_MANGA,
    PICK_CATEGORY_RANOBE,
})
_PICK_CATEGORY_ICONS = {
    PICK_CATEGORY_ANIME: "🎬",
    PICK_CATEGORY_MANGA: "📚",
    PICK_CATEGORY_RANOBE: "📖",
}
_PICK_MENU_TEXT = "text"
_PICK_MENU_PHOTO = "photo"
_LISTS_CALLBACK_PREFIX = "lists:"
_LISTS_PROGRESS_TEXT = "⏳ Формирую и отправляю список…"
_LISTS_PROGRESS_FINISHED_TEXT = "ℹ️ Обработка списка завершена."
_FACT_NEXT_CALLBACK_PREFIX = "fact:next:"
FACTS_APPLY_CALLBACK_PREFIX = "facts:apply:"
FACTS_ASK_CLEAR_CALLBACK_PREFIX = "facts:ask-clear:"
FACTS_CONFIRM_CLEAR_CALLBACK_PREFIX = "facts:confirm-clear:"
FACT_BANK_EXAMPLE_PATH = RESOURCE_ROOT / "examples" / "facts.json"
INFO_PREVIEW_PATH = RESOURCE_ROOT / "assets" / "info-preview.png"
MAIN_MENU_ASSET_DIR = RESOURCE_ROOT / "assets" / "main-menu"
_info_preview_file_id: str | None = None
_main_menu_file_ids: dict[str, str] = {}
_main_menu_artwork_bytes: dict[str, bytes] = {}
_status_cache: tuple[list[dict], list[dict]] | None = None
_status_cache_at = 0.0
_status_cache_lock: asyncio.Lock | None = None
_inline_search_service = InlineSearchService()


def _profile_privacy_owner_text() -> str:
    """Полная инструкция владельцу по открытию публичного списка."""
    settings_url = f"{SHIKI_BASE_URL.rstrip('/')}/{SHIKI_USER}/edit/profile"
    return (
        "⚠️ Профиль Shikimori закрыт.\n\n"
        "ShikiUpdatesBot использует только публичные данные и не может прочитать "
        "закрытые историю, выгрузки списков и текущие статусы.\n\n"
        "Открой настройки профиля и установи:\n"
        "«Могут видеть мой список» → «Все посетители сайта»\n\n"
        f"{settings_url}"
    )


def _profile_privacy_public_text() -> str:
    """Краткое объяснение без настроек и owner-only ссылки."""
    return (
        "⚠️ Профиль Shikimori закрыт. "
        "Владельцу бота нужно открыть доступ к списку в настройках профиля."
    )


def _get_status_cache_lock() -> asyncio.Lock:
    """Лениво создаёт лок, схлопывающий конкурентные обновления /status."""
    global _status_cache_lock
    if _status_cache_lock is None:
        _status_cache_lock = asyncio.Lock()
    return _status_cache_lock


def _cached_status_rates(now: float) -> tuple[list[dict], list[dict]] | None:
    """Возвращает свежий внутрипроцессный кеш /status или None."""
    if _status_cache is None or now - _status_cache_at >= _STATUS_CACHE_TTL:
        return None
    return _status_cache


async def _get_status_rates() -> tuple[list[dict], list[dict]] | None:
    """Получает свежие rates, переиспользуя общий успешный результат 60 секунд."""
    global _status_cache, _status_cache_at

    cached = _cached_status_rates(time.monotonic())
    if cached is not None:
        return cached

    async with _get_status_cache_lock():
        cached = _cached_status_rates(time.monotonic())
        if cached is not None:
            return cached

        anime_list, manga_list = await asyncio.gather(
            fetch_current_rates("anime", ["watching", "rewatching"]),
            fetch_current_rates("manga", ["watching", "rewatching"]),
        )
        if anime_list is None or manga_list is None:
            return None

        _status_cache = (anime_list, manga_list)
        _status_cache_at = time.monotonic()
        return _status_cache


class BroadcastStates(StatesGroup):
    waiting_content = State()   # ждём сообщение от владельца
    waiting_confirm = State()   # ждём нажатия кнопки подтверждения


class PickStates(StatesGroup):
    active = State()  # одно текущее owner-menu и его неповторяющийся цикл


class ListsStates(StatesGroup):
    active = State()  # одно публичное меню, привязанное к инициатору и сообщению


class MainMenuStates(StatesGroup):
    active = State()  # одно главное меню, привязанное к инициатору и сообщению


def _confirm_kb() -> InlineKeyboardMarkup:
    """Инлайн-клавиатура с кнопками подтверждения/отмены рассылки."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📢 Отправить", callback_data="broadcast_send"),
        InlineKeyboardButton(text="❌ Отмена",    callback_data="broadcast_cancel"),
    ]])


async def _safe_delete(bot: Bot, chat_id: int, message_id: int) -> None:
    """Удалить сообщение по возможности, не распространяя ошибку.

    Глушит штатные «message to delete not found» / уже удалённое / истёкшее
    окно: чистка чата не должна ронять основной флоу. Переиспользуемый примитив
    для любых FSM-флоу, где надо подчистить служебные сообщения.
    """
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception as e:
        log.debug("  _safe_delete: пропускаю %s (chat=%s msg=%s)", e, chat_id, message_id)


async def _send_broadcast_message(
    bot: Bot, chat_id: int, data: dict, *, reply_markup: InlineKeyboardMarkup | None = None,
) -> list[Message]:
    """Отправляет одно сообщение рассылки. Возвращает список фактически
    отправленных Message (стикер = 2 сообщения: шапка + стикер) — нужно,
    чтобы превью можно было целиком удалить по id."""
    msg_type  = data["msg_type"]
    user_text = data.get("user_text", "")
    file_id   = data.get("file_id")
    sent: list[Message] = []
    controls = {"reply_markup": reply_markup} if reply_markup is not None else {}

    if msg_type == "text":
        body = f"\n<blockquote>{h(user_text)}</blockquote>" if user_text else ""
        sent.append(await bot.send_message(
            chat_id=chat_id, text=f"{BROADCAST_HEADER}{body}", parse_mode=ParseMode.HTML, **controls,
        ))

    elif msg_type == "sticker":
        sent.append(await bot.send_message(chat_id=chat_id, text=BROADCAST_HEADER, parse_mode=ParseMode.HTML))
        sent.append(await bot.send_sticker(chat_id=chat_id, sticker=file_id, **controls))

    else:
        caption = f"{BROADCAST_HEADER}\n\n{h(user_text)}" if user_text else BROADCAST_HEADER
        common = dict(chat_id=chat_id, caption=caption, parse_mode=ParseMode.HTML, **controls)
        if msg_type == "photo":
            sent.append(await bot.send_photo(photo=file_id, show_caption_above_media=True, **common))
        elif msg_type == "video":
            sent.append(await bot.send_video(video=file_id, show_caption_above_media=True, **common))
        elif msg_type == "animation":
            sent.append(await bot.send_animation(animation=file_id, show_caption_above_media=True, **common))
        elif msg_type == "document":
            sent.append(await bot.send_document(document=file_id, **common))
        elif msg_type == "voice":
            sent.append(await bot.send_voice(voice=file_id, **common))

    return sent


# ═══════════════════════════════════════════════════════════════════
#  РОТАЦИЯ КВАРТАЛА
# ═══════════════════════════════════════════════════════════════════

_PENDING_QUARTER_DELIVERY = "pending_quarter_delivery"
_QUARTER_ROTATION_ATTEMPTS = 3


_QUARTER_STATE_NOTICE = (
    "⚠️ Не удалось продолжить квартальный отчёт. Сохранённое состояние оставлено "
    "для повторной попытки. Если ошибка повторяется, проверь журнал бота или "
    "восстанови резервную копию через /backup."
)
_last_quarter_notice_at: float | None = None


class _QuarterPlanChanged(RuntimeError):
    """Текущая попытка больше не владеет опубликованным планом."""


def _valid_pending_quarter_delivery(cur: dict) -> dict | None:
    """Проверить pending общим контрактом runtime/import без молчаливого сброса."""
    return validate_pending_quarter_delivery(cur)


async def _quarter_state_diagnostic(bot: Bot, error: QuarterDeliveryStateError) -> None:
    """Стабильное уведомление с debounce; содержимое отчёта не попадает в лог."""
    global _last_quarter_notice_at
    log.error("rotate_quarter: состояние доставки недоступно: %s", error)
    now = time.monotonic()
    if _last_quarter_notice_at is not None and now - _last_quarter_notice_at < ERROR_NOTIFY_INTERVAL:
        return
    _last_quarter_notice_at = now
    try:
        await bot.send_message(chat_id=OWNER_ID, text=_QUARTER_STATE_NOTICE)
    except Exception:
        log.warning("rotate_quarter: уведомление об ошибке состояния не доставлено.")


async def _deliver_pending_quarter(bot: Bot, cur: dict) -> dict:
    """Сериализовать попытки отчёта и backup, сохраняя lock состояния свободным."""
    try:
        async with automatic_backup_delivery():
            return await _resume_pending_quarter(bot)
    except QuarterDeliveryStateError as error:
        await _quarter_state_diagnostic(bot, error)
        try:
            return load_stats_current(strict=True)
        except QuarterDeliveryStateError:
            return cur
    except _QuarterPlanChanged:
        log.warning("rotate_quarter: план изменился; текущая попытка остановлена.")
        try:
            return load_stats_current(strict=True)
        except QuarterDeliveryStateError as error:
            await _quarter_state_diagnostic(bot, error)
            return cur


async def _resume_pending_quarter(bot: Bot) -> dict:
    """Дослать frozen plan через общий delivery loop и отдельно подтвердить backup."""
    async with restorable_state_transaction():
        cur = load_stats_current(strict=True)
        pending = _valid_pending_quarter_delivery(cur)
        if pending is None:
            return cur
        generation = restorable_restore_generation()
        migrated = migrate_quarter_delivery(pending)
        units_key = (
            "report_units" if migrated.get("version") in {2, 3, 4} else "report_messages"
        )
        total_units = len(migrated[units_key])
        complete = migrated["next_unit"] == total_units
        if migrated != pending or (complete and cur.get("last_report_sent") != migrated["new_period"]):
            cur[_PENDING_QUARTER_DELIVERY] = migrated
            if complete:
                cur["last_report_sent"] = migrated["new_period"]
                acknowledge_revisions(cur)
            save_stats_current(cur, strict=True)
        pending = migrated
    inherited_uncertain = pending.get("delivery_uncertain", False)

    def read_expected(index: int) -> dict:
        # Caller держит lock; перечитываем и сохраняем чужие независимые поля.
        current = load_stats_current(strict=True)
        actual = _valid_pending_quarter_delivery(current)
        expected = dict(pending, next_unit=index)
        if restorable_restore_generation() != generation or actual != expected:
            raise _QuarterPlanChanged
        return current

    async def before_send(index: int) -> None:
        nonlocal pending
        async with restorable_state_transaction():
            current = read_expected(index)
            if not pending.get("delivery_uncertain"):
                started = dict(pending, next_unit=index, delivery_uncertain=True)
                current[_PENDING_QUARTER_DELIVERY] = started
                save_stats_current(current, strict=True)
                pending = started

    async def acknowledge(index: int) -> None:
        nonlocal pending, inherited_uncertain
        async with restorable_state_transaction():
            current = read_expected(index)
            confirmed = dict(pending, next_unit=index + 1)
            confirmed.pop("delivery_uncertain", None)
            current[_PENDING_QUARTER_DELIVERY] = confirmed
            if index + 1 == total_units:
                current["last_report_sent"] = pending["new_period"]
                acknowledge_revisions(current)
            save_stats_current(current, strict=True)
            pending = confirmed
            if inherited_uncertain:
                log.warning("rotate_quarter: доставка подтверждена; возможен дубль прежней попытки.")
            inherited_uncertain = False

    delivery = (
        deliver_frozen_report
        if pending.get("version") in {2, 3, 4}
        else deliver_rendered_report
    )
    result = await delivery(
        bot,
        OWNER_ID,
        pending[units_key],
        start_unit=pending["next_unit"],
        before_send=before_send,
        acknowledge=acknowledge,
        sleep=asyncio.sleep,
    )
    if any(sent.duplicate_possible for sent in result.send_results):
        log.warning("rotate_quarter: повторы могли доставить один frozen-фрагмент несколько раз.")
    if not result.delivered:
        uncertain = inherited_uncertain or any(
            sent.uncertain or sent.delivered for sent in result.send_results[-1:]
        )
        # Убираем только собственный marker доказанно неуспешной попытки.
        # Унаследованный после restart/crash marker не опровергается новым отказом.
        if not uncertain and pending.get("delivery_uncertain"):
            async with restorable_state_transaction():
                current = read_expected(result.next_unit)
                rejected = dict(pending, next_unit=result.next_unit)
                rejected.pop("delivery_uncertain", None)
                current[_PENDING_QUARTER_DELIVERY] = rejected
                save_stats_current(current, strict=True)
                pending = rejected
        safe_rich_fallback = not uncertain and result.safe_to_fallback
        if pending.get("version") in {2, 3, 4} and safe_rich_fallback:
            log.warning(
                "rotate_quarter: rich transport заменён frozen HTML (%s)",
                type(result.error).__name__,
            )
            async with restorable_state_transaction():
                current = read_expected(result.next_unit)
                current[_PENDING_QUARTER_DELIVERY] = downgrade_quarter_delivery(
                    pending,
                    result.next_unit,
                )
                if EVENT_TIME_KEY in current and current[EVENT_TIME_KEY]["report_ack"] is not None:
                    current[EVENT_TIME_KEY]["report_ack"]["plan_id"] = current[_PENDING_QUARTER_DELIVERY]["plan_id"]
                save_stats_current(current, strict=True)
            return await _resume_pending_quarter(bot)
        # Исключения Telegram могут содержать весь запрос: логируем только тип.
        log.warning(
            "rotate_quarter: попытка остановлена, Telegram success=%d, next_unit=%d/%d, error=%s",
            result.delivered_units, result.next_unit, result.total_units,
            type(result.error).__name__,
        )
        if isinstance(result.error, QuarterDeliveryStateError):
            raise result.error
        return load_stats_current(strict=True)

    prepared_at = time.time()
    async with restorable_state_transaction():
        cur = read_expected(total_units)
        subscriber_state = load_subscriber_state(strict_subscribers=True)
        if prepare_backup_schedule(subscriber_state, prepared_at):
            save_subscriber_state(subscriber_state)
        expected_subscriber_state = subscriber_state_json(subscriber_state)

    backup_sent = await send_backup(
        bot,
        f"🗓️ Ротация квартала: {h(quarter_label(pending['old_period']))} → "
        f"{h(quarter_label(pending['new_period']))}.\n"
        f"Снапшот состояния.\n\n{BACKUP_TAG}",
    )
    if not backup_sent:
        return load_stats_current(strict=True)

    completed_at = time.time()
    async with restorable_state_transaction():
        cur = read_expected(total_units)
        subscriber_state = load_subscriber_state(strict_subscribers=True)
        if subscriber_state_json(subscriber_state) != expected_subscriber_state:
            raise _QuarterPlanChanged
        subscriber_state.backup_schedule["last_backup_at"] = completed_at
        save_subscriber_state(subscriber_state)
        cur[_PENDING_QUARTER_DELIVERY] = None
        if EVENT_TIME_KEY in cur:
            cur[EVENT_TIME_KEY]["report_ack"] = None
        save_stats_current(cur, strict=True)
    return cur


async def rotate_quarter_if_needed(bot: Bot, cur: dict, stats_all: dict, resync: bool = True) -> dict:
    """Не сбрасывать недоступное состояние и сообщить владельцу о проблеме."""
    try:
        await _drain_history_journal(bot)
        return await _rotate_quarter_if_needed(bot, cur, stats_all, resync)
    except _HistoryAttemptChanged:
        return await _load_stats_current_transactional()
    except EventJournalStateError:
        await _journal_diagnostic(bot)
        return cur
    except QuarterDeliveryStateError as error:
        await _quarter_state_diagnostic(bot, error)
        return cur


async def _load_stats_current_transactional() -> dict:
    """Строго прочитать квартал; создать только отсутствующий файл под lock."""
    async with restorable_state_transaction():
        return load_stats_current(strict=True, initialize_missing=True)


async def _rotate_quarter_if_needed(bot: Bot, cur: dict, stats_all: dict, resync: bool = True) -> dict:
    """
    Сначала завершаем существующий pending, даже если наступил новый квартал.
    При новой ротации синхронизируем метаданные (кроме startup), строим модель
    и рендерим вне lock. После повторной проверки состояния сохраняем снапшот,
    by_quarter и новый квартал с frozen plan до первого Telegram await.
    Возвращаем опубликованный stats_current; report и backup подтверждаем отдельно.
    """
    now_period = current_quarter()
    async with restorable_state_transaction():
        cur = load_stats_current(strict=True)
        rotation_needed = cur.get("period") < now_period
        if PROJECTION_KEY in cur:
            journal, cur = _history_state()
            if journal.get("catchup") is not None and cur.get(_PENDING_QUARTER_DELIVERY) is None:
                return cur

    if cur.get(_PENDING_QUARTER_DELIVERY) is not None or not rotation_needed:
        return await _deliver_pending_quarter(bot, cur)

    # Свежие метаданные перед отчётом. На старте (resync=False) пропускаем:
    # polling_loop уже синкнул stats_all на общей сессии, а второй синк своей
    # сессией сразу после первого ловил 429 (boot-burst в день ротации).
    if resync:
        try:
            stats_all, synced_ok = await sync_stats_all()
            if synced_ok:
                mark_full_sync_success()
        except ProfilePrivacyError:
            raise
        except Exception as e:
            log.error("rotate_quarter: sync_stats_all упал: %s", e)

    for attempt in range(1, _QUARTER_ROTATION_ATTEMPTS + 1):
        async with restorable_state_transaction():
            cur = load_stats_current(strict=True)
            if PROJECTION_KEY in cur:
                journal, cur = _history_state()
                if journal.get("catchup") is not None or journal["processed_seq"] < event_count(journal):
                    return cur
            expected_generation = restorable_restore_generation()
            if cur.get(_PENDING_QUARTER_DELIVERY) is not None or cur.get("period") >= now_period:
                return cur

            old_period = cur.get("period", "???")
            if EVENT_TIME_KEY not in cur and cur.get("last_report_sent") == now_period:
                # Отчёт уже отправлен (перезапуск в день ротации) — просто сбрасываем
                log.info("rotate_quarter: отчёт за переход в %s уже был отправлен.", now_period)
                fresh = _empty_stats_current(now_period)
                if PROJECTION_KEY in cur:
                    fresh[PROJECTION_KEY] = deepcopy(cur[PROJECTION_KEY])
                fresh["last_report_sent"] = now_period
                save_stats_current(fresh, strict=True)
                return fresh

            log.info("rotate_quarter: квартал сменился %s → %s.", old_period, now_period)

            # Строим только логическую модель. Telegram HTML renderer запускается
            # уже после освобождения restorable-state lock.
            prev_period = previous_quarter(old_period)
            prev_quarter = _load_prev_quarter_summary(prev_period) if prev_period else None
            report_ready = True
            try:
                report = build_quarterly_report_messages(cur, stats_all, prev_quarter)
            except Exception as e:
                report_ready = False
                log.error("rotate_quarter: build_quarterly_report_messages упал: %s", e)
                report = plain_report(
                    f"⚠️ Отчёт за {quarter_label(old_period)} "
                    f"не удалось сформировать: {e}"
                )
            expected_cur = cur

        try:
            report_units = freeze_report(report)
        except Exception as e:
            report_ready = False
            log.error("rotate_quarter: report renderer упал: %s", e)
            try:
                report_units = freeze_report(plain_report(
                    f"⚠️ Отчёт за {quarter_label(old_period)} "
                    f"не удалось отобразить: {e}"
                ))
            except Exception:
                log.error("rotate_quarter: fallback renderer тоже недоступен.")
                raise QuarterDeliveryStateError("frozen_plan_unavailable") from None

        card_units = ()
        if report_ready and report_units:
            try:
                card_units = await freeze_quarter_card_units(expected_cur, stats_all)
            except Exception as error:
                log.warning("rotate_quarter: не удалось подготовить карточки (%s).", type(error).__name__)

        async with restorable_state_transaction():
            cur = load_stats_current(strict=True)
            if restorable_restore_generation() != expected_generation:
                return cur
            if PROJECTION_KEY in cur:
                journal, cur = _history_state()
                if journal.get("catchup") is not None or journal["processed_seq"] < event_count(journal):
                    return cur
            if cur != expected_cur:
                # Новое квартальное событие могло успеть опубликоваться, пока
                # renderer работал без lock. Перестраиваем модель без потери.
                if attempt == _QUARTER_ROTATION_ATTEMPTS:
                    log.warning(
                        "rotate_quarter: состояние менялось во время %d попыток; "
                        "ротация отложена до следующего polling-цикла.",
                        _QUARTER_ROTATION_ATTEMPTS,
                    )
                    return cur
                continue

            # Снапшот квартала и новый текущий квартал публикуются под одним lock.
            _save_quarter_snapshot(old_period, cur, stats_all)

            try:
                _update_by_quarter(stats_all, old_period, cur)
                save_stats_all(stats_all)
            except Exception as e:
                log.error("rotate_quarter: обновление by_quarter: %s", e)

            # Один отчёт за цикл оставляет время избранному и независимым backup.
            new_period = next_period(old_period) if EVENT_TIME_KEY in cur else now_period
            fresh = _empty_stats_current(new_period)
            if PROJECTION_KEY in cur:
                fresh[PROJECTION_KEY] = deepcopy(cur[PROJECTION_KEY])
            revisions = report_revisions(cur) if EVENT_TIME_KEY in cur else None
            while True:
                pending = new_quarter_delivery_plan(
                    old_period, new_period, report_units,
                    event_time_revisions=revisions, photos=card_units,
                )
                fresh[_PENDING_QUARTER_DELIVERY] = pending
                if revisions is not None:
                    rotate_event_time(cur, fresh, pending)
                if not card_units:
                    break
                try:
                    stats_current_json(fresh)
                except QuarterDeliveryStateError as error:
                    if str(error) != "current_capacity":
                        raise
                    # JPEG не должен занимать резерв подробного отчёта.
                    card_units = card_units[:-1]
                    log.warning("rotate_quarter: карточка не поместилась в предел размера плана.")
                else:
                    break
            save_stats_current(fresh, strict=True)
        break

    return await _deliver_pending_quarter(bot, fresh)


# ═══════════════════════════════════════════════════════════════
#  /stats — МЕНЮ С КНОПКАМИ (расширяемое)
#
#  Чтобы добавить новый вид отчёта:
#    1. Написать async-builder, возвращающий Report.
#    2. Добавить запись в _STATS_MENU: (callback_key, label, builder, row).
#  Всё остальное (клавиатура, обработка нажатия) работает автоматически.
#
#  row — номер ряда кнопки. Кнопки с одинаковым row встают в один ряд
#  (горизонтальная группа), с разным — в разные ряды (вертикаль).
# ═══════════════════════════════════════════════════════════════

async def _stats_report_current(category: str | None = None) -> Report:
    """Отчёт за текущий квартал."""
    stats_all = load_stats_all()
    cur = await _load_stats_current_transactional()
    return build_current_stats_messages(cur, stats_all, category=category)


async def _stats_report_all(category: str | None = None) -> Report:
    """Отчёт за всё время."""
    stats_all = load_stats_all()
    return build_stats_all_messages(stats_all, category=category)


async def _stats_report_favourites() -> Report:
    """Отчёт по избранному (любимое). Переиспользуем для /favs и для кнопки."""
    stats_all = load_stats_all()
    return build_favourites_messages(stats_all)


async def _achievement_report() -> Report:
    """Два независимых локальных источника под одним lock, затем декорация."""
    rows, bot_achievements = None, None
    invalid, bot_invalid = False, False
    async with restorable_state_transaction():
        try:
            state = load_achievement_state()
            if state is not None:
                ensure_achievement_profile(state)
                rows = state["snapshot"]
        except AchievementStateError:
            invalid = True
        try:
            state = load_bot_achievement_state()
            bot_achievements = bot_achievement_snapshot(state, catalog=bot_catalog.BOT_ACHIEVEMENTS)
        except AchievementStateError:
            bot_invalid = True
    metadata = await cached_achievement_metadata() if rows else {}
    return build_achievement_report(
        rows, base_url=SHIKI_BASE_URL, profile=SHIKI_USER,
        metadata=metadata, invalid=invalid, bot_achievements=bot_achievements, bot_invalid=bot_invalid,
    )


async def cmd_achievs(message: Message, state: FSMContext) -> None:
    """Показать тот же общий отчёт без подписки и промежуточного меню."""
    if message.from_user is None:
        await message.answer("⚠️ Не удалось определить отправителя команды.")
        return
    await _discard_active_flow_for_menu(message, state)
    try:
        report = await _achievement_report()
    except Exception as error:
        log.error("Достижения: не удалось сформировать отчёт (%s).", type(error).__name__)
        await message.answer("⚠️ Не удалось загрузить достижения, попробуй позже.")
        return
    await deliver_report(message.bot, message.chat.id, report, disable_preview=True, notify_partial=True)


# Реестр вариантов отчёта. Кортеж: (ключ callback_data, подпись кнопки, builder, ряд)
# callback_data будет вида "stats:<ключ>".
_STATS_MENU: list[tuple[str, str, "callable", int]] = [
    ("current", "📆 За текущий квартал", _stats_report_current, 0),
    ("all",     "📚 За всё время",       _stats_report_all,     1),
]

# Быстрый доступ к builder по ключу
_STATS_BUILDERS: dict[str, "callable"] = {key: b for key, _, b, _ in _STATS_MENU}


def _stats_menu_kb() -> InlineKeyboardMarkup:
    """
    Строит клавиатуру меню из _STATS_MENU.
    Кнопки группируются по полю row: одинаковый row → один ряд.
    Порядок рядов — по возрастанию номера row.
    """
    rows: dict[int, list[InlineKeyboardButton]] = {}
    for key, label, _builder, row in _STATS_MENU:
        rows.setdefault(row, []).append(
            InlineKeyboardButton(text=label, callback_data=f"stats:{key}")
        )
    keyboard = [rows[r] for r in sorted(rows)]
    # Кнопка закрытия меню — отдельным рядом снизу. Это не вариант отчёта
    # (builder'а нет), поэтому не в _STATS_MENU: ключ "close" обрабатывается
    # в stats_menu_cb до lookup'а builder'а.
    keyboard.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="stats:close")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


async def cmd_stats(message: Message, state: FSMContext | None = None) -> None:
    """
    /stats      — показывает меню выбора отчёта (кнопки).
    /stats all  — сразу полный отчёт за всё время (быстрый путь, без меню).

    Доступна без подписки. Не делает сетевых запросов (читает файлы) —
    мгновенно и не может упасть из-за недоступности API.
    """
    arg = ""
    if message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            arg = parts[1].strip().lower()

    # Быстрый путь: /stats all — сразу полный отчёт, минуя меню (совместимость)
    if arg in ("all", "всё", "все"):
        try:
            report = await _stats_report_all()
        except Exception as e:
            log.error("cmd_stats: формирование all: %s", e)
            await message.answer("⚠️ Не удалось сформировать статистику, попробуй позже.")
            return
        result = await deliver_report(
            message.bot,
            message.chat.id,
            report,
            notify_partial=True,
        )
        if not result.delivered:
            log.error(
                "cmd_stats: доставка остановлена после %d/%d частей: %s",
                result.delivered_units,
                result.total_units,
                result.error,
            )
        return

    if state is not None:
        await _open_main_menu(message, state, screen="stats", origin="stats")
        return

    # Совместимость вызова без FSM; реальные команды получают общую guarded-сессию.
    # Иначе — показываем меню с кнопками. Отправляем ОТВЕТОМ на команду
    # (reply): так у меню появляется reply_to_message — само сообщение /stats,
    # и кнопка ❌ Закрыть сможет удалить заодно и команду.
    await message.reply(
        "📊 <b>Какую статистику показать?</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=_stats_menu_kb(),
    )


async def _cleanup_inline_control(message: Message | None) -> None:
    """Удалить только control message, сохранив исходную команду."""
    if message is None:
        return
    try:
        await message.delete()
    except Exception as e:
        log.debug("_cleanup_inline_control: не удалось удалить меню: %s", e)
        try:
            await message.edit_reply_markup(reply_markup=None)
        except Exception as e:
            log.debug("_cleanup_inline_control: не удалось убрать кнопки меню: %s", e)


async def _cleanup_inline_command(message: Message | None) -> None:
    """Удалить команду, на которую отвечает control message."""
    if message is None:
        return
    command = getattr(message, "reply_to_message", None)
    if command is not None:
        try:
            await command.delete()
        except Exception as e:
            log.debug("_cleanup_inline_command: не удалось удалить команду: %s", e)


async def _cleanup_inline_menu(message: Message | None) -> None:
    """Удалить inline-меню и команду, на которую оно отвечает, если возможно."""
    if message is None:
        return
    await _cleanup_inline_control(message)
    await _cleanup_inline_command(message)


async def _claim_inline_menu(message: Message) -> bool:
    """Одноразово забрать меню для действия, которое нельзя повторять."""
    try:
        await message.delete()
    except Exception as e:
        log.debug("_claim_inline_menu: меню уже обработано или недоступно: %s", e)
        return False
    return True


async def stats_menu_cb(callback: CallbackQuery) -> None:
    """
    Обработчик нажатия кнопки в меню /stats.
    callback_data: "stats:<ключ>" — ключ ищется в _STATS_BUILDERS.
    После выбора: убираем сообщение с кнопками и шлём выбранный отчёт.
    """
    data = callback.data or ""
    key = data.split(":", 1)[1] if ":" in data else ""

    # ❌ Закрыть — не вариант отчёта (builder'а нет): просто убираем меню.
    # Обрабатываем до lookup'а, иначе ключ ушёл бы в ветку 'Неизвестный вариант'.
    if key == "close":
        await callback.answer()
        await _cleanup_inline_menu(callback.message)
        return

    builder = _STATS_BUILDERS.get(key)

    if builder is None:
        await callback.answer("Неизвестный вариант.", show_alert=False)
        return

    await callback.answer()

    # Удаляем сообщение с кнопками — оно больше не нужно.
    # delete() может упасть (сообщение старое/уже удалено) — не критично.
    try:
        await callback.message.delete()
    except Exception as e:
        log.debug("stats_menu_cb: не удалось удалить меню: %s", e)
        # Фолбэк: хотя бы убрать кнопки, чтобы повторно не нажимали
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as e:
            log.debug("stats_menu_cb: не удалось убрать кнопки меню: %s", e)

    # Строим и шлём отчёт
    try:
        report = await builder()
    except QuarterDeliveryStateError as error:
        await _quarter_state_diagnostic(callback.message.bot, error)
        if callback.from_user.id != OWNER_ID:
            await callback.message.answer("⚠️ Статистика за текущий квартал временно недоступна.")
        return
    except Exception as e:
        log.error("stats_menu_cb: формирование (%s): %s", key, e)
        await callback.message.answer("⚠️ Не удалось сформировать статистику, попробуй позже.")
        return

    result = await deliver_report(
        callback.message.bot,
        callback.message.chat.id,
        report,
        notify_partial=True,
    )
    if not result.delivered:
        log.error(
            "stats_menu_cb: доставка (%s) остановлена после %d/%d частей: %s",
            key,
            result.delivered_units,
            result.total_units,
            result.error,
        )


def _lists_root_keyboard() -> InlineKeyboardMarkup:
    """Собрать корневое меню из декларативного media-реестра."""
    rows = []
    for definition in LIST_MEDIA_DEFINITIONS:
        action = (
            MEDIA_COMBINED
            if definition.terminal
            else f"media:{definition.key}"
        )
        rows.append([InlineKeyboardButton(
            text=definition.label,
            callback_data=f"{_LISTS_CALLBACK_PREFIX}{action}",
        )])
    rows.append([InlineKeyboardButton(
        text="❌ Закрыть",
        callback_data=f"{_LISTS_CALLBACK_PREFIX}close",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lists_media_keyboard() -> InlineKeyboardMarkup:
    """Собрать общее media-подменю из декларативного реестра видов."""
    rows = [
        [InlineKeyboardButton(
            text=definition.label,
            callback_data=f"{_LISTS_CALLBACK_PREFIX}view:{definition.key}",
        )]
        for definition in LIST_VIEW_DEFINITIONS
    ]
    rows.extend([
        [InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"{_LISTS_CALLBACK_PREFIX}back",
        )],
        [InlineKeyboardButton(
            text="❌ Закрыть",
            callback_data=f"{_LISTS_CALLBACK_PREFIX}close",
        )],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lists_root_text() -> str:
    """Текст корневого меню без чтения локального состояния."""
    return (
        "📋 <b>Какие списки показать?</b>\n\n"
        "Данные берутся из последнего сохранённого обновления профиля."
    )


def _lists_media_text(media_key: str) -> str:
    """Текст единого подменю выбранной media-категории."""
    definition = LIST_MEDIA_BY_KEY[media_key]
    return f"{definition.emoji} <b>{definition.label.removeprefix(f'{definition.emoji} ')}</b>\n\nЧто показать?"


def _lists_state_is_active(value: object) -> bool:
    """Учесть объект State и строковое значение реального FSM storage."""
    return value == ListsStates.active or value == ListsStates.active.state


async def _discard_previous_lists_menu(message: Message, state: FSMContext) -> None:
    """Инвалидировать прежнее /lists и удалить только его control message."""
    previous = await state.get_data()
    await state.clear()
    if previous.get("lists_menu_chat_id") != message.chat.id:
        return
    menu_id = previous.get("lists_menu_message_id")
    if type(menu_id) is int:
        await _safe_delete(message.bot, message.chat.id, menu_id)


async def cmd_lists(message: Message, state: FSMContext) -> None:
    """Открыть публичный read-only браузер локальных списков Shikimori."""
    if message.from_user is None:
        await message.answer("⚠️ Не удалось определить отправителя команды.")
        return
    current_state = await state.get_state()
    if _main_menu_state_is_active(current_state):
        await _discard_active_main_menu(message, state)
        current_state = None
    if current_state is not None and not _lists_state_is_active(current_state):
        await message.answer(
            "⚠️ Сначала заверши текущую операцию или отправь /cancel."
        )
        return
    if _lists_state_is_active(current_state):
        await _discard_previous_lists_menu(message, state)
    else:
        await state.clear()
    try:
        menu = await message.reply(
            _lists_root_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=_lists_root_keyboard(),
        )
    except Exception as e:
        log.warning("cmd_lists: не удалось открыть меню: %s", e)
        return
    await state.set_state(ListsStates.active)
    await state.update_data(
        lists_user_id=message.from_user.id,
        lists_menu_chat_id=message.chat.id,
        lists_menu_message_id=menu.message_id,
        lists_media=None,
    )


async def _lists_callback_session(
    callback: CallbackQuery,
    state: FSMContext,
) -> dict | None:
    """Проверить инициатора, сообщение и принадлежность активной /lists-сессии."""
    if callback.message is None:
        await callback.answer("Меню устарело. Отправь /lists ещё раз.", show_alert=True)
        return None
    if not _lists_state_is_active(await state.get_state()):
        await callback.answer("Меню устарело. Отправь /lists ещё раз.", show_alert=True)
        return None
    data = await state.get_data()
    sender_id = getattr(callback.from_user, "id", None)
    if sender_id != data.get("lists_user_id"):
        await callback.answer("Это меню открыто другим пользователем.", show_alert=True)
        return None
    if (
        data.get("lists_menu_chat_id") != callback.message.chat.id
        or data.get("lists_menu_message_id") != callback.message.message_id
    ):
        await callback.answer("Это меню уже неактивно.", show_alert=True)
        return None
    return data


async def _lists_edit_menu(
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup,
) -> bool:
    """Безопасно обновить control message, не инвалидируя сессию при ошибке."""
    try:
        await callback.message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except Exception as e:
        log.debug("lists: не удалось обновить меню: %s", e)
        await callback.answer(
            "Не удалось обновить меню. Попробуй ещё раз.",
            show_alert=True,
        )
        return False
    await callback.answer()
    return True


def _lists_snapshot_report(media_key: str, view_key: str) -> Report:
    """Построить отчёт из одного локального snapshot с честной деградацией."""
    snapshot = load_stats_all_snapshot()
    if snapshot.state == STATS_ALL_MISSING:
        return plain_report(
            "📭 Списки ещё не готовы. Попробуй снова после следующего обновления данных."
        )
    if snapshot.state == STATS_ALL_INVALID:
        return plain_report(
            "⚠️ Не получилось прочитать сохранённые списки. "
            "Попробуй снова после следующего обновления данных."
        )
    return build_list_report(
        snapshot.data,
        media_key,
        view_key,
        base_url=SHIKI_BASE_URL,
    )


async def _lists_show_progress(
    message: Message, *, text: str = _LISTS_PROGRESS_TEXT,
) -> Message | None:
    """Показать неинтерактивный прогресс, предпочитая прежний control message."""
    try:
        if _main_menu_message_has_photo(message):
            await message.edit_caption(caption=text, reply_markup=None)
        else:
            await message.edit_text(text, reply_markup=None)
        return message
    except Exception as e:
        log.debug("lists: не удалось переиспользовать меню для прогресса: %s", e)
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        log.debug("lists: не удалось убрать кнопки перед прогрессом: %s", e)
    try:
        return await message.answer(text)
    except Exception as e:
        log.debug("lists: не удалось отправить отдельный прогресс: %s", e)
        return None


async def _lists_cleanup_progress(
    control_message: Message,
    progress_message: Message | None,
    *,
    finished_text: str = _LISTS_PROGRESS_FINISHED_TEXT,
) -> None:
    """Удалить прогресс или нейтрализовать старое переиспользованное меню."""
    if progress_message is control_message:
        try:
            await control_message.delete()
        except Exception as e:
            log.debug("lists: не удалось удалить переиспользованный прогресс: %s", e)
            try:
                if _main_menu_message_has_photo(control_message):
                    await control_message.edit_caption(
                        caption=finished_text,
                        reply_markup=None,
                    )
                else:
                    await control_message.edit_text(
                        finished_text,
                        reply_markup=None,
                    )
            except Exception as e:
                log.debug("lists: не удалось нейтрализовать старый прогресс: %s", e)
                try:
                    await control_message.edit_reply_markup(reply_markup=None)
                except Exception as e:
                    log.debug("lists: не удалось убрать кнопки старого меню: %s", e)
        return
    if progress_message is not None and progress_message is not control_message:
        await _cleanup_inline_control(progress_message)
    await _cleanup_inline_control(control_message)


async def _lists_deliver(
    callback: CallbackQuery,
    state: FSMContext,
    media_key: str,
    view_key: str,
    *,
    cleanup_command: bool = False,
) -> None:
    """Доставить список с прогрессом; вход из /start также удаляет команду."""
    bot = callback.message.bot
    chat_id = callback.message.chat.id
    await state.clear()
    await callback.answer()
    if cleanup_command:
        await _cleanup_inline_command(callback.message)
    progress_message = await _lists_show_progress(callback.message)
    try:
        try:
            report = _lists_snapshot_report(media_key, view_key)
        except Exception as e:
            log.error("lists: формирование (%s/%s): %s", media_key, view_key, e)
            await callback.message.answer(
                "⚠️ Не удалось сформировать список, попробуй позже."
            )
            return
        result = await deliver_report(
            bot,
            chat_id,
            report,
            disable_preview=True,
            notify_partial=True,
        )
        if not result.delivered:
            log.error(
                "lists: доставка (%s/%s) остановлена после %d/%d частей: %s",
                media_key,
                view_key,
                result.delivered_units,
                result.total_units,
                result.error,
            )
    finally:
        await _lists_cleanup_progress(callback.message, progress_message)


async def _taste_deliver(
    callback: CallbackQuery, state: FSMContext, category: str, *, current: bool = False,
) -> None:
    """Завершить выбор до чтения списка и удерживать прогресс до отправки."""
    await state.clear()
    try:
        await callback.answer()
    except Exception as error:
        log.debug("Карточка статистики: подтверждение кнопки недоступно (%s).", type(error).__name__)
    await _cleanup_inline_command(callback.message)
    combined = category == "combined"
    noun = "карточки" if combined else "карточку"
    progress = await _lists_show_progress(
        callback.message, text=f"⏳ Формирую и отправляю {noun} статистики…",
    )
    bot, chat_id = callback.message.bot, callback.message.chat.id
    try:
        if current:
            try:
                cur = await _load_stats_current_transactional()
            except QuarterDeliveryStateError as error:
                await _quarter_state_diagnostic(bot, error)
                if callback.from_user.id != OWNER_ID:
                    await bot.send_message(chat_id, "⚠️ Статистика за текущий квартал временно недоступна.")
                return
            categories = tuple(main_menu.LIST_MEDIA) if combined else (category,)
            await deliver_current_quarter_cards(bot, chat_id, cur, categories)
        elif combined:
            await deliver_taste_cards(bot, chat_id, tuple(main_menu.LIST_MEDIA))
        else:
            await deliver_taste_card(bot, chat_id, category)
    finally:
        await _lists_cleanup_progress(
            callback.message, progress, finished_text="Обработка запроса завершена.",
        )


async def lists_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Оркестрировать декларативные пути текущего публичного меню /lists."""
    data = await _lists_callback_session(callback, state)
    if data is None:
        return
    raw_data = callback.data or ""
    parts = raw_data.split(":")

    if parts == ["lists", "close"]:
        await state.clear()
        await callback.answer()
        await _cleanup_inline_menu(callback.message)
        return

    selected_media = data.get("lists_media")
    if parts == ["lists", "back"]:
        if selected_media not in LIST_MEDIA_BY_KEY or selected_media == MEDIA_COMBINED:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        if await _lists_edit_menu(callback, _lists_root_text(), _lists_root_keyboard()):
            await state.update_data(lists_media=None)
        return

    if len(parts) == 3 and parts[:2] == ["lists", "media"]:
        media = LIST_MEDIA_BY_KEY.get(parts[2])
        if selected_media is not None or media is None or media.terminal:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        if await _lists_edit_menu(
            callback,
            _lists_media_text(media.key),
            _lists_media_keyboard(),
        ):
            await state.update_data(lists_media=media.key)
        return

    if parts == ["lists", MEDIA_COMBINED]:
        if selected_media is not None:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        await _lists_deliver(callback, state, MEDIA_COMBINED, VIEW_ALL)
        return

    if len(parts) == 3 and parts[:2] == ["lists", "view"]:
        if (
            selected_media not in LIST_MEDIA_BY_KEY
            or selected_media == MEDIA_COMBINED
            or parts[2] not in LIST_VIEW_BY_KEY
        ):
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        await _lists_deliver(callback, state, selected_media, parts[2])
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


def _pick_root_keyboard() -> InlineKeyboardMarkup:
    """Собрать неизменяемый выбор трёх пользовательских категорий."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Аниме", callback_data="pick:anime")],
        [InlineKeyboardButton(text="📚 Манга", callback_data="pick:manga")],
        [InlineKeyboardButton(text="📖 Ранобэ", callback_data="pick:ranobe")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="pick:cancel")],
    ])


def _pick_result_keyboard() -> InlineKeyboardMarkup:
    """Собрать действия над текущим результатом /pick."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Ещё вариант", callback_data="pick:more")],
        [InlineKeyboardButton(
            text="🎲 Что-нибудь совсем другое",
            callback_data="pick:contrast",
        )],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="pick:close")],
    ])


def _pick_category_label(category: str) -> str:
    """Вернуть читательское имя категории без раскрытия внутренних ключей."""
    return {
        PICK_CATEGORY_ANIME: "Аниме",
        PICK_CATEGORY_MANGA: "Манга",
        PICK_CATEGORY_RANOBE: "Ранобэ",
    }.get(category, "Тайтлы")


def _pick_freshness(updated_at: str | None) -> str:
    """Отформатировать локальную метку синхронизации или безопасный fallback."""
    parsed = _parse_iso_utc(updated_at)
    if parsed is None:
        return "время обновления списка неизвестно"
    return f"список обновлён {parsed.strftime('%d.%m.%Y %H:%M')} UTC"


def _pick_unresolved_notice(count: int) -> str:
    """Объяснить исключение unknown-записей без угадывания их категории."""
    if count <= 0:
        return ""
    return (
        f"\n\n⚠️ Часть запланированных тайтлов (<b>{count}</b>) пока нельзя "
        "отнести к манге или ранобэ, поэтому я их не предлагаю."
    )


def _pick_root_text(snapshot_state: str, catalog, *, notice: str | None = None) -> str:
    """Показать состояние локальных данных и оставить выбор управляемым."""
    prefix = f"{notice}\n\n" if notice else ""
    if snapshot_state == STATS_ALL_MISSING:
        body = (
            "Список «Запланировано» ещё не готов. Попробуй снова после "
            "следующего обновления данных."
        )
        freshness = ""
        unresolved = ""
    elif snapshot_state == STATS_ALL_INVALID or catalog is None:
        body = (
            "Не получилось прочитать сохранённый список «Запланировано». "
            "Попробуй снова после следующего обновления данных."
        )
        freshness = ""
        unresolved = ""
    else:
        body = (
            "Выбери категорию — давай найдём что-нибудь в списке "
            "«Запланировано»."
        )
        freshness = f"\n\n🕒 {_pick_freshness(catalog.updated_at)}."
        unresolved = _pick_unresolved_notice(catalog.unresolved_count)
    return (
        f"{prefix}🎲 <b>Не можешь решить, что посмотреть или почитать?</b>"
        f"\n\n{body}{freshness}{unresolved}"
    )


def _pick_suggestion_heading(category: str) -> str:
    """Предложить тайтл с естественным согласованием категории."""
    return {
        PICK_CATEGORY_ANIME: "Как насчёт этого аниме?",
        PICK_CATEGORY_MANGA: "Как насчёт этой манги?",
        PICK_CATEGORY_RANOBE: "Как насчёт этого ранобэ?",
    }.get(category, "Как насчёт этого?")


def _pick_clip(text: str, limit: int) -> str:
    """Ограничить повреждённое длинное поле до безопасного размера Telegram."""
    if len(text) <= limit:
        return text
    return f"{text[:limit - 1].rstrip()}…"


def _pick_escape_clip(text: str, limit: int) -> str:
    """Экранировать текст и обрезать его, не разрывая HTML entity."""
    escaped = h(text)
    if len(escaped) <= limit:
        return escaped

    raw_parts: list[str] = []
    escaped_length = 0
    budget = max(0, limit - 1)
    for character in text:
        escaped_character = h(character)
        if escaped_length + len(escaped_character) > budget:
            break
        raw_parts.append(character)
        escaped_length += len(escaped_character)
    return f"{h(''.join(raw_parts).rstrip())}…"


def _pick_join_values(values: tuple[str, ...], *, item_limit: int = 100) -> str:
    """Собрать безопасную компактную строку локальных значений."""
    raw = " · ".join(_pick_clip(value, item_limit) for value in values)
    return _pick_escape_clip(raw, 1000)


def _pick_fact_lines(candidate: PickCandidate) -> list[str]:
    """Собрать доступные локальные факты в иерархии inline-карточки."""
    kind_label = CARD_KIND_LABELS.get(
        candidate.kind,
        candidate.kind.replace("_", " ").capitalize(),
    )
    heading = " · ".join(
        part for part in (kind_label, str(candidate.year or "")) if part
    )
    lines = [f"<b>{_pick_escape_clip(heading, 300)}</b>"] if heading else []

    if candidate.shiki_score is not None:
        lines.append(f"⭐ Оценка Shikimori: {candidate.shiki_score:g}")
    if candidate.category == PICK_CATEGORY_ANIME:
        metrics = []
        if candidate.episodes_total is not None:
            metrics.append(f"{candidate.episodes_total} эп.")
        if candidate.duration is not None:
            metrics.append(f"{candidate.duration} мин.")
        if metrics:
            lines.append(f"⏱ {' · '.join(metrics)}")
        if candidate.origin:
            lines.append(
                f"📖 Первоисточник: {_pick_escape_clip(candidate.origin, 300)}"
            )
        if candidate.rating:
            lines.append(
                f"🔖 Возрастной рейтинг: {_pick_escape_clip(candidate.rating, 100)}"
            )
        if candidate.studios:
            label = "Студия" if len(candidate.studios) == 1 else "Студии"
            lines.append(f"🎞 {label}: {_pick_join_values(candidate.studios)}")
    else:
        metrics = []
        if candidate.chapters_total is not None:
            metrics.append(f"{candidate.chapters_total} гл.")
        if candidate.volumes_total is not None:
            metrics.append(f"{candidate.volumes_total} т.")
        if metrics:
            lines.append(f"📄 {' · '.join(metrics)}")
        if candidate.publishers:
            label = "Издатель" if len(candidate.publishers) == 1 else "Издатели"
            lines.append(f"🏢 {label}: {_pick_join_values(candidate.publishers)}")
    return lines


def _pick_taxonomy_lines(candidate: PickCandidate) -> list[str]:
    """Отрендерить только доступные локальные taxonomy-поля."""
    lines = []
    for icon, label, values in (
        ("👥", "Демография", candidate.demographic),
        ("🎭", "Жанры", candidate.genres),
        ("🏷", "Темы", candidate.themes),
    ):
        if values:
            lines.append(f"{icon} <b>{label}:</b> {_pick_join_values(values)}")
    return lines


def _pick_poster_url(candidate: PickCandidate) -> str:
    """Допустить в Telegram photo-card только абсолютную HTTP(S)-обложку."""
    parsed = urlsplit(candidate.poster_url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return candidate.poster_url
    return ""


def _pick_compose_candidate_text(
    *,
    heading: str,
    title: str,
    subtitle: str,
    facts: list[str],
    taxonomy: list[str],
    freshness: str,
    unresolved: str,
    limit: int,
) -> str:
    """Собрать карточку в общем лимите, убирая только целые хвостовые поля."""
    remaining_facts = list(facts)
    remaining_taxonomy = list(taxonomy)
    remaining_subtitle = subtitle

    def compose() -> str:
        title_lines = [title]
        if remaining_subtitle:
            title_lines.append(remaining_subtitle)
        sections = [heading, "\n".join(title_lines)]
        if remaining_facts:
            sections.append(f"<blockquote>{'\n'.join(remaining_facts)}</blockquote>")
        if remaining_taxonomy:
            sections.append("\n".join(remaining_taxonomy))
        sections.append(freshness)
        return f"{'\n\n'.join(sections)}{unresolved}"

    text = compose()
    while parsed_caption_length(text) > limit:
        if remaining_taxonomy:
            remaining_taxonomy.pop()
        elif remaining_facts:
            remaining_facts.pop()
        elif remaining_subtitle:
            remaining_subtitle = ""
        else:
            break
        text = compose()
    return text


def _pick_candidate_text(
    candidate: PickCandidate,
    catalog,
    *,
    limit: int = _TELEGRAM_MESSAGE_LIMIT,
) -> str:
    """Безопасно отрендерить один локальный результат с нормализованной ссылкой."""
    title_limit = 300 if limit <= PHOTO_CAPTION_LIMIT else 700
    subtitle_limit = 300 if limit <= PHOTO_CAPTION_LIMIT else 500
    title = _pick_escape_clip(candidate.title, title_limit)
    relative_url = _rel_url(candidate.url)
    if relative_url:
        relative_url = f"/{relative_url.lstrip('/')}"
        url = h(f"{SHIKI_BASE_URL.rstrip('/')}{relative_url}")
        rendered_title = (
            f'<a href="{url}">{title}</a>'
            if len(url) <= 1000
            else f"<b>{title}</b>"
        )
    else:
        rendered_title = f"<b>{title}</b>"

    icon = _PICK_CATEGORY_ICONS.get(candidate.category, "🎲")
    subtitle = ""
    if candidate.title_en and candidate.title_en.casefold() != candidate.title.casefold():
        subtitle = f"<i>{_pick_escape_clip(candidate.title_en, subtitle_limit)}</i>"
    facts = _pick_fact_lines(candidate)
    taxonomy = _pick_taxonomy_lines(candidate)
    unresolved = (
        ""
        if candidate.category == PICK_CATEGORY_ANIME
        else _pick_unresolved_notice(catalog.unresolved_count)
    )
    return _pick_compose_candidate_text(
        heading=f"🎲 <b>{_pick_suggestion_heading(candidate.category)}</b>",
        title=f"{icon} {rendered_title}",
        subtitle=subtitle,
        facts=facts,
        taxonomy=taxonomy,
        freshness=f"🕒 {_pick_freshness(catalog.updated_at)}.",
        unresolved=unresolved,
        limit=limit,
    )


def _pick_candidate_to_state(candidate: PickCandidate) -> dict:
    """Сериализовать текущий anchor только во внутрипроцессный FSM."""
    return {
        "id": candidate.id,
        "category": candidate.category,
        "title": candidate.title,
        "url": candidate.url,
        "year": candidate.year,
        "genres": list(candidate.genres),
    }


def _pick_candidate_from_state(value: object) -> PickCandidate | None:
    """Защитно восстановить anchor из FSM без доверия к его форме."""
    if not isinstance(value, dict):
        return None
    candidate_id = value.get("id")
    category = value.get("category")
    title = value.get("title")
    url = value.get("url")
    year = value.get("year")
    genres = value.get("genres")
    if (
        not isinstance(candidate_id, str)
        or category not in _PICK_CATEGORIES
        or not isinstance(title, str)
        or not isinstance(url, str)
        or (year is not None and type(year) is not int)
        or not isinstance(genres, list)
        or any(not isinstance(genre, str) for genre in genres)
    ):
        return None
    return PickCandidate(
        id=candidate_id,
        category=category,
        title=title,
        url=url,
        year=year,
        genres=tuple(genres),
    )


def _load_pick_catalog() -> tuple[str, object | None]:
    """Прочитать только локальный snapshot и проверить picker-структуру."""
    snapshot = load_stats_all_snapshot()
    if snapshot.state != STATS_ALL_VALID:
        return snapshot.state, None
    catalog = build_pick_catalog(snapshot.data)
    if catalog is None:
        return STATS_ALL_INVALID, None
    return snapshot.state, catalog


async def _discard_previous_pick_menu(message: Message, state: FSMContext) -> None:
    """Инвалидировать прежнюю сессию и по возможности убрать её сообщения."""
    previous = await state.get_data()
    await state.clear()
    if previous.get("pick_menu_chat_id") != message.chat.id:
        return
    menu_id = previous.get("pick_menu_message_id")
    command_id = previous.get("pick_command_message_id")
    if type(menu_id) is int:
        await _safe_delete(message.bot, message.chat.id, menu_id)
    if type(command_id) is int:
        await _safe_delete(message.bot, message.chat.id, command_id)


def _pick_state_is_active(value: object) -> bool:
    """Учесть объект State и строковое значение реального FSM storage."""
    return value == PickStates.active or value == PickStates.active.state


async def _open_pick_menu(
    message: Message,
    state: FSMContext,
    *,
    send,
    command_message_id: int | None,
) -> None:
    """Открыть существующий picker через выбранный безопасный transport."""
    current_state = await state.get_state()
    if _main_menu_state_is_active(current_state):
        await _discard_active_main_menu(message, state)
        current_state = None
    if current_state is not None and not _pick_state_is_active(current_state):
        await message.answer(
            "⚠️ Сначала заверши текущую операцию или отправь /cancel."
        )
        return
    if _pick_state_is_active(current_state):
        await _discard_previous_pick_menu(message, state)
    else:
        await state.clear()
    snapshot_state, catalog = _load_pick_catalog()
    try:
        menu = await send(
            _pick_root_text(snapshot_state, catalog),
            parse_mode=ParseMode.HTML,
            reply_markup=_pick_root_keyboard(),
        )
    except Exception as e:
        log.warning("cmd_pick: не удалось открыть меню: %s", e)
        return
    await state.set_state(PickStates.active)
    await state.update_data(
        pick_menu_chat_id=message.chat.id,
        pick_menu_message_id=menu.message_id,
        pick_menu_kind=_PICK_MENU_TEXT,
        pick_command_message_id=command_message_id,
        pick_category=None,
        pick_shown_ids=[],
        pick_anchor=None,
    )


async def cmd_pick(message: Message, state: FSMContext) -> None:
    """Открыть скрытый owner-only выбор из локального planned snapshot."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return
    await _open_pick_menu(
        message,
        state,
        send=message.reply,
        command_message_id=message.message_id,
    )


async def _pick_callback_session(
    callback: CallbackQuery,
    state: FSMContext,
) -> dict | None:
    """Проверить владельца, сообщение и принадлежность текущей FSM-сессии."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return None
    if callback.message is None:
        await callback.answer("Меню устарело. Отправь /pick ещё раз.", show_alert=True)
        return None
    if await state.get_state() != PickStates.active:
        await callback.answer("Меню устарело. Отправь /pick ещё раз.", show_alert=True)
        return None
    data = await state.get_data()
    if (
        data.get("pick_menu_chat_id") != callback.message.chat.id
        or data.get("pick_menu_message_id") != callback.message.message_id
    ):
        await callback.answer("Это меню уже неактивно.", show_alert=True)
        return None
    return data


async def _pick_edit(
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup,
    *,
    poster_url: str = "",
    current_kind: str = _PICK_MENU_TEXT,
    command_message_id: object = None,
) -> tuple[int, str] | None:
    """Показать photo/text-карточку, сохранив управляемый control message."""
    current_kind = (
        _PICK_MENU_PHOTO
        if current_kind == _PICK_MENU_PHOTO
        else _PICK_MENU_TEXT
    )
    if poster_url:
        try:
            await callback.message.edit_media(
                InputMediaPhoto(
                    media=poster_url,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    show_caption_above_media=False,
                ),
                reply_markup=keyboard,
            )
            return callback.message.message_id, _PICK_MENU_PHOTO
        except TelegramBadRequest as e:
            log.debug("pick: Telegram отклонил photo-card: %s", e)
        except Exception as e:
            log.debug("pick: не удалось обновить photo-card: %s", e)
            await callback.answer(
                "Не удалось обновить меню. Попробуй ещё раз.",
                show_alert=True,
            )
            return None

    try:
        text_options = {
            "parse_mode": ParseMode.HTML,
            "link_preview_options": LinkPreviewOptions(is_disabled=True),
            "reply_markup": keyboard,
        }
        if current_kind == _PICK_MENU_TEXT:
            await callback.message.edit_text(text, **text_options)
            return callback.message.message_id, _PICK_MENU_TEXT

        reply_parameters = (
            ReplyParameters(
                message_id=command_message_id,
                allow_sending_without_reply=True,
            )
            if type(command_message_id) is int and command_message_id > 0
            else None
        )
        replacement = await callback.message.answer(
            text,
            **text_options,
            reply_parameters=reply_parameters,
        )
        replacement_id = getattr(replacement, "message_id", None)
        if type(replacement_id) is not int:
            raise RuntimeError("Telegram не вернул id нового /pick menu")
        try:
            await callback.message.delete()
        except Exception as cleanup_error:
            log.debug(
                "pick: старую photo-card не удалось удалить: %s",
                cleanup_error,
            )
        return replacement_id, _PICK_MENU_TEXT
    except Exception as e:
        log.debug("pick: не удалось обновить text-card: %s", e)
        await callback.answer("Не удалось обновить меню. Попробуй ещё раз.", show_alert=True)
        return None


async def _pick_show_category(
    callback: CallbackQuery,
    state: FSMContext,
    data: dict,
    category: str,
    *,
    contrast: bool = False,
) -> None:
    """Выбрать и атомарно отразить следующий результат текущей категории."""
    snapshot_state, catalog = _load_pick_catalog()
    if snapshot_state != STATS_ALL_VALID or catalog is None:
        rendered = await _pick_edit(
            callback,
            _pick_root_text(snapshot_state, catalog),
            _pick_root_keyboard(),
            current_kind=data.get("pick_menu_kind", _PICK_MENU_TEXT),
            command_message_id=data.get("pick_command_message_id"),
        )
        if rendered is not None:
            menu_id, menu_kind = rendered
            await state.update_data(
                pick_menu_message_id=menu_id,
                pick_menu_kind=menu_kind,
                pick_category=None,
                pick_shown_ids=[],
                pick_anchor=None,
            )
            await callback.answer()
        return

    candidates = catalog.candidates_for(category)
    if not candidates:
        notice = (
            f"📭 В категории «{_pick_category_label(category)}» пока нечего "
            "выбирать из списка «Запланировано»."
        )
        rendered = await _pick_edit(
            callback,
            _pick_root_text(snapshot_state, catalog, notice=notice),
            _pick_root_keyboard(),
            current_kind=data.get("pick_menu_kind", _PICK_MENU_TEXT),
            command_message_id=data.get("pick_command_message_id"),
        )
        if rendered is not None:
            menu_id, menu_kind = rendered
            await state.update_data(
                pick_menu_message_id=menu_id,
                pick_menu_kind=menu_kind,
                pick_category=None,
                pick_shown_ids=[],
                pick_anchor=None,
            )
            await callback.answer()
        return

    shown_ids = data.get("pick_shown_ids")
    if not isinstance(shown_ids, list):
        shown_ids = []
    anchor = _pick_candidate_from_state(data.get("pick_anchor"))
    if contrast:
        if anchor is None or anchor.category != category:
            await callback.answer("Текущий вариант устарел. Выбери категорию заново.", show_alert=True)
            return
        selection = select_contrast_pick_candidate(candidates, anchor, shown_ids)
    else:
        selection = select_pick_candidate(candidates, shown_ids)
    if selection.candidate is None:
        await callback.answer("В этой категории пока нечего предложить.", show_alert=True)
        return

    poster_url = _pick_poster_url(selection.candidate)
    rendered = await _pick_edit(
        callback,
        _pick_candidate_text(
            selection.candidate,
            catalog,
            limit=PHOTO_CAPTION_LIMIT if poster_url else _TELEGRAM_MESSAGE_LIMIT,
        ),
        _pick_result_keyboard(),
        poster_url=poster_url,
        current_kind=data.get("pick_menu_kind", _PICK_MENU_TEXT),
        command_message_id=data.get("pick_command_message_id"),
    )
    if rendered is None:
        return
    menu_id, menu_kind = rendered
    await state.update_data(
        pick_menu_message_id=menu_id,
        pick_menu_kind=menu_kind,
        pick_category=category,
        pick_shown_ids=sorted(selection.shown_ids),
        pick_anchor=_pick_candidate_to_state(selection.candidate),
    )
    await callback.answer()


async def pick_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Оркестрировать все callback пути текущего owner-only меню /pick."""
    data = await _pick_callback_session(callback, state)
    if data is None:
        return
    raw_data = callback.data or ""
    action = raw_data.removeprefix(_PICK_CALLBACK_PREFIX)
    if action in {"cancel", "close"}:
        await state.clear()
        await callback.answer()
        await _cleanup_inline_menu(callback.message)
        return
    if action in _PICK_CATEGORIES:
        await _pick_show_category(callback, state, data, action)
        return
    if action in {"more", "contrast"}:
        category = data.get("pick_category")
        if category not in _PICK_CATEGORIES:
            await callback.answer("Сначала выбери категорию.", show_alert=True)
            return
        await _pick_show_category(
            callback,
            state,
            data,
            category,
            contrast=action == "contrast",
        )
        return
    await callback.answer("Неизвестное действие.", show_alert=True)


async def cmd_favs(message: Message) -> None:
    """
    /favs — показывает избранное (любимое аниме и манга).
    Одна категория, выбирать нечего — показываем сразу, без меню.
    Доступна всем. Не делает сетевых запросов (читает файлы).
    """
    try:
        report = await _stats_report_favourites()
    except Exception as e:
        log.error("cmd_favs: формирование: %s", e)
        await message.answer("⚠️ Не удалось загрузить избранное, попробуй позже.")
        return
    result = await deliver_report(
        message.bot,
        message.chat.id,
        report,
        disable_preview=True,
        notify_partial=True,
    )
    if not result.delivered:
        log.error(
            "cmd_favs: доставка остановлена после %d/%d частей: %s",
            result.delivered_units,
            result.total_units,
            result.error,
        )

# ═══════════════════════════════════════════════════════════════
#  ОСНОВНАЯ ЛОГИКА
# ═══════════════════════════════════════════════════════════════


# Sentinel «favourites не передан» (прямой/тестовый вызов → фетчим сами) vs
# явный None из цикла («уже пытались, недоступно» → НЕ рефетчим, деградируем).
_FAV_UNSET = object()


async def check_and_notify_favourites(
    bot: Bot, seen: set[str], favourites=_FAV_UNSET,
) -> tuple[set[str], bool]:
    """
    Проверяем избранное:
    0. favourites: если передан уже скачанный ответ /favourites (цикл тянет его
       ОДИН раз и делит между уведомлениями и ресинком) — используем его и НЕ
       ходим в сеть. favourites=_FAV_UNSET (не передан, прямой вызов) — фетчим
       сами. Явный None («в этом цикле избранное недоступно») — пропускаем цикл,
       БЕЗ повторного фетча.
    1. Загружаем текущий список с Shikimori
    2. Находим новые элементы (которых нет в seen)
    3. Отправляем уведомления и обновляем seen
    4. Если что-то новое нашли — пересобираем stats["favourites"] из УЖЕ
       скачанного списка (без повторного запроса к API), чтобы /favs показывал
       свежее сразу, не дожидаясь 6-часового ресинка.

    Ключ в seen: "{category}_{id}", например "animes_5114".
    Возвращает (seen, found_new).
    """
    if favourites is _FAV_UNSET:
        async with aiohttp.ClientSession() as session:
            favourites = await fetch_favourites(session)

    if favourites is None:
        log.info("Избранное недоступно — пропускаем цикл (без повторного фетча).")
        return seen, False

    # baseline пуст (первый запуск либо стартовая инициализация не прошла
    # из-за 429/сети) — молча фиксируем текущее избранное как baseline,
    # НИЧЕГО не шлём.
    if not seen:
        for category in _FAV_CATEGORIES:
            for item in (favourites.get(category) or []):
                if item.get("id") is not None:
                    seen.add(f"{category}_{item['id']}")
        save_seen_favourites(seen)
        log.info("Избранное: baseline инициализирован в цикле (%d), без отправки.", len(seen))
        return seen, False

    # Архив для джойна ссылок в уведомлениях: Favourites API отдаёт url=null,
    # поэтому тянем ссылку из titles{} по id (как в /favs). Чтение из кэша —
    # дёшево; запись (save_stats_all) только если ниже нашлось новое.
    stats = load_stats_all()
    # API-категория → ключ titles для джойна ссылки (остальные ссылки не имеют)
    url_join_media = {"animes": "anime", "mangas": "manga", "ranobe": "manga"}

    found_new = False
    # ID людей индустрии, по которым уже отправили уведомление в этом цикле —
    # чтобы один человек в нескольких ролях не дал дубль сообщений.
    notified_people: set[str] = set()

    for category in _FAV_CATEGORIES:
        items = favourites.get(category) or []
        for item in items:
            item_id = item.get("id")
            if item_id is None:
                continue
            key = f"{category}_{item_id}"
            if key in seen:
                continue

            # Новый элемент в избранном. seen-ключ роли фиксируем всегда (даже
            # если уведомление ниже подавим как дубль), иначе он будет считаться
            # «новым» в каждом следующем цикле.
            seen.add(key)
            found_new = True

            # Дедуп слитого блока «Люди индустрии»: один человек может лежать
            # сразу в нескольких ролях (seyu + producers) — шлём одно
            # уведомление на person id за цикл.
            if category in _INDUSTRY_CATEGORIES:
                if str(item_id) in notified_people:
                    continue
                notified_people.add(str(item_id))

            log.info("Новое в избранном: %s (id=%s)", category, item_id)

            # Подтягиваем ссылку из архива (баг: API отдаёт url=null).
            # Если тайтла нет в titles{} (или это персонаж/человек) — ссылки
            # не будет, и это ок (graceful: жирный текст без ссылки).
            media_key = url_join_media.get(category)
            if media_key:
                rec = stats.get(media_key, {}).get("titles", {}).get(str(item_id))
                rec_url = (rec or {}).get("url")
                if rec_url:
                    item = {**item, "url": rec_url}  # копия — не мутируем исходный

            text = build_favourite_message(category, item)
            await send_to_all_chats(bot, text)
            await asyncio.sleep(1)

    if found_new:
        # Пересобираем stats["favourites"] из уже скачанного списка — /favs
        # станет свежим в этом же цикле, без второго запроса к API.
        try:
            stats = await _collect_favourites(None, stats, fav=favourites)
            save_stats_all(stats)
        except ProfilePrivacyError:
            raise
        except Exception as e:
            log.error("check_and_notify_favourites: не удалось обновить stats_all: %s", e)
    else:
        log.info("Изменений в избранном нет.")

    save_seen_favourites(seen)
    return seen, found_new


async def _unsubscribe_blocked(to_remove: list[int], *, generation: int | None = None) -> None:
    """Удаляет заблокировавших из subs и сохраняет актуальный список."""
    if not to_remove:
        return
    async with restorable_state_transaction():
        if generation is not None and restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        subs = load_subscribers()
        removed = 0
        for cid in to_remove:
            if subs.pop(cid, None) is not None:
                removed += 1
        if removed:
            save_subscribers(subs)
    log.info("Отписано %d пользователей, заблокировавших бота.", removed)


async def send_to_all_chats(bot: Bot, text: str, *, before_send=None, generation: int | None = None) -> None:
    """
    Отправляем одно сообщение всем подписчикам.
    Список берём из файла каждый раз — чтобы подхватывать новых подписчиков
    без перезапуска бота.
    Если конкретный chat_id недоступен (пользователь заблокировал бота) —
    автоматически отписываем его и продолжаем рассылку остальным.
    """
    subs = load_subscribers()
    if not subs:
        log.info("Подписчиков нет — некому слать.")
        return

    # Список тех, кого нужно отписать (заблокировали бота)
    to_remove: list[int] = []

    for chat_id, name in subs.items():
        try:
            async def send():
                return await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                )
            sent = await send_with_retry(
                send,
                policy=RetryPolicy.AT_LEAST_ONCE,
                before_attempt=before_send,
            )
            if not sent.delivered:
                raise sent.error
            if sent.duplicate_possible:
                log.warning("  → Доставка подтверждена; возможен дубль предыдущей попытки.")
            log.info("  → Отправлено подписчику %s (chat_id=%d)", name, chat_id)
        except (_HistoryAttemptChanged, EventJournalStateError, QuarterDeliveryStateError):
            raise
        except Exception as e:
            if _is_blocked_error(e):
                log.warning("  ✗ %s (chat_id=%d) заблокировал бота — отписываем.", name, chat_id)
                to_remove.append(chat_id)
            else:
                log.error(
                    "  ✗ Отправка %s (chat_id=%d) не подтверждена: outcome=%s, attempts=%d, type=%s",
                    name, chat_id, sent.outcome.value, len(sent.attempts), type(e).__name__,
                )
        # Небольшая пауза между отправками — не триггерим flood control
        await asyncio.sleep(0.3)

    await _unsubscribe_blocked(to_remove, generation=generation)


class _HistoryAttemptChanged(RuntimeError):
    """Restore или другая попытка отменили текущий lease истории."""


_last_journal_notice_at: float | None = None
_last_journal_capacity_notice_at: float | None = None
_history_processing_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_JOURNAL_STATE_NOTICE = (
    "⚠️ Сохранённая история временно недоступна. Новые события не обрабатываются. "
    "Данные сохранены; восстановление доступно через /backup."
)
_JOURNAL_CAPACITY_NOTICE = (
    "⚠️ Сохранённая история и очередь уведомлений приближаются к пределу 8 МиБ. Сделай резервную копию "
    "через /backup. При заполнении новые события будут отложены; данные для статистики и доставки сохраняются."
)
_NOTIFICATION_STATE_NOTICE = (
    "⚠️ Отправка сохранённых уведомлений временно приостановлена. "
    "Данные сохранены; восстановление доступно через /backup."
)


async def _journal_diagnostic(bot: Bot, *, capacity: bool = False, delivery: bool = False) -> None:
    """Статическая owner-only диагностика без содержимого журнала."""
    global _last_journal_notice_at, _last_journal_capacity_notice_at
    now = time.monotonic()
    previous = _last_journal_capacity_notice_at if capacity else _last_journal_notice_at
    if previous is not None and now - previous < ERROR_NOTIFY_INTERVAL:
        return
    if capacity:
        _last_journal_capacity_notice_at = now
    else:
        _last_journal_notice_at = now
    try:
        await bot.send_message(
            chat_id=OWNER_ID,
            text=_JOURNAL_CAPACITY_NOTICE if capacity else _NOTIFICATION_STATE_NOTICE if delivery else _JOURNAL_STATE_NOTICE,
        )
    except Exception:
        log.warning("История: диагностика владельцу не доставлена.")


def _journal_seen(journal: dict) -> set[int]:
    return known_history_ids(journal)


def _history_state(*, full_recovery: bool = True) -> tuple[dict | None, dict]:
    """Вызывается под lock; отсутствие привязанного файла не есть первый запуск."""
    journal = load_event_journal()
    cur = load_stats_current(strict=True, initialize_missing=journal is None)
    if journal is None:
        if PROJECTION_KEY in cur:
            raise EventJournalStateError("bound_journal_missing")
    elif PROJECTION_KEY in cur:
        validate_recovery_set(journal, cur, full_recovery=full_recovery)
    elif journal["events"] or journal["processed_seq"] or journal.get("catchup") is not None:
        raise EventJournalStateError("projection_missing")
    return journal, cur


async def _initialize_history_journal(ids: set[int], generation: int) -> tuple[dict, dict]:
    """Журнал публикуется первым; оборванная пустая привязка безопасно повторяется."""
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        journal, cur = _history_state()
        if journal is None:
            journal = {
                "version": 2, "catchup": None, "journal_id": uuid4().hex, "profile": SHIKI_USER,
                "normalization_version": 1, "baseline_initialized": True,
                "baseline_ids": sorted(ids), "events": [], "processed_seq": 0,
            }
            save_event_journal(journal, admitting=True)
        elif not journal["baseline_initialized"]:
            journal = deepcopy(journal)
            journal["baseline_initialized"] = True
            journal["baseline_ids"] = sorted(ids)
            save_event_journal(journal, admitting=True)
        if PROJECTION_KEY not in cur:
            cur = deepcopy(cur)
            cur[PROJECTION_KEY] = {
                "journal_id": journal["journal_id"], "baseline_seq": 0, "applied_seq": 0,
            }
            ensure_event_time(cur)
            save_stats_current(cur, strict=True)
        return journal, cur


async def _drain_history_journal(bot: Bot, *, expected_generation: int | None = None) -> tuple[dict | None, dict]:
    """Последовательно завершить локально принятые события без обращения к API."""
    loop = asyncio.get_running_loop()
    lock = _history_processing_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        return await _consume_history_journal(bot, expected_generation=expected_generation)


async def _consume_history_journal(bot: Bot, *, expected_generation: int | None = None) -> tuple[dict | None, dict]:
    """Один потребитель удерживает очередь, но не state lock во время отправки."""
    async with restorable_state_transaction():
        if expected_generation is not None and restorable_restore_generation() != expected_generation:
            raise _HistoryAttemptChanged
        journal, cur = _history_state()
        generation = restorable_restore_generation()
        if journal is not None and PROJECTION_KEY in cur and ensure_event_time(cur):
            save_stats_current(cur, strict=True)
        if journal is not None and PROJECTION_KEY in cur and journal["version"] != 3:
            journal = migrate_outbox(journal, cur[PROJECTION_KEY]["applied_seq"])
            save_event_journal(journal)
        if journal is not None:
            journal = compact_event_journal(journal, expected_generation=generation, cur=cur)
        period_events = index_event_periods(cur, journal) if journal is not None and PROJECTION_KEY in cur else {}
    preparation_attempted = False
    while journal is not None and journal["processed_seq"] < event_count(journal):
        seq = journal["processed_seq"] + 1
        event = event_at_seq(journal, seq)
        if (
            not preparation_attempted and event_plan(journal, seq) is None
            and journal["outbox"]["legacy_uncertain_seq"] != seq
        ):
            preparation_attempted = True
            journal, cur = await _prepare_history_digest(journal, generation)
        entry = history_entry_from_event(event)
        async with restorable_state_transaction():
            if restorable_restore_generation() != generation:
                raise _HistoryAttemptChanged
            cur = load_stats_current(strict=True)
            validate_recovery_set(journal, cur, full_recovery=False)
            if cur[PROJECTION_KEY]["applied_seq"] < seq:
                cur = deepcopy(cur)
                project_event(cur, journal, seq, period_events=period_events)
                cur[PROJECTION_KEY]["applied_seq"] = seq
                save_stats_current(cur, strict=True)
                # Кеш восстановим и при следующем полном sync; его сбой не
                # отменяет уже опубликованную restorable-проекцию.
                try:
                    stats_all = load_stats_all()
                    if refresh_event_time_by_quarter(stats_all, cur):
                        save_stats_all(stats_all)
                except Exception as error:
                    log.warning("История: by_quarter не обновлён (%s).", type(error).__name__)
        text = None
        if notification_event(event):
            if event["event_type"] == "unknown":
                log.warning("Неизвестное описание истории entry id=%d.", event["history_id"])
            if event_plan(journal, seq) is None:
                text = build_message(entry, normalized=event)
        journal, cur = await _enqueue_history_event(journal, event, text, generation)
    return journal, cur


async def _prepare_history_digest(journal: dict, generation: int) -> tuple[dict, dict]:
    """План до новых projections; ошибки rendering допускают обычный путь."""
    events = [event_at_seq(journal, seq) for seq in range(journal["processed_seq"] + 1, event_count(journal) + 1)]
    entries = notification_entries(events)
    coalesced = any(len(entry) == 2 for entry in entries)
    eligible = [event for event in events if notification_event(event)]
    if (
        not entries or len(entries) < 2 and not coalesced
        or journal.get("catchup") is not None
        or journal["outbox"]["legacy_uncertain_seq"] in {event["seq"] for event in events}
    ):
        return journal, load_stats_current(strict=True)
    rendered = {}

    def ordinary(event):
        if event["seq"] not in rendered:
            rendered[event["seq"]] = build_message(history_entry_from_event(event), normalized=event)
        return rendered[event["seq"]]

    presentation = "digest" if len(entries) >= 2 else "ordinary"
    try:
        if presentation == "ordinary":
            parts = render_ordinary_entries(entries, ordinary=ordinary)
        else:
            parts = render_digest(
                eligible, ordinary=ordinary, heading=build_history_digest_heading(),
                **({"entries": entries} if coalesced else {}),
            )
    except Exception as error:
        log.warning("История: compact-представление недоступно; обычная подготовка (%s).", type(error).__name__)
        if not coalesced:
            return journal, load_stats_current(strict=True)
        # После решения о паре fallback также замораживает оба источника.
        presentation = "ordinary"
        parts = render_ordinary_entries(entries, ordinary=ordinary)
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        current, cur = _history_state(full_recovery=False)
        if not _same_history_authority(current, journal, cur):
            raise _HistoryAttemptChanged
        try:
            memberships = notification_memberships()
            blocked = load_blocked_users() if memberships else set()
        except (ValueError, OSError):
            raise EventJournalStateError("notification_state") from None
        memberships = {cid: token for cid, token in memberships.items() if cid not in blocked}
        candidate = prepare_digest(
            current, parts, memberships, time.time(),
            **({"entries": entries, "presentation": presentation} if coalesced else {}),
        )
        # Ошибка durable publication не является безопасным rendering fallback.
        return _save_history_progress(current, candidate, generation, cur=cur), cur


async def _enqueue_history_event(journal: dict, event: dict, text: str | None, generation: int) -> tuple[dict, dict]:
    """Единая публикация frozen audience/payload и завершённой обработки."""
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        current_journal, cur = _history_state(full_recovery=False)
        if not _same_history_authority(current_journal, journal, cur) or cur[PROJECTION_KEY]["applied_seq"] != event["seq"]:
            raise _HistoryAttemptChanged
        try:
            memberships = notification_memberships() if notification_event(event) and event_plan(current_journal, event["seq"]) is None else {}
            blocked = load_blocked_users() if memberships else set()
        except (ValueError, OSError):
            raise EventJournalStateError("notification_state") from None
        memberships = {cid: token for cid, token in memberships.items() if cid not in blocked}
        candidate = enqueue(current_journal, event, text, memberships, time.time())
        candidate = _save_history_progress(current_journal, candidate, generation, cur=cur)
        return candidate, cur


def _same_history_authority(current: dict | None, expected: dict, cur: dict) -> bool:
    """Подтверждение получателя и очистка outbox не меняют принятую историю."""
    if not same_history_authority(current, expected):
        return False
    if prefix_seq(current) == prefix_seq(expected):
        return True
    return current["source_base"] == compact_source_history(expected, cur, prefix_seq(current))["source_base"]


def _save_history_progress(current: dict, candidate: dict, generation: int, *, cur: dict | None = None) -> dict:
    """При нехватке места освободить принятый outbox, затем повторить публикацию."""
    try:
        save_event_journal(candidate, admitting=True)
        return candidate
    except EventJournalStateError as error:
        if str(error) != "journal_capacity":
            raise
        reclaimed = compact_event_journal(
            current, expected_generation=generation, cur=cur,
            force_history=True,
        )
        if reclaimed == current:
            raise
    candidate = deepcopy(rebase_source_candidate(candidate, reclaimed))
    suffix = [
        record for record in candidate["outbox"]["records"]
        if record["seq"] > reclaimed["outbox"]["enqueued_seq"]
    ]
    new_plans = [
        plan for plan in candidate["outbox"].get("plans", [])
        if plan["plan_id"] not in {existing["plan_id"] for existing in current["outbox"].get("plans", [])}
    ]
    candidate["outbox"] = deepcopy(reclaimed["outbox"])
    if new_plans:
        candidate["outbox"].update(version=4, completed_seq=candidate["outbox"].get("completed_seq", candidate["outbox"]["baseline_seq"]))
        candidate["outbox"].setdefault("plans", []).extend(new_plans)
    candidate["outbox"]["records"].extend(suffix)
    candidate["outbox"]["enqueued_seq"] = candidate["processed_seq"]
    save_event_journal(candidate, admitting=True)
    return candidate


def _export_history_seen(journal: dict) -> set[int]:
    """Ошибка совместимого экспорта не меняет авторитет журнала."""
    seen = _journal_seen(journal)
    try:
        save_seen_ids(seen)
    except Exception:
        log.warning("История: экспорт seen_ids недоступен; журнал сохранён.")
    return seen


async def check_and_notify(bot: Bot, seen_ids: set[int], cur: dict | None) -> tuple[set[int], dict]:
    """Принять полный батч до любых отправок, затем обработать локальную очередь."""
    try:
        return await _check_history_journal(bot)
    except _HistoryAttemptChanged:
        log.info("История: restore или изменение checkpoint остановили старую попытку.")
        async with restorable_state_transaction():
            journal, cur = _history_state()
        return _journal_seen(journal) if journal is not None else set(), cur


async def _check_history_journal(bot: Bot) -> tuple[set[int], dict]:
    async with restorable_state_transaction():
        journal, cur = _history_state()
        generation = restorable_restore_generation()
        legacy = load_legacy_seen_ids() if journal is None else None
    if journal is None and legacy is not None:
        journal, cur = await _initialize_history_journal(legacy, generation)
    elif journal is not None and PROJECTION_KEY not in cur:
        journal, cur = await _initialize_history_journal(set(), generation)
    if journal is not None and len(journal_json(journal).encode("utf-8")) + progress_reserve(journal) >= JOURNAL_WARN_BYTES:
        await _journal_diagnostic(bot, capacity=True)
    journal, cur = await _drain_history_journal(bot, expected_generation=generation)
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        published_journal, cur = _history_state()
        if published_journal != journal and not _same_history_authority(published_journal, journal, cur):
            raise _HistoryAttemptChanged
        journal = published_journal
    seen = _journal_seen(journal) if journal is not None else set()
    if journal is None or not journal["baseline_initialized"]:
        async with aiohttp.ClientSession() as session:
            entries = await fetch_history(session)
        if entries is None:
            return seen, cur
        journal, cur = await _initialize_history_journal({entry["id"] for entry in entries}, generation)
        return _export_history_seen(journal), cur
    return await _acquire_history_pages(bot, journal, generation)


async def _publish_history_candidate(expected: dict, candidate: dict, generation: int) -> tuple[dict, dict]:
    """Публиковать только продолжение той же authority и restore generation."""
    async with restorable_state_transaction():
        if restorable_restore_generation() != generation:
            raise _HistoryAttemptChanged
        current, cur = _history_state()
        if not _same_history_authority(current, expected, cur):
            raise _HistoryAttemptChanged
        if candidate != expected:
            candidate = deepcopy(rebase_source_candidate(candidate, current))
            if current.get("outbox") is not None:
                candidate["outbox"] = deepcopy(current["outbox"])
            candidate = _save_history_progress(current, candidate, generation, cur=cur)
        else:
            candidate = current
        return candidate, cur


def _stage_history_page(state: dict, entries: list[dict], journal: dict) -> None:
    """Сохранить первую семантику ID без приёма staged записей в журнал."""
    baseline = set(journal["baseline_ids"])
    by_id = {event["history_id"]: event for event in journal["events"] + state["staged"]}
    compact_ids = dict(journal.get("source_base", {}).get("ids", []))
    observed_at = _utcnow().replace(tzinfo=timezone.utc).isoformat()
    conflicts = 0

    for entry in entries:
        history_id = entry["id"]
        if history_id in baseline or history_id in compact_ids and compact_ids[history_id] is None:
            continue
        try:
            event = normalize_history_event(entry, observed_at)
            fingerprint = semantic_hash(event)
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError, UnicodeError):
            if history_id in by_id or history_id in compact_ids:
                conflicts += 1
                continue
            raise EventJournalStateError("normalization_failed") from None
        if history_id in compact_ids:
            if compact_ids[history_id] != fingerprint:
                conflicts += 1
        elif history_id in by_id:
            if semantic_hash(by_id[history_id]) != fingerprint:
                conflicts += 1
        else:
            event["seq"] = len(state["staged"]) + 1
            state["staged"].append(event)
            by_id[history_id] = event
    if conflicts:
        log.warning("История: конфликт семантики повторных ID (%d); первые записи сохранены.", conflicts)


async def _acquire_history_pages(bot: Bot, journal: dict, generation: int) -> tuple[set[int], dict]:
    """Ограниченный связный сбор; только полный батч получает processing seq."""
    seen = _journal_seen(journal)
    previous = journal.get("catchup")
    state = resume_acquisition(previous) if previous is not None else new_acquisition()
    async with aiohttp.ClientSession() as session:
        for _ in range(_HISTORY_CATCHUP_MAX_PAGES):
            page = state["page"]
            entries = await fetch_history(session, page=page)
            if entries is not None and (
                not isinstance(entries, list) or len(entries) > HISTORY_PAGE_LIMIT + 1
                or any(not isinstance(entry, dict) or type(entry.get("id")) is not int for entry in entries)
            ):
                entries = None
            if entries is None:
                # Не сохранять временный rewind после неудачного запроса:
                # повторные ошибки должны оставлять последний checkpoint.
                # Первая ошибка создаёт пустую отметку неполноты, чтобы
                # ротация не закрыла квартал до проверки истории.
                candidate = journal if journal.get("catchup") is not None else {**journal, "version": max(2, journal["version"]), "catchup": state}
                candidate, cur = await _publish_history_candidate(journal, candidate, generation)
                log.warning("История: страница %d недоступна; незавершённый сбор сохранён.", page)
                return seen, cur
            connected, complete = advance_acquisition(
                state, [entry["id"] for entry in entries], seen, HISTORY_PAGE_LIMIT,
            )
            if connected:
                _stage_history_page(state, entries, journal)
            candidate = deepcopy(journal)
            if complete:
                for event in sorted(state["staged"], key=lambda value: value["history_id"]):
                    event = deepcopy(event)
                    event["seq"] = event_count(candidate) + 1
                    candidate["events"].append(event)
                if state["staged"] or previous is not None or journal.get("catchup") is not None:
                    candidate.update(version=max(2, journal["version"]), catchup=None)
                candidate, cur = await _publish_history_candidate(journal, candidate, generation)
                if candidate == journal:
                    return seen, cur
                if len(journal_json(candidate).encode("utf-8")) + progress_reserve(candidate) >= JOURNAL_WARN_BYTES:
                    await _journal_diagnostic(bot, capacity=True)
                journal, cur = await _drain_history_journal(bot, expected_generation=generation)
                return _export_history_seen(journal), cur
            candidate.update(version=max(2, journal["version"]), catchup=deepcopy(state))
            candidate, cur = await _publish_history_candidate(journal, candidate, generation)
            journal = candidate
            if len(journal_json(journal).encode("utf-8")) + progress_reserve(journal) >= JOURNAL_WARN_BYTES:
                await _journal_diagnostic(bot, capacity=True)
    log.warning("История: за %d страниц не найдена известная граница; сбор продолжится в следующем цикле.", _HISTORY_CATCHUP_MAX_PAGES)
    return seen, cur


def _should_full_sync(last_full_sync: float | None, now: float, interval: float) -> bool:
    """Пора ли пересинкивать stats_all: ещё ни разу успешно в этой сессии
    (last_full_sync is None ⇒ ретраим каждый цикл, пока не выйдет) либо с
    последнего успешного синка прошло больше interval секунд."""
    return last_full_sync is None or (now - last_full_sync) >= interval


async def _notify_profile_privacy_owner(
    bot: Bot,
    last_notify_at: float | None,
) -> float | None:
    """Шлёт owner-only диагностику с общим интервалом фоновых ошибок."""
    now = time.monotonic()
    if (
        last_notify_at is not None
        and now - last_notify_at < ERROR_NOTIFY_INTERVAL
    ):
        return last_notify_at

    try:
        await bot.send_message(
            OWNER_ID,
            _profile_privacy_owner_text(),
            parse_mode=ParseMode.HTML,
        )
    except Exception as notify_error:
        log.exception(
            "Не удалось отправить владельцу диагностику приватности: %s",
            notify_error,
        )
    return now


async def polling_loop(bot: Bot) -> None:
    """
    Бесконечный цикл проверки каждые CHECK_INTERVAL секунд.

    Первый запуск (seen_ids.json не существует):
      — бот молча запоминает все текущие ID из истории и избранного
      — старые события истории и избранного не рассылаются
      — с этого момента бот следит только за НОВЫМИ событиями
    """
    seen_ids  = load_seen_ids()
    seen_favs = load_seen_favourites()
    try:
        cur = await _load_stats_current_transactional()
    except QuarterDeliveryStateError as error:
        cur = None
        await _quarter_state_diagnostic(bot, error)
    log.info(
        "Бот запущен. Отображаемое имя: %s | Подписчиков: %d | Виденных ID: %d | Интервал: %d сек.",
        DISPLAY_NAME, len(load_subscribers()), len(seen_ids), CHECK_INTERVAL,
    )

    last_error_notify_at: float | None = None
    privacy_error: ProfilePrivacyError | None = None
    pending_seen_ids: set[int] | None = None
    pending_seen_favs: set[str] | None = None
    startup_generation = restorable_restore_generation()
    stats_all = load_stats_all()
    synced_ok = False

    # boot-throttle: одна общая ClientSession на все стартовые фетчи (анти-429),
    # фиксированные паузы между фазами; избранное тянем ОДИН раз и переиспользуем.
    async with aiohttp.ClientSession() as session:
        try:
            if cur is not None:
                try:
                    async with restorable_state_transaction():
                        startup_journal, cur = _history_state()
                        startup_generation = restorable_restore_generation()
                        legacy = load_legacy_seen_ids() if startup_journal is None else None
                    if startup_journal is None and legacy is not None:
                        pending_seen_ids = legacy
                    elif startup_journal is None or not startup_journal["baseline_initialized"]:
                        entries = await fetch_history(session)
                        if entries is not None:
                            pending_seen_ids = {e["id"] for e in entries}
                    elif PROJECTION_KEY not in cur:
                        pending_seen_ids = set()
                except EventJournalStateError:
                    cur = None
                    await _journal_diagnostic(bot)
                except QuarterDeliveryStateError as error:
                    cur = None
                    await _quarter_state_diagnostic(bot, error)
            await asyncio.sleep(BOOT_PHASE_DELAY)

            # Избранное фетчим ОДИН раз: для baseline и sync (fav=).
            favourites = await fetch_favourites(session)
            if not seen_favs:
                log.info("Инициализируем избранное без отправки сообщений.")
                if favourites is None:
                    log.warning(
                        "Не удалось получить избранное при инициализации — "
                        "пропускаем, повторим на следующем цикле."
                    )
                else:
                    pending_seen_favs = {
                        f"{category}_{item['id']}"
                        for category in _FAV_CATEGORIES
                        for item in (favourites.get(category) or [])
                        if item.get("id") is not None
                    }
            await asyncio.sleep(BOOT_PHASE_DELAY)

            # Сохранять baseline можно только после всех стартовых сетевых фаз:
            # privacy failure одного endpoint отменяет весь стартовый результат.
            log.info("Синхронизируем статистику за всё время (stats_all)...")
            try:
                stats_all, synced_ok = await sync_stats_all(
                    session=session,
                    fav=favourites,
                )
            except ProfilePrivacyError:
                raise
            except Exception as e:
                log.exception("Не удалось синхронизировать stats_all при старте: %s", e)
            await asyncio.sleep(BOOT_PHASE_DELAY)
            await _refresh_achievements(bot, session=session)
        except ProfilePrivacyError as error:
            privacy_error = error
            log.warning(
                "На старте обнаружен закрытый профиль (%s); "
                "baseline и статистика не продвигаются.",
                error.endpoint,
            )

    if privacy_error is None:
        if pending_seen_ids is not None:
            try:
                journal, cur = await _initialize_history_journal(pending_seen_ids, startup_generation)
                seen_ids = _export_history_seen(journal)
            except _HistoryAttemptChanged:
                cur = None
            except EventJournalStateError:
                cur = None
                await _journal_diagnostic(bot)
            except QuarterDeliveryStateError as error:
                cur = None
                await _quarter_state_diagnostic(bot, error)
        if pending_seen_favs is not None:
            seen_favs = pending_seen_favs
            save_seen_favourites(seen_favs)
            log.info("Инициализировано %d записей избранного.", len(seen_favs))
    else:
        last_error_notify_at = await _notify_profile_privacy_owner(
            bot,
            last_error_notify_at,
        )

    # Метка последнего успешного полного синка (monotonic). None ⇒ в этой
    # сессии ещё не синкнулись успешно — цикл будет ретраить каждый раз.
    last_full_sync = time.monotonic() if synced_ok else None
    if synced_ok:
        mark_full_sync_success()

    # Если квартал успел смениться пока бот не работал — ротируем и шлём отчёт.
    if privacy_error is None and cur is not None:
        try:
            # Готовая baseline не доказывает, что после простоя нет длинного
            # хвоста. Новый квартал ждёт первой проверки; frozen pending живёт.
            async with restorable_state_transaction():
                startup_ready = load_event_journal() is None or cur.get(_PENDING_QUARTER_DELIVERY) is not None
            if startup_ready:
                cur = await rotate_quarter_if_needed(bot, cur, stats_all, resync=False)
        except QuarterDeliveryStateError as error:
            cur = None
            await _quarter_state_diagnostic(bot, error)
        except Exception as e:
            log.exception("Ошибка ротации квартала при старте: %s", e)

    try:
        await _backup_after_subscription(bot)
        if cur is not None:
            cur = await _weekly_backup_if_due(bot, cur)
    except Exception as e:
        log.exception("Ошибка automatic backup при старте: %s", e)

    while True:
        try:
            await _refresh_achievements(bot)
            log.info("Проверяем историю и избранное...")
            history_available = True
            try:
                history_generation = restorable_restore_generation()
                seen_ids, cur = await check_and_notify(bot, seen_ids, cur)
                history_available = restorable_restore_generation() == history_generation
            except EventJournalStateError as error:
                history_available = False
                await _journal_diagnostic(bot, capacity=str(error) == "journal_capacity")
                cur = await _load_stats_current_transactional()
            # Избранное фетчим ОДИН раз за цикл и переиспользуем — в уведомлениях
            # и в ресинке stats_all (fav=), как на старте. Дедуп убирает второй
            # фетч избранного внутри sync_stats_all → на цикл 1 запрос вместо 2.
            async with aiohttp.ClientSession() as fav_session:
                cycle_favourites = await fetch_favourites(fav_session)
            seen_favs, _  = await check_and_notify_favourites(
                bot, seen_favs, favourites=cycle_favourites,
            )

            # Периодический (и ретрай-после-неудачного-старта) ресинк stats_all,
            # чтобы сбой одного запроса не оставлял статистику протухшей/пустой
            # до перезапуска. Новая/битая мета загружается как correctness-работа,
            # устаревшая — в фиксированном maintenance-бюджете. save_stats_all
            # обновляет кэш, поэтому ротация ниже видит свежие данные.
            if _should_full_sync(last_full_sync, time.monotonic(), FULL_SYNC_INTERVAL):
                try:
                    _, synced_ok = await sync_stats_all(fav=cycle_favourites)
                    if synced_ok:
                        last_full_sync = time.monotonic()
                        mark_full_sync_success()
                    else:
                        log.warning("stats_all: ресинк не удался (429?), повторим в следующем цикле.")
                except ProfilePrivacyError:
                    raise
                except Exception as e:
                    log.exception("stats_all: ресинк в цикле упал: %s", e)

            # Проверяем смену квартала (раз в цикл, дёшево).
            # Внутри — защита last_report_sent от повторной отправки.
            if history_available:
                cur = await rotate_quarter_if_needed(bot, cur, load_stats_all())

            # Subscription pending имеет приоритет над weekly fallback.
            await _backup_after_subscription(bot)

            # Еженедельный авто-бэкап использует общий durable timestamp.
            cur = await _weekly_backup_if_due(bot, cur)

            heartbeat()  # отметить успешный цикл для healthcheck-watchdog
            log.info("Следующая проверка через %d мин.", CHECK_INTERVAL // 60)
        except asyncio.CancelledError:
            # Штатная отмена задачи — пробрасываем, не глушим
            raise
        except EventJournalStateError as error:
            cur = None
            await _journal_diagnostic(bot, capacity=str(error) == "journal_capacity")
            heartbeat()
        except QuarterDeliveryStateError as error:
            cur = None
            await _quarter_state_diagnostic(bot, error)
            heartbeat()
        except ProfilePrivacyError as error:
            log.warning(
                "Закрытый профиль обнаружен в фоновом цикле (%s); "
                "состояние сохранено без изменений.",
                error.endpoint,
            )
            last_error_notify_at = await _notify_profile_privacy_owner(
                bot,
                last_error_notify_at,
            )
            heartbeat()
        except Exception as e:
            log.exception("Непредвиденная ошибка в цикле проверки, продолжаем: %s", e)

            now = time.monotonic()
            if (
                last_error_notify_at is None
                or now - last_error_notify_at >= ERROR_NOTIFY_INTERVAL
            ):
                last_error_notify_at = now

                try:
                    error_text = str(e)
                    if len(error_text) > 1000:
                        error_text = error_text[:1000] + "..."

                    await bot.send_message(
                        OWNER_ID,
                        "⚠️ ShikiUpdatesBot: ошибка в цикле проверки.\n\n"
                        f"Тип: {type(e).__name__}\n"
                        f"Текст: {error_text}\n\n"
                        "Цикл не остановлен, следующая проверка будет позже.",
                    )
                except Exception as notify_error:
                    log.exception(
                        "Не удалось отправить уведомление владельцу об ошибке: %s",
                        notify_error,
                    )
        await _wait_and_dispatch_notifications(bot)


_NOTIFICATION_INTERVAL = 60


async def _refresh_achievements(bot: Bot, *, session=None) -> None:
    """Локальные сбои достижений не останавливают историю и бэкапы."""
    try:
        await synchronize_achievements(session=session)
    except AchievementStateError as error:
        await achievement_diagnostic(bot, error)
    except (asyncio.CancelledError, ProfilePrivacyError):
        raise
    except Exception as error:
        log.warning("Достижения: обновление пропущено (%s).", type(error).__name__)


async def _wait_and_dispatch_notifications(bot: Bot) -> None:
    """Обслуживать очередь в паузе, не перезапуская срок следующего acquisition."""
    deadline = time.monotonic() + CHECK_INTERVAL
    while True:
        started = time.monotonic()
        try:
            pending = await dispatch_notifications(bot)
        except Exception as error:
            log.warning("Уведомления: consumer приостановлен (%s).", type(error).__name__)
            await _journal_diagnostic(bot, delivery=True)
            pending = True
        try:
            achievement_pending = await dispatch_achievements(bot)
        except Exception as error:
            await achievement_diagnostic(bot, error)
            achievement_pending = True
        try:
            bot_achievement_pending = await dispatch_bot_achievements(bot)
        except Exception as error:
            await bot_achievement_diagnostic(bot, error)
            bot_achievement_pending = True
        pending = pending or achievement_pending or bot_achievement_pending
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if not pending:
            await asyncio.sleep(remaining)
            return
        # Даже после медленной порции отдаём управление event loop; уже
        # начатый bounded dispatch не отменяем по сроку acquisition.
        delay = min(remaining, max(1.0, _NOTIFICATION_INTERVAL - (time.monotonic() - started)))
        await asyncio.sleep(delay)
        if delay == remaining or time.monotonic() >= deadline:
            return


# ───────────────────────────────────────────────────────────────
#  ЗАПУСК ФОНОВОГО ЦИКЛА + ПРОБА ДОСТУПНОСТИ ВЛАДЕЛЬЦА (owner-gate)
# ───────────────────────────────────────────────────────────────

_polling_task: "asyncio.Task | None" = None


def _on_polling_done(task: "asyncio.Task") -> None:
    """Логируем, если polling_loop завершился неожиданно."""
    if task is _polling_task:
        set_polling_active(False)
        polling_stopped()
    if task.cancelled():
        log.warning("polling_loop: задача отменена.")
    elif exc := task.exception():
        log.critical(
            "polling_loop завершился с необработанной ошибкой: %s", exc, exc_info=exc,
        )


def start_polling_loop(bot: Bot) -> bool:
    """Идемпотентно запускает фоновый цикл. True — запустили сейчас, False — уже жив."""
    global _polling_task
    if _polling_task is not None and not _polling_task.done():
        return False
    try:
        _polling_task = asyncio.create_task(polling_loop(bot))
    except Exception:
        set_polling_active(False)
        polling_stopped()
        raise
    polling_started()
    set_polling_active(True)
    _polling_task.add_done_callback(_on_polling_done)
    return True


def _build_startup_text() -> str:
    """Стартовый health-снапшот для owner-gate со счётчиком достижений.
    При ошибке сборки остаётся короткий сигнал со статусом достижений:
    проба доставки не должна падать из-за кривого таймстемпа. Все источники —
    локальные загрузчики (без сети); времена берутся от прошлого запуска, их
    протухлость и есть диагностика."""
    try:
        state = load_achievement_state()
        summary = achievement_summary(None if state is None else state["snapshot"])
    except Exception:
        summary = achievement_summary(None, invalid=True)
    try:
        stats_all = load_stats_all()
        text = build_startup_snapshot(
            display_name=DISPLAY_NAME,
            shiki_user=SHIKI_USER,
            check_interval_sec=CHECK_INTERVAL,
            subscriber_count=len(load_subscribers()),
            seen_ids_count=len(load_seen_ids()),
            seen_favs_count=len(load_seen_favourites()),
            stats_updated_at=stats_all.get("updated_at"),
            last_backup_at=load_subscription_backup_state().get("last_backup_at"),
        )
        return text + "\n\n" + summary
    except Exception as e:
        log.warning("Не удалось собрать стартовый снапшот, шлём голый пинг: %s", e)
        return "🟢 Бот запущен\n\n" + summary


async def probe_owner_and_start(bot: Bot) -> None:
    """Проверка доступности владельца. Шлёт '🟢 Бот запущен' — пробу аварийного
    канала + легитимный сигнал рестарта (без дебаунса). Доставилось → стартуем
    фоновый цикл; не доставилось (владелец заблокировал бота / TelegramForbiddenError
    и т.п.) → WARNING, цикл НЕ стартуем. Апдейт-поллинг (dp.start_polling) жив всегда:
    бот отвечает на команды, владелец /start добудит цикл без рестарта контейнера."""
    text = _build_startup_text()
    register_achievement_startup(0, text)
    try:
        sent = await bot.send_message(
            OWNER_ID,
            text,
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        log.warning(
            "Владелец недоступен при старте (%s: %s) — фоновый цикл не запущен. "
            "Разбудить: владелец шлёт /start.", type(e).__name__, e,
        )
        return
    message_id = getattr(sent, "message_id", None)
    if type(message_id) is int and message_id > 0:
        register_achievement_startup(message_id, text)
    if start_polling_loop(bot):
        log.info("Владелец на связи — фоновый цикл запущен.")


# ═══════════════════════════════════════════════════════════════
#  РЕЗЕРВНОЕ КОПИРОВАНИЕ (/backup) — ЭКСПОРТ / ИМПОРТ + АВТО-БЭКАП
# ═══════════════════════════════════════════════════════════════
#
#  Экспорт = zip всего DATA_DIR (минус *.tmp-огрызки _atomic_write).
#  Импорт  = recovery-набор журнала и квартала, политики, подписчики,
#            факты, настройки и quarters/* (точный whitelist — в backup).
#            всё прочее в архиве намеренно отбрасывается — seen_ids,
#            seen_favourites и stats_all служат экспортными проекциями/кешами.
#            Асимметрия экспорт(всё)/импорт(бел.список)
#            сознательная: архив — и страховка состояния, и зонд внутрь
#            эфемерного контейнера (apply.build без тома на /data).
#  Доставка — всегда владельцу (OWNER_ID); в subscribers лежат chat_id.


# Бэкап при остановке (SIGTERM-триггер): дополняет событийные бэкапы, ловит
# «последнюю милю» перед смертью контейнера на редеплое. Дебаунс — не слать,
# если только что уже бэкапили; короткий таймаут — лучше не успеть, чем зависнуть.

# Файлы DATA_DIR, которые восстанавливаем при импорте (см. асимметрию выше).
# Каталог снапшотов кварталов: разрешаем quarters/<period>.json.


class BackupStates(StatesGroup):
    waiting_import_file = State()   # ждём .zip-архив от владельца


class FactsStates(StatesGroup):
    waiting_upload_file = State()   # ждём facts.json от владельца
    waiting_apply_confirmation = State()  # preview уже показан


def _backup_menu_kb() -> InlineKeyboardMarkup:
    """Инлайн-меню /backup: резервная копия, полный экспорт и импорт."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💾 Скачать копию", callback_data="backup:recovery"),
        ],
        [InlineKeyboardButton(text="🧰 Скачать для диагностики", callback_data="backup:export")],
        [InlineKeyboardButton(text="📥 Восстановить из архива", callback_data="backup:import")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="backup:close")],
    ])


async def cmd_backup(message: Message) -> None:
    """Меню резервного копирования для владельца в личном чате."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("🔒 Резервное копирование доступно только в личном чате с ботом.")
        return
    # Отправляем ОТВЕТОМ на команду (reply): у меню появляется reply_to_message
    # = само сообщение /backup, и кнопка ❌ Закрыть удалит заодно и команду.
    await message.reply(
        main_menu.owner_backup_view().text,
        reply_markup=_backup_menu_kb(),
        parse_mode=ParseMode.HTML,
    )


async def _send_backup_export(bot: Bot, chat_id: int, *, full_export: bool = True) -> None:
    """Выполнить ручную выгрузку, не подтверждая автоматические обязательства."""
    label = "Архив для диагностики" if full_export else "Резервная копия для восстановления"
    caption = (
        f"💾 {label}.\n"
        f"Подписчиков: <b>{len(load_subscribers())}</b>\n\n{BACKUP_TAG}"
    )
    try:
        sent = await send_backup(bot, caption, full_export=full_export)
    except BackupLimitError as e:
        await bot.send_message(chat_id, f"❌ Архив для диагностики не создан: {e}.")
        return
    if not sent:
        await bot.send_message(
            chat_id,
            "❌ Не удалось собрать/отправить архив — см. логи.",
        )


async def backup_export_cb(callback: CallbackQuery, *, full_export: bool = True) -> None:
    """Собрать архив после проверки владельца и личного чата, убрать меню."""
    if (
        callback.from_user is None
        or callback.message is None
        or isinstance(callback.message, InaccessibleMessage)
        or not _menu_owner_allowed(callback.from_user.id, callback.message.chat.type)
    ):
        await callback.answer("🚫 Только для владельца в личном чате.", show_alert=True)
        return
    await callback.answer("Собираю архив...")
    bot, chat_id = callback.message.bot, callback.message.chat.id
    await _safe_delete(bot, chat_id, callback.message.message_id)
    await _send_backup_export(bot, chat_id, full_export=full_export)


async def backup_recovery_cb(callback: CallbackQuery) -> None:
    """Кнопка копии использует общий сценарий с проверкой владельца и личного чата."""
    await backup_export_cb(callback, full_export=False)


async def _begin_backup_import(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Войти в существующий FSM ожидания ZIP с заданной навигацией."""
    try:
        prompt = await _edit_main_menu_content(
            callback.message,
            "📥 Пришли <b>.zip</b>-архив бэкапа (как файл-документ).\n\n"
            "Возьму из него только нужное — список блокировок, подписчиков, "
            "дополнительные факты, сведения о доступных обновлениях и данные "
            "текущего и завершённых кварталов. Лишнее в архиве не помешает, "
            "спокойно пропущу.\n\n/cancel — отмена",
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as e:
        log.warning("backup: не удалось открыть импорт: %s", e)
        await callback.answer(
            "Не удалось открыть импорт. Попробуй ещё раз.",
            show_alert=True,
        )
        return False
    await state.set_state(BackupStates.waiting_import_file)
    await state.update_data(prompt_msg_id=prompt.message_id)
    await callback.answer()
    return True


async def backup_import_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка «Импорт» — входим в FSM ожидания .zip-файла."""
    if (
        callback.from_user is None
        or callback.message is None
        or isinstance(callback.message, InaccessibleMessage)
        or not _menu_owner_allowed(callback.from_user.id, callback.message.chat.type)
    ):
        await callback.answer("🚫 Только для владельца в личном чате.", show_alert=True)
        return
    await _begin_backup_import(callback, state)


async def backup_close_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка «❌ Закрыть» — убираем меню и саму команду /backup. Тот же
    отработанный паттерн, что и ❌ Закрыть в /stats: меню отправлено reply'ем
    на команду, поэтому reply_to_message = сообщение /backup, и его тоже чистим."""
    if (
        callback.from_user is None
        or callback.message is None
        or isinstance(callback.message, InaccessibleMessage)
        or not _menu_owner_allowed(callback.from_user.id, callback.message.chat.type)
    ):
        await callback.answer("🚫 Только для владельца в личном чате.", show_alert=True)
        return
    await state.clear()   # защитно: Закрыть снимает любое повисшее FSM-состояние
    await callback.answer()
    await _cleanup_inline_menu(callback.message)


async def backup_receive(message: Message, state: FSMContext) -> None:
    """Принять .zip от владельца в личном чате, восстановить и отчитаться."""
    if message.from_user is None or not _menu_owner_allowed(message.from_user.id, message.chat.type):
        return
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".zip"):
        await message.answer("📎 Жду <b>.zip</b>-архив бэкапа. Или /cancel.",
                             parse_mode=ParseMode.HTML)
        return
    if not isinstance(doc.file_size, int) or doc.file_size > IMPORT_DOCUMENT_MAX_BYTES:
        await message.answer(
            "📦 Архив должен иметь известный размер не больше <b>20 МиБ</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    fsm = await state.get_data()
    await state.clear()
    prompt_id = fsm.get("prompt_msg_id")
    if prompt_id:
        await _safe_delete(message.bot, message.chat.id, prompt_id)

    try:
        buf = io.BytesIO()
        await message.bot.download(doc, destination=buf)
        raw = buf.getvalue()
    except Exception as e:
        log.warning("backup_receive: не удалось скачать архив: %s", e)
        await message.answer(
            "❌ Не удалось скачать архив. Попробуй ещё раз.",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        result = await restore_backup_zip(raw)
    except ValueError as e:
        log.warning("backup_receive: архив не восстановлен: %s", e)
        await message.answer(
            "❌ Архив не восстановлен. Проверь формат и целостность файла.",
            parse_mode=ParseMode.HTML,
        )
        return

    restored, skipped = result["restored"], result["skipped"]
    lines = [f"✅ Восстановлено файлов: <b>{len(restored)}</b>"]
    lines += [f"  • <code>{h(n)}</code>" for n in restored]
    if "subscribers.json" in restored:
        lines.append(f"\n👥 Подписчиков теперь: <b>{len(load_subscribers())}</b>")
    if "update_state.json" in restored:
        lines.append("\n🔄 Сведения о доступных обновлениях восстановлены.")
    if "blocked_users.json" in restored:
        lines.append("\n🚫 Список блокировок восстановлен.")
    if "facts.json" in restored:
        lines.append("\n💡 Дополнительный банк фактов восстановлен и активирован.")
    if FEEDBACK_FILE_NAME in skipped:
        lines.append("\n⚠️ Отклики подписчиков не восстановлены: файл в архиве повреждён или недоступен.")
    if skipped:
        lines.append(f"\n⏭️ Пропущено (вне белого списка/битые): {len(skipped)}")
    await _safe_delete(message.bot, message.chat.id, message.message_id)
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


# ═══════════════════════════════════════════════════════════════
#  УПРАВЛЕНИЕ ДОПОЛНИТЕЛЬНЫМ БАНКОМ ФАКТОВ
# ═══════════════════════════════════════════════════════════════


def _facts_status_text(
    snapshot: FactBankSnapshot,
    *,
    notice: str | None = None,
) -> str:
    """Показать владельцу активный состав и состояние внешнего файла."""
    if snapshot.file_state == FACT_FILE_MISSING:
        file_state = "⚪ файл ещё не создан; работает базовый банк"
    elif snapshot.file_state == FACT_FILE_INVALID:
        file_state = "🔴 файл не читается или повреждён; работает базовый банк"
    else:
        file_state = "🟢 файл корректен"
    version = h(snapshot.bank_version) if snapshot.bank_version else "—"
    prefix = f"{notice}\n\n" if notice else ""
    return (
        f"{prefix}💡 <b>Банк фактов</b>\n\n"
        f"Встроенных: <b>{len(snapshot.base_facts)}</b>\n"
        f"Дополнительных: <b>{len(snapshot.additional_facts)}</b>\n"
        f"Всего активно: <b>{len(snapshot.facts)}</b>\n"
        f"Версия дополнения: <code>{version}</code>\n\n"
        f"{file_state}"
    )


def _facts_menu_keyboard(snapshot: FactBankSnapshot) -> InlineKeyboardMarkup:
    """Собрать скрытое owner-only меню без кнопки очистки пустого банка."""
    rows = [[InlineKeyboardButton(
        text="📤 Загрузить дополнительные",
        callback_data="facts:upload",
    )]]
    if snapshot.additional_facts:
        rows.append([InlineKeyboardButton(
            text="📥 Скачать дополнительные",
            callback_data="facts:download",
        )])
        rows.append([InlineKeyboardButton(
            text="🗑 Очистить дополнительные",
            callback_data=(
                f"{FACTS_ASK_CLEAR_CALLBACK_PREFIX}{snapshot.revision}"
            ),
        )])
    else:
        rows.append([InlineKeyboardButton(
            text="📄 Скачать пример facts.json",
            callback_data="facts:example",
        )])
    rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="facts:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _safe_facts_edit(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Обновить owner-menu, не превращая Telegram-сбой в сбой мутации."""
    try:
        return await message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as e:
        detail = str(e).casefold()
        if (
            "message is not modified" in detail
            or "message to edit not found" in detail
        ):
            log.debug("facts: служебное сообщение уже не требует обновления: %s", e)
        else:
            log.warning("facts: Telegram не позволил обновить owner-menu: %s", e)
    except Exception as e:
        log.warning(
            "facts: не удалось обновить owner-menu (%s)",
            type(e).__name__,
        )
    return None


async def _facts_edit_status(
    message: Message | None,
    *,
    notice: str | None = None,
) -> FactBankSnapshot:
    """Перечитать файл и заменить текущее owner-menu актуальным статусом."""
    snapshot = reload_fact_bank()
    if message is not None:
        await _safe_facts_edit(
            message,
            _facts_status_text(snapshot, notice=notice),
            reply_markup=_facts_menu_keyboard(snapshot),
        )
    return snapshot


async def _open_facts_menu(
    message: Message,
    state: FSMContext,
    *,
    send,
) -> None:
    """Открыть существующее меню банка фактов через заданный transport."""
    await _discard_active_main_menu(message, state)
    await state.clear()
    snapshot = reload_fact_bank()
    await send(
        _facts_status_text(snapshot),
        parse_mode=ParseMode.HTML,
        reply_markup=_facts_menu_keyboard(snapshot),
    )


async def cmd_facts(message: Message, state: FSMContext) -> None:
    """Открыть скрытое меню управления дополнительными фактами."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return
    await _open_facts_menu(message, state, send=message.reply)


async def facts_upload_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Перевести owner-flow в ожидание полного JSON-кандидата."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    if callback.message is None:
        await callback.answer("Меню устарело. Отправь /facts ещё раз.", show_alert=True)
        return
    await state.set_state(FactsStates.waiting_upload_file)
    prompt = await _safe_facts_edit(
        callback.message,
        "📤 Пришли <b>JSON-файл</b> дополнительных фактов как документ. "
        "Имя может быть любым, расширение — <code>.json</code>.\n\n"
        "Сначала проверю весь файл и покажу изменения. Диск и активный банк "
        "поменяются только после кнопки «Применить».\n\n/cancel — отмена",
    )
    if prompt is None:
        await state.clear()
        await callback.answer(
            "Не удалось открыть меню. Отправь /facts ещё раз.",
            show_alert=True,
        )
        return
    await callback.answer()
    command = callback.message.reply_to_message
    command_msg_id = command.message_id if command is not None else None
    await state.update_data(
        prompt_msg_id=prompt.message_id,
        command_msg_id=command_msg_id,
    )


async def _reject_facts_upload(
    message: Message,
    state: FSMContext,
    text: str,
) -> None:
    """Удалить отклонённую попытку и переиспользовать один upload-промпт."""
    data = await state.get_data()
    await _safe_delete(message.bot, message.chat.id, message.message_id)
    prompt_id = data.get("prompt_msg_id")
    if isinstance(prompt_id, int) and prompt_id > 0:
        try:
            await message.bot.edit_message_text(
                text=text,
                chat_id=message.chat.id,
                message_id=prompt_id,
                parse_mode=ParseMode.HTML,
            )
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).casefold():
                return
            log.debug("facts: не удалось переиспользовать upload-промпт: %s", e)
        except Exception as e:
            log.warning(
                "facts: не удалось обновить upload-промпт (%s)",
                type(e).__name__,
            )
    fallback = await message.answer(text, parse_mode=ParseMode.HTML)
    await state.update_data(prompt_msg_id=fallback.message_id)


async def facts_receive(message: Message, state: FSMContext) -> None:
    """Проверить загруженный JSON и показать replacement-preview без мутации."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        return
    document = message.document
    if not document or not (document.file_name or "").casefold().endswith(".json"):
        await _reject_facts_upload(
            message,
            state,
            "📎 Жду файл-документ с расширением <code>.json</code>. Или /cancel.",
        )
        return
    file_size = document.file_size
    if (
        isinstance(file_size, bool)
        or not isinstance(file_size, int)
        or file_size < 0
        or file_size > FACT_BANK_MAX_BYTES
    ):
        await _reject_facts_upload(
            message,
            state,
            "📦 JSON-файл должен иметь известный размер не больше "
            f"<b>{FACT_BANK_MAX_BYTES // 1024} КиБ</b>.",
        )
        return

    try:
        buffer = io.BytesIO()
        await message.bot.download(document, destination=buffer)
        candidate = parse_fact_bank_bytes(buffer.getvalue())
    except FactBankValidationError as e:
        await _reject_facts_upload(
            message,
            state,
            "❌ <b>Файл не прошёл проверку</b>\n\n"
            f"{h(str(e))}\n\nИсправь файл и пришли его снова. Или /cancel.",
        )
        return
    except Exception as e:
        log.warning("facts: не удалось скачать файл-кандидат: %s", e)
        await _reject_facts_upload(
            message,
            state,
            "❌ Не удалось скачать JSON-файл. Попробуй ещё раз. Или /cancel.",
        )
        return

    snapshot = reload_fact_bank()
    added, changed, removed = fact_bank_delta(candidate, snapshot)
    canonical = serialize_fact_bank(candidate)
    candidate_revision = fact_bank_candidate_revision(candidate)
    fsm = await state.get_data()
    command_msg_id = fsm.get("command_msg_id")
    prompt_id = fsm.get("prompt_msg_id")
    if prompt_id is not None:
        await _safe_delete(message.bot, message.chat.id, prompt_id)
    control_id = fsm.get("control_msg_id")
    if control_id is not None:
        await _safe_delete(message.bot, message.chat.id, control_id)
    await _safe_delete(message.bot, message.chat.id, message.message_id)
    await state.set_state(FactsStates.waiting_apply_confirmation)
    reply_parameters = (
        ReplyParameters(
            message_id=command_msg_id,
            allow_sending_without_reply=True,
        )
        if isinstance(command_msg_id, int) and command_msg_id > 0
        else None
    )
    preview = await message.answer(
        "🔎 <b>Предпросмотр замены</b>\n\n"
        f"Версия: <code>{h(candidate.bank_version or '—')}</code>\n"
        f"Фактов в кандидате: <b>{len(candidate.facts)}</b>\n\n"
        f"Добавится: <b>{added}</b>\n"
        f"Изменится: <b>{changed}</b>\n"
        f"Удалится: <b>{removed}</b>\n\n"
        "Применение полностью заменит текущий дополнительный банк.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="✅ Применить",
                callback_data=(
                    f"{FACTS_APPLY_CALLBACK_PREFIX}{snapshot.revision}:"
                    f"{candidate_revision}"
                ),
            ),
            InlineKeyboardButton(text="❌ Отмена", callback_data="facts:cancel"),
        ]]),
        reply_parameters=reply_parameters,
    )
    await state.update_data(
        prompt_msg_id=prompt_id,
        control_msg_id=preview.message_id,
        candidate_json=canonical,
        candidate_revision=candidate_revision,
        expected_revision=snapshot.revision,
    )


def _parse_facts_apply_callback(data: str) -> tuple[str, str] | None:
    """Разобрать hash-привязку preview к исходному и новому банкам."""
    if not data.startswith(FACTS_APPLY_CALLBACK_PREFIX):
        return None
    expected, separator, candidate = data.removeprefix(
        FACTS_APPLY_CALLBACK_PREFIX
    ).partition(":")
    if not separator or len(expected) != 16 or len(candidate) != 16:
        return None
    return expected, candidate


async def facts_apply_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Применить только всё ещё актуальный preview-кандидат."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    parsed = _parse_facts_apply_callback(callback.data or "")
    data = await state.get_data()
    if parsed is None or not data.get("candidate_json"):
        await callback.answer(
            "Это подтверждение уже недействительно. Отправь /facts ещё раз.",
            show_alert=True,
        )
        return
    expected_revision, candidate_revision = parsed
    if (
        data.get("expected_revision") != expected_revision
        or data.get("candidate_revision") != candidate_revision
    ):
        await callback.answer(
            "Это подтверждение устарело. Отправь /facts ещё раз.",
            show_alert=True,
        )
        return
    try:
        candidate = parse_fact_bank_bytes(data["candidate_json"].encode("utf-8"))
        if fact_bank_candidate_revision(candidate) != candidate_revision:
            raise FactBankValidationError("preview-кандидат изменился")
        snapshot = await publish_fact_bank(
            candidate,
            expected_revision=expected_revision,
        )
    except StaleFactBankError:
        await state.clear()
        await callback.answer(
            "Банк уже изменился. Открой /facts и проверь новое состояние.",
            show_alert=True,
        )
        await _facts_edit_status(
            callback.message,
            notice="⚠️ Подтверждение устарело; изменения не применены.",
        )
        return
    except (FactBankValidationError, OSError) as e:
        log.warning("facts: кандидат не опубликован: %s", e)
        await callback.answer(
            "Не удалось безопасно применить банк; прежний банк сохранён.",
            show_alert=True,
        )
        return

    await state.clear()
    await callback.answer("Дополнительный банк применён.")
    if callback.message is not None:
        await _safe_facts_edit(
            callback.message,
            _facts_status_text(snapshot, notice="✅ Дополнительный банк применён."),
            reply_markup=_facts_menu_keyboard(snapshot),
        )


async def facts_cancel_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Отменить upload/preview/clear и вернуться к актуальному статусу."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    await state.clear()
    await callback.answer("Отменено.")
    await _facts_edit_status(callback.message, notice="❌ Изменения отменены.")


async def facts_download_cb(callback: CallbackQuery) -> None:
    """Отправить текущий дополнительный банк в канонической форме."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    if callback.message is None:
        await callback.answer("Меню устарело. Отправь /facts ещё раз.", show_alert=True)
        return
    snapshot = reload_fact_bank()
    if not snapshot.additional_facts:
        await callback.answer(
            "Дополнительных фактов больше нет. Проверь состояние файла.",
            show_alert=True,
        )
        await _facts_edit_status(callback.message)
        return
    payload = canonical_active_fact_bank().encode("utf-8")
    if not await _claim_inline_menu(callback.message):
        await callback.answer(
            "Это меню уже обработано. Отправь /facts ещё раз.",
            show_alert=True,
        )
        return
    await callback.answer("Готовлю facts.json...")
    await callback.message.answer_document(
        BufferedInputFile(payload, filename="facts.json"),
        caption="💡 Канонический дополнительный банк фактов.",
        parse_mode=ParseMode.HTML,
    )


async def facts_example_cb(callback: CallbackQuery) -> None:
    """Отправить владельцу встроенный валидный пример дополнительного банка."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    if callback.message is None:
        await callback.answer("Меню устарело. Отправь /facts ещё раз.", show_alert=True)
        return
    try:
        example = parse_fact_bank_bytes(FACT_BANK_EXAMPLE_PATH.read_bytes())
        payload = serialize_fact_bank(example).encode("utf-8")
    except (FactBankValidationError, OSError) as e:
        log.error("facts: встроенный пример недоступен: %s", e)
        await callback.answer(
            "Пример facts.json недоступен в этой сборке.",
            show_alert=True,
        )
        return
    if not await _claim_inline_menu(callback.message):
        await callback.answer(
            "Это меню уже обработано. Отправь /facts ещё раз.",
            show_alert=True,
        )
        return
    await callback.answer("Готовлю пример facts.json...")
    await callback.message.answer_document(
        BufferedInputFile(payload, filename="facts.json"),
        caption=(
            "💡 Готовый пример из пяти фактов. Его можно отредактировать и "
            "загрузить через /facts."
        ),
        parse_mode=ParseMode.HTML,
    )


def _fact_count_word(count: int) -> str:
    """Выбрать русскую форму слова «факт» для указанного количества."""
    return russian_count_word(count, "факт", "факта", "фактов")


async def facts_ask_clear_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Первое нажатие очистки: показать единственное подтверждение с числом."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    data = callback.data or ""
    expected_revision = data.removeprefix(FACTS_ASK_CLEAR_CALLBACK_PREFIX)
    snapshot = reload_fact_bank()
    if expected_revision != snapshot.revision or not snapshot.additional_facts:
        await callback.answer(
            "Банк уже изменился. Открой /facts и проверь новое состояние.",
            show_alert=True,
        )
        await _facts_edit_status(callback.message)
        return
    await state.clear()
    await callback.answer()
    if callback.message is not None:
        count = len(snapshot.additional_facts)
        await _safe_facts_edit(
            callback.message,
            "🗑 <b>Очистить дополнительные факты?</b>\n\n"
            f"Будет удалено: <b>{count}</b>. Встроенные 50+6 останутся.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f"Да, удалить {count} {_fact_count_word(count)}",
                    callback_data=(
                        f"{FACTS_CONFIRM_CLEAR_CALLBACK_PREFIX}"
                        f"{snapshot.revision}"
                    ),
                )],
                [InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data="facts:cancel",
                )],
            ]),
        )


async def facts_confirm_clear_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Вторым и последним нажатием атомарно очистить дополнительный банк."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    expected_revision = (callback.data or "").removeprefix(
        FACTS_CONFIRM_CLEAR_CALLBACK_PREFIX
    )
    if len(expected_revision) != 16:
        await callback.answer("Подтверждение повреждено.", show_alert=True)
        return
    try:
        snapshot = await clear_fact_bank(expected_revision=expected_revision)
    except StaleFactBankError:
        await callback.answer(
            "Банк уже изменился. Очистка не выполнена.",
            show_alert=True,
        )
        await _facts_edit_status(callback.message)
        return
    except OSError as e:
        log.warning("facts: не удалось очистить дополнительный банк: %s", e)
        await callback.answer(
            "Не удалось безопасно очистить банк; прежний банк сохранён.",
            show_alert=True,
        )
        return
    await state.clear()
    await callback.answer("Дополнительные факты удалены.")
    if callback.message is not None:
        await _safe_facts_edit(
            callback.message,
            _facts_status_text(snapshot, notice="✅ Дополнительные факты удалены."),
            reply_markup=_facts_menu_keyboard(snapshot),
        )


async def facts_close_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Закрыть owner-menu и защитно сбросить его FSM."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await _cleanup_inline_menu(callback.message)


# ═══════════════════════════════════════════════════════════════
#  КОМАНДЫ БОТА
# ═══════════════════════════════════════════════════════════════

def _fact_keyboard(fact_id: str, *, initiator_id: int) -> InlineKeyboardMarkup:
    """Привязать обновление к показанному факту и инициатору команды."""
    return build_fact_keyboard(
        next_callback_data=(
            f"{_FACT_NEXT_CALLBACK_PREFIX}{initiator_id}:{fact_id}"
        ),
        share_query=build_fact_share_query(fact_id),
    )


def _fact_message_seed(initiator_id: int, message_id: int) -> str:
    """Собрать стабильное зерно выбора факта для конкретной команды."""
    return f"{initiator_id}\0{message_id}"


def _parse_fact_next_callback(data: str) -> tuple[int, str] | None:
    """Разобрать callback обновления и отклонить старый или поддельный формат."""
    if not data.startswith(_FACT_NEXT_CALLBACK_PREFIX):
        return None
    initiator_raw, separator, fact_id = data.removeprefix(
        _FACT_NEXT_CALLBACK_PREFIX
    ).partition(":")
    if not separator or not fact_id:
        return None
    try:
        initiator_id = int(initiator_raw)
    except ValueError:
        return None
    if initiator_id <= 0:
        return None
    return initiator_id, fact_id


async def cmd_fact(message: Message) -> None:
    """Показать публичный локальный факт без подписки и сетевых обращений."""
    if message.from_user is None:
        return
    initiator_id = message.from_user.id
    fact = select_fact(_fact_message_seed(initiator_id, message.message_id))
    await message.answer(
        build_fact_text(fact),
        parse_mode=ParseMode.HTML,
        reply_markup=_fact_keyboard(fact.id, initiator_id=initiator_id),
    )


async def fact_next_cb(callback: CallbackQuery) -> None:
    """Заменить показанный факт следующим и всегда подтвердить callback."""
    parsed = _parse_fact_next_callback(callback.data or "")
    if parsed is None:
        await callback.answer(
            "Этот факт устарел. Отправь /fact ещё раз.",
            show_alert=True,
        )
        return
    initiator_id, current_id = parsed
    sender_id = getattr(getattr(callback, "from_user", None), "id", None)
    if sender_id != initiator_id:
        await callback.answer(
            "Обновить этот факт может только тот, кто его запросил.",
            show_alert=True,
        )
        return
    try:
        fact = select_next_fact(current_id)
    except ValueError:
        await callback.answer(
            "Этот факт устарел. Отправь /fact ещё раз.",
            show_alert=True,
        )
        return

    await callback.answer()
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(
            build_fact_text(fact),
            parse_mode=ParseMode.HTML,
            reply_markup=_fact_keyboard(fact.id, initiator_id=initiator_id),
        )
    except TelegramBadRequest as e:
        log.warning(
            "fact: Telegram не позволил заменить сообщение (%s)",
            e,
        )


def _inline_limit_text() -> str:
    """Объяснение после перехода из кнопки исчерпанного inline-лимита."""
    return (
        "⏳ <b>Shikimori попросил сделать паузу</b>\n\n"
        "Минутный лимит запросов к Shikimori временно исчерпан. "
        "Бот приостановил новые поисковые запросы, чтобы сохранить запас для "
        "уведомлений, /status и остальных функций.\n\n"
        "Обычно поиск возобновляется меньше чем через минуту. Вернитесь к поиску и "
        "повторите запрос чуть позже."
    )


async def _answer_inline_access(inline_query: InlineQuery, status: str) -> bool:
    """Ответить на отклонённый inline-запрос; вернуть признак завершения."""
    if status == INLINE_ACCESS_ALLOWED:
        return False
    kwargs = {"cache_time": 0}
    if status != INLINE_ACCESS_BLOCKED:
        kwargs["button"] = InlineQueryResultsButton(
            text="Подписаться для поиска",
            start_parameter="inline_search",
        )
    await inline_query.answer([], **kwargs)
    return True


async def cmd_inline_search(inline_query: InlineQuery) -> None:
    """Развести публичные факты и доступный подписчикам поиск тайтлов."""
    user_id = inline_query.from_user.id
    try:
        fact_query = classify_fact_query(inline_query.query)
        if fact_query == FACT_QUERY_MATCH:
            if inline_query.offset:
                await inline_query.answer([], cache_time=0)
                return
            fact = fact_from_share_query(inline_query.query)
            if fact is None:
                fact = select_fact(f"{user_id}\0{inline_query.id}")
            await inline_query.answer(
                [build_fact_result(fact, page=1)],
                cache_time=0,
            )
            return
        if fact_query == FACT_QUERY_REJECT:
            await inline_query.answer([], cache_time=0)
            return

        status = inline_access_status(user_id)
        if await _answer_inline_access(inline_query, status):
            return
        actor = InlineActor(
            user_id=user_id,
            full_name=inline_query.from_user.full_name,
            username=inline_query.from_user.username,
        )

        query = parse_inline_query(inline_query.query)
        offset = inline_query.offset or ""
        generation: int | None = None
        if offset:
            if query is None:
                await inline_query.answer([], cache_time=0)
                return
            page = _inline_search_service.resolve_continuation(query, offset)
            if page is None:
                await inline_query.answer([], cache_time=0)
                return
        else:
            if query is None:
                _inline_search_service.invalidate_debounce(user_id)
                await inline_query.answer([], cache_time=0)
                return
            generation = await _inline_search_service.debounce(user_id)
            if generation is None:
                await inline_query.answer([], cache_time=0)
                return
            if not _inline_search_service.is_current(user_id, generation):
                await inline_query.answer([], cache_time=0)
                return
            page = 1

        def authorized() -> bool:
            return inline_access_status(user_id) == INLINE_ACCESS_ALLOWED

        current_status = inline_access_status(user_id)
        if current_status != INLINE_ACCESS_ALLOWED:
            await _answer_inline_access(inline_query, current_status)
            return
        try:
            search_page = await _inline_search_service.get_page(
                query,
                page,
                authorized=authorized,
                actor=actor,
            )
        except InlineSearchLimitExceeded as e:
            current_status = inline_access_status(user_id)
            if current_status != INLINE_ACCESS_ALLOWED:
                await _answer_inline_access(inline_query, current_status)
                return
            retry_after = max(1, math.ceil(e.retry_after))
            await inline_query.answer(
                [],
                cache_time=0,
                button=InlineQueryResultsButton(
                    text=f"⏳ Лимит Shikimori: повторите через {retry_after} с",
                    start_parameter="inline_search_limit",
                ),
            )
            return
        if search_page is None:
            await inline_query.answer([], cache_time=0)
            return
        if (
            generation is not None
            and not _inline_search_service.is_current(user_id, generation)
        ):
            await inline_query.answer([], cache_time=0)
            return

        bot_username = None
        try:
            bot_user = await inline_query.bot.me()
            bot_username = bot_user.username
        except Exception as e:
            log.warning(
                "inline-search: не удалось определить username бота (%s)",
                type(e).__name__,
            )

        rendered_results = []
        for item in search_page.items:
            try:
                rendered_results.append(
                    build_inline_result(
                        query.media_type,
                        item,
                        bot_username=bot_username,
                    )
                )
            except Exception as e:
                log.warning(
                    "inline-search: пропущена повреждённая карточка (%s)",
                    type(e).__name__,
                )
        fact_seed = (
            f"{user_id}\0{query.media_type}\0{query.title.casefold()}"
        )
        results = finalize_inline_results(
            rendered_results,
            page=page,
            fact_seed=fact_seed,
        )
        next_offset = ""
        if len(search_page.items) == SHIKIMORI_PAGE_SIZE:
            next_offset = _inline_search_service.issue_continuation(
                query,
                page=page + 1,
                preceding_expires_at=search_page.expires_at,
            )
        await inline_query.answer(
            results,
            cache_time=0,
            next_offset=next_offset,
        )
    except Exception as e:
        if isinstance(e, TelegramBadRequest):
            log.warning(
                "inline-search: Telegram отклонил результаты; "
                "отправляю безопасный пустой ответ: %s",
                e,
            )
        else:
            log.warning("inline-search: безопасный пустой ответ (%s)", type(e).__name__)
        try:
            await inline_query.answer([], cache_time=0)
        except Exception:
            log.debug("inline-search: Telegram не принял пустой ответ")


def _main_menu_state_is_active(value: object) -> bool:
    """Учесть объект State и строковое значение реального FSM storage."""
    return value == MainMenuStates.active or value == MainMenuStates.active.state


async def _cleanup_main_menu_messages(message: Message, data: dict) -> bool:
    """Удалить сообщения одной main-menu сессии в привязанном чате."""
    if data.get("main_menu_chat_id") != message.chat.id:
        return False
    found = False
    for key in ("main_menu_message_id", "main_menu_command_message_id"):
        message_id = data.get(key)
        if type(message_id) is int:
            found = True
            await _safe_delete(message.bot, message.chat.id, message_id)
    return found


async def _discard_active_main_menu(message: Message, state: FSMContext) -> bool:
    """Инвалидировать активную main-menu сессию и убрать её сообщения."""
    if not _main_menu_state_is_active(await state.get_state()):
        return False
    data = await state.get_data()
    await state.clear()
    await _cleanup_main_menu_messages(message, data)
    return True


def _menu_owner_allowed(user_id: object, chat_type: object) -> bool:
    """Проверить обе границы приватных инструментов владельца."""
    return user_id == OWNER_ID and chat_type == ChatType.PRIVATE


def _chat_is_subscribed(chat_id: int) -> bool:
    """Прочитать текущее состояние подписки без миграции или записи."""
    return chat_id in load_subscribers()


def _inline_search_allowed(
    user_id: int,
    subscribers: dict[int, str],
) -> bool:
    """Проверить единое личное право inline-поиска без storage I/O."""
    return user_id == OWNER_ID or user_id in subscribers


_BOT_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _shikimori_profile_url() -> str:
    """Собрать ссылку на настроенный профиль без HTML-представления."""
    username = quote(SHIKI_USER, safe="")
    return f"{SHIKI_BASE_URL.rstrip('/')}/{username}"


async def _private_inline_search_url(bot: Bot) -> str | None:
    """Получить private deep link либо безопасно оставить callback fallback."""
    try:
        bot_user = await bot.me()
    except Exception as e:
        log.debug(
            "main-menu: не удалось определить username бота: %s",
            type(e).__name__,
        )
        return None
    username = getattr(bot_user, "username", None)
    if not isinstance(username, str):
        return None
    username = username.removeprefix("@")
    if not _BOT_USERNAME_RE.fullmatch(username):
        return None
    return f"https://t.me/{username}?start=inline_search"


async def _main_menu_home_view(
    bot: Bot,
    chat_id: int,
    user_id: int,
    chat_type: object,
    *,
    notice: str | None = None,
) -> main_menu.MenuView:
    """Собрать home по chat-подписке и независимому личному entitlement."""
    subscribers = load_subscribers()
    subscribed = chat_id in subscribers
    inline_search_allowed = _inline_search_allowed(user_id, subscribers)
    private_chat = chat_type == ChatType.PRIVATE
    private_search_url = None
    if not private_chat and not inline_search_allowed:
        private_search_url = await _private_inline_search_url(bot)
    return main_menu.home_view(
        DISPLAY_NAME,
        _shikimori_profile_url(),
        subscribed=subscribed,
        owner_tools=_menu_owner_allowed(user_id, chat_type),
        inline_search_allowed=inline_search_allowed,
        private_chat=private_chat,
        private_search_url=private_search_url,
        notice=notice,
    )


async def _discard_active_flow_for_menu(
    message: Message,
    state: FSMContext | None,
) -> None:
    """Отменить прежний flow и убрать известные служебные сообщения."""
    await cancel_feedback_input(message)
    if state is None:
        return
    data = await state.get_data()
    await state.clear()
    chat_id = message.chat.id
    bound_chat = data.get("main_menu_chat_id")
    if bound_chat is not None and bound_chat != chat_id:
        return
    message_ids = {
        data.get("main_menu_message_id"),
        data.get("main_menu_command_message_id"),
        data.get("lists_menu_message_id"),
        data.get("pick_menu_message_id"),
        data.get("prompt_msg_id"),
        data.get("control_msg_id"),
    }
    message_ids.update(data.get("preview_msg_ids", []))
    for message_id in message_ids:
        if type(message_id) is int:
            await _safe_delete(message.bot, chat_id, message_id)


def _load_main_menu_artwork(view: main_menu.MenuView) -> str | BufferedInputFile | None:
    """Материализовать иллюстрацию или вернуть текстовый fallback."""
    cached = _main_menu_file_ids.get(view.artwork)
    if cached:
        return cached
    filename = main_menu.MAIN_MENU_ASSETS.get(view.artwork)
    if filename is None:
        log.warning("main-menu: неизвестная иллюстрация %s", view.artwork)
        return None
    content = _main_menu_artwork_bytes.get(filename)
    if content is None:
        path = MAIN_MENU_ASSET_DIR / filename
        try:
            content = path.read_bytes()
        except OSError as e:
            log.warning(
                "main-menu: не удалось прочитать иллюстрацию %s: %s",
                view.artwork,
                type(e).__name__,
            )
            return None
        if not content:
            log.warning("main-menu: иллюстрация %s пуста", view.artwork)
            return None
        _main_menu_artwork_bytes[filename] = content
    return BufferedInputFile(content, filename=filename)


def _remember_main_menu_file_id(artwork: str, message: Message) -> None:
    """Запомнить Telegram file_id после первой загрузки иллюстрации."""
    photos = getattr(message, "photo", None)
    if not isinstance(photos, (list, tuple)) or not photos:
        return
    file_id = getattr(photos[-1], "file_id", None)
    if isinstance(file_id, str) and file_id:
        _main_menu_file_ids[artwork] = file_id


def _main_menu_message_has_photo(message: Message) -> bool:
    """Определить реальное photo-сообщение без зависимости от mock-атрибутов."""
    photos = getattr(message, "photo", None)
    return isinstance(photos, (list, tuple)) and bool(photos)


def _main_menu_edit_is_not_modified(error: TelegramBadRequest) -> bool:
    """Распознать идемпотентный отказ Telegram для уже актуального меню."""
    return "message is not modified" in str(error).casefold()


async def _edit_main_menu_content(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Изменить инструкцию в caption или обычном текстовом сообщении."""
    try:
        if _main_menu_message_has_photo(message):
            return await message.edit_caption(
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        return await message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as e:
        if _main_menu_edit_is_not_modified(e):
            return message
        raise


async def _send_main_menu_view(
    message: Message,
    view: main_menu.MenuView,
) -> Message:
    """Ответить экраном с иллюстрацией либо полным текстовым fallback."""
    artwork = _load_main_menu_artwork(view)
    if artwork is None:
        return await message.reply(
            view.text,
            parse_mode=ParseMode.HTML,
            reply_markup=view.keyboard,
        )
    try:
        sent = await message.reply_photo(
            artwork,
            caption=view.caption,
            parse_mode=ParseMode.HTML,
            reply_markup=view.keyboard,
        )
    except TelegramBadRequest as e:
        _main_menu_file_ids.pop(view.artwork, None)
        log.warning(
            "main-menu: Telegram отклонил иллюстрацию %s: %s",
            view.artwork,
            e,
        )
        return await message.reply(
            view.text,
            parse_mode=ParseMode.HTML,
            reply_markup=view.keyboard,
        )
    _remember_main_menu_file_id(view.artwork, sent)
    return sent


async def _replace_main_menu_with_text(
    callback: CallbackQuery,
    state: FSMContext,
    view: main_menu.MenuView,
) -> Message:
    """Заменить photo-control полным текстовым экраном при отказе media."""
    data = await state.get_data()
    reply_parameters = None
    command_message_id = data.get("main_menu_command_message_id")
    if type(command_message_id) is int:
        reply_parameters = ReplyParameters(
            message_id=command_message_id,
            allow_sending_without_reply=True,
        )
    sent = await callback.message.bot.send_message(
        callback.message.chat.id,
        view.text,
        parse_mode=ParseMode.HTML,
        reply_markup=view.keyboard,
        reply_parameters=reply_parameters,
    )
    await _safe_delete(
        callback.message.bot,
        callback.message.chat.id,
        callback.message.message_id,
    )
    return sent


async def _edit_main_menu_view(
    callback: CallbackQuery,
    state: FSMContext,
    view: main_menu.MenuView,
) -> Message:
    """Переключить экран, сохранив media-режим текущей сессии."""
    if not _main_menu_message_has_photo(callback.message):
        try:
            return await callback.message.edit_text(
                view.text,
                parse_mode=ParseMode.HTML,
                reply_markup=view.keyboard,
            )
        except TelegramBadRequest as e:
            if _main_menu_edit_is_not_modified(e):
                return callback.message
            raise
    artwork = _load_main_menu_artwork(view)
    if artwork is None:
        return await _replace_main_menu_with_text(callback, state, view)
    try:
        sent = await callback.message.edit_media(
            media=InputMediaPhoto(
                media=artwork,
                caption=view.caption,
                parse_mode=ParseMode.HTML,
            ),
            reply_markup=view.keyboard,
        )
    except TelegramBadRequest as e:
        if _main_menu_edit_is_not_modified(e):
            return callback.message
        _main_menu_file_ids.pop(view.artwork, None)
        log.warning(
            "main-menu: Telegram отклонил иллюстрацию %s: %s",
            view.artwork,
            e,
        )
        return await _replace_main_menu_with_text(callback, state, view)
    _remember_main_menu_file_id(view.artwork, sent)
    return sent


async def _open_main_menu(
    message: Message,
    state: FSMContext | None,
    *,
    screen: str = "home",
    target_subscription: bool | None = None,
    origin: str = "start",
) -> None:
    """Открыть корень или подтверждение как одну session-bound FSM-сессию."""
    if message.from_user is None:
        await message.answer("⚠️ Не удалось определить отправителя команды.")
        return
    await _discard_active_flow_for_menu(message, state)
    try:
        if screen == "stats":
            target = None
            view = main_menu.stats_view()
        elif screen == "subscription":
            subscribed = _chat_is_subscribed(message.chat.id)
            target = bool(target_subscription)
            view = main_menu.subscription_view(
                subscribed=subscribed,
                target=target,
            )
        else:
            target = None
            view = await _main_menu_home_view(
                message.bot,
                message.chat.id,
                message.from_user.id,
                message.chat.type,
            )
    except Exception as e:
        log.error("main-menu: не удалось прочитать подписку: %s", e)
        await message.answer(
            "⚠️ Не удалось открыть меню: состояние подписки недоступно."
        )
        return
    try:
        control = await _send_main_menu_view(message, view)
    except Exception as e:
        log.warning("main-menu: не удалось открыть меню: %s", e)
        return
    if state is None:
        return
    await state.set_state(MainMenuStates.active)
    await state.update_data(
        main_menu_user_id=message.from_user.id,
        main_menu_chat_id=message.chat.id,
        main_menu_message_id=control.message_id,
        main_menu_command_message_id=message.message_id,
        main_menu_screen=screen,
        main_menu_origin=origin,
        main_menu_target_subscription=target,
    )


def _main_menu_known_state(value: object, screen: object) -> bool:
    """Связать разрешённое FSM-состояние с экраном главного меню."""
    if value in {
        MainMenuStates.active,
        MainMenuStates.active.state,
    }:
        return True
    if screen == "owner:backup:import":
        return value in {
            BackupStates.waiting_import_file,
            BackupStates.waiting_import_file.state,
        }
    if screen == "owner:broadcast:content":
        return value in {
            BroadcastStates.waiting_content,
            BroadcastStates.waiting_content.state,
        }
    return False


async def _main_menu_session(
    callback: CallbackQuery,
    state: FSMContext,
) -> dict | None:
    """Проверить инициатора, чат, control message и живую FSM-сессию."""
    if callback.message is None or isinstance(callback.message, InaccessibleMessage):
        await callback.answer(
            "Меню устарело. Отправь /start ещё раз.",
            show_alert=True,
        )
        return None
    data = await state.get_data()
    if not _main_menu_known_state(
        await state.get_state(),
        data.get("main_menu_screen"),
    ):
        await callback.answer(
            "Меню устарело. Отправь /start ещё раз.",
            show_alert=True,
        )
        return None
    sender_id = getattr(callback.from_user, "id", None)
    if sender_id != data.get("main_menu_user_id"):
        await callback.answer(
            "Это меню открыто другим пользователем.",
            show_alert=True,
        )
        return None
    if (
        data.get("main_menu_chat_id") != callback.message.chat.id
        or data.get("main_menu_message_id") != callback.message.message_id
    ):
        await callback.answer("Это меню уже неактивно.", show_alert=True)
        return None
    return data


async def _edit_main_menu(
    callback: CallbackQuery,
    state: FSMContext,
    view: main_menu.MenuView,
    *,
    screen: str,
    target_subscription: bool | None = None,
    origin: str | None = None,
) -> bool:
    """Безопасно заменить экран и только затем опубликовать переход FSM."""
    try:
        control = await _edit_main_menu_view(callback, state, view)
    except Exception as e:
        log.debug("main-menu: не удалось обновить экран: %s", e)
        await callback.answer(
            "Не удалось обновить меню. Попробуй ещё раз.",
            show_alert=True,
        )
        return False
    await state.set_state(MainMenuStates.active)
    updates = dict(
        main_menu_message_id=control.message_id,
        main_menu_screen=screen,
        main_menu_target_subscription=target_subscription,
        prompt_msg_id=None,
    )
    if origin is not None:
        updates["main_menu_origin"] = origin
    await state.update_data(**updates)
    await callback.answer()
    return True


async def _show_main_home(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    notice: str | None = None,
) -> None:
    """Вернуть session-bound меню в корень по текущей подписке."""
    try:
        view = await _main_menu_home_view(
            callback.message.bot,
            callback.message.chat.id,
            callback.from_user.id,
            callback.message.chat.type,
            notice=notice,
        )
    except Exception as e:
        log.error("main-menu: не удалось перечитать подписку: %s", e)
        await callback.answer("Состояние подписки недоступно.", show_alert=True)
        return
    await _edit_main_menu(
        callback,
        state,
        view,
        screen="home",
        origin="start",
    )


async def _finish_main_menu(
    callback: CallbackQuery,
    state: FSMContext,
) -> tuple[Bot, int]:
    """Инвалидировать сессию до best-effort очистки terminal action."""
    bot = callback.message.bot
    chat_id = callback.message.chat.id
    await state.clear()
    await callback.answer()
    await _cleanup_inline_menu(callback.message)
    return bot, chat_id


async def _confirmed_subscription_change(
    chat_id: int,
    name: str,
    *,
    subscribed: bool,
):
    """Изменить подписку и вернуть точный результат мутации."""
    mutation = await mutate_subscription(
        chat_id,
        name,
        subscribed=subscribed,
    )
    if not mutation.changed:
        return mutation
    action = "Новый подписчик" if subscribed else "Отписался"
    log.info(
        "%s: %s (chat_id=%d). Всего: %d.",
        action,
        name,
        chat_id,
        mutation.subscriber_count,
    )
    return mutation


async def _backup_after_confirmed_change(bot: Bot, mutation) -> None:
    """Запустить backup после ответа UI только для реального изменения."""
    if not mutation.changed:
        return
    try:
        await _backup_after_subscription(bot)
    except Exception as e:
        log.exception(
            "Не удалось обработать подписочный backup после подтверждения: %s",
            e,
        )


async def _deliver_main_report(
    callback: CallbackQuery,
    state: FSMContext,
    builder,
    *,
    label: str,
    disable_preview: bool = False,
) -> None:
    """Завершить меню и доставить существующий typed report."""
    bot, chat_id = await _finish_main_menu(callback, state)
    try:
        report = builder()
        if inspect.isawaitable(report):
            report = await report
    except QuarterDeliveryStateError as error:
        await _quarter_state_diagnostic(bot, error)
        if callback.from_user.id != OWNER_ID:
            await bot.send_message(chat_id, "⚠️ Статистика за текущий квартал временно недоступна.")
        return
    except Exception as e:
        log.error("main-menu: формирование %s: %s", label, e)
        await bot.send_message(
            chat_id,
            "⚠️ Не удалось сформировать отчёт, попробуй позже.",
        )
        return
    result = await deliver_report(
        bot,
        chat_id,
        report,
        disable_preview=disable_preview,
        notify_partial=True,
    )
    if not result.delivered:
        log.error(
            "main-menu: доставка %s остановлена после %d/%d частей: %s",
            label,
            result.delivered_units,
            result.total_units,
            result.error,
        )


async def _main_menu_subscription_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    data: dict,
    *,
    subscribed: bool,
) -> None:
    """Подтвердить ожидаемое состояние и обновить либо завершить меню."""
    if data.get("main_menu_screen") != "subscription":
        await callback.answer("Это действие уже неактивно.", show_alert=True)
        return
    if data.get("main_menu_target_subscription") is not subscribed:
        await callback.answer("Это действие уже неактивно.", show_alert=True)
        return
    if callback.message.chat.type == ChatType.PRIVATE:
        candidate_name = getattr(callback.from_user, "full_name", None)
    else:
        candidate_name = getattr(callback.message.chat, "title", None)
    name = (
        candidate_name
        if isinstance(candidate_name, str) and candidate_name.strip()
        else str(callback.message.chat.id)
    )
    try:
        mutation = await _confirmed_subscription_change(
            callback.message.chat.id,
            name,
            subscribed=subscribed,
        )
    except Exception as e:
        log.error("main-menu: подтверждение подписки: %s", e)
        await callback.answer(
            "Не удалось изменить подписку. Попробуй позже.",
            show_alert=True,
        )
        return
    if data.get("main_menu_origin") == "inline_search" and subscribed:
        await state.clear()
        await callback.answer()
        text = (
            "✅ Подписка оформлена. Можно вернуться к поиску."
            if mutation.changed
            else "☕ Подписка уже активна. Можно вернуться к поиску."
        )
        try:
            await _edit_main_menu_content(
                callback.message,
                text,
                reply_markup=main_menu.inline_return_keyboard(),
            )
        except Exception as e:
            log.debug("main-menu: не удалось завершить inline deep link: %s", e)
        await _cleanup_inline_command(callback.message)
        await _backup_after_confirmed_change(callback.message.bot, mutation)
        return
    if mutation.changed:
        notice = (
            "✅ Подписка оформлена."
            if subscribed
            else "✅ Подписка отключена. Остальные функции доступны как раньше."
        )
    else:
        notice = (
            "ℹ️ Подписка уже активна."
            if subscribed
            else "ℹ️ Подписка уже отключена."
        )
    await _show_main_home(callback, state, notice=notice)
    await _backup_after_confirmed_change(callback.message.bot, mutation)


async def main_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Оркестрировать меню без переноса доменной логики в navigation layer."""
    data = await _main_menu_session(callback, state)
    if data is None:
        return
    action = callback.data or ""
    screen = data.get("main_menu_screen")
    if action.startswith("menu:owner") and not _menu_owner_allowed(
        callback.from_user.id,
        callback.message.chat.type,
    ):
        await callback.answer(
            "Только для владельца в личном чате.",
            show_alert=True,
        )
        return

    if screen == "home":
        if action == "menu:close":
            await state.clear()
            await callback.answer()
            await _cleanup_inline_menu(callback.message)
            return
        if action == "menu:inline_search":
            try:
                inline_search_allowed = _inline_search_allowed(
                    callback.from_user.id,
                    load_subscribers(),
                )
            except Exception as e:
                log.error("main-menu: не удалось проверить inline-поиск: %s", e)
                await callback.answer(
                    "Состояние подписки недоступно.",
                    show_alert=True,
                )
                return
            if inline_search_allowed:
                await _show_main_home(
                    callback,
                    state,
                    notice="✅ Поиск уже доступен — нажми кнопку ещё раз.",
                )
                return
            if callback.message.chat.type != ChatType.PRIVATE:
                await callback.answer(
                    "Открой личный чат с ботом, чтобы оформить подписку.",
                    show_alert=True,
                )
                return
            await _edit_main_menu(
                callback,
                state,
                main_menu.subscription_view(
                    subscribed=False,
                    target=True,
                ),
                screen="subscription",
                target_subscription=True,
                origin="inline_search",
            )
            return
        if action == "menu:subscription":
            try:
                subscribed = _chat_is_subscribed(callback.message.chat.id)
            except Exception as e:
                log.error("main-menu: не удалось открыть подписку: %s", e)
                await callback.answer(
                    "Состояние подписки недоступно.",
                    show_alert=True,
                )
                return
            await _edit_main_menu(
                callback,
                state,
                main_menu.subscription_view(
                    subscribed=subscribed,
                    target=not subscribed,
                ),
                screen="subscription",
                target_subscription=not subscribed,
                origin="start",
            )
            return
        if action == "menu:stats":
            await _edit_main_menu(
                callback,
                state,
                main_menu.stats_view(),
                screen="stats",
            )
            return
        if action == "menu:achievements":
            await _deliver_main_report(
                callback, state, _achievement_report,
                label="achievements", disable_preview=True,
            )
            return
        if action == "menu:lists":
            await _edit_main_menu(
                callback,
                state,
                main_menu.lists_view(),
                screen="lists",
            )
            return
        if action == "menu:owner":
            await _edit_main_menu(
                callback,
                state,
                main_menu.owner_view(),
                screen="owner",
            )
            return
        if action == "menu:status":
            bot, chat_id = await _finish_main_menu(callback, state)
            await _send_status_to_chat(
                bot,
                chat_id,
                is_owner=callback.from_user.id == OWNER_ID,
            )
            return
        if action == "menu:favs":
            await _deliver_main_report(
                callback,
                state,
                _stats_report_favourites,
                label="favourites",
                disable_preview=True,
            )
            return
        if action == "menu:fact":
            bot, chat_id = await _finish_main_menu(callback, state)
            fact = select_fact(
                _fact_message_seed(
                    callback.from_user.id,
                    callback.message.message_id,
                )
            )
            await bot.send_message(
                chat_id,
                build_fact_text(fact),
                parse_mode=ParseMode.HTML,
                reply_markup=_fact_keyboard(
                    fact.id,
                    initiator_id=callback.from_user.id,
                ),
            )
            return
        if action == "menu:info":
            bot, chat_id = await _finish_main_menu(callback, state)
            await _send_info_to_chat(
                bot,
                chat_id,
                is_owner=callback.from_user.id == OWNER_ID,
            )
            return

    if screen == "subscription":
        if action == "menu:home":
            await _show_main_home(callback, state)
            return
        if action == "menu:subscription:confirm:on":
            await _main_menu_subscription_confirm(
                callback,
                state,
                data,
                subscribed=True,
            )
            return
        if action == "menu:subscription:confirm:off":
            await _main_menu_subscription_confirm(
                callback,
                state,
                data,
                subscribed=False,
            )
            return

    if screen == "stats":
        if action == "menu:home":
            await _show_main_home(callback, state)
            return
        for category in (*main_menu.LIST_MEDIA, "combined"):
            if action == f"menu:stats:{category}":
                await _edit_main_menu(
                    callback, state, main_menu.stats_period_view(category),
                    screen=f"stats:{category}",
                )
                return

    if isinstance(screen, str) and screen.startswith("stats:"):
        category, _, period = screen.removeprefix("stats:").partition(":")
        route = f"menu:stats:{category}"
        valid_category = category in main_menu.LIST_MEDIA or category == "combined"
        selected = None if category == "combined" else category
        if not period and valid_category:
            if action == "menu:stats":
                await _edit_main_menu(callback, state, main_menu.stats_view(), screen="stats")
                return
            if action in (f"{route}:current", f"{route}:all"):
                selected_period = action.rsplit(":", 1)[1]
                await _edit_main_menu(
                    callback, state, main_menu.stats_format_view(category, selected_period),
                    screen=f"stats:{category}:{selected_period}",
                )
                return
        if period in ("current", "all") and valid_category:
            current = period == "current"
            format_route = f"{route}:current" if current else route
            if action == route:
                await _edit_main_menu(
                    callback, state, main_menu.stats_period_view(category), screen=f"stats:{category}",
                )
                return
            if action == f"{format_route}:detail":
                builder = _stats_report_current if current else _stats_report_all
                await _deliver_main_report(callback, state, lambda: builder(selected), label=f"stats-{period}")
                return
            if action == f"{format_route}:short":
                await _taste_deliver(callback, state, category, current=current)
                return

    if screen == "lists":
        if action == "menu:home":
            await _show_main_home(callback, state)
            return
        if action == "menu:lists:combined":
            await _lists_deliver(
                callback,
                state,
                MEDIA_COMBINED,
                VIEW_ALL,
                cleanup_command=True,
            )
            return
        media_actions = {
            f"menu:lists:{key}": key
            for key in main_menu.LIST_MEDIA
        }
        media_key = media_actions.get(action)
        if media_key is not None:
            await _edit_main_menu(
                callback,
                state,
                main_menu.list_media_view(media_key),
                screen=f"lists:{media_key}",
            )
            return

    if isinstance(screen, str) and screen.startswith("lists:"):
        media_key = screen.split(":", 1)[1]
        if action == "menu:lists":
            await _edit_main_menu(
                callback,
                state,
                main_menu.lists_view(),
                screen="lists",
            )
            return
        prefix = f"menu:lists:{media_key}:"
        if action.startswith(prefix):
            view_key = action.removeprefix(prefix)
            if view_key in LIST_VIEW_BY_KEY:
                await _lists_deliver(
                    callback,
                    state,
                    media_key,
                    view_key,
                    cleanup_command=True,
                )
                return

    if screen == "owner":
        if action == "menu:home":
            await _show_main_home(callback, state)
            return
        if action == "menu:owner:pick":
            await _finish_main_menu(callback, state)
            await _open_pick_menu(
                callback.message,
                state,
                send=callback.message.answer,
                command_message_id=None,
            )
            return
        if action == "menu:owner:facts":
            await _finish_main_menu(callback, state)
            await _open_facts_menu(
                callback.message,
                state,
                send=callback.message.answer,
            )
            return
        if action == "menu:owner:backup":
            await _edit_main_menu(
                callback,
                state,
                main_menu.owner_backup_view(),
                screen="owner:backup",
            )
            return
        if action == "menu:owner:broadcast":
            await _edit_main_menu(
                callback,
                state,
                main_menu.owner_broadcast_view(),
                screen="owner:broadcast",
            )
            return
        if action == "menu:owner:feedback":
            try:
                enabled = feedback_enabled()
            except FeedbackStateError:
                await callback.answer("Настройка откликов временно недоступна.", show_alert=True)
                return
            await _edit_main_menu(
                callback, state, main_menu.owner_feedback_view(enabled), screen="owner:feedback",
            )
            return
        if action == "menu:owner:users":
            bot, chat_id = await _finish_main_menu(callback, state)
            await deliver_user_directory(bot, chat_id)
            return
    if screen == "owner:feedback":
        if action == "menu:owner":
            await _edit_main_menu(callback, state, main_menu.owner_view(), screen="owner")
            return
        if action in {"menu:owner:feedback:on", "menu:owner:feedback:off"}:
            enabled = action.endswith(":on")
            try:
                async with restorable_state_transaction():
                    feedback_settings = load_feedback_state()
                    if feedback_settings["enabled"] != enabled:
                        feedback_settings["enabled"] = enabled
                        save_feedback_state(feedback_settings)
            except FeedbackStateError:
                await callback.answer("Не удалось изменить настройку откликов.", show_alert=True)
                return
            await _edit_main_menu(
                callback, state, main_menu.owner_feedback_view(enabled), screen="owner:feedback",
            )
            return

    if screen == "owner:backup":
        if action == "menu:owner":
            await _edit_main_menu(
                callback,
                state,
                main_menu.owner_view(),
                screen="owner",
            )
            return
        if action in {"menu:owner:backup:recovery", "menu:owner:backup:export"}:
            bot, chat_id = await _finish_main_menu(callback, state)
            await _send_backup_export(bot, chat_id, full_export=action.endswith(":export"))
            return
        if action == "menu:owner:backup:import":
            opened = await _begin_backup_import(
                callback,
                state,
                reply_markup=main_menu.owner_operation_back_keyboard(
                    "menu:owner:backup"
                ),
            )
            if opened:
                await state.update_data(main_menu_screen="owner:backup:import")
            return

    if screen == "owner:backup:import" and action == "menu:owner:backup":
        await _edit_main_menu(
            callback,
            state,
            main_menu.owner_backup_view(),
            screen="owner:backup",
        )
        return

    if screen == "owner:broadcast":
        if action == "menu:owner":
            await _edit_main_menu(
                callback,
                state,
                main_menu.owner_view(),
                screen="owner",
            )
            return
        if action == "menu:owner:broadcast:start":
            try:
                prompt = await _edit_main_menu_content(
                    callback.message,
                    "✍️ Пришли сообщение для рассылки.\n"
                    "Поддерживаются: текст, фото, видео, GIF, стикер, "
                    "документ, голосовое.",
                    reply_markup=main_menu.owner_operation_back_keyboard(
                        "menu:owner:broadcast"
                    ),
                )
            except Exception as e:
                log.debug("main-menu: не удалось начать рассылку: %s", e)
                await callback.answer(
                    "Не удалось начать рассылку.",
                    show_alert=True,
                )
                return
            await state.set_state(BroadcastStates.waiting_content)
            await state.update_data(
                main_menu_screen="owner:broadcast:content",
                prompt_msg_id=prompt.message_id,
            )
            await callback.answer()
            return

    if (
        screen == "owner:broadcast:content"
        and action == "menu:owner:broadcast"
    ):
        await _edit_main_menu(
            callback,
            state,
            main_menu.owner_broadcast_view(),
            screen="owner:broadcast",
        )
        return

    await callback.answer(
        "Неизвестное или устаревшее действие.",
        show_alert=True,
    )


async def cmd_start(
    message: Message,
    command: CommandObject | None = None,
    state: FSMContext | None = None,
) -> None:
    """Открыть нейтральное главное меню и сохранить recovery path владельца."""
    chat_id = message.chat.id
    args = command.args.strip() if command and command.args else ""
    private = (
        message.from_user is not None
        and message.chat.type == ChatType.PRIVATE
        and chat_id == message.from_user.id
    )
    if private and args == "info":
        await _send_info(message)
        return
    if private and args == "inline_search_limit":
        await message.answer(
            _inline_limit_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu.inline_return_keyboard(),
        )
        return
    if private and args == "inline_search":
        try:
            subscribed = _chat_is_subscribed(chat_id)
        except Exception as e:
            log.error("inline deep link: не удалось прочитать подписку: %s", e)
            await message.answer("⚠️ Состояние подписки недоступно.")
            return
        if message.from_user.id == OWNER_ID or subscribed:
            await message.answer(
                "🔎 Можно вернуться к поиску.",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu.inline_return_keyboard(),
            )
            return
        await _open_main_menu(
            message,
            state,
            screen="subscription",
            target_subscription=True,
            origin="inline_search",
        )
        return

    if not args and message.from_user is not None and message.from_user.id == OWNER_ID:
        if start_polling_loop(message.bot):
            log.info("Фоновый цикл добужен владельцем через /start.")
    await _open_main_menu(message, state)


async def cmd_stop(
    message: Message,
    state: FSMContext | None = None,
) -> None:
    """Открыть подтверждение отключения уведомлений без немедленной мутации."""
    await _open_main_menu(
        message,
        state,
        screen="subscription",
        target_subscription=False,
        origin="stop",
    )


async def cmd_subs(message: Message) -> None:
    """Список подписчиков (только для владельца)."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return

    subs = load_subscribers()
    if not subs:
        await message.answer("📭 Подписчиков пока нет.")
        return

    count = len(subs)
    lines = [f"👥 Подписчиков: <b>{count}</b>", ""]
    for i, (cid, uname) in enumerate(subs.items(), 1):
        lines.append(f"{i}. {_subscriber_link(cid, uname)}")
    sep = "\n"
    await message.answer(sep.join(lines), parse_mode=ParseMode.HTML)


async def cmd_users(message: Message) -> None:
    """Доставить владельцу единый read-only каталог пользователей."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer(
            "🚫 Эта команда только для владельца бота.",
            parse_mode=ParseMode.HTML,
        )
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer(
            "🔒 Каталог пользователей доступен только в личном чате с ботом.",
            parse_mode=ParseMode.HTML,
        )
        return

    await deliver_user_directory(message.bot, message.chat.id)


async def cmd_useralerts(
    message: Message,
    command: CommandObject | None = None,
) -> None:
    """Изменить owner-only настройку уведомлений о новых пользователях."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer(
            "🚫 Эта команда только для владельца бота.",
            parse_mode=ParseMode.HTML,
        )
        return

    value = command.args.strip().lower() if command and command.args else ""
    if value not in {"on", "off"}:
        await message.answer(
            "Использование: <code>/useralerts on</code> или "
            "<code>/useralerts off</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    enabled = value == "on"
    try:
        changed = await set_user_alerts_enabled(enabled)
    except (UserAlertsStateError, OSError):
        await message.answer(
            "❌ Настройка уведомлений повреждена или недоступна. "
            "Восстанови корректный файл через /backup.",
            parse_mode=ParseMode.HTML,
        )
        return

    state = "включены" if enabled else "отключены"
    prefix = "✅" if changed else "ℹ️"
    suffix = (
        "Отключить: <code>/useralerts off</code>."
        if enabled
        else "Включить снова: <code>/useralerts on</code>."
    )
    await message.answer(
        f"{prefix} Уведомления о новых пользователях {state}.\n{suffix}",
        parse_mode=ParseMode.HTML,
    )


def _command_target_user_id(message: Message) -> int | None:
    """Извлечь единственный ASCII decimal user ID из owner-команды."""
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return None
    parts = text.split()
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdecimal():
        return None
    try:
        return validate_telegram_user_id(int(parts[1]))
    except ValueError:
        return None


async def cmd_block(message: Message) -> None:
    """Скрытая owner-only команда постоянной блокировки Telegram user ID."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer(
            "🚫 Эта команда только для владельца бота.",
            parse_mode=ParseMode.HTML,
        )
        return
    user_id = _command_target_user_id(message)
    if user_id is None:
        await message.answer(
            "Использование: <code>/block 123456789</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if user_id == OWNER_ID:
        await message.answer(
            "🚫 Владельца бота нельзя заблокировать.",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        added, subscriber_removed = await add_blocked_user(user_id)
    except (BlockedUsersMutationError, BlockedUsersStateError, OSError) as e:
        log.error("cmd_block: не удалось изменить список блокировок: %s", e)
        await message.answer(
            "❌ Не удалось безопасно изменить список блокировок. Подробности записаны в лог.",
            parse_mode=ParseMode.HTML,
        )
        return

    rendered_id = f"<code>{user_id}</code>"
    if added and subscriber_removed:
        text = f"✅ Пользователь {rendered_id} заблокирован и удалён из подписчиков."
    elif added:
        text = f"✅ Пользователь {rendered_id} заблокирован."
    elif subscriber_removed:
        text = f"ℹ️ Пользователь {rendered_id} уже был заблокирован; подписка удалена."
    else:
        text = f"ℹ️ Пользователь {rendered_id} уже заблокирован."
    await message.answer(text, parse_mode=ParseMode.HTML)


async def cmd_unblock(message: Message) -> None:
    """Скрытая owner-only команда снятия блокировки без возврата подписки."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer(
            "🚫 Эта команда только для владельца бота.",
            parse_mode=ParseMode.HTML,
        )
        return
    user_id = _command_target_user_id(message)
    if user_id is None:
        await message.answer(
            "Использование: <code>/unblock 123456789</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if user_id == OWNER_ID:
        await message.answer(
            "ℹ️ Владелец бота не находится в списке блокировок.",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        removed = await remove_blocked_user(user_id)
    except (BlockedUsersMutationError, BlockedUsersStateError, OSError) as e:
        log.error("cmd_unblock: не удалось изменить список блокировок: %s", e)
        await message.answer(
            "❌ Не удалось безопасно изменить список блокировок. Подробности записаны в лог.",
            parse_mode=ParseMode.HTML,
        )
        return

    rendered_id = f"<code>{user_id}</code>"
    text = (
        f"✅ Пользователь {rendered_id} разблокирован. Подписка не восстановлена."
        if removed
        else f"ℹ️ Пользователь {rendered_id} не был заблокирован."
    )
    await message.answer(text, parse_mode=ParseMode.HTML)


def _build_blocklist_messages(blocked_user_ids: set[int]) -> list[str]:
    """Собрать HTML-сообщения со списком, не разрывая строки ID."""
    ordered_ids = sorted(blocked_user_ids)
    if not ordered_ids:
        return [f"📭 Список блокировок пуст.\n\n{_BLOCKLIST_HINT}"]

    header = f"🚫 <b>Заблокированные пользователи: {len(ordered_ids)}</b>"
    rows = [f"• <code>{user_id}</code>" for user_id in ordered_ids]
    messages: list[str] = []
    current = header

    for row in rows:
        separator = "\n\n" if current == header else "\n"
        candidate = f"{current}{separator}{row}"
        if len(f"{candidate}\n\n{_BLOCKLIST_HINT}") <= _TELEGRAM_MESSAGE_LIMIT:
            current = candidate
            continue
        messages.append(current)
        current = row

    messages.append(f"{current}\n\n{_BLOCKLIST_HINT}")
    return messages


async def cmd_blocklist(message: Message) -> None:
    """Показать владельцу полный список заблокированных Telegram ID."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer(
            "🚫 Эта команда только для владельца бота.",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        blocked_user_ids = list_blocked_users()
    except (BlockedUsersStateError, OSError) as e:
        log.error("cmd_blocklist: не удалось прочитать список блокировок: %s", e)
        await message.answer(
            "❌ Не удалось безопасно прочитать список блокировок. "
            "Подробности записаны в лог.",
            parse_mode=ParseMode.HTML,
        )
        return

    for text in _build_blocklist_messages(blocked_user_ids):
        await message.answer(text, parse_mode=ParseMode.HTML)


async def cmd_broadcast(message: Message, state: FSMContext) -> None:
    """Начать рассылку сообщения подписчикам."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return
    await _safe_delete(message.bot, message.chat.id, message.message_id)  # убираем саму /broadcast
    await state.set_state(BroadcastStates.waiting_content)
    prompt = await message.answer(
        "✍️ Пришли сообщение для рассылки.\n"
        "Поддерживаются: текст, фото, видео, GIF, стикер, документ, голосовое.\n\n"
        "/cancel — передумал",
    )
    await state.update_data(prompt_msg_id=prompt.message_id)


async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """Отменить текущую операцию (работает в любом FSM-состоянии)."""
    if await cancel_feedback_input(message):
        return
    if await state.get_state() is None:
        await message.answer("🤷 Нечего отменять.")
        return
    data = await state.get_data()
    await state.clear()
    if await _cleanup_main_menu_messages(message, data):
        await _safe_delete(message.bot, message.chat.id, message.message_id)
    # /pick хранит только ID текущего control message и команды. Удаляем их
    # тем же best-effort контрактом, что использует Close.
    if (
        data.get("pick_menu_chat_id") == message.chat.id
        and type(data.get("pick_menu_message_id")) is int
    ):
        await _safe_delete(
            message.bot,
            message.chat.id,
            data["pick_menu_message_id"],
        )
        if type(data.get("pick_command_message_id")) is int:
            await _safe_delete(
                message.bot,
                message.chat.id,
                data["pick_command_message_id"],
            )
        await _safe_delete(message.bot, message.chat.id, message.message_id)
    # broadcast-флоу: подчищаем всё, что флоу мог создать к этому моменту
    if data.get("prompt_msg_id") is not None:
        await _safe_delete(message.bot, message.chat.id, data["prompt_msg_id"])
        for mid in data.get("preview_msg_ids", []):
            await _safe_delete(message.bot, message.chat.id, mid)
        if data.get("control_msg_id") is not None:
            await _safe_delete(message.bot, message.chat.id, data["control_msg_id"])
        await _safe_delete(message.bot, message.chat.id, message.message_id)  # эхо /cancel
    await message.answer("❌ Отменено.")


async def broadcast_receive(message: Message, state: FSMContext) -> None:
    """Принять контент от владельца, показать превью, убрать служебный мусор."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        return
    if message.sticker:
        data = {"msg_type": "sticker", "file_id": message.sticker.file_id, "user_text": ""}
    elif message.photo:
        data = {"msg_type": "photo",   "file_id": message.photo[-1].file_id, "user_text": message.caption or ""}
    elif message.video:
        data = {"msg_type": "video",   "file_id": message.video.file_id,     "user_text": message.caption or ""}
    elif message.animation:
        data = {"msg_type": "animation","file_id": message.animation.file_id, "user_text": message.caption or ""}
    elif message.document:
        data = {"msg_type": "document","file_id": message.document.file_id,  "user_text": message.caption or ""}
    elif message.voice:
        data = {"msg_type": "voice",   "file_id": message.voice.file_id,     "user_text": message.caption or ""}
    elif message.text:
        data = {"msg_type": "text",    "file_id": None,                      "user_text": message.text}
    else:
        await message.answer("⚠️ Такой тип сообщения не поддерживается. Попробуй другой или /cancel.")
        return

    fsm = await state.get_data()
    await state.update_data(**data, feedback_id=uuid4().hex)
    await state.set_state(BroadcastStates.waiting_confirm)

    # Чистим служебное: промпт бота и само сообщение владельца
    prompt_id = fsm.get("prompt_msg_id")
    if prompt_id:
        await _safe_delete(message.bot, message.chat.id, prompt_id)
    await _safe_delete(message.bot, message.chat.id, message.message_id)

    # Превью — ровно то же, что увидят подписчики (тот же helper)
    preview_msgs = await _send_broadcast_message(message.bot, message.chat.id, data)

    subs_count = len(load_subscribers())
    control = await message.answer(
        f"👀 Так увидят подписчики ↑\n\nОтправить {subs_count} подписчик(ам)?",
        reply_markup=_confirm_kb(),
    )
    await state.update_data(
        preview_msg_ids=[m.message_id for m in preview_msgs],
        control_msg_id=control.message_id,   # ← добавили: чтобы /cancel мог убрать и контрол
    )


async def broadcast_confirm_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Подтверждение — рассылаем подписчикам, превью убираем, контрол правим в результат."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    data = await state.get_data()
    await state.clear()
    bot, chat_id = callback.message.bot, callback.message.chat.id

    for mid in data.get("preview_msg_ids", []):
        await _safe_delete(bot, chat_id, mid)

    subs = load_subscribers()
    if not subs:
        await callback.answer()
        await callback.message.edit_text("📭 Подписчиков нет — некому отправлять.")
        return

    await callback.answer("Отправляю...")
    sent, failed = 0, 0
    to_remove: list[int] = []
    feedback_id = data.get("feedback_id") or uuid4().hex

    for cid, name in subs.items():
        try:
            keyboard = await prepare_broadcast_keyboard(feedback_id, cid)
            await _send_broadcast_message(bot, cid, data, reply_markup=keyboard)
            sent += 1
            log.info("  broadcast → %s (chat_id=%d)", name, cid)
        except Exception as e:
            if _is_blocked_error(e):
                log.warning("  broadcast ✗ %s (chat_id=%d) заблокировал бота.", name, cid)
                to_remove.append(cid)
            else:
                log.error("  broadcast ✗ %s (chat_id=%d): %s", name, cid, e)
            failed += 1
        await asyncio.sleep(0.3)

    await _unsubscribe_blocked(to_remove)

    await callback.message.edit_text(
        f"✅ Отправлено: {sent}" + (f", ошибок: {failed}" if failed else "") + "."
    )


async def broadcast_cancel_cb(callback: CallbackQuery, state: FSMContext) -> None:
    """Отмена — ничего не шлём, чистим превью и контрол подчистую."""
    if callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer("🚫 Только для владельца.", show_alert=True)
        return
    data = await state.get_data()
    await state.clear()
    bot, chat_id = callback.message.bot, callback.message.chat.id
    await callback.answer("Отменено.")
    for mid in data.get("preview_msg_ids", []):
        await _safe_delete(bot, chat_id, mid)
    await _safe_delete(bot, chat_id, callback.message.message_id)


async def _deliver_status_response(
    bot: Bot,
    chat_id: int,
    send,
    *,
    is_owner: bool,
) -> None:
    """Доставить текущую активность через общий command/menu use-case."""
    try:
        rates = await _get_status_rates()
    except ProfilePrivacyError:
        text = (
            _profile_privacy_owner_text()
            if is_owner
            else _profile_privacy_public_text()
        )
        await send(text, parse_mode=ParseMode.HTML)
        return
    if rates is None:
        await send(
            "⚠️ Не удалось получить данные от Shikimori. Попробуй позже.",
        )
        return
    anime_list, manga_list = rates

    # Фильтруем аниме по разрешённым видам
    anime_list = [
        item for item in anime_list
        if (item.get("anime") or {}).get("kind", "") in ANIME_ALLOWED_KINDS
    ]

    if not anime_list and not manga_list:
        await send(
            f"😴 {DISPLAY_NAME} сейчас ничего не смотрит и не читает. Подозрительно.",
        )
        return

    report = build_status_report(anime_list, manga_list, load_stats_all())
    result = await deliver_report(
        bot,
        chat_id,
        report,
        disable_preview=False,
        notify_partial=True,
    )
    if not result.delivered:
        log.error(
            "status: доставка остановлена после %d/%d частей: %s",
            result.delivered_units,
            result.total_units,
            result.error,
        )


async def _send_status_to_chat(
    bot: Bot,
    chat_id: int,
    *,
    is_owner: bool,
) -> None:
    """Адаптировать общий status use-case к отдельной Telegram-доставке."""

    async def send(text: str, **kwargs) -> None:
        await bot.send_message(chat_id, text, **kwargs)

    await _deliver_status_response(
        bot,
        chat_id,
        send,
        is_owner=is_owner,
    )


async def cmd_status(message: Message) -> None:
    """Показать текущую активность через общий command/menu use-case."""
    from_user = getattr(message, "from_user", None)
    await _deliver_status_response(
        message.bot,
        message.chat.id,
        message.answer,
        is_owner=from_user is not None and from_user.id == OWNER_ID,
    )


async def _deliver_owner_version(send) -> None:
    """Обновить сведения о версиях и безопасно доставить один результат."""
    try:
        state = await refresh_update_state(force=True)
        text = _build_info_text(state)
        keyboard = build_version_keyboard(
            state.get("release_url"),
            include_refresh=True,
        )
    except Exception as e:
        log.error(
            "Не удалось подготовить сведения о версиях (%s)",
            type(e).__name__,
        )
        try:
            await send("⚠️ Сведения о версиях сейчас недоступны.")
        except Exception as send_error:
            log.warning(
                "Не удалось отправить отказ сведений о версиях (%s)",
                type(send_error).__name__,
            )
        return
    try:
        await send(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except Exception as e:
        log.warning(
            "Не удалось отправить сведения о версиях (%s)",
            type(e).__name__,
        )


async def cmd_version(message: Message) -> None:
    """Показать владельцу версию и состояние проверки обновлений."""
    if message.from_user is None or message.from_user.id != OWNER_ID:
        await message.answer("🚫 Эта команда только для владельца бота.")
        return
    await _deliver_owner_version(message.answer)


def _build_info_text(state: dict) -> str:
    """Собрать локальный runtime-снимок без раскрытия ошибок чтения."""
    try:
        last_backup_at = load_subscription_backup_state().get("last_backup_at")
    except Exception as e:
        log.warning("Не удалось прочитать время automatic backup для /info: %s", e)
        last_backup_at = "unknown"
    try:
        runtime = get_runtime_snapshot()
    except Exception as e:
        log.warning("Не удалось прочитать runtime status для /info: %s", e)
        runtime = RuntimeSnapshot(None, None, False)
    return build_version_text(
        state,
        runtime=runtime,
        last_backup_at=last_backup_at,
    )


def _load_info_preview() -> BufferedInputFile | None:
    """Прочитать локальную иллюстрацию; при проблеме оставить текстовый ответ."""
    try:
        content = INFO_PREVIEW_PATH.read_bytes()
    except OSError as e:
        log.warning("Не удалось прочитать иллюстрацию /info: %s", e)
        return None
    if not content:
        log.warning("Иллюстрация /info пуста")
        return None
    return BufferedInputFile(content, filename=INFO_PREVIEW_PATH.name)


def _remember_info_preview_file_id(message: Message) -> None:
    """Запомнить Telegram file_id после первой локальной загрузки иллюстрации."""
    global _info_preview_file_id
    photos = getattr(message, "photo", None)
    if not isinstance(photos, (list, tuple)) or not photos:
        return
    file_id = getattr(photos[-1], "file_id", None)
    if isinstance(file_id, str) and file_id:
        _info_preview_file_id = file_id


async def _deliver_info_card(
    send_text,
    send_photo,
    *,
    is_owner: bool,
) -> None:
    """Собрать и доставить общую локальную карточку для command/menu входа."""
    global _info_preview_file_id
    state = load_update_state()
    text = _build_info_text(state)
    keyboard = build_version_keyboard(
        state.get("release_url"),
        include_refresh=is_owner,
    )
    preview = _info_preview_file_id or _load_info_preview()
    if preview is None:
        await send_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return
    try:
        sent = await send_photo(
            preview,
            caption=text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except TelegramBadRequest as e:
        _info_preview_file_id = None
        log.warning("Не удалось отправить иллюстрацию /info: %s", e)
        await send_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return
    if _info_preview_file_id is None:
        _remember_info_preview_file_id(sent)


async def _send_info(message: Message) -> None:
    """Отправить публичную карточку только из локального состояния."""
    await _deliver_info_card(
        message.answer,
        message.answer_photo,
        is_owner=message.from_user is not None and message.from_user.id == OWNER_ID,
    )


async def _send_info_to_chat(
    bot: Bot,
    chat_id: int,
    *,
    is_owner: bool,
) -> None:
    """Адаптировать общую info-карточку к отдельной Telegram-доставке."""

    async def send_text(text: str, **kwargs):
        return await bot.send_message(chat_id, text, **kwargs)

    async def send_photo(photo, **kwargs):
        return await bot.send_photo(chat_id, photo, **kwargs)

    await _deliver_info_card(
        send_text,
        send_photo,
        is_owner=is_owner,
    )


async def cmd_info(message: Message) -> None:
    """Публично показать только сохранённое и process-local состояние."""
    await _send_info(message)


async def version_refresh_cb(callback: CallbackQuery) -> None:
    """Повторно проверить owner guard и вручную обновить GitHub cache."""
    if callback.from_user.id != OWNER_ID:
        await callback.answer("Только для владельца бота.", show_alert=True)
        return

    await callback.answer("Обновляю сведения…")
    state = await refresh_update_state(force=True)
    if callback.message is not None:
        text = _build_info_text(state)
        keyboard = build_version_keyboard(
            state.get("release_url"),
            include_refresh=True,
        )
        try:
            if getattr(callback.message, "photo", None):
                await callback.message.edit_caption(
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
            else:
                await callback.message.edit_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
        except TelegramBadRequest as e:
            log.warning("Не удалось обновить сообщение /info: %s", e)
