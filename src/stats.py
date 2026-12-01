# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""
Статистика ShikiUpdatesBot.

Доменный слой: агрегирование списков, синхронизация stats_all, события
текущего квартала, снапшоты кварталов, построение типизированных отчётов
(/stats, квартальный), чистая логика подбора запланированного.
Синхронизация делегирует сбор избранного модулю favourites.
"""

import asyncio
import json
import math
import random
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from fractions import Fraction
from urllib.parse import urlsplit

import aiohttp

from bot_achievement_delivery import capture_bot_achievement_sync
from config import (
    QUARTERS_DIR,
    SHIKI_BASE_URL,
    log,
)
from event_journal_schema import JOURNAL_MAX_BYTES
from event_time_stats import (
    EVENT_TIME_KEY,
    correction_periods,
    period_start,
)
from favourites import (
    FAVOURITES_UNSET,
    _collect_favourites,
)
from messages import (
    _avg_score_from_dist,
    _pct_diff,
)
from reading_catalog import (
    reading_evidence,
    reading_family_inputs,
)
from report_model import (
    Bold,
    Heading,
    Italic,
    Line,
    Link,
    Report,
    Row,
    Rows,
    Section,
    Text,
    Unit,
    heading,
    line,
    section,
    unit,
)
from report_titles import _title_inline
from shiki_api import (
    _STAT_STATUSES,
    RANOBE_KINDS,
    ProfilePrivacyError,
    fetch_list_export,
    fetch_meta_batch,
    is_relevant,
    translate_origin,
)
from storage import (
    QuarterDeliveryStateError,
    _atomic_write,
    json_publication_size,
    load_stats_all,
    load_stats_current,
    restorable_restore_generation,
    save_stats_all,
)
from taste_card import (
    QuarterCard,
    rank_completed_genres,
)
from utils import (
    _is_partial_quarter,
    _parse_iso_utc,
    _rel_url,
    _safe_int,
    _utcnow,
    canonical_title_id,
    current_quarter,
    personal_score,
    quarter_label,
    russian_count_word,
    tracking_period_label,
)

# ═══════════════════════════════════════════════════════════════════
#  СТАТИСТИКА: АГРЕГАЦИЯ, СИНХРОНИЗАЦИЯ, ОТЧЁТЫ, РОТАЦИЯ КВАРТАЛА
# ═══════════════════════════════════════════════════════════════════

# Локализация kind для разбивки в шапке статистики
_KIND_RU_ANIME: dict[str, str] = {
    "tv":    "Сериалы",
    "movie": "Фильмы",
    "ova":   "OVA",
    "ona":   "ONA",
}

_KIND_RU_MANGA: dict[str, str] = {
    "manga":       "Манга",
    "manhwa":      "Манхва",
    "manhua":      "Маньхуа",
    "light_novel": "Ранобэ",
    "novel":       "Новеллы",
    "ranobe":      "Ранобэ",
}

_MANGA_REPORT_LABELS = {
    "manga": "МАНГА",
    "ranobe": "РАНОБЭ",
    "unknown": "НЕ ОПРЕДЕЛЕНО",
}
_MANGA_REPORT_EMOJIS = {
    "manga": "📚",
    "ranobe": "📖",
    "unknown": "⚠️",
}

PICK_CATEGORY_ANIME = "anime"
PICK_CATEGORY_MANGA = "manga"
PICK_CATEGORY_RANOBE = "ranobe"
PICK_CATEGORY_UNKNOWN = "unknown"
_MANGA_PRESENTATION_KINDS: frozenset[str] = frozenset({
    "manga",
    "manhwa",
    "manhua",
})

_META_ACTIVE_STATUSES: frozenset[str] = frozenset({
    "planned",
    "watching",
    "rewatching",
    "on_hold",
})
_META_TERMINAL_STATUSES: frozenset[str] = frozenset({
    "completed",
    "dropped",
})
_META_ACTIVE_MAX_AGE = timedelta(days=7)
_META_TERMINAL_MAX_AGE = timedelta(days=30)
_META_MAINTENANCE_LIMIT = 50

_QUARTER_TITLE_FIELDS: tuple[str, ...] = (
    "title",
    "title_en",
    "score",
    "status",
    "rewatches",
    "url",
    "poster_url",
    "kind",
    "release_status",
    "year",
    "shiki_score",
    "genres",
    "themes",
    "demographic",
    "meta_updated_at",
    "episodes_watched",
    "episodes_total",
    "duration",
    "rating",
    "origin",
    "studios",
    "chapters_read",
    "volumes_read",
    "chapters_total",
    "volumes_total",
    "publishers",
)


@dataclass(frozen=True)
class PickCandidate:
    """Нормализованный локальный кандидат для меню /pick."""

    id: str
    category: str
    title: str
    url: str
    year: int | None
    genres: tuple[str, ...]
    title_en: str = ""
    poster_url: str = ""
    kind: str = ""
    shiki_score: float | None = None
    themes: tuple[str, ...] = ()
    demographic: tuple[str, ...] = ()
    episodes_total: int | None = None
    duration: int | None = None
    rating: str = ""
    origin: str = ""
    studios: tuple[str, ...] = ()
    chapters_total: int | None = None
    volumes_total: int | None = None
    publishers: tuple[str, ...] = ()


@dataclass(frozen=True)
class PickCatalog:
    """Классифицированный planned-срез одного stats_all snapshot."""

    anime: tuple[PickCandidate, ...]
    manga: tuple[PickCandidate, ...]
    ranobe: tuple[PickCandidate, ...]
    unresolved_count: int
    updated_at: str | None

    def candidates_for(self, category: str) -> tuple[PickCandidate, ...]:
        """Вернуть неизменяемый пул известной пользовательской категории."""
        if category == PICK_CATEGORY_ANIME:
            return self.anime
        if category == PICK_CATEGORY_MANGA:
            return self.manga
        if category == PICK_CATEGORY_RANOBE:
            return self.ranobe
        return ()


@dataclass(frozen=True)
class PickSelection:
    """Результат выбора и новое состояние цикла без повторов."""

    candidate: PickCandidate | None
    shown_ids: frozenset[str]
    pool_reset: bool


def classify_manga_presentation_kind(kind: object) -> str:
    """Классифицировать manga-domain kind без догадок и побочных эффектов."""
    if not isinstance(kind, str):
        return PICK_CATEGORY_UNKNOWN
    normalized = kind.strip().lower()
    if normalized in RANOBE_KINDS:
        return PICK_CATEGORY_RANOBE
    if normalized in _MANGA_PRESENTATION_KINDS:
        return PICK_CATEGORY_MANGA
    return PICK_CATEGORY_UNKNOWN


def _pick_year(value: object) -> int | None:
    """Оставить только пригодный для десятилетия календарный год."""
    if type(value) is int and 1 <= value <= 9999:
        return value
    return None


def _pick_positive_int(value: object) -> int | None:
    """Оставить только положительное целое локальное значение."""
    if type(value) is int and value > 0:
        return value
    return None


def _pick_score(value: object) -> float | None:
    """Оставить только правдоподобную оценку Shikimori."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        score = float(value)
        if 0 < score <= 10:
            return score
    return None


def _pick_text(value: object) -> str:
    """Нормализовать необязательное локальное текстовое поле."""
    return value.strip() if isinstance(value, str) else ""


def _pick_genres(value: object) -> tuple[str, ...]:
    """Нормализовать жанры, сохранив исходный порядок и регистр."""
    if not isinstance(value, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for raw_genre in value:
        if not isinstance(raw_genre, str):
            continue
        genre = raw_genre.strip()
        key = genre.casefold()
        if not genre or key in seen:
            continue
        seen.add(key)
        result.append(genre)
    return tuple(result)


def _pick_candidate(
    title_id: object,
    record: object,
    category: str,
) -> PickCandidate | None:
    """Построить безопасного кандидата из одной title record."""
    if not _pick_record_is_eligible(record):
        return None
    candidate_id = str(title_id).strip()
    if not candidate_id:
        return None
    raw_title = record.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    raw_url = record.get("url")
    return PickCandidate(
        id=candidate_id,
        category=category,
        title=title or "Без названия",
        url=raw_url.strip() if isinstance(raw_url, str) else "",
        year=_pick_year(record.get("year")),
        genres=_pick_genres(record.get("genres")),
        title_en=_pick_text(record.get("title_en")),
        poster_url=_pick_text(record.get("poster_url")),
        kind=_pick_text(record.get("kind")).lower(),
        shiki_score=_pick_score(record.get("shiki_score")),
        themes=_pick_genres(record.get("themes")),
        demographic=_pick_genres(record.get("demographic")),
        episodes_total=_pick_positive_int(record.get("episodes_total")),
        duration=_pick_positive_int(record.get("duration")),
        rating=_pick_text(record.get("rating")),
        origin=_pick_text(record.get("origin")),
        studios=_pick_genres(record.get("studios")),
        chapters_total=_pick_positive_int(record.get("chapters_total")),
        volumes_total=_pick_positive_int(record.get("volumes_total")),
        publishers=_pick_genres(record.get("publishers")),
    )


def _pick_record_is_eligible(record: object) -> bool:
    """Оставить planned-запись, если она не помечена точным анонсом."""
    if not isinstance(record, dict) or record.get("status") != "planned":
        return False
    release_status = record.get("release_status")
    return not (
        isinstance(release_status, str)
        and release_status.strip().lower() == "anons"
    )


def build_pick_catalog(stats_all: object) -> PickCatalog | None:
    """Собрать planned-каталог или вернуть None для непригодной структуры."""
    if not isinstance(stats_all, dict):
        return None
    sections: dict[str, dict] = {}
    for media in (PICK_CATEGORY_ANIME, PICK_CATEGORY_MANGA):
        section = stats_all.get(media)
        if not isinstance(section, dict) or not isinstance(section.get("titles"), dict):
            return None
        sections[media] = section["titles"]

    anime: list[PickCandidate] = []
    manga: list[PickCandidate] = []
    ranobe: list[PickCandidate] = []
    unresolved_count = 0

    for title_id, record in sections[PICK_CATEGORY_ANIME].items():
        candidate = _pick_candidate(title_id, record, PICK_CATEGORY_ANIME)
        if candidate is not None:
            anime.append(candidate)

    for title_id, record in sections[PICK_CATEGORY_MANGA].items():
        if not _pick_record_is_eligible(record):
            continue
        category = classify_manga_presentation_kind(record.get("kind"))
        if category == PICK_CATEGORY_UNKNOWN:
            unresolved_count += 1
            continue
        candidate = _pick_candidate(title_id, record, category)
        if candidate is None:
            continue
        if category == PICK_CATEGORY_MANGA:
            manga.append(candidate)
        else:
            ranobe.append(candidate)

    updated_at = stats_all.get("updated_at")
    return PickCatalog(
        anime=tuple(anime),
        manga=tuple(manga),
        ranobe=tuple(ranobe),
        unresolved_count=unresolved_count,
        updated_at=updated_at if isinstance(updated_at, str) else None,
    )


def _pick_remaining(
    candidates: tuple[PickCandidate, ...],
    shown_ids: frozenset[str],
) -> tuple[tuple[PickCandidate, ...], frozenset[str], bool]:
    """Вернуть непоказанный остаток или начать новый цикл."""
    remaining = tuple(candidate for candidate in candidates if candidate.id not in shown_ids)
    if remaining:
        return remaining, shown_ids, False
    return candidates, frozenset(), bool(candidates)


def select_pick_candidate(
    candidates: tuple[PickCandidate, ...],
    shown_ids: object = (),
) -> PickSelection:
    """Равномерно выбрать непоказанный вариант и безопасно сбросить цикл."""
    shown = frozenset(str(item) for item in shown_ids) if shown_ids else frozenset()
    remaining, cycle_shown, pool_reset = _pick_remaining(candidates, shown)
    if not remaining:
        return PickSelection(None, shown, False)
    candidate = random.choice(remaining)  # nosec B311  (выбор рекомендации — не крипта)
    return PickSelection(candidate, cycle_shown | {candidate.id}, pool_reset)


def _pick_decade(candidate: PickCandidate) -> int | None:
    """Вернуть начало десятилетия только при известном годе."""
    if candidate.year is None:
        return None
    return candidate.year // 10 * 10


def _pick_genre_keys(candidate: PickCandidate) -> frozenset[str]:
    """Подготовить регистронезависимое множество жанров для сравнения."""
    return frozenset(genre.casefold() for genre in candidate.genres)


def select_contrast_pick_candidate(
    candidates: tuple[PickCandidate, ...],
    anchor: PickCandidate,
    shown_ids: object = (),
) -> PickSelection:
    """Выбрать контраст: другое десятилетие, затем минимум общих жанров."""
    shown = frozenset(str(item) for item in shown_ids) if shown_ids else frozenset()
    remaining, cycle_shown, pool_reset = _pick_remaining(candidates, shown)
    if not remaining:
        return PickSelection(None, shown, False)

    if len(candidates) > 1:
        without_anchor = tuple(item for item in remaining if item.id != anchor.id)
        if not without_anchor and pool_reset:
            without_anchor = tuple(item for item in candidates if item.id != anchor.id)
        if without_anchor:
            remaining = without_anchor

    anchor_decade = _pick_decade(anchor)
    if anchor_decade is not None:
        different_decade = tuple(
            item
            for item in remaining
            if _pick_decade(item) is not None and _pick_decade(item) != anchor_decade
        )
        if different_decade:
            remaining = different_decade

    anchor_genres = _pick_genre_keys(anchor)
    if anchor_genres:
        known_genres = tuple(item for item in remaining if item.genres)
        if known_genres:
            overlaps = {
                item.id: len(anchor_genres & _pick_genre_keys(item))
                for item in known_genres
            }
            minimum = min(overlaps.values())
            remaining = tuple(item for item in known_genres if overlaps[item.id] == minimum)

    candidate = random.choice(remaining)  # nosec B311  (выбор рекомендации — не крипта)
    return PickSelection(candidate, cycle_shown | {candidate.id}, pool_reset)


def _merge_title_record(
    media: str,
    export_row: dict,
    meta: dict | None,
    previous: dict | None = None,
    meta_updated_at: str | None = None,
) -> dict:
    """
    Собираем одну запись titles{} из строки экспорта и метаданных GraphQL.
    meta может быть None — тогда метаданные пустые, но пользовательские данные есть.
    При ремонте сохраняем уже известный release_status, если свежий ответ пуст.
    """
    meta = meta or {}
    previous = previous or {}
    record = {
        "title":    export_row.get("target_title_ru") or export_row.get("target_title") or "???",
        "title_en": export_row.get("target_title") or "",
        "score":    personal_score(export_row.get("score")) or 0,
        "status":   (export_row.get("status") or "").lower(),
        "rewatches": _safe_int(export_row.get("rewatches")),
        "url":       meta.get("url") or "",
        "poster_url": meta.get("poster_url") or "",
        "kind":      meta.get("kind") or "",
        "release_status": meta.get("release_status") or previous.get("release_status") or "",
        "year":      meta.get("year"),
        "shiki_score": meta.get("shiki_score"),
        "genres":      meta.get("genres") or [],
        "themes":      meta.get("themes") or [],
        "demographic": meta.get("demographic") or [],
    }
    if media == "anime":
        record.update({
            "episodes_watched": _safe_int(export_row.get("episodes")),
            "episodes_total":   meta.get("episodes_total"),
            "duration":         meta.get("duration"),
            "rating":           meta.get("rating"),
            "origin":           meta.get("origin"),
            "studios":          meta.get("studios") or [],
        })
    else:
        record.update({
            "chapters_read":  _safe_int(export_row.get("chapters")),
            "volumes_read":   _safe_int(export_row.get("volumes")),
            "chapters_total": meta.get("chapters_total"),
            "volumes_total":  meta.get("volumes_total"),
            "publishers":     meta.get("publishers") or [],
            "reading_evidence": reading_evidence(meta),
        })
    if meta_updated_at is not None:
        record["meta_updated_at"] = meta_updated_at
    comment = _normalize_list_comment(export_row.get("text"))
    if comment is not None:
        record["comment"] = comment
    return record


def _normalize_list_comment(value: object) -> str | None:
    """Нормализовать комментарий list_export или вернуть отсутствие значения."""
    if not isinstance(value, str):
        return None
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    return normalized or None


def _sync_list_comment(record: dict, export_row: dict) -> bool:
    """Применить authoritative comment export-строки и вернуть факт изменения."""
    comment = _normalize_list_comment(export_row.get("text"))
    if comment is None:
        if "comment" not in record:
            return False
        del record["comment"]
        return True
    if record.get("comment") == comment:
        return False
    record["comment"] = comment
    return True


def _metadata_id_sort_key(title_id: str) -> tuple[int, int, str]:
    """Устойчивый порядок числовых ID с защитным строковым фолбэком."""
    try:
        return 0, int(title_id), title_id
    except ValueError:
        return 1, 0, title_id


def _select_metadata_refresh_ids(
    valid_rows: dict[str, dict],
    titles: dict[str, dict],
    now: datetime,
    *, reading: bool = False,
) -> list[str]:
    """Выбрать oldest-first кандидатов одного media-домена в фиксированный бюджет."""
    candidates: list[tuple[datetime, tuple[int, int, str], str]] = []
    for title_id, row in valid_rows.items():
        record = titles.get(title_id)
        if not isinstance(record, dict) or not (record.get("kind") or ""):
            continue

        status = (row.get("status") or "").lower()
        if status in _META_ACTIVE_STATUSES:
            max_age = _META_ACTIVE_MAX_AGE
        elif status in _META_TERMINAL_STATUSES:
            max_age = _META_TERMINAL_MAX_AGE
        else:
            continue

        updated_at = _parse_iso_utc(record.get("meta_updated_at"))
        if reading and set(reading_evidence(record)) != {"chapters", "year", "taxonomy"}:
            updated_at = None
        if updated_at is not None and updated_at > now:
            updated_at = None
        if updated_at is not None and now - updated_at < max_age:
            continue

        candidates.append((
            updated_at or datetime.min,
            _metadata_id_sort_key(title_id),
            title_id,
        ))

    candidates.sort()
    return [
        title_id
        for _, _, title_id in candidates[:_META_MAINTENANCE_LIMIT]
    ]


def _bump(counter: dict, key, n: int = 1) -> None:
    """counter[key] += n, с защитой от None/пустых ключей."""
    if key is None or key == "":
        return
    counter[str(key)] = counter.get(str(key), 0) + n


def recompute_aggregates(media: str, titles: dict, existing_by_quarter: dict | None = None) -> dict:
    """
    Полный пересчёт агрегатов из titles{}.
    by_quarter не вычисляется отсюда (он накапливается при ротации квартала) —
    передаём существующий, чтобы не потерять.

    Все жанрово-оценочные агрегаты считаются ТОЛЬКО по completed.
    Счётчики статусов (total_*) — по всем записям.
    """
    agg: dict = {
        "total_completed":  0,
        "total_dropped":    0,
        "total_watching":   0,
        "total_planned":    0,
        "total_on_hold":    0,
        "total_rewatching": 0,
        "score_dist":   {},
        "genres":       {},
        "themes":       {},
        "demographic":  {},
        "kinds":        {},
        "by_year":      {},
        "by_quarter":   existing_by_quarter or {},
        "avg_shiki_completed": None,  # средний рейтинг Shikimori по завершённым с оценкой
    }
    if media == "anime":
        agg.update({
            "studios": {}, "origins": {}, "ratings": {},
            "total_episodes_watched": 0,
            "total_hours_watched":    0.0,
        })
    else:
        agg.update({
            "publishers": {},
            "total_chapters_read": 0,
            "total_volumes_read":  0,
        })

    status_counter = {
        "completed":  "total_completed",
        "dropped":    "total_dropped",
        "watching":   "total_watching",
        "planned":    "total_planned",
        "on_hold":    "total_on_hold",
        "rewatching": "total_rewatching",
    }

    total_minutes = 0
    shiki_scores: list[float] = []   # рейтинги Shikimori по completed с личной оценкой

    for rec in titles.values():
        status = rec.get("status", "")
        # Счётчик статусов
        if status in status_counter:
            agg[status_counter[status]] += 1

        # Жанровые/оценочные агрегаты — только completed
        if status != "completed":
            continue

        _bump(agg["score_dist"], rec.get("score", 0))
        # Рейтинг Shikimori — собираем только если есть личная оценка (для честного сравнения)
        if _safe_int(rec.get("score")) > 0 and isinstance(rec.get("shiki_score"), (int, float)):
            shiki_scores.append(float(rec["shiki_score"]))
        for g in rec.get("genres", []):
            _bump(agg["genres"], g)
        for t in rec.get("themes", []):
            _bump(agg["themes"], t)
        for d in rec.get("demographic", []):
            _bump(agg["demographic"], d)
        _bump(agg["kinds"], rec.get("kind"))
        if rec.get("year"):
            _bump(agg["by_year"], rec.get("year"))

        if media == "anime":
            for s in rec.get("studios", []):
                _bump(agg["studios"], s)
            _bump(agg["origins"], rec.get("origin"))
            _bump(agg["ratings"], rec.get("rating"))

            eps = _safe_int(rec.get("episodes_watched"))
            agg["total_episodes_watched"] += eps
            dur = rec.get("duration")
            if isinstance(dur, int) and dur > 0 and eps > 0:
                total_minutes += dur * eps
        else:
            for p in rec.get("publishers", []):
                _bump(agg["publishers"], p)
            agg["total_chapters_read"] += _safe_int(rec.get("chapters_read"))
            agg["total_volumes_read"]  += _safe_int(rec.get("volumes_read"))

    if media == "anime":
        agg["total_hours_watched"] = round(total_minutes / 60, 1)

    if shiki_scores:
        agg["avg_shiki_completed"] = round(sum(shiki_scores) / len(shiki_scores), 2)

    return agg


def _reading_rows(export):
    """Полнота ID/статусов общая, конфликт отметок портит только свою метрику."""
    if not isinstance(export, list):
        return None
    rows = {}
    for row in export:
        if not isinstance(row, dict):
            return None
        raw_id, status = row.get("target_id"), row.get("status")
        if not (
            (type(raw_id) is int and raw_id > 0)
            or (isinstance(raw_id, str) and re.fullmatch(r"[1-9][0-9]*", raw_id))
        ) or not isinstance(status, str) or status.lower() not in _STAT_STATUSES:
            return None
        if row.get("target_type", "Manga") != "Manga":
            return None
        tid, status = str(raw_id), status.lower()
        if tid in rows and rows[tid]["status"].lower() != status:
            return None
        if tid in rows:
            for field in ("chapters", "volumes"):
                if rows[tid].get(field) != row.get(field) or type(rows[tid].get(field)) is not type(row.get(field)):
                    rows[tid][field] = None
        else:
            rows[tid] = dict(row)
    return rows


def _reading_eligibility(kind):
    """Единая политика видов для всех метрик чтения."""
    normalized = kind.strip().lower() if isinstance(kind, str) else ""
    if normalized and not is_relevant("manga", normalized):
        return False
    return True if classify_manga_presentation_kind(normalized) != PICK_CATEGORY_UNKNOWN else None


def reading_observation(export, kinds):
    """Полный текущий экспорт; неизвестная мета не превращается в пригодный ноль."""
    rows = _reading_rows(export)
    if rows is None:
        return None
    completed = {}
    for tid, row in rows.items():
        if row["status"].lower() != "completed":
            continue
        completed[tid] = _reading_eligibility(kinds.get(tid))
    return completed


def reading_catalog_observation(export, metadata):
    """Общий подтверждённый вход каталога до очистки исключённых произведений."""
    rows = _reading_rows(export)
    if rows is None:
        return None
    eligibility = {
        key: _reading_eligibility(metadata[key].get("kind") if isinstance(metadata.get(key), dict) else None)
        for key in rows
    }
    result = reading_family_inputs(rows, eligibility, metadata)
    return {"reader": {key: eligibility[key] for key, row in rows.items() if row["status"].lower() == "completed"}, **result}


def _validated_list_export(export: object, media: str) -> list[dict] | None:
    """Неполный или конфликтующий экспорт не доказывает удаление записей."""
    if not isinstance(export, list):
        return None
    rows = {}
    result = []
    for row in export:
        if not isinstance(row, dict):
            return None
        title_id = canonical_title_id(row.get("target_id"))
        status = row.get("status")
        target_type = row.get("target_type")
        if (
            title_id is None or not isinstance(status, str)
            or status.lower() not in _STAT_STATUSES
            or ("target_type" in row and target_type != media.capitalize())
        ):
            return None
        normalized = {**row, "target_id": title_id, "status": status.lower()}
        if title_id in rows and (
            rows[title_id]["status"] != normalized["status"]
            or personal_score(rows[title_id].get("score")) != personal_score(row.get("score"))
        ):
            return None
        rows[title_id] = normalized
        result.append(normalized)
    return result


async def sync_stats_all(
    session: "aiohttp.ClientSession | None" = None,
    fav=FAVOURITES_UNSET,
) -> tuple[dict, bool]:
    """
    Главная функция актуализации stats_all.

    1. Скачиваем list_export для аниме и манги.
    2. Сверяем с titles{} в stats_all — находим новые/изменившиеся записи
       (новый id, либо изменился пользовательский стейт или comment).
    3. Новые, безвидовые и повреждённые записи обогащаем одним correctness-
       батчем GraphQL. Для остальных обновляем пользовательский стейт из экспорта.
    4. Отдельно обновляем до 50 самых старых метаданных каждого media-домена.
    5. Пересчитываем агрегаты, сохраняем.
    6. При явном корректном manga-экспорте захватываем общий каталог чтения.

    Вызывается при старте бота и периодически из цикла. Уведомлений не шлёт.
    Возвращает (stats_all, ok): ok=False, если нет ни одного корректного экспорта
    (тогда stats_all — прежний, нетронутый); ok=True при частичном/полном успехе.
    """
    # boot-throttle: переданную сессию переиспользуем (одну на весь старт),
    # иначе открываем свою короткоживущую и рекурсивно прогоняем тело.
    if session is None:
        async with aiohttp.ClientSession() as own:
            return await sync_stats_all(session=own, fav=fav)

    stats = load_stats_all(use_cache=False)
    reading_generation = restorable_restore_generation()
    reading_inputs = None

    exports = {}
    export_times = {}
    for media in ("anime", "manga"):
        raw_export = await fetch_list_export(session, media)
        export = _validated_list_export(raw_export, media)
        if raw_export is not None and export is None:
            log.warning("sync_stats_all: неполный экспорт %s — пропускаем эту половину.", media)
        exports[media] = export
        if export is not None:
            export_times[media] = _utcnow().replace(tzinfo=timezone.utc).isoformat()

    if all(export is None for export in exports.values()):
        log.warning("sync_stats_all: оба экспорта недоступны — пропускаем синхронизацию.")
        return stats, False

    # load_stats_all обновляет процессный кэш и возвращает тот же объект.
    # Изолируем рабочие изменения, чтобы поздний privacy failure не опубликовал
    # частичный результат через кэш до атомарного сохранения.
    stats = deepcopy(stats)
    sync_time = _utcnow()
    meta_updated_at = sync_time.isoformat()

    changed = False

    for media, export in exports.items():
        if export is None:
            log.info("sync_stats_all: экспорт %s недоступен, пропускаем эту половину.", media)
            continue

        # Чиним контейнеры только в рабочей копии успешно скачанного домена.
        # Недоступная половина и исходный кэш остаются без изменений.
        if not isinstance(stats.get(media), dict):
            stats[media] = {}
            changed = True
        domain = stats[media]
        # Проверка неизменившегося списка тоже является новым наблюдением.
        # Дата принадлежит только успешно полученной половине экспорта.
        if domain.get("list_synced_at") != export_times[media]:
            domain["list_synced_at"] = export_times[media]
            changed = True
        if not isinstance(domain.get("titles"), dict):
            domain["titles"] = {}
            changed = True
        if not isinstance(domain.get("aggregates"), dict):
            domain["aggregates"] = {}
            changed = True
        titles = domain["titles"]
        # Ключи старого кеша должны совпадать с каноническими ID экспорта.
        # Готовая каноническая запись приоритетнее алиаса; пригодный алиас
        # сохраняет метаданные, если каноническая запись отсутствует или повреждена.
        for old_id in tuple(titles):
            canonical_id = canonical_title_id(old_id)
            if canonical_id is not None and canonical_id != old_id:
                if canonical_id not in titles or (
                    not isinstance(titles[canonical_id], dict)
                    and isinstance(titles[old_id], dict)
                ):
                    titles[canonical_id] = titles[old_id]
                del titles[old_id]
                changed = True

        # Релевантные строки экспорта: с валидным id и известным статусом
        valid_rows: dict[str, dict] = {}
        for row in export:
            tid = str(row.get("target_id") or "")
            status = (row.get("status") or "").lower()
            if tid and status in _STAT_STATUSES:
                valid_rows[tid] = row

        # ID, которым нужны метаданные (отсутствуют в titles)
        new_ids = [tid for tid in valid_rows if tid not in titles]

        # Синтаксически валидный JSON может хранить вместо title-record любое
        # значение. Чиним только записи актуального экспорта; отсутствующие ID
        # ниже удалит обычная очистка без попытки разобрать их содержимое.
        malformed_ids = [
            tid for tid in valid_rows
            if tid in titles and not isinstance(titles[tid], dict)
        ]

        # Ремонт битой меты (Codacy / баг «ваншоты не фильтруются»):
        # записи с пустым kind — это тайтлы, у которых мета не доехала при
        # первом заносе (GraphQL не вернул элемент → ВСЕ мета-поля пусты разом).
        # Они навсегда оставались в titles{} (new_ids их не видит, самоочистка
        # пропускает пустой kind) и, если completed, врали в счётчике.
        # Дозапрашиваем их повторно. При новом точном release_status обновляем
        # запись даже с пустым kind; полностью повторный ответ остаётся no-op.
        retry_ids = [
            tid for tid in valid_rows
            if (
                tid in titles
                and isinstance(titles[tid], dict)
                and not (titles[tid].get("kind") or "")
            )
        ]

        # Новые записи и оба вида ремонта — correctness-работа: один общий
        # запрос всегда идёт отдельно и не расходует maintenance-батч.
        need_meta = new_ids + retry_ids + malformed_ids
        meta_map: dict[str, dict] = {}
        if need_meta:
            log.info(
                "sync_stats_all(%s): тайтлов для обогащения: %d "
                "(новых %d, kind-ремонт %d, повреждённых %d)",
                media,
                len(need_meta),
                len(new_ids),
                len(retry_ids),
                len(malformed_ids),
            )
            try:
                meta_map = await fetch_meta_batch(media, need_meta, session=session)
            except ProfilePrivacyError:
                raise
            except Exception as e:
                log.error("sync_stats_all(%s): fetch_meta_batch упал: %s", media, e)

        maintenance_ids = _select_metadata_refresh_ids(
            valid_rows,
            titles,
            sync_time,
            reading=media == "manga",
        )
        maintenance_meta: dict[str, dict] = {}
        if maintenance_ids:
            log.info(
                "sync_stats_all(%s): планово обновляем метаданные: %d",
                media,
                len(maintenance_ids),
            )
            try:
                maintenance_meta = await fetch_meta_batch(
                    media,
                    maintenance_ids,
                    session=session,
                )
            except ProfilePrivacyError:
                raise
            except Exception as e:
                log.error(
                    "sync_stats_all(%s): maintenance fetch_meta_batch упал: %s",
                    media,
                    e,
                )

        skipped_irrelevant = 0
        repaired = 0

        # Обновляем / создаём записи
        for tid, row in valid_rows.items():
            if tid in titles:
                rec = titles[tid]
                fresh = meta_map.get(tid)

                # Непригодное значение заменяем канонической записью в любом
                # случае. Только реально полученная мета заслуживает timestamp;
                # missing-kind фолбэк останется correctness-кандидатом.
                if not isinstance(rec, dict):
                    applied_meta = fresh if isinstance(fresh, dict) else None
                    titles[tid] = _merge_title_record(
                        media,
                        row,
                        applied_meta,
                        meta_updated_at=(
                            meta_updated_at if applied_meta is not None else None
                        ),
                    )
                    changed = True
                    continue

                if _sync_list_comment(rec, row):
                    changed = True

                # Ремонт битой меты: запись с пустым kind, и сейчас GraphQL
                # вернул непустой kind → пересобираем ЦЕЛИКОМ (url/year/жанры/
                # kind — всё, что побилось вместе с kind). Дальнейшая
                # самоочистка по kind вынесет ставшие нерелевантными (ваншоты).
                # Если kind снова пуст, сохраняем только впервые полученный
                # точный release_status; повторный такой ответ остаётся no-op.
                if not (rec.get("kind") or ""):
                    if fresh and (fresh.get("kind") or ""):
                        titles[tid] = _merge_title_record(
                            media,
                            row,
                            fresh,
                            previous=rec,
                            meta_updated_at=meta_updated_at,
                        )
                        repaired += 1
                        changed = True
                        continue
                    if (
                        fresh
                        and fresh.get("release_status")
                        and rec.get("release_status") != fresh["release_status"]
                    ):
                        rec["release_status"] = fresh["release_status"]
                        changed = True

                refreshed = maintenance_meta.get(tid)
                if refreshed is not None:
                    titles[tid] = _merge_title_record(
                        media,
                        row,
                        refreshed,
                        previous=rec,
                        meta_updated_at=meta_updated_at,
                    )
                    changed = True
                    continue

                # Существующая запись — обновляем только пользовательский стейт,
                # если она не попала в успешный maintenance-ответ.
                new_score  = personal_score(row.get("score")) or 0
                new_status = (row.get("status") or "").lower()
                new_rew    = _safe_int(row.get("rewatches"))
                if media == "anime":
                    new_progress = _safe_int(row.get("episodes"))
                    if (rec.get("score") != new_score or rec.get("status") != new_status
                            or rec.get("episodes_watched") != new_progress
                            or rec.get("rewatches") != new_rew):
                        rec["score"] = new_score
                        rec["status"] = new_status
                        rec["episodes_watched"] = new_progress
                        rec["rewatches"] = new_rew
                        changed = True
                else:
                    new_ch = _safe_int(row.get("chapters"))
                    new_vol = _safe_int(row.get("volumes"))
                    if (rec.get("score") != new_score or rec.get("status") != new_status
                            or rec.get("chapters_read") != new_ch
                            or rec.get("volumes_read") != new_vol
                            or rec.get("rewatches") != new_rew):
                        rec["score"] = new_score
                        rec["status"] = new_status
                        rec["chapters_read"] = new_ch
                        rec["volumes_read"] = new_vol
                        rec["rewatches"] = new_rew
                        changed = True
            else:
                # Новая запись. Фильтруем по kind тем же критерием, что и
                # уведомления (is_relevant): спецвыпуски, клипы, PV и т.п.
                # не должны попадать в статистику.
                # kind берём только из метаданных — в list_export его нет.
                meta = meta_map.get(tid)
                kind = (meta or {}).get("kind", "")
                # Если метаданные пришли и kind явно нерелевантный — пропускаем.
                # Если метаданные НЕ пришли (kind пустой, сбой API) — заносим
                # запись, чтобы не потерять реальный тайтл; отфильтруется
                # при следующей синхронизации, когда метаданные подтянутся.
                if kind and not is_relevant(media, kind):
                    skipped_irrelevant += 1
                    continue
                titles[tid] = _merge_title_record(
                    media,
                    row,
                    meta,
                    meta_updated_at=(
                        meta_updated_at if meta is not None else None
                    ),
                )
                changed = True

        if skipped_irrelevant:
            log.info("sync_stats_all(%s): пропущено нерелевантных по kind: %d",
                     media, skipped_irrelevant)
        if repaired:
            log.info("sync_stats_all(%s): дозапрошена битая мета (kind был пуст): %d",
                     media, repaired)
        if malformed_ids:
            log.warning(
                "sync_stats_all(%s): восстановлено повреждённых title-записей: %d",
                media,
                len(malformed_ids),
            )
        if media == "manga":
            # Исключённые новые записи уже отсутствуют в titles; их точный kind
            # остаётся в ответе correctness-батча. Экспорт доказывает статус/ID.
            reading_metadata = {tid: rec for tid, rec in titles.items() if isinstance(rec, dict)}
            for tid, meta in meta_map.items():
                if tid not in reading_metadata and isinstance(meta, dict):
                    reading_metadata[tid] = meta
            reading_inputs = reading_catalog_observation(export, reading_metadata)

        # Чистка существующих записей, чей kind не проходит фильтр
        # (самоочистка при изменении критерия или после обновления метаданных).
        stale_kind = [
            tid for tid, rec in titles.items()
            if (
                isinstance(rec, dict)
                and rec.get("kind")
                and not is_relevant(media, rec["kind"])
            )
        ]
        for tid in stale_kind:
            del titles[tid]
            changed = True
        if stale_kind:
            log.info("sync_stats_all(%s): удалено нерелевантных по kind из titles: %d",
                     media, len(stale_kind))

        # Удаляем записи, которых больше нет в экспорте (тайтл убран из списка)
        removed = [tid for tid in titles if tid not in valid_rows]
        for tid in removed:
            del titles[tid]
            changed = True
        if removed:
            log.info("sync_stats_all(%s): удалено отсутствующих в экспорте: %d", media, len(removed))

        # Пересчитываем агрегаты (сохраняя by_quarter)
        existing_bq = stats[media].get("aggregates", {}).get("by_quarter")
        stats[media]["aggregates"] = recompute_aggregates(media, titles, existing_bq)

    # Собираем избранное (джойн с уже построенными titles)
    try:
        before = json.dumps(stats.get("favourites"), ensure_ascii=False, sort_keys=True)
        stats = await _collect_favourites(session, stats, fav=fav)
        after = json.dumps(stats.get("favourites"), ensure_ascii=False, sort_keys=True)
        if before != after:
            changed = True
    except ProfilePrivacyError:
        raise
    except Exception as e:
        log.error("sync_stats_all: сбор избранного упал: %s", e)

    # by_quarter — восстановимый кеш source-quarter authority, включая
    # поздние корректировки. Ошибка строгого квартала не сбрасывает кеш.
    try:
        changed = refresh_event_time_by_quarter(stats, load_stats_current(strict=True)) or changed
    except Exception as error:
        log.warning("sync_stats_all: by_quarter не обновлён (%s).", type(error).__name__)

    if changed:
        save_stats_all(stats)
        log.info("sync_stats_all: stats_all.json обновлён.")
    else:
        log.info("sync_stats_all: изменений нет.")

    if reading_inputs is not None:
        try:
            await capture_bot_achievement_sync(reading_inputs, generation=reading_generation)
        except (asyncio.CancelledError, ProfilePrivacyError):
            raise
        except Exception as error:
            # Ошибка отдельной authority не отменяет успешный список/историю.
            log.warning("Достижения бота: наблюдение не опубликовано (%s).", type(error).__name__)
    return stats, True


def record_current_event(
    cur: dict, entry: dict, event_type: str, media_type: str, score: int | None,
) -> dict:
    """
    Фиксируем событие истории в stats_current (для хронологии квартала).
    Учитываем только значимые для статистики типы.
    Дедупликация: один (media_type, id, event_type) на квартал.
    """
    # Первая, изменённая или отменённая оценка внутри квартала обновляет score
    # уже записанного completed-события того же тайтла. Если completed-события
    # в этом квартале нет, оценку не добавляем: в отчёте тайтла всё равно нет.
    if event_type in ("score_set", "score_changed", "score_removed"):
        if event_type != "score_removed" and score is None:
            return cur
        try:
            tid = str((entry.get("target") or {}).get("id") or "")
            if not tid:
                return cur
            new_score = None if event_type == "score_removed" else score
            for ev in cur.get("events", []):
                if (
                    ev.get("media") == media_type
                    and ev.get("id") == tid
                    and ev.get("event") == "completed"
                ):
                    if ev.get("score") != new_score:
                        ev["score"] = new_score
                        log.info(
                            "Обновлена оценка в квартале: id=%s → %s",
                            tid,
                            new_score,
                        )
                    break
        except Exception as e:
            log.error("record_current_event(%s): %s", event_type, e)
        return cur

    if event_type not in ("completed", "dropped", "planned", "rewatching"):
        return cur
    try:
        target = entry.get("target") or {}
        tid = str(target.get("id") or "")
        if not tid:
            return cur
        # Дедуп
        for ev in cur.get("events", []):
            if (
                ev.get("media") == media_type
                and ev.get("id") == tid
                and ev.get("event") == event_type
            ):
                return cur
        cur.setdefault("events", []).append({
            "id":          tid,
            "media":       media_type,
            "event":       event_type,
            "score":       score,
            "recorded_at": _utcnow().isoformat(),
        })
    except Exception as e:
        log.error("record_current_event: %s", e)
    return cur


def _quarter_events(cur: dict) -> list[dict]:
    """Валидные словари событий квартала; повреждённое состояние игнорируем."""
    raw_events = cur.get("events")
    if not isinstance(raw_events, list):
        return []
    events = []
    for event in raw_events:
        if not isinstance(event, dict):
            continue
        normalized = dict(event)
        if normalized.get("event") in ("completed", "dropped"):
            tid = normalized.get("id")
            if normalized.get("media") == "manga":
                # Повреждённый ID нельзя соединять с тайтлом, но событие видимо.
                normalized["id"] = _manga_event_id(tid)
            elif isinstance(tid, bool) or not isinstance(tid, (str, int)):
                continue
            else:
                normalized["id"] = str(tid)
        if normalized.get("score") is not None:
            normalized["score"] = _report_int(normalized["score"])
        events.append(normalized)
    return events


def _manga_event_id(value: object) -> str | None:
    """ID для локального соединения; повреждённые значения не угадываем."""
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value.lstrip("0") or None
    return None


def _report_media_mapping(stats: dict, media: str, field: str) -> tuple[dict, bool]:
    """Прочитать контейнер отчёта, отличая отсутствие от повреждения."""
    state = stats.get(media, {})
    if not isinstance(state, dict):
        return {}, True
    value = state.get(field, {})
    return (value, False) if isinstance(value, dict) else ({}, True)


def _report_int(value: object) -> int:
    """Неотрицательное целое для отображения без bool и бесконечности."""
    if isinstance(value, bool):
        return 0
    try:
        return max(0, _safe_int(value))
    except OverflowError:
        return 0


def _report_title(record: object) -> dict:
    """Подготовить поля отображения, не изменяя запись или raw kind."""
    if not isinstance(record, dict):
        return {}
    updates = {}
    for field in ("genres", "themes", "demographic", "publishers", "studios"):
        value = record.get(field, [])
        if not isinstance(value, list):
            updates[field] = []
        elif any(not isinstance(item, str) for item in value):
            updates[field] = [item for item in value if isinstance(item, str)]
    for field in ("status", "url", "origin", "rating"):
        if field in record and not isinstance(record[field], str):
            updates[field] = ""
    for field in ("score", "episodes_watched", "chapters_read", "volumes_read"):
        if field in record:
            value = _report_int(record[field])
            if field == "score" and value > 10:
                value = 0
            if type(record[field]) is not int or record[field] != value:
                updates[field] = value
    for field in ("year", "duration"):
        if record.get(field) is not None and (
            type(record[field]) is not int or record[field] < 0
        ):
            updates[field] = None
    value = record.get("shiki_score")
    if value is not None and (
        type(value) not in (int, float) or not 0 <= value <= 10
    ):
        updates["shiki_score"] = None
    return {**record, **updates} if updates else record


def _report_anime_aggregates(stats: dict) -> tuple[dict, bool]:
    """Проверить готовые anime-агрегаты; повреждённый блок явно недоступен."""
    aggregate, unreadable = _report_media_mapping(stats, "anime", "aggregates")
    counters = ("kinds", "score_dist", "genres", "themes", "demographic",
                "studios", "origins", "ratings")
    totals = ("total_completed", "total_dropped", "total_watching", "total_planned",
              "total_on_hold", "total_rewatching", "total_episodes_watched")
    for field in counters:
        value = aggregate.get(field, {})
        if not isinstance(value, dict) or any(
            type(count) is not int or count < 0 for count in value.values()
        ):
            unreadable = True
    for field in totals:
        value = aggregate.get(field, 0)
        if type(value) is not int or value < 0:
            unreadable = True
    hours = aggregate.get("total_hours_watched", 0)
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours < 0:
        unreadable = True
    score = aggregate.get("avg_shiki_completed")
    if score is not None and (type(score) not in (int, float) or not 0 <= score <= 10):
        unreadable = True
    if aggregate and not any(field in aggregate for field in (*counters, *totals)):
        unreadable = True
    return ({}, True) if unreadable else (aggregate, False)


def partition_manga_titles(titles: dict) -> dict[str, dict]:
    """Разложить записи; повреждённые значения представить пустыми unknown-записями."""
    subsets: dict[str, dict] = {"manga": {}, "ranobe": {}, "unknown": {}}
    for title_id, record in titles.items():
        safe_record = _report_title(record)
        subsets[classify_manga_presentation_kind(safe_record.get("kind"))][title_id] = safe_record
    return subsets


def _quarter_titles(cur: dict, stats_all: dict, media: str, event: str) -> list[dict]:
    """
    Возвращает записи titles{} для тайтлов, у которых в текущем квартале
    было событие event ("completed"|"dropped"), джойня события с stats_all.
    Для completed подставляем score из события (на момент завершения).
    """
    titles, _ = _report_media_mapping(stats_all, media, "titles")
    out = []
    seen = set()
    for ev in _quarter_events(cur):
        if ev.get("media") != media or ev.get("event") != event:
            continue
        tid = ev.get("id")
        if tid in seen or (not tid and media != "manga"):
            continue
        if tid:
            seen.add(tid)
        rec = titles.get(tid) if tid is not None else None
        if isinstance(rec, dict) and rec:
            merged = _quarter_title_projection(rec)
            # score события приоритетнее (актуально на момент завершения квартала)
            if event == "completed" and ev.get("score") is not None:
                merged["score"] = ev["score"]
            elif event == "completed" and "title" in ev:
                # Явное снятие/отсутствие source-оценки не заменяется export.
                merged["score"] = 0
            if "kind" in ev:
                merged["kind"] = ev["kind"]
            out.append(merged)
        else:
            # Метаданных нет (тайтл не успел попасть в stats_all) — минимальная запись
            out.append({
                "title": (ev.get("title") or {}).get("russian") or (ev.get("title") or {}).get("name") or "???",
                "url": (ev.get("title") or {}).get("url") or "", "score": ev.get("score") or 0,
                "kind": ev.get("kind", ""),
                "genres": [], "themes": [], "demographic": [],
            })
    return out


def _quarter_title_projection(record: dict) -> dict:
    """Скопировать только поля presentation/history для квартальной истории."""
    return deepcopy({
        field: record[field]
        for field in _QUARTER_TITLE_FIELDS
        if field in record
    })


def _header_line(emoji: str, title: str) -> Heading:
    """Типизированный акцентированный заголовок архиблока."""
    return heading(f"{emoji} ", Bold(title.capitalize()), level=2)


def _metric_line(metrics: list[tuple[str, str, int]]) -> Line:
    """Собрать компактную строку ключевых счётчиков без строковой разметки."""
    parts: list[Text | Bold] = []
    for index, (emoji, label, value) in enumerate(metrics):
        if index:
            parts.append(Text("  ·  "))
        parts.extend((Text(f"{emoji} "), Bold(str(value)), Text(f" {label}")))
    return Line(tuple(parts))


def _episode_duration_line(episodes: int, hours: int | float) -> Line:
    """Показать эпизоды и примерное время с русскими формами слов."""
    episode_word = russian_count_word(episodes, "эпизод", "эпизода", "эпизодов")
    # Дробные часы требуют формы "часа", поэтому не обрезаем float до int.
    hour_word = russian_count_word(hours, "час", "часа", "часов")
    hours_text = str(hours).replace(".", ",")
    return line(
        "📺 ",
        Bold(str(episodes)),
        f" {episode_word}  ·  ⏱ ≈",
        Bold(hours_text),
        f" {hour_word}",
    )


def _average_line(average: int | float, shiki_average: int | float | None) -> Line:
    """Сравнить оценки, сохраняя привычную для Shikimori десятичную точку."""
    parts: list[Text | Bold | Italic] = [Text("⭐ Средняя: "), Bold(str(average))]
    if shiki_average is not None:
        difference = round(average - shiki_average, 1)
        operator = ">" if difference > 0 else "<" if difference < 0 else "="
        sign = "+" if difference > 0 else ""
        # Нулевая дельта остаётся явной частью выбранного comparison UI.
        parts.extend((
            Text(f"  {operator}  "),
            Bold(str(shiki_average)),
            Text(" Shikimori"),
            Italic(f" ({sign}{difference})"),
        ))
    return Line(tuple(parts))


def _translated_origin_counter(counter: dict) -> dict:
    """Объединить сохранённые raw и уже локализованные значения счётчика."""
    translated: dict = {}
    for name, count in counter.items():
        label = translate_origin(name)
        translated[label] = translated.get(label, 0) + count
    return translated


def _counter_rows(
    pairs: list[tuple[str, int]],
    *,
    show_percent: bool = False,
    total: int = 0,
) -> Rows:
    """Логические выровненные rows без готового HTML."""
    return Rows(tuple(
        Row(
            str(name),
            str(count),
            f"  {round(count / total * 100)}%" if show_percent and total > 0 else "",
        )
        for name, count in pairs
    ))


def _top_pairs(counter: dict, count: int) -> list[tuple[str, int]]:
    """Топ-N пар в прежнем стабильном порядке по убыванию count."""
    return sorted(counter.items(), key=lambda pair: pair[1], reverse=True)[:count]


def _top_section(
    emoji: str,
    title: str,
    counter: dict,
    count: int,
    *,
    show_percent: bool = False,
    total: int = 0,
) -> Section | None:
    pairs = _top_pairs(counter, count)
    if not pairs:
        return None
    return section(
        heading(
            f"{emoji} ",
            Bold(title),
            level=3,
            collapsible=True,
            is_open=False,
        ),
        _counter_rows(pairs, show_percent=show_percent, total=total),
    )


def _score_section(dist: dict) -> Section | None:
    pairs = [(_safe_int(score), count) for score, count in dist.items() if _safe_int(score) > 0]
    if not pairs:
        return None
    pairs.sort(key=lambda pair: pair[0], reverse=True)
    return section(
        heading("⭐ ", Bold("Оценки"), level=3, collapsible=True, is_open=False),
        Rows(tuple(
            Row(f"★{score}", str(count), table_label=f"{score}★")
            for score, count in pairs
        )),
    )


def _status_section(
    aggregate: dict,
    *,
    completed_label: str,
    watching_label: str,
    rewatching_label: str | None = None,
) -> Section | None:
    pairs = [
        (completed_label, aggregate.get("total_completed", 0)),
        ("Брошено", aggregate.get("total_dropped", 0)),
        (watching_label, aggregate.get("total_watching", 0)),
        ("В планах", aggregate.get("total_planned", 0)),
        ("Отложено", aggregate.get("total_on_hold", 0)),
    ]
    if rewatching_label:
        pairs.append((rewatching_label, aggregate.get("total_rewatching", 0)))
    pairs = [(name, count) for name, count in pairs if count]
    if not pairs:
        return None
    return section(
        heading("📦 ", Bold("Статусы"), level=3, collapsible=True, is_open=False),
        _counter_rows(pairs),
    )


def _kinds_section(kinds: dict, labels: dict) -> Section | None:
    if not kinds:
        return None
    pairs = [(name, kinds.get(key, 0)) for key, name in labels.items() if kinds.get(key, 0)]
    pairs.extend((str(key), count) for key, count in kinds.items() if key not in labels and count)
    if not pairs:
        return None
    return section(
        heading("🎞 ", Bold("Типы"), level=3, collapsible=True, is_open=False),
        _counter_rows(pairs),
    )


def _insight_title(record: dict, media: str) -> Link | Text:
    """Подготовить название и только безопасную ссылку на нужный раздел Shikimori."""
    raw_title = record.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    title = title or "Без названия"
    try:
        title.encode("utf-8")
    except UnicodeEncodeError:
        title = "Без названия"
    raw_url = record.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return Text(title)
    url = raw_url.strip()
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return Text(title)
    try:
        url.encode("utf-8")
        parsed = urlsplit(url)
        base = urlsplit(SHIKI_BASE_URL)
    except (UnicodeEncodeError, ValueError):
        return Text(title)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme not in {"http", "https"} or parsed.netloc.casefold() != base.netloc.casefold():
            return Text(title)
    relative = _rel_url(url)
    try:
        path = urlsplit(relative)
    except ValueError:
        return Text(title)
    domain = "animes" if media == "anime" else "mangas"
    if (
        path.scheme or path.netloc
        or not re.fullmatch(rf"/{domain}/[1-9][0-9]*(?:-[A-Za-z0-9_%\-]+)?", path.path)
    ):
        return Text(title)
    return Link(title, f"{SHIKI_BASE_URL.rstrip('/')}{relative}")


def _all_time_insights_section(titles: dict, media: str) -> Section | None:
    """Выбрать независимые рекорды только из завершённых локальных тайтлов."""
    completed = [
        (str(title_id), record)
        for title_id, record in titles.items()
        if isinstance(record, dict) and record.get("status") == "completed"
    ]
    if not completed:
        return None

    def add_extreme(
        label: str,
        field: str,
        word_forms: tuple[str, str, str] | None = None,
        *,
        kind: str | None = None,
        oldest: bool = False,
    ) -> None:
        valid = []
        for title_id, record in completed:
            if kind is not None and record.get("kind") != kind:
                continue
            value = (_pick_year(record.get(field)) if field == "year"
                     else _pick_positive_int(record.get(field)))
            if value is not None:
                valid.append((title_id, record, value))
        if not valid:
            return
        extreme = (min if oldest else max)(value for _, _, value in valid)
        tied = [item for item in valid if item[2] == extreme]
        _, winner, _ = min(tied, key=lambda item: item[0])
        suffix = " (один из нескольких)" if len(tied) > 1 else ""
        value_text = (
            f"{extreme} {russian_count_word(extreme, *word_forms)}"
            if word_forms else f"{extreme} г."
        )
        lines.append(line(
            f"{label}{suffix}: ",
            _insight_title(winner, media),
            " — ",
            Bold(value_text),
        ))

    lines: list[Line] = []
    if media == "anime":
        add_extreme("📺 Больше всего эпизодов среди сериалов", "episodes_total",
                    ("эпизод", "эпизода", "эпизодов"), kind="tv")
        add_extreme("🎬 Самый длинный фильм", "duration",
                    ("минута", "минуты", "минут"), kind="movie")
    else:
        add_extreme("📖 Больше всего прочитанных глав", "chapters_read",
                    ("глава", "главы", "глав"))
        add_extreme("📚 Больше всего прочитанных томов", "volumes_read",
                    ("том", "тома", "томов"))
    add_extreme("📅 Самый старый тайтл", "year", oldest=True)
    add_extreme("🆕 Самый новый тайтл", "year")
    if not lines:
        return None
    return section(
        heading("✨ ", Bold("Интересное"), level=3,
                collapsible=True, is_open=False),
        *lines,
    )


def _build_quarter_sections(
    records: list[dict],
    media: str,
) -> tuple[list[Line], list[Section]]:
    """Логические sections статистики по завершённым тайтлам квартала."""
    lead_lines: list[Line] = []
    sections: list[Section] = []
    if not records:
        return lead_lines, sections

    score_line: Line | None = None
    score_section: Section | None = None
    chronology_line: Line | None = None
    progress_line: Line | None = None
    scores = [record["score"] for record in records if _safe_int(record.get("score")) > 0]
    if scores:
        average = round(sum(scores) / len(scores), 1)
        shiki_scores = [
            record["shiki_score"]
            for record in records
            if _safe_int(record.get("score")) > 0
            and isinstance(record.get("shiki_score"), (int, float))
        ]
        shiki_average = None
        if shiki_scores:
            shiki_average = round(sum(shiki_scores) / len(shiki_scores), 1)
        score_line = _average_line(average, shiki_average)
        distribution: dict = {}
        for score in scores:
            _bump(distribution, score)
        score_section = _score_section(distribution)

    top = sorted(
        [record for record in records if _safe_int(record.get("score")) > 0],
        key=lambda record: record["score"],
        reverse=True,
    )[:3]
    if top:
        top_lines = [heading(
            "🏆 ",
            Bold("Топ по оценке"),
            level=3,
            collapsible=True,
            is_open=True,
        )]
        for index, record in enumerate(top, 1):
            top_lines.append(line(
                f"  {index}. ",
                _title_inline(record, poster=True),
                " — ",
                str(record["score"]),
                "⭐",
            ))
        sections.append(section(*top_lines))
    if score_section:
        sections.append(score_section)

    years = [
        (record["year"], str(record.get("title") or "???"))
        for record in records
        if isinstance(record.get("year"), int) and record["year"] > 1900
    ]
    if years:
        oldest = min(years, key=lambda item: item[0])
        newest = max(years, key=lambda item: item[0])
        average_year = round(sum(year for year, _ in years) / len(years))
        if oldest[0] == newest[0]:
            chronology_line = line("📅 Год выпуска: ", Bold(str(oldest[0])))
        else:
            chronology_line = line(
                "📅 Хронология: ",
                Bold(str(oldest[0])),
                " (",
                oldest[1],
                ") → ",
                Bold(str(newest[0])),
                " (",
                newest[1],
                f"),  ср. {average_year}",
            )
    genres: dict = {}
    themes: dict = {}
    demographic: dict = {}
    for record in records:
        for genre in record.get("genres", []):
            _bump(genres, genre)
        for theme in record.get("themes", []):
            _bump(themes, theme)
        for audience in record.get("demographic", []):
            _bump(demographic, audience)

    completed_count = len(records)
    if media == "anime":
        studios: dict = {}
        origins: dict = {}
        total_episodes = 0
        total_minutes = 0
        for record in records:
            for studio in record.get("studios", []):
                _bump(studios, studio)
            origin = record.get("origin")
            _bump(origins, translate_origin(origin))
            episodes = _safe_int(record.get("episodes_watched"))
            total_episodes += episodes
            duration = record.get("duration")
            if isinstance(duration, int) and duration > 0 and episodes > 0:
                total_minutes += duration * episodes
        if total_episodes:
            progress_line = _episode_duration_line(
                total_episodes,
                round(total_minutes / 60, 1),
            )
        candidates = (
            _top_section("🎭", "Жанры", genres, 8, show_percent=True, total=completed_count),
            _top_section("🏷", "Темы", themes, 8, show_percent=True, total=completed_count),
            _top_section("👥", "Аудитория", demographic, 99, show_percent=True, total=completed_count),
            _top_section("🏢", "Студии", studios, 6),
            _top_section("📚", "Источники", origins, 99),
        )
    else:
        publishers: dict = {}
        total_chapters = 0
        total_volumes = 0
        for record in records:
            for publisher in record.get("publishers", []):
                _bump(publishers, publisher)
            total_chapters += _safe_int(record.get("chapters_read"))
            total_volumes += _safe_int(record.get("volumes_read"))
        if total_chapters or total_volumes:
            progress_line = line(
                "📖 Прочитано: ",
                Bold(str(total_chapters)),
                " ",
                russian_count_word(total_chapters, "глава", "главы", "глав"),
                "  ·  ",
                Bold(str(total_volumes)),
                " ",
                russian_count_word(total_volumes, "том", "тома", "томов"),
            )
        candidates = (
            _top_section("🎭", "Жанры", genres, 8, show_percent=True, total=completed_count),
            _top_section("🏷", "Темы", themes, 8, show_percent=True, total=completed_count),
            _top_section("👥", "Аудитория", demographic, 99, show_percent=True, total=completed_count),
            _top_section("🏢", "Издатели", publishers, 6),
        )
    sections.extend(candidate for candidate in candidates if candidate is not None)
    lead_lines.extend(
        item for item in (progress_line, score_line, chronology_line)
        if item is not None
    )
    return lead_lines, sections


def _media_quarter_unit(
    media: str,
    completed: list[dict],
    dropped: list[dict],
    planned: int,
    *prefix_sections: Section,
) -> Unit:
    """Собрать самостоятельную anime/manga тему квартального отчёта."""
    if media == "anime":
        completed_label = "завершено"
    else:
        completed_label = "прочитано"
    metrics = [("✅", completed_label, len(completed))]
    if dropped:
        metrics.append(("🗑", "брошено", len(dropped)))
    summary = [_metric_line(metrics)]
    if planned:
        summary.append(line("📌 Добавлено в планы: ", Bold(str(planned))))
    if not completed and not dropped and not planned:
        summary.append(line(Italic("Пока ничего не завершено.")))
    lead_lines, detail_sections = _build_quarter_sections(completed, media)
    summary.extend(lead_lines)
    return unit(
        *prefix_sections,
        section(_header_line(
            "🎬" if media == "anime" else _MANGA_REPORT_EMOJIS[media],
            "АНИМЕ" if media == "anime" else _MANGA_REPORT_LABELS[media],
        )),
        section(*summary),
        *detail_sections,
    )


def _manga_quarter_units(report: dict) -> list[Unit]:
    """Непустые самостоятельные темы категорий чтения."""
    return [
        _media_quarter_unit(category, data["completed"], data["dropped"], data["planned"])
        for category, data in report["manga_split"].items()
        if data["completed"] or data["dropped"] or data["planned"]
    ]


def build_stats_all_messages(stats: dict, *, category: str | None = None) -> Report:
    """Общий отчёт или самостоятельный отчёт одной категории."""
    updated = _parse_iso_utc(stats.get("updated_at"))
    title_items = [heading("📊 ", Bold("СТАТИСТИКА ЗА ВСЁ ВРЕМЯ"), level=1)]
    if updated is not None:
        title_items.append(line(Italic(f"актуально на {updated:%d.%m.%Y}")))
    header = section(*title_items)

    if category in ("manga", "ranobe"):
        titles, unreadable = _report_media_mapping(stats, "manga", "titles")
        subset = partition_manga_titles(titles)[category]
        reading = _reading_all_unit(category, subset, titles, unreadable_collection=unreadable)
        if not subset and not unreadable:
            empty = section(line(Italic("В этой категории пока нет тайтлов.")))
            reading = Unit((*reading.sections, empty))
        return Report((Unit((header, *reading.sections)),))

    a_agg, unreadable_anime = _report_anime_aggregates(stats)
    anime_titles, _ = _report_media_mapping(stats, "anime", "titles")
    anime_insights = _all_time_insights_section(anime_titles, "anime")
    if category == "anime":
        anime = _anime_all_unit(a_agg, unreadable_anime, anime_insights, header)
        return Report((anime,))

    manga_titles, unreadable_collection = _report_media_mapping(stats, "manga", "titles")
    manga_subsets = partition_manga_titles(manga_titles)
    # Пустая статистика — одно короткое сообщение
    if (a_agg.get("total_completed", 0) == 0
            and anime_insights is None
            and not any(manga_subsets.values())
            and not unreadable_collection and not unreadable_anime):
        return Report((unit(
            section(title_items[0]),
            section(line(Italic("Статистика ещё не собрана. Дай боту немного времени."))),
        ),))

    anime = _anime_all_unit(a_agg, unreadable_anime, anime_insights, header)
    reading_units = tuple(
        _reading_all_unit(
            key, titles, manga_titles,
            unreadable_collection=key == "unknown" and unreadable_collection,
        )
        for key, titles in manga_subsets.items()
        if titles or (key == "unknown" and unreadable_collection)
    )
    return Report((anime, *reading_units))


def _anime_all_unit(
    a_agg: dict, unreadable_anime: bool, anime_insights: Section | None, header: Section,
) -> Unit:
    """Собрать аниме-часть отчёта на сохранённых агрегатах."""
    a_total = a_agg.get("total_completed", 0)
    anime_sections = [header, section(_header_line("🎬", "АНИМЕ"))]

    # Акцент сверху: сколько посмотрено · эпизоды/время, средняя оценка
    eps = a_agg.get("total_episodes_watched", 0)
    hrs = a_agg.get("total_hours_watched", 0)
    anime_summary = [
        line("⚠️ Не удалось прочитать статистику аниме.")
        if unreadable_anime else _metric_line([
            ("✅", "завершено", a_total),
        ])
    ]
    if eps:
        anime_summary.append(_episode_duration_line(eps, hrs))
    avg_a = _avg_score_from_dist(a_agg.get("score_dist", {}))
    if avg_a is not None:
        avg_shiki_a = a_agg.get("avg_shiki_completed")
        shiki_average = (
            round(avg_shiki_a, 1)
            if isinstance(avg_shiki_a, (int, float))
            else None
        )
        anime_summary.append(_average_line(avg_a, shiki_average))
    anime_sections.append(section(*anime_summary))

    # Детализация блоками
    for block in (
        _status_section(
            a_agg,
            completed_label="Завершено",
            watching_label="Смотрю",
        ),
        _kinds_section(a_agg.get("kinds", {}), _KIND_RU_ANIME),
        _score_section(a_agg.get("score_dist", {})),
        _top_section("🎭", "Жанры", a_agg.get("genres", {}), 8, show_percent=True, total=a_total),
        _top_section("🏷", "Темы", a_agg.get("themes", {}), 8, show_percent=True, total=a_total),
        _top_section("👥", "Аудитория", a_agg.get("demographic", {}), 99, show_percent=True, total=a_total),
        _top_section("🏢", "Студии", a_agg.get("studios", {}), 6),
        _top_section(
            "📚",
            "Источники",
            _translated_origin_counter(a_agg.get("origins", {})),
            99,
        ),
        _top_section("🔞", "Рейтинги", a_agg.get("ratings", {}), 99),
    ):
        if block:
            anime_sections.append(block)
    if anime_insights:
        anime_sections.append(anime_insights)

    return Unit(tuple(anime_sections))


def _reading_all_unit(
    category: str, titles: dict, raw_titles: dict, *, unreadable_collection: bool,
) -> Unit:
    """Собрать часть отчёта по одной известной или неопределённой категории чтения."""
    aggregate = recompute_aggregates("manga", titles)
    aggregate["unreadable_collection"] = unreadable_collection
    if category == "unknown":
        aggregate["unreadable_titles"] = sum(
            not isinstance(record, dict) for record in raw_titles.values()
        )
    reading = _manga_all_unit(category, aggregate)
    if category == "unknown":
        return reading
    insights = _all_time_insights_section(
        {title_id: raw_titles[title_id] for title_id in titles}, "manga",
    )
    return Unit((*reading.sections, insights)) if insights else reading


def _manga_all_unit(category: str, m_agg: dict) -> Unit:
    """Отобразить независимые агрегаты одной категории чтения."""
    m_total = m_agg.get("total_completed", 0)
    manga_sections = [section(_header_line(
        _MANGA_REPORT_EMOJIS[category],
        _MANGA_REPORT_LABELS[category],
    ))]

    ch = m_agg.get("total_chapters_read", 0)
    vol = m_agg.get("total_volumes_read", 0)
    manga_summary = [_metric_line([
        ("✅", "прочитано", m_total),
    ])]
    if ch or vol:
        chapter_word = russian_count_word(ch, "глава", "главы", "глав")
        volume_word = russian_count_word(vol, "том", "тома", "томов")
        manga_summary.append(line(
            "📖 ",
            Bold(str(ch)),
            f" {chapter_word}  ·  ",
            Bold(str(vol)),
            f" {volume_word}",
        ))
    if m_agg.get("unreadable_collection"):
        manga_summary.append(line(
            "⚠️ Не удалось прочитать список манги и ранобэ; число тайтлов неизвестно."
        ))
    unreadable = m_agg.get("unreadable_titles", 0)
    if unreadable:
        manga_summary.append(line(
            "⚠️ Не удалось прочитать данные тайтлов: ", Bold(str(unreadable)),
        ))
    avg_m = _avg_score_from_dist(m_agg.get("score_dist", {}))
    if avg_m is not None:
        avg_shiki_m = m_agg.get("avg_shiki_completed")
        shiki_average = (
            round(avg_shiki_m, 1)
            if isinstance(avg_shiki_m, (int, float))
            else None
        )
        manga_summary.append(_average_line(avg_m, shiki_average))
    manga_sections.append(section(*manga_summary))

    for block in (
        _status_section(
            m_agg,
            completed_label="Прочитано",
            watching_label="Читаю",
            rewatching_label="Перечитываю",
        ),
        _kinds_section(m_agg.get("kinds", {}), _KIND_RU_MANGA),
        _score_section(m_agg.get("score_dist", {})),
        _top_section("🎭", "Жанры", m_agg.get("genres", {}), 8, show_percent=True, total=m_total),
        _top_section("🏷", "Темы", m_agg.get("themes", {}), 8, show_percent=True, total=m_total),
        _top_section("👥", "Аудитория", m_agg.get("demographic", {}), 99, show_percent=True, total=m_total),
        _top_section("🏢", "Издатели", m_agg.get("publishers", {}), 6),
    ):
        if block:
            manga_sections.append(block)

    return Unit(tuple(manga_sections))


def _prepare_quarter_report(cur: dict, stats_all: dict) -> dict:
    """Общие входные данные текущего и итогового квартальных отчётов."""
    events = _quarter_events(cur)
    report = {
        "anime": {
            "completed": _quarter_titles(cur, stats_all, "anime", "completed"),
            "dropped": _quarter_titles(cur, stats_all, "anime", "dropped"),
            "planned": sum(
                1 for event in events
                if event.get("media") == "anime"
                and event.get("event") == "planned"
            ),
        },
        "manga": {
            "completed": _quarter_titles(cur, stats_all, "manga", "completed"),
            "dropped": _quarter_titles(cur, stats_all, "manga", "dropped"),
            "planned": sum(
                1 for event in events
                if event.get("media") == "manga"
                and event.get("event") == "planned"
            ),
        },
    }
    split = {
        category: {"completed": [], "dropped": [], "planned": 0}
        for category in _MANGA_REPORT_LABELS
    }
    for media in ("anime", "manga"):
        for event_type in ("completed", "dropped"):
            report[media][event_type] = [
                _report_title(record) for record in report[media][event_type]
            ]
    for event_type in ("completed", "dropped"):
        subsets = partition_manga_titles(dict(enumerate(report["manga"][event_type])))
        for category, records in subsets.items():
            split[category][event_type] = list(records.values())
    titles, _ = _report_media_mapping(stats_all, "manga", "titles")
    for event in events:
        if event.get("media") == "manga" and event.get("event") == "planned":
            title_id = _manga_event_id(event.get("id"))
            record = titles.get(title_id) if title_id is not None else None
            kind = event.get("kind", record.get("kind") if isinstance(record, dict) else None)
            split[classify_manga_presentation_kind(kind)]["planned"] += 1
    report["manga_split"] = split
    return report


def _current_quarter_view(cur: dict, calendar: str) -> dict:
    """Показать календарный квартал, пока очередь доставляет старые отчёты."""
    if EVENT_TIME_KEY not in cur or cur["period"] == calendar:
        return cur
    start = period_start(calendar)
    return {**cur, "period": calendar, "period_start": start, "tracking_since": start,
            "events": deepcopy(cur[EVENT_TIME_KEY]["periods"].get(calendar, {}).get("events", []))}


def build_quarter_cards(
    cur: dict, stats_all: dict, categories: tuple[str, ...], *, current: bool = False,
) -> tuple[QuarterCard, ...]:
    """Использовать выборки подробного отчёта и не вычислять итоги по всему списку."""
    if current:
        calendar = current_quarter()
        cur = _current_quarter_view(cur, calendar)
        if cur["period"] != calendar:
            # Старый формат хранит только отслеживаемый квартал. Его события
            # нельзя показывать под названием другого календарного периода.
            cur = {"period": calendar, "events": []}
    report = _prepare_quarter_report(cur, stats_all)
    samples = {"anime": report["anime"], **report["manga_split"]}
    partial = EVENT_TIME_KEY in cur or _is_partial_quarter(cur)
    cards = []
    for category in categories:
        sample = samples[category]
        completed = sample["completed"]
        scores = [record["score"] for record in completed if personal_score(record.get("score")) is not None]
        genres, coverage = rank_completed_genres(record.get("genres", ()) for record in completed)
        cards.append(QuarterCard(
            category, cur["period"], len(completed), len(sample["dropped"]), sample["planned"],
            Fraction(sum(scores), len(scores)) if scores else None, len(scores), genres, coverage, partial,
        ))
    return tuple(cards)


def build_current_stats_messages(
    cur: dict, stats_all: dict, *, category: str | None = None,
) -> Report:
    """Типизированный текущий квартал с отдельными категориями чтения."""
    cur = _current_quarter_view(cur, current_quarter())
    title_label = tracking_period_label(cur)

    report = _prepare_quarter_report(cur, stats_all)
    anime = report["anime"]

    header_lines = [heading("📊 ", Bold(f"СТАТИСТИКА {title_label.upper()}"), level=1)]
    header_lines.extend(_quarter_source_notices(stats_all, category))
    header_lines.extend(_event_time_notices(cur))
    if _is_partial_quarter(cur):
        header_lines.append(line(Italic(
            "⚠️ Квартал отслеживается не с самого начала — данные неполные."
        )))

    if category in ("manga", "ranobe"):
        reading = report["manga_split"][category]
        return Report((_media_quarter_unit(
            category, reading["completed"], reading["dropped"], reading["planned"],
            section(*header_lines),
        ),))
    anime_unit = _media_quarter_unit(
        "anime",
        anime["completed"],
        anime["dropped"],
        anime["planned"],
        section(*header_lines),
    )
    return Report((anime_unit,)) if category == "anime" else Report((
        anime_unit, *_manga_quarter_units(report),
    ))


def _quarter_source_notices(stats_all: dict, category: str | None = None) -> list[Line]:
    """Не скрывать повреждение источника, сохраняя известные события квартала."""
    domain = "manga" if category == "ranobe" else category
    return [
        line(f"⚠️ Не удалось прочитать список {label}; показаны известные события.")
        for media, label in (("anime", "аниме"), ("manga", "манги и ранобэ"))
        if domain in (None, media) and _report_media_mapping(stats_all, media, "titles")[1]
    ]


def _event_time_notices(cur: dict) -> list[Line]:
    """Не объявлять доступную часть истории полной календарной статистикой."""
    state = cur.get(EVENT_TIME_KEY)
    if state is None:
        return []
    notices = [line(Italic(
        "Границы кварталов — UTC. Учтена только доступная история; "
        "события, отсутствующие у источника, восстановить нельзя."
    ))]
    if cur["period"] <= state["legacy_period"]:
        notices.append(line(Italic(
            "⚠️ Старые данные сохранены по прежним правилам и не пересчитаны по исходному времени."
        )))
    unknown = state["unknown"]
    if sum(unknown.values()):
        notices.append(line(Italic(
            "⚠️ После обновления не распределены по кварталам события: "
            f"без даты — {unknown['missing']}, без часового пояса — {unknown['naive']}, "
            f"с неверной датой — {unknown['invalid']}, с будущей датой — {unknown['future']}."
        )))
    return notices


def _correction_units(cur: dict) -> list[Unit]:
    """Полная известная проекция поправки; исходный frozen report не меняется."""
    if EVENT_TIME_KEY not in cur:
        return []
    units = []
    for period in correction_periods(cur):
        events = cur[EVENT_TIME_KEY]["periods"][period]["events"]
        completed = [ev for ev in events if ev.get("event") == "completed"]
        lines = [heading("📝 ", Bold(f"Корректировка за {quarter_label(period)}"), level=1),
                 line(Italic("Показана учтённая часть истории с учётом поздних событий. Исходный отчёт сохранён."))]
        for media, label in (("anime", "Аниме"), ("manga", "Манга и ранобэ")):
            count = sum(ev.get("media") == media for ev in completed)
            lines.append(line(f"{label}: завершено — {count}."))
        for ev in completed:
            title = ev.get("title") or {}
            name = title.get("russian") or title.get("name") or f"Тайтл {ev.get('id', '?')}"
            score = ev.get("score")
            lines.append(line(name, f" — оценка {score}" if score else " — без оценки"))
        for kind, label in (("dropped", "Брошено"), ("planned", "Добавлено в планы"), ("rewatching", "Начато повторно")):
            lines.append(line(f"{label}: {sum(ev.get('event') == kind for ev in events)}."))
        units.append(Unit((section(*lines),)))
    return units


def build_quarterly_report_messages(
    cur: dict,
    stats_all: dict,
    prev_quarter: dict | None,
) -> Report:
    """Типизированный итог квартала для owner delivery."""
    title_label = tracking_period_label(cur)

    report = _prepare_quarter_report(cur, stats_all)
    anime = report["anime"]
    manga = report["manga"]

    header_lines = [
        heading("📊 ", Bold("КВАРТАЛЬНЫЙ ОТЧЁТ"), level=1),
        line(Bold(title_label)),
    ]
    header_lines.extend(_quarter_source_notices(stats_all))
    header_lines.extend(_event_time_notices(cur))
    if _is_partial_quarter(cur):
        header_lines.append(line(Italic(
            "⚠️ Квартал отслеживался не с самого начала — данные неполные."
        )))

    units = [_media_quarter_unit(
        "anime",
        anime["completed"],
        anime["dropped"],
        anime["planned"],
        section(*header_lines),
    )]
    units.extend(_manga_quarter_units(report))
    units.extend(_correction_units(cur))

    extra_sections: list[Section] = []
    if prev_quarter is not None and not isinstance(prev_quarter, dict):
        prev_quarter = {"anime_completed": None, "manga_completed": None}
    if prev_quarter:
        prev_a = prev_quarter.get("anime_completed")
        anime_diff = (
            _pct_diff(len(anime["completed"]), prev_a)
            if type(prev_a) is int and prev_a >= 0
            else "сравнение недоступно"
        )
        prev_m = prev_quarter.get("manga_completed")
        prev_label = quarter_label(prev_quarter.get("period") or "прошлый квартал")
        comparison = [
            heading(
                "📈 ",
                Bold(f"Сравнение с {prev_label}:"),
                level=3,
                collapsible=True,
                is_open=False,
            ),
            line(f"🎬 Аниме: {anime_diff}"),
        ]
        previous_split = _snapshot_manga_counts(prev_quarter)
        if previous_split is None:
            combined_diff = (
                _pct_diff(len(manga["completed"]), prev_m)
                if type(prev_m) is int and prev_m >= 0
                else "сравнение недоступно"
            )
            comparison.append(line(
                "📚 Манга и ранобэ (вместе, включая не определённое): ",
                combined_diff,
            ))
            comparison.append(line(Italic(
                "Прошлый квартал: недостаточно данных для разделения."
            )))
        else:
            for category, count in previous_split.items():
                current_count = len(report["manga_split"][category]["completed"])
                comparison.append(line(
                    f"{_MANGA_REPORT_EMOJIS[category]} "
                    f"{_MANGA_REPORT_LABELS[category].capitalize()}: ",
                    _pct_diff(current_count, count),
                ))
        extra_sections.append(section(*comparison))

    all_comp = anime["completed"] + manga["completed"]
    ach: list[str] = []
    tens = [r for r in all_comp if r.get("score") == 10]
    if len(tens) >= 3:
        times_word = russian_count_word(len(tens), "раз", "раза", "раз")
        ach.append(f"💎 Десятку поставил {len(tens)} {times_word} — строгий критик!")
    elif len(tens) == 1:
        ach.append("💎 Один безоговорочный шедевр за квартал.")
    total_drops = len(anime["dropped"]) + len(manga["dropped"])
    if total_drops == 0 and all_comp:
        ach.append("🎯 Ни одного дропа — железная воля или идеальный вкус!")
    elif total_drops >= 5:
        ach.append(f"🗑️ {total_drops} дропов — знает, чего не хочет.")
    low = [r for r in all_comp if 0 < _safe_int(r.get("score")) <= 3]
    if low:
        n = len(low)
        title_word = russian_count_word(n, "тайтл", "тайтла", "тайтлов")
        ach.append(f"🧟 Домучил {n} {title_word} с оценкой ≤3 — стойкость.")

    if ach:
        extra_sections.append(section(
            heading(
                "🏆 ",
                Bold("Достижения:"),
                level=3,
                collapsible=True,
                is_open=False,
            ),
            *(line("• ", achievement) for achievement in ach),
        ))

    if extra_sections:
        units.append(Unit(tuple(extra_sections)))

    return Report(tuple(units))


def _snapshot_manga_counts(snapshot: dict) -> dict[str, int] | None:
    """Разделять историю только при полном согласованном наборе title-level kind."""
    records = snapshot.get("manga_titles")
    count = snapshot.get("manga_completed")
    if (not isinstance(records, list) or type(count) is not int
            or count < 0 or len(records) != count):
        return None
    if any(
        not isinstance(record, dict)
        or not isinstance(record.get("kind"), str)
        or not record["kind"].strip()
        for record in records
    ):
        return None
    return {
        category: len(titles)
        for category, titles in partition_manga_titles(dict(enumerate(records))).items()
    }


def _load_prev_quarter_summary(period: str) -> dict | None:
    """Краткая сводка предыдущего квартала из снапшота для сравнения."""
    try:
        path = QUARTERS_DIR / f"{period}.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return {
                "period": data.get("period"),
                "anime_completed": data.get("anime_completed"),
                "manga_completed": data.get("manga_completed"),
                "manga_titles": data.get("manga_titles"),
            }
    except Exception as e:
        log.warning("_load_prev_quarter_summary(%s): %s", period, e)
    return None


def _save_quarter_snapshot(period: str, cur: dict, stats_all: dict) -> None:
    """Сохраняем замороженный снапшот квартала в quarters/<period>.json."""
    try:
        QUARTERS_DIR.mkdir(parents=True, exist_ok=True)
        comp_a = _quarter_titles(cur, stats_all, "anime", "completed")
        comp_m = _quarter_titles(cur, stats_all, "manga", "completed")
        snapshot = {
            "period": period,
            "anime_completed": len(comp_a),
            "manga_completed": len(comp_m),
            "events": cur.get("events", []),
            "anime_titles": comp_a,
            "manga_titles": comp_m,
        }
        if EVENT_TIME_KEY in cur:
            snapshot["time_basis"] = "UTC"
            snapshot["history_complete"] = False
            snapshot["legacy_data"] = period <= cur[EVENT_TIME_KEY]["legacy_period"]
            snapshot["unallocated_times"] = deepcopy(cur[EVENT_TIME_KEY]["unknown"])
        payload = json.dumps(snapshot, ensure_ascii=False, indent=2)
        if EVENT_TIME_KEY in cur and json_publication_size(payload) > JOURNAL_MAX_BYTES:
            raise QuarterDeliveryStateError("snapshot_capacity")
        _atomic_write(QUARTERS_DIR / f"{period}.json", payload)
        log.info("Снапшот квартала %s сохранён.", period)
    except Exception as e:
        log.error("_save_quarter_snapshot(%s): %s", period, type(e).__name__)
        if EVENT_TIME_KEY in cur:
            raise QuarterDeliveryStateError("snapshot_write") from None


def _update_by_quarter(
    stats_all: dict, period: str, cur: dict, *, media_types: tuple[str, ...] = ("anime", "manga")
) -> None:
    """Добавляем сводку квартала в aggregates.by_quarter для аниме и манги."""
    for media in media_types:
        comp = _quarter_titles(cur, stats_all, media, "completed")
        scores = [r["score"] for r in comp if _safe_int(r.get("score")) > 0]
        avg = round(sum(scores) / len(scores), 2) if scores else None
        bq = stats_all[media].setdefault("aggregates", {}).setdefault("by_quarter", {})
        entry = {"completed": len(comp), "avg_score": avg}
        if media == "anime":
            entry["episodes_watched"] = sum(_safe_int(r.get("episodes_watched")) for r in comp)
        else:
            entry["chapters_read"] = sum(_safe_int(r.get("chapters_read")) for r in comp)
        bq[period] = entry


def refresh_event_time_by_quarter(stats_all: dict, cur: dict) -> bool:
    """Согласовать восстановимый кеш с закрытыми source-проекциями."""
    if EVENT_TIME_KEY not in cur:
        return False
    media_types = tuple(
        media
        for media in ("anime", "manga")
        if isinstance(stats_all.get(media), dict)
        and not _report_media_mapping(stats_all, media, "aggregates")[1]
        and isinstance(_report_media_mapping(stats_all, media, "aggregates")[0].get("by_quarter", {}), dict)
    )
    before = {
        media: deepcopy(_report_media_mapping(stats_all, media, "aggregates")[0].get("by_quarter"))
        for media in media_types
    }
    for period, bucket in cur[EVENT_TIME_KEY]["periods"].items():
        if period < cur["period"]:
            legacy = period < cur[EVENT_TIME_KEY]["legacy_period"]
            if legacy and bucket["revision"] == 0:
                continue
            # Повреждённый legacy-итог нельзя заменить известной новой частью.
            period_media = tuple(
                media for media in media_types
                if not legacy or isinstance(
                    _report_media_mapping(stats_all, media, "aggregates")[0].get("by_quarter", {}).get(period, {}), dict
                )
            )
            previous = {
                media: deepcopy(_report_media_mapping(stats_all, media, "aggregates")[0].get("by_quarter", {}).get(period, {}))
                for media in period_media
            } if legacy else {}
            _update_by_quarter(stats_all, period, {**cur, "events": bucket["events"]}, media_types=period_media)
            if legacy:
                # Для уже закрытой до миграции истории известна лишь новая
                # часть. Не заменяем сохранённые legacy-итоги нулём/частью.
                for media in period_media:
                    by_quarter = stats_all[media]["aggregates"]["by_quarter"]
                    by_quarter[period] = {**previous[media], "event_time_partial": by_quarter[period], "history_complete": False}
    return any(
        before[media] != _report_media_mapping(stats_all, media, "aggregates")[0].get("by_quarter")
        for media in media_types
    )

