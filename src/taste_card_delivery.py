# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Локальное формирование и доставка карточек без изменения списков."""

import asyncio
from dataclasses import (
    dataclass,
    field,
)
from datetime import (
    datetime,
    timezone,
)
from weakref import WeakKeyDictionary

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import BufferedInputFile

from config import (
    SHIKI_BASE_URL,
    SHIKI_USER,
    log,
)
from profile_avatar import (
    ProfileAvatar,
    current_profile_avatar,
)
from report_plan import photo_transport_unit
from stats import build_quarter_cards
from storage import (
    published_stats_all_revision,
    read_stats_all_snapshot,
)
from taste_card import (
    CATEGORY_LABELS,
    build_taste_card,
    unavailable_text,
)
from taste_card_data import build_taste_input
from taste_card_render import (
    RenderedTasteCard,
    render_quarter_card,
    render_taste_card,
)
from telegram_delivery import (
    RetryPolicy,
    SendResult,
    send_with_retry,
)

_RENDER_FAILURE = "Не удалось сформировать карточку статистики. Попробуй позже."
_SEND_FAILURE = "Не удалось отправить карточку статистики. Попробуй позже."
_SEND_UNCERTAIN = (
    "Не удалось подтвердить доставку карточки. Она могла прийти; "
    "повторный запрос может создать дубль."
)


@dataclass(frozen=True)
class _CachedCard:
    revision: tuple
    avatar_version: tuple
    payload: RenderedTasteCard


@dataclass
class _Generation:
    worker: asyncio.Lock = field(default_factory=asyncio.Lock)
    cards: dict[str, _CachedCard] = field(default_factory=dict)


_generations = WeakKeyDictionary()


@dataclass(frozen=True)
class TasteDeliveryResult:
    """Исход интерактивного запроса, не являющийся durable-обязательством."""

    state: str
    send_result: SendResult | None = None


async def _notice(bot: Bot, chat_id: int, text: str) -> None:
    """Один best-effort результат с безопасной политикой повторов."""
    try:
        await send_with_retry(
            lambda: bot.send_message(chat_id=chat_id, text=text),
            policy=RetryPolicy.SAFE_ONLY,
        )
    except Exception as error:
        log.warning("Карточка статистики: пояснение не доставлено (%s).", type(error).__name__)


def _prepare(
    categories: tuple[str, ...], cached: dict[str, _CachedCard], avatar: ProfileAvatar,
) -> tuple[dict[str, RenderedTasteCard | str | None], tuple | None]:
    """Подготовить карточки из одного опубликованного среза вне event loop."""
    snapshot = read_stats_all_snapshot()
    now = datetime.now(timezone.utc)
    prepared = {}
    for category in categories:
        ready = cached.get(category)
        if ready is not None and ready.revision == snapshot.revision:
            prepared[category] = ready.payload
            continue
        try:
            source = build_taste_input(
                snapshot, category, profile=SHIKI_USER, base_url=SHIKI_BASE_URL, now=now,
            )
            card = build_taste_card(source)
            prepared[category] = (
                render_taste_card(card, avatar=avatar.image) if card.available else unavailable_text(card)
            )
        except Exception as error:
            log.warning("Карточка статистики (%s): формирование не выполнено (%s).",
                        category, type(error).__name__)
            prepared[category] = None
    return prepared, snapshot.revision


async def _run_card_worker(prepare, *args):
    """Дождаться ограниченного worker даже при отмене, не отправляя его результат."""
    worker = asyncio.create_task(asyncio.to_thread(prepare, *args))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError:
            cancelled = True
            if worker.cancelled():
                raise
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


async def deliver_taste_card(bot: Bot, chat_id: int, category: str) -> TasteDeliveryResult:
    """Доставить одну карточку по тем же правилам, что и набор карточек."""
    (result,) = await deliver_taste_cards(bot, chat_id, (category,))
    return result


async def deliver_taste_cards(
    bot: Bot, chat_id: int, categories: tuple[str, ...],
) -> tuple[TasteDeliveryResult, ...]:
    """Подготовить совместимый по свежести набор и доставить его в порядке категорий."""
    loop = asyncio.get_running_loop()
    generation = _generations.setdefault(loop, _Generation())
    avatar = current_profile_avatar()
    revision = published_stats_all_revision()
    cached = {}
    for category in categories:
        ready = generation.cards.get(category)
        if ready and ready.revision == revision and ready.avatar_version == avatar.version:
            cached[category] = ready
        else:
            generation.cards.pop(category, None)

    if len(cached) == len(categories):
        prepared = {category: ready.payload for category, ready in cached.items()}
    else:
        if generation.worker.locked():
            await _notice(bot, chat_id, "Карточки статистики уже формируются. Попробуй через несколько секунд.")
            return tuple(TasteDeliveryResult("busy") for _ in categories)
        try:
            async with generation.worker:
                prepared, source_revision = await _run_card_worker(_prepare, categories, cached, avatar)
        except Exception as error:
            log.warning("Карточки статистики: чтение данных не выполнено (%s).", type(error).__name__)
            prepared = dict.fromkeys(categories)
        else:
            current_avatar = current_profile_avatar()
            if avatar.image and avatar.user_id != current_avatar.user_id:
                prepared = {
                    category: None if isinstance(payload, RenderedTasteCard) else payload
                    for category, payload in prepared.items()
                }
            elif (
                source_revision is not None and source_revision == published_stats_all_revision()
                and avatar.version == current_avatar.version
            ):
                for category, payload in prepared.items():
                    if isinstance(payload, RenderedTasteCard):
                        generation.cards[category] = _CachedCard(source_revision, avatar.version, payload)

    results = []
    for category in categories:
        results.append(await _deliver_prepared(bot, chat_id, category, prepared[category], avatar))
    return tuple(results)


def _render_quarter_set(cards):
    """Подготовить независимые карточки из уже рассчитанных выборок."""
    prepared = {}
    for card in cards:
        if not card.available:
            prepared[card.category] = "За этот квартал пока нет данных для карточки."
            continue
        try:
            prepared[card.category] = render_quarter_card(card)
        except Exception as error:
            log.warning("Карточка квартала (%s): формирование не выполнено (%s).",
                        card.category, type(error).__name__)
            prepared[card.category] = None
    return prepared


def _prepare_current_quarter(cur, categories):
    snapshot = read_stats_all_snapshot()
    return _render_quarter_set(build_quarter_cards(cur, snapshot.data, categories, current=True))


async def deliver_current_quarter_cards(bot: Bot, chat_id: int, cur: dict, categories: tuple[str, ...]) -> None:
    """Прочитать свежие метаданные и отправить карточки текущего квартала по очереди."""
    generation = _generations.setdefault(asyncio.get_running_loop(), _Generation())
    if generation.worker.locked():
        await _notice(bot, chat_id, "Карточки статистики уже формируются. Попробуй через несколько секунд.")
        return
    try:
        async with generation.worker:
            prepared = await _run_card_worker(_prepare_current_quarter, cur, categories)
    except Exception as error:
        log.warning("Карточки квартала: не удалось подготовить данные (%s).", type(error).__name__)
        prepared = dict.fromkeys(categories)
    for category in categories:
        await _deliver_prepared(bot, chat_id, category, prepared[category], ProfileAvatar(), parse_mode=None)


async def freeze_quarter_card_units(cur: dict, stats_all: dict) -> tuple[dict, ...]:
    """Зафиксировать JPEG и подписи закрытого квартала до передачи плана в хранилище."""
    cards = build_quarter_cards(cur, stats_all, tuple(CATEGORY_LABELS))
    if not any(card.available for card in cards):
        return ()
    generation = _generations.setdefault(asyncio.get_running_loop(), _Generation())
    async with generation.worker:
        prepared = await _run_card_worker(_render_quarter_set, cards)
    return tuple(
        photo_transport_unit(payload.image, payload.caption)
        for payload in prepared.values() if isinstance(payload, RenderedTasteCard)
    )


async def _deliver_prepared(
    bot: Bot, chat_id: int, category: str, prepared: RenderedTasteCard | str | None,
    avatar: ProfileAvatar, *, parse_mode: str | None = ParseMode.HTML,
) -> TasteDeliveryResult:
    """Отправить подготовленное фото или пояснение для одной категории."""
    heading = CATEGORY_LABELS[category]
    if prepared is None:
        await _notice(bot, chat_id, f"{heading}\n{_RENDER_FAILURE}")
        return TasteDeliveryResult("render_error")
    if isinstance(prepared, str):
        await _notice(bot, chat_id, f"{heading}\n{prepared}")
        return TasteDeliveryResult("unavailable")

    async def check_avatar_identity() -> None:
        if avatar.image and avatar.user_id != current_profile_avatar().user_id:
            raise RuntimeError("taste_card_avatar_identity_changed")

    result = await send_with_retry(
        lambda: bot.send_photo(
            chat_id=chat_id,
            photo=BufferedInputFile(prepared.image, filename=prepared.filename),
            caption=prepared.caption,
            parse_mode=parse_mode,
        ),
        policy=RetryPolicy.AT_LEAST_ONCE,
        before_attempt=check_avatar_identity,
    )
    if result.delivered:
        return TasteDeliveryResult("sent", result)
    notice = _SEND_UNCERTAIN if result.uncertain else _SEND_FAILURE
    await _notice(bot, chat_id, f"{heading}\n{notice}")
    return TasteDeliveryResult("uncertain" if result.uncertain else "failed", result)
