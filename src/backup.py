# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""
Резервное копирование ShikiUpdatesBot.

Логика бэкапа: сборка/восстановление zip-архива состояния, доставка владельцу,
авто-триггеры (подписка, ротация, еженедельно) и shutdown-хук. Тонкие aiogram-
обёртки /backup живут в handlers и зовут отсюда. Зависит от config/storage/utils.
"""

import asyncio
import io
import json
import lzma
import math
import tempfile
import threading
import time
import weakref
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    asynccontextmanager,
    suppress,
)
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import BufferedInputFile

import bot_achievement_catalog as bot_catalog
import feedback_state as feedback
from achievement_state import (
    ACHIEVEMENTS_FILE_NAME,
    parse_achievement_member,
)
from bot_achievements import (
    BOT_ACHIEVEMENTS_FILE_NAME,
    parse_bot_member,
)
from config import (
    DATA_DIR,
    OWNER_ID,
    SHIKI_USER,
    WEEKLY_BACKUP_INTERVAL,
    log,
)
from event_journal_schema import (
    PROJECTION_KEY,
    validate_projection,
    validate_recovery_set,
)
from event_time_stats import validate_event_time
from fact_bank import (
    FactBankDocument,
    FactBankValidationError,
    activate_restored_fact_bank,
    parse_fact_bank_bytes,
    serialize_fact_bank,
)
from notification_outbox import (
    OutboxStateError,
    parse_subscriber_payload,
)
from notification_progress_schema import (
    PROGRESS_FILE_NAME,
    compact_json,
    parse_history_member,
    parse_progress_member,
    parse_recovery_journal,
)
from storage import (
    BlockedUsersStateError,
    KnownUsersStateError,
    QuarterDeliveryStateError,
    SubscriberState,
    SubscriptionBackupStateError,
    UserAlertsStateError,
    _atomic_write,
    blocked_users_from_payload,
    ensure_backup_schedule,
    json_publication_size,
    known_users_from_payload,
    load_blocked_users,
    load_event_journal,
    load_subscriber_state,
    mark_restorable_state_restored,
    restorable_restore_generation,
    restorable_state_transaction,
    save_subscriber_state,
    stats_current_json,
    subscriber_state_from_payload,
    user_alerts_from_payload,
    validate_pending_quarter_delivery,
    validate_quarter_period,
)
from storage import subscriber_state_json as storage_subscriber_state_json
from telegram_delivery import (
    RetryPolicy,
    send_with_retry,
)
from utils import _utcnow

# ═══════════════════════════════════════════════════════════════════
#  КОНСТАНТЫ И СОСТОЯНИЕ
# ═══════════════════════════════════════════════════════════════════

BACKUP_TAG = "#backup"

IMPORT_DOCUMENT_MAX_BYTES = 20 * 1024 * 1024
_IMPORT_ARCHIVE_MAX_MEMBERS = 256
_IMPORT_MEMBER_MAX_BYTES = 8 * 1024 * 1024
_IMPORT_TOTAL_MAX_BYTES = 32 * 1024 * 1024

_BACKUP_ARCHIVE_MAX_MEMBERS = _IMPORT_ARCHIVE_MAX_MEMBERS
_BACKUP_RESTORABLE_MEMBER_MAX_BYTES = _IMPORT_MEMBER_MAX_BYTES
_BACKUP_TOTAL_MAX_BYTES = _IMPORT_TOTAL_MAX_BYTES
_BACKUP_ZIP_MAX_BYTES = IMPORT_DOCUMENT_MAX_BYTES
_BACKUP_IO_CHUNK_BYTES = 256 * 1024

SHUTDOWN_BACKUP_DEBOUNCE = 60   # с: не дублировать shutdown-бэкап после свежего

SHUTDOWN_BACKUP_TIMEOUT = 8  # с: deadline; после него только bounded cancellation drain

_last_backup_sent_at: float | None = None   # monotonic-метка последнего успешного бэкапа

SUBSCRIPTION_BACKUP_INTERVAL = 24 * 60 * 60

_automatic_backup_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)

_IMPORT_ALLOWED_FILES: frozenset[str] = frozenset({
    "blocked_users.json", "facts.json", "subscribers.json", "stats_current.json",
    "update_state.json", "known_users.json", "user_alerts.json", "event_journal.json",
    feedback.FILE_NAME,
    PROGRESS_FILE_NAME,
    ACHIEVEMENTS_FILE_NAME,
    BOT_ACHIEVEMENTS_FILE_NAME,
})

_STRICT_IMPORT_FILES: frozenset[str] = frozenset({
    "facts.json",
    "known_users.json",
    "user_alerts.json",
    "event_journal.json",
    PROGRESS_FILE_NAME,
    ACHIEVEMENTS_FILE_NAME,
    BOT_ACHIEVEMENTS_FILE_NAME,
})

_IMPORT_ALLOWED_DIR = "quarters"


class BackupSnapshotInvalidated(RuntimeError):
    """Restorable-state был восстановлен во время подготовки или доставки."""


class BackupLimitError(ValueError):
    """Архив превышает фиксированный лимит; текст безопасен для владельца."""


class _BackupWorkerCancelled(RuntimeError):
    """Кооперативная остановка синхронной стадии backup worker."""


@dataclass(frozen=True, slots=True)
class _BackupManifestMember:
    """Зафиксированный путь одного участника архива."""

    path: Path
    name: str
    restorable: bool


@dataclass(frozen=True, slots=True)
class _BackupMember:
    """Неизменяемые bytes одного участника готовящегося архива."""

    name: str
    data: bytes


def _backup_filename(*, full_export: bool = False) -> str:
    """Имя архива с меткой времени UTC — чтобы файлы не перезатирались в чате."""
    kind = "export" if full_export else "backup"
    return f"shikibot-{kind}-{_utcnow().strftime('%Y%m%d-%H%M%S')}.zip"


def _automatic_backup_lock() -> asyncio.Lock:
    """Вернуть общий lock автоматической доставки для текущего event loop."""
    loop = asyncio.get_running_loop()
    lock = _automatic_backup_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _automatic_backup_locks[loop] = lock
    return lock


@asynccontextmanager
async def automatic_backup_delivery():
    """Сериализовать automatic backup без удержания restorable-state lock."""
    async with _automatic_backup_lock():
        yield


def _valid_past_timestamp(value: object, now: float) -> float | None:
    """Вернуть конечную непросроченную UTC-метку либо None."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or value > now
    ):
        return None
    return float(value)


def _prepare_schedule(state: SubscriberState, now: float) -> bool:
    """Подготовить миграции подписок/расписания и исправить будущие метки."""
    changed = ensure_backup_schedule(state, now=now) or state.notification_memberships is None
    schedule = state.backup_schedule
    last = _valid_past_timestamp(schedule.get("last_backup_at"), now)
    if schedule.get("last_backup_at") is not None and last is None:
        schedule["last_backup_at"] = None
        changed = True
    weekly_started = _valid_past_timestamp(schedule.get("weekly_started_at"), now)
    if weekly_started is None:
        schedule["weekly_started_at"] = now
        changed = True
    return changed


def prepare_backup_schedule(state: SubscriberState, now: float) -> bool:
    """Подготовить subscriber-state к публикации для automatic backup flow."""
    return _prepare_schedule(state, now)


def _subscription_backup_due(schedule: dict, now: float) -> bool:
    """Пора ли доставлять существующий pending subscription batch."""
    if schedule.get("pending") is None:
        return False
    last = _valid_past_timestamp(schedule.get("last_backup_at"), now)
    return last is None or now - last >= SUBSCRIPTION_BACKUP_INTERVAL


def _subscription_backup_caption(pending: dict, subscriber_count: int) -> str:
    """Собрать честную агрегированную подпись подписочного бэкапа."""
    if pending["counts_known"]:
        details = (
            f"➕ Подписок: <b>{pending['subscriptions']}</b>\n"
            f"➖ Отписок: <b>{pending['unsubscriptions']}</b>"
        )
    else:
        details = (
            "⚠️ Точные количества прошлых изменений недоступны: "
            "служебное состояние было повреждено."
        )
    return (
        "👥 Накопленные изменения подписок.\n"
        f"{details}\n"
        f"Сейчас подписчиков: <b>{subscriber_count}</b>\n\n"
        f"{BACKUP_TAG}"
    )


def _remaining_pending_after_success(current: dict, delivered: dict) -> dict | None:
    """Оставить только изменения, накопленные после снимка отправки."""
    if current.get("token") != delivered.get("token"):
        raise SubscriptionBackupStateError("pending batch был заменён во время отправки")
    remaining_subscriptions = current["subscriptions"] - delivered["subscriptions"]
    remaining_unsubscriptions = current["unsubscriptions"] - delivered["unsubscriptions"]
    if remaining_subscriptions < 0 or remaining_unsubscriptions < 0:
        raise SubscriptionBackupStateError("pending batch уменьшился во время отправки")
    if remaining_subscriptions + remaining_unsubscriptions == 0:
        return None
    return {
        "subscriptions": remaining_subscriptions,
        "unsubscriptions": remaining_unsubscriptions,
        "counts_known": True,
        "token": current["token"],
    }


def _raise_if_backup_cancelled(cancelled: threading.Event) -> None:
    """Остановить worker на ближайшей ограниченной границе работы."""
    if cancelled.is_set():
        raise _BackupWorkerCancelled


def _backup_history_version(raw: bytes) -> int | None:
    """Только exact int выбирает формат; повреждённые данные сохраняем для диагностики."""
    try:
        history = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    version = history.get("version") if isinstance(history, dict) else None
    return version if type(version) is int else None


def _scan_backup_manifest(
    cancelled: threading.Event,
    full_export: bool = False,
) -> tuple[_BackupManifestMember, ...]:
    """Зафиксировать выбранный состав; диагностику отсеять до лимитов и чтения."""
    members: list[_BackupManifestMember] = []
    required_count = 0
    exclude_preparation = False
    if (DATA_DIR / PROGRESS_FILE_NAME).is_file():
        try:
            with (DATA_DIR / "event_journal.json").open("rb") as source:
                version = _backup_history_version(source.read(_BACKUP_RESTORABLE_MEMBER_MAX_BYTES + 1))
            exclude_preparation = version in {1, 2, 3}
        except OSError:
            pass
    for path in DATA_DIR.rglob("*"):
        _raise_if_backup_cancelled(cancelled)
        if path.name.endswith(".tmp"):
            continue
        relative = path.relative_to(DATA_DIR)
        if any(
            part.startswith(".restore-") and part.endswith(".tmp")
            for part in relative.parts
        ):
            continue
        name = relative.as_posix()
        restorable = _is_allowed_import_member(name)
        if not full_export and not restorable:
            continue
        if not path.is_file():
            continue
        if name == PROGRESS_FILE_NAME and exclude_preparation:
            continue
        members.append(
            _BackupManifestMember(
                path=path,
                name=name,
                restorable=restorable,
            )
        )
        required_count += name != feedback.FILE_NAME
        if required_count > _BACKUP_ARCHIVE_MAX_MEMBERS:
            raise BackupLimitError(
                f"в архиве больше {_BACKUP_ARCHIVE_MAX_MEMBERS} файлов"
            )
    return tuple(sorted(members, key=lambda member: member.name))


def _validate_backup_total(total: int) -> None:
    if total > _BACKUP_TOTAL_MAX_BYTES:
        raise BackupLimitError(
            "суммарный размер архива больше "
            f"{_BACKUP_TOTAL_MAX_BYTES // (1024 * 1024)} МиБ"
        )


def _read_backup_members(
    cancelled: threading.Event,
    manifest: tuple[_BackupManifestMember, ...],
    initial_total: int,
) -> tuple[tuple[_BackupMember, ...], int]:
    """Прочитать manifest ограниченными chunks и вернуть неизменяемые bytes."""
    total = initial_total
    captured: list[_BackupMember] = []
    for member in manifest:
        _raise_if_backup_cancelled(cancelled)
        size = 0
        buf = io.BytesIO()
        with member.path.open("rb") as source:
            while True:
                _raise_if_backup_cancelled(cancelled)
                chunk = source.read(_BACKUP_IO_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                total += len(chunk)
                if (
                    member.restorable
                    and size > _BACKUP_RESTORABLE_MEMBER_MAX_BYTES
                ):
                    raise BackupLimitError(
                        "восстанавливаемый файл больше "
                        f"{_BACKUP_RESTORABLE_MEMBER_MAX_BYTES // (1024 * 1024)} МиБ"
                    )
                _validate_backup_total(total)
                buf.write(chunk)
        captured.append(_BackupMember(member.name, buf.getvalue()))
    return tuple(captured), total


def _compress_backup_zip(
    cancelled: threading.Event,
    members: tuple[_BackupMember, ...],
) -> bytes:
    """Сжать immutable snapshot ограниченными chunks вне event loop."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for member in members:
            _raise_if_backup_cancelled(cancelled)
            with archive.open(member.name, "w") as target:
                view = memoryview(member.data)
                for offset in range(0, len(view), _BACKUP_IO_CHUNK_BYTES):
                    _raise_if_backup_cancelled(cancelled)
                    target.write(view[offset:offset + _BACKUP_IO_CHUNK_BYTES])
                    if buf.tell() > _BACKUP_ZIP_MAX_BYTES:
                        raise BackupLimitError(
                            "готовый ZIP больше "
                            f"{_BACKUP_ZIP_MAX_BYTES // (1024 * 1024)} МиБ"
                        )
    data = buf.getvalue()
    if len(data) > _BACKUP_ZIP_MAX_BYTES:
        raise BackupLimitError(
            "готовый ZIP больше "
            f"{_BACKUP_ZIP_MAX_BYTES // (1024 * 1024)} МиБ"
        )
    return data


async def _drain_backup_worker(future: asyncio.Future) -> None:
    """Дождаться кооперативной остановки, не оставляя detached worker."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled():
                return
            continue
        except Exception:
            return
        return
    if not future.cancelled():
        with suppress(Exception):
            future.result()


async def _run_backup_worker(
    executor: ThreadPoolExecutor,
    cancelled: threading.Event,
    operation,
    *args,
):
    """Запустить одну стадию и обязательно остановить её при отмене coroutine."""
    future = asyncio.get_running_loop().run_in_executor(
        executor,
        operation,
        cancelled,
        *args,
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        cancelled.set()
        await _drain_backup_worker(future)
        raise


def _ensure_backup_generation(generation: int) -> None:
    """Не продолжать работу со snapshot, пережившим restore publication."""
    if restorable_restore_generation() != generation:
        raise BackupSnapshotInvalidated


def _active_history_members(cancelled: threading.Event, members: tuple) -> tuple:
    """Неактивированная migration preparation не входит в recovery-набор."""
    _raise_if_backup_cancelled(cancelled)
    for member in members:
        if member.name == ACHIEVEMENTS_FILE_NAME:
            parse_achievement_member(member.data, profile=SHIKI_USER, owner_id=OWNER_ID)
        if member.name == BOT_ACHIEVEMENTS_FILE_NAME:
            parse_bot_member(member.data, catalog=bot_catalog.BOT_ACHIEVEMENTS, profile=SHIKI_USER, owner_id=OWNER_ID)
    raw = next((member.data for member in members if member.name == "event_journal.json"), None)
    if raw is None:
        if any(member.name == PROGRESS_FILE_NAME for member in members):
            raise ValueError("Прогресс уведомлений требует журнал истории")
        return members
    version = _backup_history_version(raw)
    if version in {1, 2, 3}:
        return tuple(member for member in members if member.name != PROGRESS_FILE_NAME)
    if version in {4, 5, 6}:
        if not any(member.name == PROGRESS_FILE_NAME for member in members):
            raise ValueError("Журнал требует сохранённый прогресс уведомлений")
    captured = {member.name: member.data for member in members}
    digest_progress = False
    if version == 4:
        try:
            progress = json.loads(captured[PROGRESS_FILE_NAME])
            box = progress.get("outbox") if isinstance(progress, dict) else None
            digest_progress = isinstance(box, dict) and (box.get("version") == 4 or "plans" in box)
        except (ValueError, UnicodeError, RecursionError):
            pass
    if version in {5, 6} or digest_progress:
        # Compact base и frozen digest проходят тот же proof, что runtime/import.
        if "stats_current.json" not in captured:
            raise ValueError("Журнал требует соответствующий текущий квартал")
        journal = parse_recovery_journal(raw, captured[PROGRESS_FILE_NAME], profile=SHIKI_USER)
        try:
            cur = json.loads(captured["stats_current.json"])
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("Текущий квартал повреждён") from None
        if not isinstance(cur, dict):
            raise ValueError("Текущий квартал повреждён")
        validate_pending_quarter_delivery(cur)
        validate_recovery_set(journal, cur)
    return members


def _capture_feedback_member(
    cancelled: threading.Event, member: _BackupManifestMember,
) -> _BackupMember | None:
    """Снять независимый файл откликов. При повреждении сохранить остальной набор."""
    try:
        captured, _ = _read_backup_members(cancelled, (member,), 0)
        state = feedback.parse(captured[0].data, profile=SHIKI_USER, owner=OWNER_ID)
        feedback.prune(state, int(time.time()))
        return _BackupMember(member.name, feedback.serialize(state).encode("utf-8"))
    except (OSError, BackupLimitError, feedback.FeedbackStateError) as exc:
        log.warning("Бэкап: пропущены отклики подписчиков (%s).", type(exc).__name__)
        return None


async def _build_backup_zip(
    *, full_export: bool = False, skipped_members: list[str] | None = None,
) -> tuple[bytes, int]:
    """Снять согласованный набор восстановления либо полный экспорт."""
    cancelled = threading.Event()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shikibot-backup")
    try:
        async with restorable_state_transaction():
            generation = restorable_restore_generation()
            manifest = await _run_backup_worker(
                executor,
                cancelled,
                _scan_backup_manifest,
                full_export,
            )
            restorable_manifest = tuple(
                member for member in manifest if member.restorable and member.name != feedback.FILE_NAME
            )
            restorable_members, total = await _run_backup_worker(
                executor,
                cancelled,
                _read_backup_members,
                restorable_manifest,
                0,
            )
            restorable_members = await _run_backup_worker(
                executor, cancelled, _active_history_members, restorable_members,
            )
            feedback_member = next((member for member in manifest if member.name == feedback.FILE_NAME), None)
            if feedback_member is not None:
                captured = await _run_backup_worker(
                    executor, cancelled, _capture_feedback_member, feedback_member,
                )
                if captured is None:
                    if skipped_members is not None:
                        skipped_members.append(feedback.FILE_NAME)
                else:
                    if len(manifest) > _BACKUP_ARCHIVE_MAX_MEMBERS:
                        raise BackupLimitError(f"в архиве больше {_BACKUP_ARCHIVE_MAX_MEMBERS} файлов")
                    total += len(captured.data)
                    _validate_backup_total(total)
                    restorable_members += (captured,)

        _ensure_backup_generation(generation)
        export_manifest = tuple(
            member for member in manifest if not member.restorable
        )
        export_members, _ = await _run_backup_worker(
            executor,
            cancelled,
            _read_backup_members,
            export_manifest,
            total,
        )
        _ensure_backup_generation(generation)
        members = tuple(
            sorted(
                (*restorable_members, *export_members),
                key=lambda member: member.name,
            )
        )
        data = await _run_backup_worker(
            executor,
            cancelled,
            _compress_backup_zip,
            members,
        )
        _ensure_backup_generation(generation)
        return data, generation
    finally:
        cancelled.set()
        executor.shutdown(wait=True, cancel_futures=True)


async def send_backup(bot: Bot, caption: str, *, full_export: bool = False) -> bool:
    """Отправить recovery-копию; полный экспорт выбирается только вручную.

    Автоматическим вызовам возвращаем False при сбое. Для полного экспорта
    BackupLimitError передаёт безопасную причину отказа в ручной интерфейс.
    """
    global _last_backup_sent_at
    skipped_members: list[str] = []
    try:
        data, generation = await _build_backup_zip(full_export=full_export, skipped_members=skipped_members)
    except BackupLimitError as e:
        log.warning("send_backup: превышен лимит архива: %s", e)
        if full_export:
            raise
        return False
    except BackupSnapshotInvalidated:
        log.warning("send_backup: snapshot устарел после восстановления состояния.")
        return False
    except Exception as e:
        log.error("send_backup: не удалось собрать архив: %s", e)
        return False
    filename = _backup_filename(full_export=full_export)
    if feedback.FILE_NAME in skipped_members:
        caption += "\n\n⚠️ Отклики подписчиков пропущены: файл повреждён или недоступен."

    async def _before_attempt():
        _ensure_backup_generation(generation)

    async def _send_document():
        return await bot.send_document(
            OWNER_ID,
            document=BufferedInputFile(data, filename=filename),
            caption=caption,
            parse_mode=ParseMode.HTML,
        )

    try:
        sent = await send_with_retry(
            _send_document,
            policy=RetryPolicy.AT_LEAST_ONCE,
            before_attempt=_before_attempt,
        )
        if not sent.delivered:
            log.warning(
                "send_backup: отправка не подтверждена (outcome=%s, attempts=%d, type=%s).",
                sent.outcome.value, len(sent.attempts), type(sent.error).__name__,
            )
            return False
        _ensure_backup_generation(generation)
        if sent.duplicate_possible:
            log.warning("send_backup: доставка подтверждена; возможен дубль предыдущей попытки.")
        log.info("send_backup: архив отправлен владельцу (%d байт).", len(data))
        if not full_export:
            _last_backup_sent_at = time.monotonic()
        return True
    except BackupSnapshotInvalidated:
        log.warning("send_backup: restore отменил подтверждение старого snapshot.")
        return False
    except Exception as e:
        log.error("send_backup: не удалось отправить владельцу: %s", e)
        return False


async def _shutdown_backup(bot: Bot) -> None:
    """Финальный бэкап при остановке. aiogram сам ловит SIGTERM/SIGINT и эмитит
    событие shutdown, к которому мы цепляемся (dp.shutdown.register). SIGTERM от
    хостинга = плановый редеплой/рестарт. Это ДОПОЛНЕНИЕ к событийным авто-бэкапам,
    а не замена: ловит «последнюю милю» перед смертью контейнера. Дебаунс — если
    бэкап уходил только что, второй не шлём. Короткий таймаут — лучше не успеть,
    чем зависнуть и быть убитым жёстко на полпути. SIGKILL/OOM/слишком короткий
    grace этим не покрыть by design — на то и событийные бэкапы (две сети внахлёст).
    После deadline send_backup кооперативно останавливает и дожидается своего
    chunked worker; compression, retry и upload после возврата не продолжаются.
    Бонус: само сообщение — сигнал владельцу «бот гасится», на проде нетипично."""
    if (_last_backup_sent_at is not None
            and time.monotonic() - _last_backup_sent_at < SHUTDOWN_BACKUP_DEBOUNCE):
        log.info("_shutdown_backup: недавний бэкап свежий, на shutdown не дублирую.")
        return
    caption = (f"🔻 Бот завершает работу (SIGTERM). Финальный снапшот состояния.\n\n"
               f"{BACKUP_TAG}")
    try:
        await asyncio.wait_for(send_backup(bot, caption), timeout=SHUTDOWN_BACKUP_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("_shutdown_backup: отправка не уложилась в %d с — выходим без бэкапа.",
                    SHUTDOWN_BACKUP_TIMEOUT)


def _is_allowed_import_member(name: str) -> bool:
    """Разрешено ли имя из архива к восстановлению?
    Бел.список: blocked_users.json, facts.json, known_users.json,
    subscribers.json, stats_current.json, event_journal.json, notification_progress.json,
    update_state.json, user_alerts.json
    и кварталы.
    Глушим zip-slip: '..'-сегменты, абсолютные пути и бэкслеши отвергаем."""
    if not name or name.endswith("/"):
        return False
    if name.startswith("/") or "\\" in name or ".." in name.split("/"):
        return False
    if name in _IMPORT_ALLOWED_FILES:
        return True
    parts = name.split("/")
    return (
        len(parts) == 2
        and parts[0] == _IMPORT_ALLOWED_DIR
        and parts[1].endswith(".json")
    )


def _valid_import_payload(name: str, obj) -> bool:
    """Грубая проверка структуры восстанавливаемого файла: чтобы синтаксически
    валидный, но мусорный по смыслу JSON не затёр рабочее состояние. Проверяем
    ровно ту форму, которую ждут загрузчики (load_subscribers/load_stats_current
    и чтение снапшотов), не строже — иначе отвергли бы легитимные старые файлы."""
    if name == "blocked_users.json":
        try:
            blocked_users_from_payload(obj)
        except BlockedUsersStateError:
            return False
        return True
    if name == "subscribers.json":
        try:
            subscriber_state_from_payload(obj, strict_schedule=True)
        except SubscriptionBackupStateError:
            raise
        except OutboxStateError:
            raise
        except ValueError:
            return False
        return True
    if name == "known_users.json":
        try:
            known_users_from_payload(obj)
        except KnownUsersStateError:
            return False
        return True
    if name == "user_alerts.json":
        try:
            user_alerts_from_payload(obj)
        except UserAlertsStateError:
            return False
        return True
    if name == "stats_current.json":
        if isinstance(obj, dict):
            if "period" in obj:
                validate_quarter_period(obj["period"])
            # Ошибка декодирования JPEG отменяет импорт до блокировки и записи.
            validate_pending_quarter_delivery(obj, decode_photos=True)
            if PROJECTION_KEY in obj:
                validate_projection(obj[PROJECTION_KEY])
            validate_event_time(obj)
            stats_current_json(obj)
            if obj.get("pending_quarter_delivery") is not None and not isinstance(obj.get("events"), list):
                raise QuarterDeliveryStateError("current_structure")
        return (isinstance(obj, dict) and "period" in obj
                and isinstance(obj.get("events"), list))
    if name == "update_state.json":
        legacy_keys = {
            "last_checked_at",
            "latest_version",
            "release_url",
            "last_notified_version",
        }
        current_keys = legacy_keys | {"latest_main_version"}
        return (
            isinstance(obj, dict)
            and set(obj) in (legacy_keys, current_keys)
            and all(
                value is None or isinstance(value, str)
                for value in obj.values()
            )
        )
    if name.startswith(_IMPORT_ALLOWED_DIR + "/"):
        return isinstance(obj, dict) and "period" in obj
    return False


def _subscriber_state_from_import_payload(payload: str) -> SubscriberState:
    """Разобрать уже проверенный candidate subscribers.json."""
    return subscriber_state_from_payload(
        json.loads(payload),
        strict_schedule=True,
    )


def _prepare_history_restore_candidate(pending: dict[str, str]) -> dict[str, str]:
    """Полный recovery-набор либо явная граница старого квартального архива."""
    if "event_journal.json" in pending:
        if "stats_current.json" not in pending:
            raise ValueError("Журнал требует соответствующий текущий квартал в архиве")
        progress = pending.get(PROGRESS_FILE_NAME)
        journal = parse_recovery_journal(
            pending["event_journal.json"].encode("utf-8"),
            progress.encode("utf-8") if progress is not None else None,
            profile=SHIKI_USER,
        )
        cur = json.loads(pending["stats_current.json"])
        validate_recovery_set(journal, cur)
    elif PROGRESS_FILE_NAME in pending:
        raise ValueError("Прогресс уведомлений требует журнал истории и текущий квартал")
    elif "stats_current.json" in pending:
        cur = json.loads(pending["stats_current.json"])
        if PROJECTION_KEY in cur:
            raise ValueError("Архив с привязанным кварталом требует журнал истории")
        journal = load_event_journal()
        if journal is not None:
            cur[PROJECTION_KEY] = {
                "journal_id": journal["journal_id"],
                "baseline_seq": journal["processed_seq"],
                "applied_seq": journal["processed_seq"],
            }
            validate_recovery_set(journal, cur)
    if "stats_current.json" in pending:
        # После legacy-binding повторно резервируем последующие штатные записи.
        pending = {**pending, "stats_current.json": stats_current_json(cur)}
    return pending


def _prepare_access_restore_candidate(pending: dict[str, str]) -> dict[str, str]:
    """Согласовать список блокировок и подписчиков в полном кандидате восстановления.

    Любой восстановленный список подписчиков фильтруется текущим или новым
    списком блокировок. Новый список блокировок удаляет совпавших пользователей
    из текущих подписчиков в той же транзакции восстановления.
    """
    access_names = {"blocked_users.json", "subscribers.json"}
    if not access_names.intersection(pending):
        return pending

    if "blocked_users.json" in pending:
        blocked = blocked_users_from_payload(json.loads(pending["blocked_users.json"]))
    else:
        try:
            blocked = load_blocked_users()
        except BlockedUsersStateError as e:
            raise ValueError(
                "текущий список блокировок повреждён; сначала восстанови blocked_users.json"
            ) from e

    if "subscribers.json" in pending:
        subscriber_state = _subscriber_state_from_import_payload(
            pending["subscribers.json"]
        )
        if subscriber_state.schedule_missing:
            restored_at = time.time()
            ensure_backup_schedule(subscriber_state, now=restored_at)
            if "stats_current.json" in pending:
                legacy_current = json.loads(pending["stats_current.json"])
                legacy_anchor = _valid_past_timestamp(
                    legacy_current.get("last_backup_at"),
                    restored_at,
                )
                subscriber_state.backup_schedule["weekly_started_at"] = (
                    legacy_anchor if legacy_anchor is not None else restored_at
                )
        subscribers = subscriber_state.subscribers
        publish_subscribers = True
    else:
        subscriber_state = load_subscriber_state(strict_subscribers=True)
        subscribers = subscriber_state.subscribers
        publish_subscribers = any(user_id in subscribers for user_id in blocked)
        if publish_subscribers and subscriber_state.schedule_missing:
            ensure_backup_schedule(subscriber_state, now=time.time())

    filtered = {
        chat_id: name
        for chat_id, name in subscribers.items()
        if chat_id not in blocked
    }
    if publish_subscribers:
        subscriber_state.subscribers = filtered
        pending["subscribers.json"] = storage_subscriber_state_json(subscriber_state)
    return pending


def _publish_staged_file(source: Path, target: Path) -> None:
    """Атомарно опубликовать заранее записанный файл восстановления."""
    target.parent.mkdir(parents=True, exist_ok=True)
    source.replace(target)


def _publish_restore_files(pending: dict[str, str], *, remove: tuple[str, ...] = ()) -> list[str]:
    """Применить набор файлов с откатом при ошибке текущего процесса.

    Новые данные и снимки заменяемых файлов сначала записываются рядом с
    DATA_DIR. Поэтому публикация идёт атомарными rename, а уже опубликованные
    файлы можно вернуть без новой записи и дополнительного места на диске.
    """
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".restore-",
            suffix=".tmp",
            dir=DATA_DIR,
            ignore_cleanup_errors=True,
        ) as raw_stage:
            stage = Path(raw_stage)
            new_root = stage / "new"
            old_root = stage / "old"
            existed: dict[str, bool] = {}

            changes = {**pending, **{name: None for name in remove}}
            for name, payload in tuple(changes.items()):
                target = DATA_DIR / name
                try:
                    is_file = target.is_file()
                    if name == feedback.FILE_NAME and not is_file and target.exists():
                        raise OSError("feedback_target_not_regular")
                    old_data = target.read_bytes() if is_file else None
                except OSError as exc:
                    if name != feedback.FILE_NAME:
                        raise
                    log.warning("Восстановление: недоступен локальный файл откликов (%s).", type(exc).__name__)
                    del changes[name]
                    continue
                if payload is not None:
                    _atomic_write(new_root / name, payload)
                existed[name] = old_data is not None
                if existed[name]:
                    original = old_root / name
                    original.parent.mkdir(parents=True, exist_ok=True)
                    original.write_bytes(old_data)

            if not changes:
                raise ValueError("нет файлов, которые можно безопасно восстановить")
            published: list[str] = []
            try:
                for name, payload in changes.items():
                    if payload is None:
                        (DATA_DIR / name).unlink(missing_ok=True)
                    else:
                        _publish_staged_file(new_root / name, DATA_DIR / name)
                    published.append(name)
            except Exception as publish_error:
                rollback_errors: list[Exception] = []
                for name in reversed(published):
                    target = DATA_DIR / name
                    try:
                        if existed[name]:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            (old_root / name).replace(target)
                        else:
                            target.unlink(missing_ok=True)
                    except Exception as rollback_error:
                        rollback_errors.append(rollback_error)
                if rollback_errors:
                    log.critical(
                        "restore_backup_zip: публикация и откат завершились ошибкой: %s; %s",
                        publish_error,
                        rollback_errors,
                    )
                    raise ValueError(
                        "не удалось применить архив и полностью вернуть исходное состояние"
                    ) from publish_error
                raise ValueError(
                    "не удалось применить архив; исходное состояние восстановлено"
                ) from publish_error
            return [name for name, payload in changes.items() if payload is not None]
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"не удалось подготовить восстановление: {e}") from e


def _validate_import_metadata(infos: list[zipfile.ZipInfo]) -> None:
    """Проверить ресурсные границы архива до чтения его содержимого."""
    if len(infos) > _IMPORT_ARCHIVE_MAX_MEMBERS:
        raise ValueError(
            f"в архиве больше {_IMPORT_ARCHIVE_MAX_MEMBERS} файлов и каталогов"
        )

    restorable_size = 0
    for info in infos:
        if info.is_dir() or not _is_allowed_import_member(info.filename):
            continue
        if info.filename == feedback.FILE_NAME:
            # У откликов свой предел, а валидный снимок войдёт в общий лимит перед публикацией.
            continue
        if info.file_size > _IMPORT_MEMBER_MAX_BYTES:
            raise ValueError(
                f"файл {info.filename} больше {_IMPORT_MEMBER_MAX_BYTES // (1024 * 1024)} МиБ"
            )
        restorable_size += info.file_size
        if restorable_size > _IMPORT_TOTAL_MAX_BYTES:
            raise ValueError(
                "суммарный размер восстанавливаемых файлов больше "
                f"{_IMPORT_TOTAL_MAX_BYTES // (1024 * 1024)} МиБ"
            )


async def restore_backup_zip(raw: bytes) -> dict:
    """Восстанавливаем состояние из архива по белому списку.
    Все разрешённые члены сперва валидируем как JSON, затем публикуем из
    staging-каталога под общим lock; ошибка публикации запускает откат уже
    заменённых файлов.
    Возвращаем {'restored': [...], 'skipped': [...]}.
    Бросаем ValueError, если архив битый или в нём нет ни одного валидного
    файла из белого списка."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as e:
        raise ValueError(f"битый zip-архив: {e}") from e

    restored: list[str] = []
    skipped: list[str] = []
    pending: dict[str, str] = {}
    invalid_access_members: set[str] = set()
    restored_fact_document: FactBankDocument | None = None
    with zf:
        infos = zf.infolist()
        _validate_import_metadata(infos)
        feedback_infos = [info for info in infos if info.filename == feedback.FILE_NAME and not info.is_dir()]
        for info in infos:
            name = info.filename
            if info.is_dir():
                continue
            if not _is_allowed_import_member(name):
                skipped.append(name)
                continue
            if name == "facts.json":
                try:
                    fact_raw = zf.read(info)
                except (
                    zipfile.BadZipFile,
                    RuntimeError,
                    NotImplementedError,
                    OSError,
                    EOFError,
                    zlib.error,
                    lzma.LZMAError,
                ) as e:
                    raise ValueError(
                        "facts.json в архиве повреждён; восстановление отменено"
                    ) from e
                try:
                    restored_fact_document = parse_fact_bank_bytes(fact_raw)
                except FactBankValidationError as e:
                    raise ValueError(
                        "facts.json в архиве повреждён; восстановление отменено"
                    ) from e
                pending[name] = serialize_fact_bank(restored_fact_document)
                continue
            if name in {"event_journal.json", PROGRESS_FILE_NAME}:
                try:
                    document = (
                        parse_history_member(zf.read(info), profile=SHIKI_USER)
                        if name == "event_journal.json"
                        else parse_progress_member(zf.read(info))
                    )
                except (
                    ValueError, OSError, RuntimeError, zipfile.BadZipFile,
                    NotImplementedError, EOFError, zlib.error, lzma.LZMAError,
                ):
                    raise ValueError(f"Файл {name} в архиве повреждён; восстановление отменено") from None
                pending[name] = compact_json(document)
                continue
            if name == feedback.FILE_NAME:
                continue
            if name in {ACHIEVEMENTS_FILE_NAME, BOT_ACHIEVEMENTS_FILE_NAME}:
                try:
                    if name == ACHIEVEMENTS_FILE_NAME:
                        document = parse_achievement_member(zf.read(info), profile=SHIKI_USER, owner_id=OWNER_ID)
                    else:
                        document = parse_bot_member(
                            zf.read(info), catalog=bot_catalog.BOT_ACHIEVEMENTS,
                            profile=SHIKI_USER, owner_id=OWNER_ID,
                        )
                except (
                    ValueError, OSError, RuntimeError, zipfile.BadZipFile,
                    NotImplementedError, EOFError, zlib.error, lzma.LZMAError,
                ):
                    raise ValueError(f"Файл {name} в архиве повреждён; восстановление отменено") from None
                pending[name] = compact_json(document)
                continue
            try:
                payload = zf.read(info).decode("utf-8")
                obj = json.loads(payload)   # синтаксически валидный JSON?
                if name == "subscribers.json":
                    obj = parse_subscriber_payload(payload.encode("utf-8"), _IMPORT_MEMBER_MAX_BYTES)
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                RecursionError,
                zipfile.BadZipFile,
                RuntimeError,
                NotImplementedError,
                OSError,
                EOFError,
                zlib.error,
                lzma.LZMAError,
            ) as e:
                if name in _STRICT_IMPORT_FILES:
                    raise ValueError(
                        f"{name} в архиве повреждён; восстановление отменено"
                    ) from e
                log.warning("restore_backup_zip: пропускаю битый %s: %s", name, e)
                skipped.append(name)
                if name in {"blocked_users.json", "subscribers.json"}:
                    invalid_access_members.add(name)
                continue
            if not _valid_import_payload(name, obj):   # и похож на ожидаемую структуру?
                if name in _STRICT_IMPORT_FILES:
                    raise ValueError(
                        f"{name} в архиве повреждён; восстановление отменено"
                    )
                log.warning("restore_backup_zip: %s не похож на ожидаемый формат — пропускаю.", name)
                skipped.append(name)
                if name in {"blocked_users.json", "subscribers.json"}:
                    invalid_access_members.add(name)
                continue
            pending[name] = payload

        if feedback_infos:
            try:
                if len(feedback_infos) != 1:
                    raise feedback.FeedbackStateError("duplicate_member")
                info = feedback_infos[0]
                if info.file_size > feedback.MAX_BYTES:
                    raise feedback.FeedbackStateError("size")
                document = feedback.parse(zf.read(info), profile=SHIKI_USER, owner=OWNER_ID)
            except (
                ValueError, OSError, RuntimeError, zipfile.BadZipFile,
                NotImplementedError, EOFError, zlib.error, lzma.LZMAError,
            ) as exc:
                log.warning("Восстановление: пропущены отклики подписчиков (%s).", type(exc).__name__)
                skipped.append(feedback.FILE_NAME)
            else:
                pending[feedback.FILE_NAME] = feedback.serialize(document)

    if not pending:
        raise ValueError("в архиве нет валидных файлов из белого списка")
    if (
        "blocked_users.json" in invalid_access_members
        and "subscribers.json" in pending
    ):
        raise ValueError(
            "список блокировок в архиве повреждён; подписчики не восстановлены"
        )

    async with restorable_state_transaction():
        if feedback.FILE_NAME in pending:
            document = feedback.parse(
                pending[feedback.FILE_NAME].encode("utf-8"), profile=SHIKI_USER, owner=OWNER_ID,
            )
            now = int(time.time())
            feedback.prune(document, now)
            feedback.close_restored_inputs(document, now)
            pending[feedback.FILE_NAME] = feedback.serialize(document)
        pending = _prepare_history_restore_candidate(pending)
        pending = _prepare_access_restore_candidate(pending)
        sizes = [json_publication_size(payload) for payload in pending.values()]
        if any(size > _IMPORT_MEMBER_MAX_BYTES for size in sizes) or sum(sizes) > _IMPORT_TOTAL_MAX_BYTES:
            raise ValueError("Подготовленный recovery-набор превышает предел размера")
        remove = (
            (PROGRESS_FILE_NAME,)
            if "event_journal.json" in pending and PROGRESS_FILE_NAME not in pending
            else ()
        )
        restored = _publish_restore_files(pending, remove=remove)
        if feedback.FILE_NAME in pending and feedback.FILE_NAME not in restored:
            skipped.append(feedback.FILE_NAME)
        mark_restorable_state_restored()
        if restored_fact_document is not None:
            activate_restored_fact_bank(restored_fact_document)
    log.info("restore_backup_zip: восстановлено %d, пропущено %d.",
             len(restored), len(skipped))
    return {"restored": restored, "skipped": skipped}


async def _backup_after_subscription(bot: Bot) -> bool:
    """Если rolling-окно открыто, доставить накопленный subscription batch."""
    async with automatic_backup_delivery():
        now = time.time()
        async with restorable_state_transaction():
            state = load_subscriber_state(strict_subscribers=True)
            if _prepare_schedule(state, now):
                save_subscriber_state(state)
            pending = state.backup_schedule.get("pending")
            if pending is None or not _subscription_backup_due(
                state.backup_schedule,
                now,
            ):
                return False
            delivered = dict(pending)
            subscriber_count = len(state.subscribers)
            generation = restorable_restore_generation()

        if not await send_backup(
            bot,
            _subscription_backup_caption(delivered, subscriber_count),
        ):
            return False

        completed_at = time.time()
        async with restorable_state_transaction():
            if restorable_restore_generation() != generation:
                log.warning(
                    "subscription backup: состояние восстановлено во время "
                    "отправки; успех не подтверждаю."
                )
                return False
            state = load_subscriber_state(strict_subscribers=True)
            current = state.backup_schedule.get("pending")
            if current is None:
                log.warning(
                    "subscription backup: pending исчез во время отправки; "
                    "успех не подтверждаю в durable state."
                )
                return False
            try:
                remaining = _remaining_pending_after_success(current, delivered)
            except SubscriptionBackupStateError as e:
                log.warning(
                    "subscription backup: состояние заменено во время отправки: %s",
                    e,
                )
                return False
            state.backup_schedule["last_backup_at"] = completed_at
            state.backup_schedule["pending"] = remaining
            save_subscriber_state(state)
        return True


async def _weekly_backup_if_due(bot: Bot, cur: dict) -> dict:
    """Доставить weekly fallback только после полного семидневного интервала."""
    async with automatic_backup_delivery():
        now = time.time()
        async with restorable_state_transaction():
            state = load_subscriber_state(strict_subscribers=True)
            if _prepare_schedule(state, now):
                save_subscriber_state(state)
            schedule = state.backup_schedule
            if _subscription_backup_due(schedule, now):
                return cur
            last = _valid_past_timestamp(schedule.get("last_backup_at"), now)
            weekly_started = _valid_past_timestamp(
                schedule.get("weekly_started_at"),
                now,
            )
            anchor = last if last is not None else weekly_started
            if anchor is None or now - anchor < WEEKLY_BACKUP_INTERVAL:
                return cur
            expected_state = storage_subscriber_state_json(state)
            subscriber_count = len(state.subscribers)
            generation = restorable_restore_generation()

        caption = (
            "🗓️ Еженедельный бэкап состояния.\n"
            f"Подписчиков: <b>{subscriber_count}</b>\n\n{BACKUP_TAG}"
        )
        if not await send_backup(bot, caption):
            return cur

        completed_at = time.time()
        async with restorable_state_transaction():
            if restorable_restore_generation() != generation:
                log.warning(
                    "weekly backup: состояние восстановлено во время отправки; "
                    "успех не подтверждаю."
                )
                return cur
            state = load_subscriber_state(strict_subscribers=True)
            if storage_subscriber_state_json(state) != expected_state:
                log.warning(
                    "weekly backup: subscriber-state изменился во время отправки; "
                    "успех не подтверждаю в durable state."
                )
                return cur
            state.backup_schedule["last_backup_at"] = completed_at
            save_subscriber_state(state)
    return cur


