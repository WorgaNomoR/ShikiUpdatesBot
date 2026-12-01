# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""
Тесты модуля stats: агрегация (recompute_aggregates),
фильтр мусора по kind, metadata-retry в sync_stats_all,
и smoke-тесты билдеров отчётов.

Report builders тестируются здесь как чистые producers типизированной модели;
HTML rendering и chunking имеют отдельный авторитетный test_report_model.py.

Дисциплина: падает на непропатченном, проходит на пропатченном.
"""

import asyncio
import copy
import json
import logging
import re
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from html.parser import HTMLParser
from unittest.mock import (
    AsyncMock,
    MagicMock,
    call,
)

import pytest

import handlers
import messages
import report_delivery
import shiki_api
import stats as smod
import storage
import utils
from report_model import (
    Bold,
    Heading,
    Italic,
    Link,
    Poster,
    Report,
    Text,
    Title,
    Unit,
    render_report,
    rendered_html,
)
from rich_report import render_rich_report


def _manga_record(title, kind, status="completed", chapters_read=1):
    return {
        "title": title, "title_en": title, "score": 0, "status": status,
        "rewatches": 0, "url": "", "kind": kind, "year": None,
        "shiki_score": None, "genres": [], "themes": [], "demographic": [],
        "chapters_read": chapters_read, "volumes_read": 0,
        "chapters_total": None, "volumes_total": None, "publishers": [],
    }


def _export_manga_row(tid, status="completed", chapters=1):
    return {"target_id": tid, "target_type": "Manga", "target_title": "x",
            "target_title_ru": "x", "score": 0, "status": status,
            "rewatches": 0, "chapters": chapters, "volumes": 0}


def test_avg_score_from_dist():
    # (10*1 + 8*2) / 3 = 8.67
    assert messages._avg_score_from_dist({"10": 1, "8": 2}) == pytest.approx(8.67, abs=0.01)

def test_avg_score_from_dist_ignores_zero():
    # нули (без оценки) не участвуют
    assert messages._avg_score_from_dist({"8": 1, "0": 100}) == 8.0

def test_avg_score_from_dist_empty():
    assert messages._avg_score_from_dist({}) is None


# ════════════════════════════════════════════════════════════════
#  recompute_aggregates
# ════════════════════════════════════════════════════════════════

def _anime_rec(**kw):
    base = dict(status="completed", score=8, shiki_score=7.5, kind="tv", year=2013,
                genres=["Экшен"], themes=["Школа"], demographic=["Сёнэн"],
                studios=["MAPPA"], origin="Манга", rating="R-17",
                episodes_watched=24, duration=24)
    base.update(kw)
    return base

def test_aggregates_status_counters():
    titles = {
        "1": _anime_rec(status="completed"),
        "2": _anime_rec(status="dropped"),
        "3": _anime_rec(status="planned"),
        "4": _anime_rec(status="watching"),
    }
    agg = smod.recompute_aggregates("anime", titles)
    assert agg["total_completed"] == 1
    assert agg["total_dropped"] == 1
    assert agg["total_planned"] == 1
    assert agg["total_watching"] == 1

def test_aggregates_only_completed_counted_in_genres():
    # жанры считаются ТОЛЬКО по completed
    titles = {
        "1": _anime_rec(status="completed", genres=["Экшен"]),
        "2": _anime_rec(status="dropped", genres=["Драма"]),
    }
    agg = smod.recompute_aggregates("anime", titles)
    assert agg["genres"].get("Экшен") == 1
    assert "Драма" not in agg["genres"]  # дроп не учитывается в жанрах

def test_aggregates_score_dist():
    titles = {
        "1": _anime_rec(score=9),
        "2": _anime_rec(score=9),
        "3": _anime_rec(score=7),
    }
    agg = smod.recompute_aggregates("anime", titles)
    # Ключи score_dist — строки (для JSON-совместимости)
    assert agg["score_dist"].get("9") == 2
    assert agg["score_dist"].get("7") == 1

def test_aggregates_avg_shiki_only_with_personal_score():
    # shiki берётся только если есть личная оценка
    titles = {
        "1": _anime_rec(score=8, shiki_score=7.0),
        "2": _anime_rec(score=0, shiki_score=9.0),  # без личной оценки -> shiki не учитывается
    }
    agg = smod.recompute_aggregates("anime", titles)
    assert agg["avg_shiki_completed"] == 7.0

def test_aggregates_episodes_and_hours():
    titles = {"1": _anime_rec(episodes_watched=25, duration=24)}  # 600 мин = 10 ч
    agg = smod.recompute_aggregates("anime", titles)
    assert agg["total_episodes_watched"] == 25
    assert agg["total_hours_watched"] == 10.0

def test_aggregates_manga_chapters():
    titles = {"1": dict(status="completed", score=8, kind="manga",
                        genres=[], themes=[], demographic=[], publishers=["Young Ace"],
                        chapters_read=100, volumes_read=10)}
    agg = smod.recompute_aggregates("manga", titles)
    assert agg["total_chapters_read"] == 100
    assert agg["total_volumes_read"] == 10
    assert agg["publishers"].get("Young Ace") == 1


# ════════════════════════════════════════════════════════════════
#  /pick: classifier, planned-каталог и чистые selector-контракты
# ════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("manga", smod.PICK_CATEGORY_MANGA),
        ("manhwa", smod.PICK_CATEGORY_MANGA),
        ("manhua", smod.PICK_CATEGORY_MANGA),
        ("light_novel", smod.PICK_CATEGORY_RANOBE),
        ("novel", smod.PICK_CATEGORY_RANOBE),
        ("ranobe", smod.PICK_CATEGORY_RANOBE),
        (None, smod.PICK_CATEGORY_UNKNOWN),
        (123, smod.PICK_CATEGORY_UNKNOWN),
        ("", smod.PICK_CATEGORY_UNKNOWN),
        ("future_book_kind", smod.PICK_CATEGORY_UNKNOWN),
    ],
)
def test_manga_presentation_classifier_is_tri_state_without_guessing(kind, expected):
    assert smod.classify_manga_presentation_kind(kind) == expected


def _pick_record(
    title,
    *,
    status="planned",
    release_status=None,
    kind="tv",
    year=2011,
    genres=None,
):
    return {
        "title": title,
        "status": status,
        "release_status": release_status,
        "kind": kind,
        "url": f"https://shikimori.one/animes/{title}",
        "year": year,
        "genres": ["Экшен"] if genres is None else genres,
    }


def _pick_candidate(candidate_id, *, year=2011, genres=("Экшен",)):
    return smod.PickCandidate(
        id=candidate_id,
        category=smod.PICK_CATEGORY_ANIME,
        title=candidate_id,
        url=f"/animes/{candidate_id}",
        year=year,
        genres=genres,
    )


def test_pick_catalog_contains_only_planned_and_discloses_unknown_manga_records():
    stats = storage._empty_stats_all()
    stats["updated_at"] = "2026-09-01T10:00:00+00:00"
    stats["anime"]["titles"] = {
        "1": _pick_record("anime", kind="future_anime_kind"),
        "2": _pick_record("completed", status="completed"),
        "3": _pick_record("uppercase", status="PLANNED"),
    }
    stats["manga"]["titles"] = {
        "4": _pick_record("manga", kind="manga"),
        "5": _pick_record("ranobe", kind="light_novel"),
        "6": _pick_record("unknown", kind="future_book_kind"),
        "7": _pick_record("missing-kind", kind=None),
    }

    catalog = smod.build_pick_catalog(stats)

    assert catalog is not None
    assert [candidate.id for candidate in catalog.anime] == ["1"]
    assert [candidate.id for candidate in catalog.manga] == ["4"]
    assert [candidate.id for candidate in catalog.ranobe] == ["5"]
    assert catalog.unresolved_count == 2
    assert catalog.updated_at == "2026-09-01T10:00:00+00:00"
    all_ids = {
        candidate.id
        for pool in (catalog.anime, catalog.manga, catalog.ranobe)
        for candidate in pool
    }
    assert all_ids == {"1", "4", "5"}


def test_pick_catalog_excludes_only_explicitly_announced_titles():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "1": _pick_record("released", release_status="released"),
        "2": _pick_record("ongoing", release_status="ongoing"),
        "3": _pick_record("announced", release_status="anons"),
        "4": _pick_record("legacy"),
        "5": _pick_record("future-status", release_status="future_status"),
    }
    stats["manga"]["titles"] = {
        "6": _pick_record("manga-announced", release_status=" ANONS ", kind="manga"),
        "7": _pick_record(
            "unknown-announced",
            release_status="anons",
            kind="future_book_kind",
        ),
    }

    catalog = smod.build_pick_catalog(stats)

    assert catalog is not None
    assert [candidate.id for candidate in catalog.anime] == ["1", "2", "4", "5"]
    assert catalog.manga == ()
    assert catalog.ranobe == ()
    assert catalog.unresolved_count == 0


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"anime": {}, "manga": {"titles": {}}},
        {"anime": {"titles": []}, "manga": {"titles": {}}},
    ],
)
def test_pick_catalog_rejects_structurally_unusable_snapshot(payload):
    assert smod.build_pick_catalog(payload) is None


def test_pick_catalog_normalizes_missing_optional_fields_without_crashing():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "1": {"status": "planned", "genres": ["Экшен", None, "экшен", ""]},
    }

    catalog = smod.build_pick_catalog(stats)

    assert catalog is not None
    assert catalog.anime == (
        smod.PickCandidate(
            id="1",
            category=smod.PICK_CATEGORY_ANIME,
            title="Без названия",
            url="",
            year=None,
            genres=("Экшен",),
        ),
    )


def test_ordinary_pick_is_uniform_over_unseen_pool_and_resets_after_exhaustion(
    monkeypatch,
):
    candidates = tuple(_pick_candidate(str(index)) for index in range(1, 4))
    offered: list[tuple[str, ...]] = []

    def choose(items):
        offered.append(tuple(candidate.id for candidate in items))
        return items[0]

    monkeypatch.setattr(smod.random, "choice", choose)
    shown = frozenset()
    selected = []
    resets = []
    for _ in range(4):
        result = smod.select_pick_candidate(candidates, shown)
        selected.append(result.candidate.id)
        resets.append(result.pool_reset)
        shown = result.shown_ids

    assert selected == ["1", "2", "3", "1"]
    assert offered == [("1", "2", "3"), ("2", "3"), ("3",), ("1", "2", "3")]
    assert resets == [False, False, False, True]
    assert shown == frozenset({"1"})


def test_contrast_pick_prefers_other_decade_then_minimum_genre_overlap(
    monkeypatch,
):
    anchor = _pick_candidate("anchor", year=2011, genres=("Экшен", "Драма"))
    candidates = (
        anchor,
        _pick_candidate("same-zero", year=2015, genres=("Комедия",)),
        _pick_candidate("other-two", year=1998, genres=("Экшен", "Драма")),
        _pick_candidate("other-zero", year=1987, genres=("Комедия",)),
        _pick_candidate("other-zero-2", year=1977, genres=("Музыка",)),
        _pick_candidate("other-missing-genres", year=1967, genres=()),
        _pick_candidate("missing-year", year=None, genres=("Комедия",)),
    )
    offered = []

    def choose(items):
        offered.append(tuple(candidate.id for candidate in items))
        return items[0]

    monkeypatch.setattr(smod.random, "choice", choose)

    result = smod.select_contrast_pick_candidate(candidates, anchor, {anchor.id})

    assert result.candidate.id == "other-zero"
    assert offered == [("other-zero", "other-zero-2")]


def test_contrast_pick_weakens_missing_metadata_and_handles_one_item(monkeypatch):
    anchor = _pick_candidate("only", year=None, genres=())
    offered = []

    def choose(items):
        offered.append(tuple(items))
        return items[0]

    monkeypatch.setattr(smod.random, "choice", choose)

    result = smod.select_contrast_pick_candidate((anchor,), anchor, {anchor.id})

    assert result.candidate == anchor
    assert result.pool_reset is True
    assert result.shown_ids == frozenset({anchor.id})
    assert offered == [(anchor,)]


def test_metadata_refresh_selection_uses_thresholds_age_and_stable_ties():
    now = datetime(2026, 9, 2, 12, 0, 0)
    rows = {
        "10": {"status": "watching"},
        "2": {"status": "planned"},
        "3": {"status": "completed"},
        "4": {"status": "dropped"},
        "5": {"status": "rewatching"},
        "6": {"status": "on_hold"},
        "7": {"status": "planned"},
        "8": {"status": "completed"},
    }
    titles = {
        "10": {"kind": "tv", "meta_updated_at": (now - timedelta(days=7)).isoformat()},
        "2": {"kind": "tv", "meta_updated_at": (now - timedelta(days=7)).isoformat()},
        "3": {"kind": "tv", "meta_updated_at": (now - timedelta(days=30)).isoformat()},
        "4": {"kind": "tv", "meta_updated_at": (now - timedelta(days=29)).isoformat()},
        "5": {"kind": "tv", "meta_updated_at": (now - timedelta(days=6)).isoformat()},
        "6": {"kind": "tv"},
        "7": {"kind": ""},
        "8": {"kind": "tv", "meta_updated_at": "повреждено"},
    }

    selected = smod._select_metadata_refresh_ids(rows, titles, now)

    # Нет/битая метка старее любой валидной; равный возраст разрешается по
    # числовому ID. Свежие active/terminal и missing-kind сюда не попадают.
    assert selected == ["6", "8", "3", "2", "10"]


def test_metadata_refresh_selection_is_limited_to_fifty_per_domain():
    now = datetime(2026, 9, 2, 12, 0, 0)
    rows = {str(title_id): {"status": "planned"} for title_id in range(60, 0, -1)}
    titles = {title_id: {"kind": "tv"} for title_id in rows}

    selected = smod._select_metadata_refresh_ids(rows, titles, now)

    assert selected == [str(title_id) for title_id in range(1, 51)]


def test_metadata_refresh_selection_treats_future_timestamp_as_stale():
    now = datetime(2026, 9, 2, 12, 0, 0)
    rows = {"1": {"status": "planned"}}
    titles = {
        "1": {
            "kind": "tv",
            "meta_updated_at": (now + timedelta(days=365)).isoformat(),
        },
    }

    assert smod._select_metadata_refresh_ids(rows, titles, now) == ["1"]


# ════════════════════════════════════════════════════════════════
#  Регрессия: фильтр нерелевантных kind в sync_stats_all
# ════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_sync_stats_all_filters_special_before_aggregating(monkeypatch):
    """Спецвыпуск не попадает в titles и не раздувает счётчик студии."""
    stats = storage._empty_stats_all()
    export_anime = [
        {
            "target_id": tid,
            "target_type": "Anime",
            "target_title": f"Title {tid}",
            "target_title_ru": f"Тайтл {tid}",
            "score": 8,
            "status": "completed",
            "rewatches": 0,
            "episodes": 1,
        }
        for tid in (1, 2, 3)
    ]
    metadata = {
        "1": {
            "kind": "tv",
            "poster_url": "https://cdn.example/1.jpg",
            "release_status": "released",
            "studios": ["Studio Deen"],
        },
        "2": {"kind": "ova", "studios": ["Studio Deen"]},
        "3": {"kind": "special", "studios": ["Studio Deen"]},
    }

    async def fake_export(session, media):
        return export_anime if media == "anime" else []

    async def fake_meta(media, ids, session=None):
        assert media == "anime"
        assert ids == ["1", "2", "3"]
        return {tid: metadata[tid] for tid in ids}

    async def fake_collect(session, current, fav=None):
        return current

    saved = []
    now = datetime(2026, 9, 2, 12, 0, 0)
    monkeypatch.setattr("stats.load_stats_all", lambda use_cache=False: stats)
    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda data: saved.append(data))

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    assert set(result["anime"]["titles"]) == {"1", "2"}
    assert result["anime"]["titles"]["1"]["poster_url"] == (
        "https://cdn.example/1.jpg"
    )
    assert result["anime"]["titles"]["1"]["release_status"] == "released"
    assert result["anime"]["titles"]["1"]["meta_updated_at"] == now.isoformat()
    assert result["anime"]["titles"]["2"]["meta_updated_at"] == now.isoformat()
    assert result["anime"]["aggregates"]["studios"] == {"Studio Deen": 2}
    assert saved == [result]


# ════════════════════════════════════════════════════════════════
#  Комментарии list_export: нормализация, sync и границы потребителей
# ════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  первая\r\nвторая\rтретья\n  ", "первая\nвторая\nтретья"),
        ("строка\nс <b>hostile</b> & текстом", "строка\nс <b>hostile</b> & текстом"),
        (" \r\n\t ", None),
        ("", None),
        (None, None),
        (42, None),
        (["не строка"], None),
    ],
)
def test_normalize_list_comment(value, expected):
    assert smod._normalize_list_comment(value) == expected


@pytest.mark.parametrize("value", ["", " \r\n\t ", None, 42, ["не строка"]])
def test_empty_or_non_string_export_text_removes_existing_comment(value):
    record = {"comment": "старый"}

    assert smod._sync_list_comment(record, {"text": value}) is True
    assert "comment" not in record


@pytest.mark.parametrize("media", ["anime", "manga"])
def test_quarter_projection_allowlist_covers_title_record_schema(media):
    """Проекция квартала знает все поля title-record, кроме comment."""
    row = {
        "target_id": 1,
        "target_title": "Title",
        "target_title_ru": "Тайтл",
        "score": 8,
        "status": "completed",
        "rewatches": 0,
        "episodes": 1,
        "chapters": 2,
        "volumes": 3,
        "text": "заметка",
    }
    record = smod._merge_title_record(
        media,
        row,
        {},
        meta_updated_at="2026-01-01T00:00:00",
    )
    denylist = {"comment", "reading_evidence"}
    record_before = copy.deepcopy(record)

    assert set(record) <= set(smod._QUARTER_TITLE_FIELDS) | denylist
    assert denylist.isdisjoint(smod._QUARTER_TITLE_FIELDS)
    projection = smod._quarter_title_projection(record)

    assert record == record_before
    assert projection == {
        key: value
        for key, value in record_before.items()
        if key not in denylist
    }


@pytest.mark.asyncio
async def test_comment_only_sync_saves_create_change_delete_and_repeated_noop(
    monkeypatch,
):
    now = datetime(2026, 9, 9, 12, 0, 0)
    state = storage._empty_stats_all()
    state["anime"]["titles"]["1"] = {
        **_anime_rec(status="completed"),
        "meta_updated_at": now.isoformat(),
    }
    row = {
        "target_id": 1,
        "target_title": "Title",
        "target_title_ru": "Тайтл",
        "score": 8,
        "status": "completed",
        "rewatches": 0,
        "episodes": 24,
        "text": "  первая\rстрока  ",
    }
    saves = []

    async def fake_export(session, media):
        return [row] if media == "anime" else []

    async def fake_collect(session, value, fav=None):
        return value

    def save(value):
        nonlocal state
        state = copy.deepcopy(value)
        saves.append(copy.deepcopy(value))

    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(state))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr(
        "stats.fetch_meta_batch",
        AsyncMock(side_effect=AssertionError("comment-only sync запросил GraphQL")),
    )
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", save)

    await smod.sync_stats_all(session=object())
    await smod.sync_stats_all(session=object())
    assert state["anime"]["titles"]["1"]["comment"] == "первая\nстрока"
    assert len(saves) == 1

    row["text"] = "изменено"
    await smod.sync_stats_all(session=object())
    await smod.sync_stats_all(session=object())
    assert state["anime"]["titles"]["1"]["comment"] == "изменено"
    assert len(saves) == 2

    row.pop("text")
    await smod.sync_stats_all(session=object())
    await smod.sync_stats_all(session=object())
    assert "comment" not in state["anime"]["titles"]["1"]
    assert len(saves) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged_media", ["anime", "manga"])
@pytest.mark.parametrize("sibling_available", [False, True])
@pytest.mark.parametrize("damage", ["missing", None, 0, False, [], {}, "future", "non_object"])
async def test_sync_incomplete_status_preserves_entire_media_half(
    monkeypatch, damaged_media, sibling_available, damage,
):
    state = storage._empty_stats_all()
    for media in ("anime", "manga"):
        record = _anime_rec() if media == "anime" else _manga_record("Манга", "manga")
        state[media]["titles"] = {
            str(tid): {**record, "comment": "сохранить"} for tid in (1, 2, 3)
        }
        state[media]["aggregates"] = smod.recompute_aggregates(media, state[media]["titles"])
    before = copy.deepcopy(state)
    sibling = "manga" if damaged_media == "anime" else "anime"
    broken = {"target_id": 1}
    if damage != "missing":
        broken["status"] = damage
    exports = {
        damaged_media: [
            None if damage == "non_object" else broken,
            {"target_id": 2, "status": "completed", "score": 10, "text": "не публиковать"},
        ],
        sibling: [] if sibling_available else None,
    }
    saved = []
    meta = AsyncMock(return_value={})
    capture = AsyncMock()
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=lambda session, media: exports[media]))
    monkeypatch.setattr("stats.fetch_meta_batch", meta)
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(value))
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda session, data, **kw: data))
    monkeypatch.setattr("stats.capture_bot_achievement_sync", capture)

    result, ok = await smod.sync_stats_all(session=object(), fav={})

    assert ok is sibling_available
    assert result[damaged_media] == before[damaged_media]
    assert state == before
    assert saved == ([result] if sibling_available else [])
    meta.assert_not_awaited()
    assert capture.await_count == int(sibling_available and damaged_media == "anime")
    if sibling_available:
        assert result[sibling]["titles"] == {}
        assert result[sibling]["aggregates"]["total_completed"] == 0
    else:
        assert result == before


@pytest.mark.asyncio
async def test_authoritative_export_removes_title_together_with_comment(monkeypatch):
    state = storage._empty_stats_all()
    state["anime"]["titles"]["1"] = {
        **_anime_rec(),
        "comment": "удаляется вместе с записью",
    }
    saved = []

    async def fake_export(session, media):
        return [] if media == "anime" else None

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(state))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", AsyncMock(return_value={}))
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(value))

    result, ok = await smod.sync_stats_all(session=object(), fav={})

    assert ok is True
    assert result["anime"]["titles"] == {}
    assert saved == [result]


@pytest.mark.asyncio
async def test_sync_keeps_export_comment_in_every_record_rebuild_path(monkeypatch):
    now = datetime(2026, 9, 9, 12, 0, 0)
    old = (now - timedelta(days=31)).isoformat()
    state = storage._empty_stats_all()
    state["anime"]["titles"] = {
        "1": {**_anime_rec(), "meta_updated_at": now.isoformat(), "comment": "старый"},
        "2": {**_anime_rec(kind=""), "comment": "старый"},
        "3": ["повреждено"],
        "4": {**_anime_rec(), "meta_updated_at": old, "comment": "старый"},
    }
    rows = []
    for title_id, comment in enumerate(
        ("обычный", "kind repair", "malformed", "metadata refresh", "новый"),
        start=1,
    ):
        rows.append({
            "target_id": title_id,
            "target_title": f"Title {title_id}",
            "target_title_ru": f"Тайтл {title_id}",
            "score": 8,
            "status": "completed",
            "rewatches": 0,
            "episodes": 24,
            "text": f"  {comment}\r\n  ",
        })
    meta_calls = []

    async def fake_export(session, media):
        return rows if media == "anime" else []

    async def fake_meta(media, ids, session=None):
        meta_calls.append((media, list(ids)))
        return {
            title_id: {
                "kind": "tv",
                "url": f"/animes/{title_id}",
                "studios": ["Studio"],
            }
            for title_id in ids
        }

    async def fake_collect(session, value, fav=None):
        return value

    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(state))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    assert meta_calls == [("anime", ["5", "2", "3"]), ("anime", ["4"])]
    assert [
        result["anime"]["titles"][str(title_id)]["comment"]
        for title_id in range(1, 6)
    ] == ["обычный", "kind repair", "malformed", "metadata refresh", "новый"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_media", ["anime", "manga"])
async def test_comment_sync_preserves_failed_export_half(monkeypatch, failed_media):
    now = datetime(2026, 9, 9, 12, 0, 0)
    state = storage._empty_stats_all()
    state["anime"]["titles"]["1"] = {
        **_anime_rec(),
        "meta_updated_at": now.isoformat(),
        "comment": "anime old",
    }
    state["manga"]["titles"]["2"] = {
        **_manga_record("Манга", "manga"),
        "meta_updated_at": now.isoformat(),
        "comment": "manga old",
    }
    exports = {
        "anime": [{
            "target_id": 1,
            "target_title": "Anime",
            "target_title_ru": "Аниме",
            "score": 8,
            "status": "completed",
            "rewatches": 0,
            "episodes": 24,
            "text": "anime new",
        }],
        "manga": [{**_export_manga_row(2), "text": "manga new"}],
    }

    async def fake_export(session, media):
        return None if media == failed_media else exports[media]

    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(state))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", AsyncMock(return_value={}))
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)

    result, ok = await smod.sync_stats_all(session=object(), fav={})

    assert ok is True
    expected = {
        "anime": "anime old" if failed_media == "anime" else "anime new",
        "manga": "manga old" if failed_media == "manga" else "manga new",
    }
    assert result["anime"]["titles"]["1"]["comment"] == expected["anime"]
    assert result["manga"]["titles"]["2"]["comment"] == expected["manga"]


@pytest.mark.asyncio
async def test_comment_sync_does_not_add_export_graphql_or_favourites_requests(
    monkeypatch,
):
    exports = {
        "anime": [{
            "target_id": 1,
            "target_title": "Anime",
            "target_title_ru": "Аниме",
            "score": 0,
            "status": "planned",
            "rewatches": 0,
            "episodes": 0,
            "text": "anime comment",
        }],
        "manga": [{**_export_manga_row(2, status="planned", chapters=0), "text": "manga comment"}],
    }
    export_calls = []
    meta_calls = []
    favourite_calls = []

    async def fake_export(session, media):
        export_calls.append(media)
        return exports[media]

    async def fake_meta(media, ids, session=None):
        meta_calls.append((media, list(ids)))
        return {
            title_id: {"kind": "tv" if media == "anime" else "manga"}
            for title_id in ids
        }

    async def fake_favourites(session):
        favourite_calls.append(session)
        return {}

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: storage._empty_stats_all())
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("favourites.fetch_favourites", fake_favourites)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    session = object()

    result, ok = await smod.sync_stats_all(session=session)

    assert ok is True
    assert export_calls == ["anime", "manga"]
    assert meta_calls == [("anime", ["1"]), ("manga", ["2"])]
    assert favourite_calls == [session]
    assert result["anime"]["titles"]["1"]["comment"] == "anime comment"
    assert result["manga"]["titles"]["2"]["comment"] == "manga comment"


@pytest.mark.asyncio
@pytest.mark.parametrize("own_session", [False, True])
@pytest.mark.parametrize("input_kind", ["omitted", "unavailable", "prefetched"])
async def test_sync_forwards_favourites_input_and_session(monkeypatch, own_session, input_kind):
    state = storage._empty_stats_all()
    session = object()
    response = {"animes": []}
    calls = []

    class SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            pass

    async def collect(received_session, value, fav):
        calls.append((received_session, value, fav))
        return value

    monkeypatch.setattr("stats.aiohttp.ClientSession", SessionContext)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(return_value=[]))
    monkeypatch.setattr("stats._collect_favourites", collect)
    save = MagicMock()
    monkeypatch.setattr("stats.save_stats_all", save)
    kwargs = {} if own_session else {"session": session}
    if input_kind != "omitted":
        kwargs["fav"] = None if input_kind == "unavailable" else response

    result, ok = await smod.sync_stats_all(**kwargs)

    assert ok is True
    assert len(calls) == 1
    assert calls[0][0] is session
    assert calls[0][1] is result and result is not state
    expected = smod.FAVOURITES_UNSET if input_kind == "omitted" else kwargs["fav"]
    assert calls[0][2] is expected
    save.assert_called_once_with(result)
    assert result["anime"]["list_synced_at"] and result["manga"]["list_synced_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["changed", "unchanged", "error", "privacy"])
async def test_sync_retains_collection_publication_and_failure_policy(monkeypatch, outcome):
    state = storage._empty_stats_all()
    state["favourites"]["anime"] = [{"id": "old", "title": "Old", "url": ""}]
    if outcome in {"error", "privacy"}:
        state["anime"]["titles"]["1"] = _anime_rec()
    before = copy.deepcopy(state)
    saved = []

    async def collect(session, value, fav):
        if outcome == "privacy":
            raise shiki_api.ProfilePrivacyError("fetch_favourites")
        if outcome == "error":
            raise RuntimeError("enrichment unavailable")
        if outcome == "changed":
            value["favourites"]["anime"] = [{"id": "new", "title": "New", "url": ""}]
        return value

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(return_value=[]))
    monkeypatch.setattr("stats._collect_favourites", collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(value))

    if outcome == "privacy":
        with pytest.raises(shiki_api.ProfilePrivacyError):
            await smod.sync_stats_all(session=object(), fav=None)
        assert saved == []
    else:
        result, ok = await smod.sync_stats_all(session=object(), fav=None)
        assert ok is True
        assert saved == [result]
        if outcome == "changed":
            assert result["favourites"]["anime"][0]["id"] == "new"
        else:
            assert result["favourites"] == before["favourites"]
        if outcome == "error":
            assert result["anime"]["titles"] == {}
    assert state == before


@pytest.mark.asyncio
async def test_comment_is_excluded_from_derived_and_historical_consumers(
    monkeypatch,
    tmp_path,
):
    comment_marker = "COMMENT_MARKER_137 </script> & <b>hostile</b>"
    stats = storage._empty_stats_all()
    stats["anime"]["titles"]["1"] = {
        **_anime_rec(),
        "title": "Аниме",
        "title_en": "Anime",
        "url": "/animes/1",
        "comment": comment_marker,
    }
    stats["anime"]["aggregates"] = smod.recompute_aggregates(
        "anime",
        stats["anime"]["titles"],
    )
    cur = {
        "period": "2026-Q3",
        "events": [{
            "id": "1",
            "media": "anime",
            "event": "completed",
            "score": 8,
        }],
    }

    assert comment_marker not in json.dumps(stats["anime"]["aggregates"], ensure_ascii=False)

    monkeypatch.setattr("stats.current_quarter", lambda: "2026-Q3")
    reports = (
        smod.build_stats_all_messages(stats),
        smod.build_current_stats_messages(cur, stats),
        smod.build_quarterly_report_messages(cur, stats, None),
    )
    for report in reports:
        assert "COMMENT_MARKER_137" not in "".join(rendered_html(report))

    frozen = report_delivery.freeze_report(reports[2])
    assert "COMMENT_MARKER_137" not in json.dumps(frozen, ensure_ascii=False)

    before = copy.deepcopy(stats)
    monkeypatch.setattr("stats.QUARTERS_DIR", tmp_path)
    smod._save_quarter_snapshot("2026-Q3", cur, stats)
    snapshot = json.loads((tmp_path / "2026-Q3.json").read_text(encoding="utf-8"))
    assert comment_marker not in json.dumps(snapshot, ensure_ascii=False)
    assert "comment" not in snapshot["anime_titles"][0]
    assert stats == before


@pytest.mark.asyncio
async def test_comment_only_atomic_write_failure_preserves_file_cache_and_logs(
    monkeypatch,
    tmp_path,
    caplog,
):
    comment_marker = "COMMENT_MARKER_137_ATOMIC"
    now = datetime(2026, 9, 9, 12, 0, 0)
    initial = storage._empty_stats_all()
    initial["anime"]["titles"]["1"] = {
        **_anime_rec(),
        "meta_updated_at": now.isoformat(),
        "comment": "previous",
    }
    stats_file = tmp_path / "stats_all.json"
    stats_file.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    before = stats_file.read_bytes()
    row = {
        "target_id": 1,
        "target_title": "Anime",
        "target_title_ru": "Аниме",
        "score": 8,
        "status": "completed",
        "rewatches": 0,
        "episodes": 24,
        "text": comment_marker,
    }

    async def fake_export(session, media):
        return [row] if media == "anime" else []

    async def fake_collect(session, value, fav=None):
        return value

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "STATS_ALL_FILE", stats_file)
    monkeypatch.setattr(storage, "_stats_all_cache", None)
    monkeypatch.setattr(storage, "_stats_all_cache_ts", 0.0)
    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", AsyncMock(return_value={}))
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr(storage, "_atomic_write", fail_write)
    caplog.set_level(logging.DEBUG)

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    assert result["anime"]["titles"]["1"]["comment"] == comment_marker
    assert stats_file.read_bytes() == before
    assert storage.load_stats_all()["anime"]["titles"]["1"]["comment"] == "previous"
    assert comment_marker not in caplog.text


# ════════════════════════════════════════════════════════════════
#  SMOKE-тесты билдеров (поймали бы оба прод-бага)
#    1. build_stats_all_messages undefined после ручного мержа
#    2. двойной домен в ссылках
# ════════════════════════════════════════════════════════════════

def _populated_stats():
    stats = storage._empty_stats_all()
    stats["anime"]["aggregates"] = smod.recompute_aggregates("anime", {
        "1": _anime_rec(score=9, year=2013),
    })
    stats["manga"]["aggregates"] = smod.recompute_aggregates("manga", {})
    stats["favourites"]["anime"] = [
        {"id": "1", "title": "Эрго Прокси", "url": "/animes/790", "score": 9}
    ]
    return stats

def test_smoke_build_stats_all_returns_report():
    report = smod.build_stats_all_messages(_populated_stats())
    assert isinstance(report, Report)
    assert rendered_html(report)


def _insight_section(report, unit_index):
    return next((block for block in report.units[unit_index].sections
                 if block.items and isinstance(block.items[0], Heading)
                 and block.items[0].parts == (
                     Text("✨ "), Bold("Интересное"))), None)


def _insight_lines(report, unit_index):
    block = _insight_section(report, unit_index)
    assert block is not None
    assert block.items[0].collapsible and not block.items[0].open
    return block.items[1:]


def _line_text(value):
    return "".join(part.text if isinstance(part, Link) else part.value
                   for part in value.parts)


def test_all_time_anime_insights_select_four_independent_records():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "11": {**_anime_rec(kind="tv", year=2015), "title": "TV short",
               "episodes_total": 12, "url": "/animes/11"},
        "12": {**_anime_rec(kind="tv", year=2001), "title": "TV long",
               "episodes_total": 52, "url": "https://shikimori.io/animes/12"},
        "13": {**_anime_rec(kind="movie", year=1990), "title": "Old film",
               "duration": 90, "url": "/animes/13"},
        "14": {**_anime_rec(kind="movie", year=2025), "title": "Long film",
               "duration": 125, "url": "/animes/14"},
    }
    stats["anime"]["aggregates"] = smod.recompute_aggregates(
        "anime", stats["anime"]["titles"])

    report = smod.build_stats_all_messages(stats)
    lines = _insight_lines(report, 0)

    assert len(lines) == 4
    assert [part for value in lines for part in value.parts if isinstance(part, Link)] == [
        Link("TV long", "https://shikimori.io/animes/12"),
        Link("Long film", "https://shikimori.io/animes/14"),
        Link("Old film", "https://shikimori.io/animes/13"),
        Link("Long film", "https://shikimori.io/animes/14"),
    ]
    assert "52 эпизода" in _line_text(lines[0])
    assert _line_text(lines[0]).startswith("📺 Больше всего эпизодов среди сериалов: ")
    assert "125 минут" in _line_text(lines[1])
    assert "1990 г." in _line_text(lines[2])
    assert _line_text(lines[2]).startswith("📅 Самый старый тайтл: ")
    assert "2025 г." in _line_text(lines[3])
    assert _line_text(lines[3]).startswith("🆕 Самый новый тайтл: ")


@pytest.mark.parametrize("kind,other_kind,unit_index", [
    ("manga", "light_novel", 1),
    ("light_novel", "manga", 2),
])
def test_all_time_reading_insights_select_within_each_category(kind, other_kind, unit_index):
    stats = storage._empty_stats_all()
    stats["manga"]["titles"] = {
        "1": {**_manga_record("Most chapters", kind, chapters_read=91),
              "volumes_read": 2, "year": 2012, "url": "/mangas/1"},
        "2": {**_manga_record("Most volumes", kind, chapters_read=20),
              "volumes_read": 14, "year": 2022, "url": "/mangas/2"},
        "3": {**_manga_record("Oldest", kind, chapters_read=10),
              "volumes_read": 1, "year": 1980, "url": "/mangas/3"},
        "4": {**_manga_record("Other category", other_kind, chapters_read=999),
              "volumes_read": 999, "year": 1900, "url": "/mangas/4"},
    }

    report = smod.build_stats_all_messages(stats)
    lines = _insight_lines(report, unit_index)

    assert len(lines) == 4
    assert [part.text for value in lines for part in value.parts
            if isinstance(part, Link)] == [
                "Most chapters", "Most volumes", "Oldest", "Most volumes",
            ]
    assert "91 глава" in _line_text(lines[0])
    assert "14 томов" in _line_text(lines[1])
    assert "1980 г." in _line_text(lines[2])
    assert _line_text(lines[2]).startswith("📅 Самый старый тайтл: ")
    assert "2022 г." in _line_text(lines[3])
    assert _line_text(lines[3]).startswith("🆕 Самый новый тайтл: ")


@pytest.mark.parametrize("status", [
    "planned", "watching", "reading", "dropped", "on_hold", "rewatching", "Completed",
])
def test_all_time_insights_require_exact_completed_status(status):
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "1": {**_anime_rec(), "title": "Eligible", "episodes_total": 12, "year": 2000},
        "2": {**_anime_rec(status=status), "title": "Ineligible",
              "episodes_total": 999, "year": 1900},
    }
    stats["anime"]["aggregates"] = smod.recompute_aggregates(
        "anime", stats["anime"]["titles"])
    stats["manga"]["titles"] = {
        "3": _manga_record("Read", "manga", chapters_read=12),
        "4": {**_manga_record("Ineligible", "manga", status, 999),
              "volumes_read": 999, "year": 1900},
    }

    report = smod.build_stats_all_messages(stats)

    assert "Ineligible" not in "".join(
        _line_text(value) for index in (0, 1)
        for value in _insight_lines(report, index))
    assert "12 эпизодов" in _line_text(_insight_lines(report, 0)[0])
    assert "12 глав" in _line_text(_insight_lines(report, 1)[0])


@pytest.mark.parametrize("bad", [
    None, 0, -3, True, False, 2.5, "12", "broken", [], {}, float("inf"),
])
@pytest.mark.parametrize("field,media,kind", [
    ("episodes_total", "anime", "tv"),
    ("duration", "anime", "movie"),
    ("chapters_read", "manga", "manga"),
    ("volumes_read", "manga", "light_novel"),
    ("year", "anime", "tv"),
])
def test_all_time_insights_reject_bad_metric_without_losing_other_facts(field, media, kind, bad):
    stats = storage._empty_stats_all()
    record = {"title": "Valid other field", "status": "completed", "kind": kind,
              "year": 2001, "episodes_total": 12, "duration": 90,
              "chapters_read": 12, "volumes_read": 2, field: bad}
    stats[media]["titles"] = {"1": record}
    if media == "anime":
        stats["anime"]["aggregates"]["total_completed"] = 1
    report = smod.build_stats_all_messages(stats)
    lines = _insight_lines(report, 0 if media == "anime" else 1)
    text = "\n".join(map(_line_text, lines))

    if field == "year":
        assert "Самый старый тайтл" not in text
        assert "Самый новый тайтл" not in text
    else:
        missing_label = {
            "episodes_total": "Больше всего эпизодов",
            "duration": "Самый длинный фильм",
            "chapters_read": "Больше всего прочитанных глав",
            "volumes_read": "Больше всего прочитанных томов",
        }[field]
        assert missing_label not in text
    assert len(lines) >= 1


def test_all_time_insights_ties_are_stable_and_do_not_claim_uniqueness():
    first = {**_manga_record("First", "manga", chapters_read=20),
             "volumes_read": 4, "year": 2000}
    second = {**_manga_record("Second", "manga", chapters_read=20),
              "volumes_read": 4, "year": 2000}
    results = []
    for pairs in (("2", second), ("1", first)), (("1", first), ("2", second)):
        stats = storage._empty_stats_all()
        stats["manga"]["titles"] = dict(pairs)
        report = smod.build_stats_all_messages(stats)
        lines = _insight_lines(report, 1)
        results.append(tuple(_line_text(value) for value in lines))
        assert len(lines) == 4
        assert all("(один из нескольких)" in value for value in results[-1])
        assert all("First" in value and "Second" not in value for value in results[-1])
    assert results[0] == results[1]


@pytest.mark.parametrize("url,linked", [
    ("/animes/7", True),
    ("https://shikimori.io/animes/7", True),
    ("https://evil.example/animes/7", False),
    ("javascript:alert(1)", False),
    ("//evil.example/animes/7", False),
    ("/mangas/7", False),
    ('/animes/7" onclick="evil', False),
    (None, False),
    ([], False),
])
def test_all_time_insight_title_and_url_remain_safe_typed_values(url, linked):
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "7": {"status": "completed", "kind": "tv", "episodes_total": 7,
              "title": '<script> & "quoted"', "url": url},
    }
    stats["anime"]["aggregates"]["total_completed"] = 1

    report = smod.build_stats_all_messages(stats)
    item = _insight_lines(report, 0)[0].parts[1]
    html = "\n".join(rendered_html(report))

    assert isinstance(item, Link if linked else Text)
    assert (item.text if linked else item.value) == '<script> & "quoted"'
    assert "&lt;script&gt; &amp; &quot;quoted&quot;" in html
    assert "<script>" not in html
    if linked:
        assert item.url == "https://shikimori.io/animes/7"


def test_all_time_insights_missing_title_is_plain_fallback():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "7": {"status": "completed", "kind": "tv", "episodes_total": 7,
              "title": None, "url": None},
    }
    stats["anime"]["aggregates"]["total_completed"] = 1

    assert _insight_lines(smod.build_stats_all_messages(stats), 0)[0].parts[1] == Text(
        "Без названия")


def test_all_time_insights_invalid_unicode_uses_plain_fallback():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "7": {"status": "completed", "kind": "tv", "episodes_total": 7,
              "title": "\ud800", "url": "/animes/7\ud800"},
    }

    report = smod.build_stats_all_messages(stats)

    assert _insight_lines(report, 0)[0].parts[1] == Text("Без названия")
    assert "Без названия" in "\n".join(rendered_html(report))


def test_all_time_insights_omit_empty_sections_and_unresolved():
    stats = storage._empty_stats_all()
    stats["anime"]["aggregates"]["total_completed"] = 1
    stats["manga"]["titles"] = {
        "1": {"status": "completed", "kind": "manga"},
        "2": {"status": "completed", "kind": "light_novel"},
        "3": {"status": "completed", "kind": "future", "chapters_read": 100,
              "volumes_read": 10, "year": 2000},
    }

    report = smod.build_stats_all_messages(stats)

    assert len(report.units) == 4
    assert all(_insight_section(report, index) is None for index in range(4))


def test_all_time_insights_do_not_change_empty_report_without_eligible_facts():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "1": {"status": "planned", "kind": "tv", "episodes_total": 24},
    }
    assert "Статистика ещё не собрана" in "\n".join(
        rendered_html(smod.build_stats_all_messages(stats)))


def test_all_time_insights_rich_html_semantics_match():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        "1": {"title": "A <B>", "url": "/animes/1", "status": "completed",
              "kind": "tv", "episodes_total": 24, "year": 2001},
        "2": {"title": "Film & more", "url": "https://shikimori.io/animes/2",
              "status": "completed", "kind": "movie", "duration": 120,
              "year": 2024},
    }
    stats["anime"]["aggregates"]["total_completed"] = 2
    section = _insight_section(smod.build_stats_all_messages(stats), 0)
    assert section is not None
    isolated = Report((Unit((section,)),))

    class SemanticHTML(HTMLParser):
        def __init__(self):
            super().__init__()
            self.text = ""
            self.links = []

        def handle_data(self, data):
            self.text += data

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.links.append(dict(attrs)["href"])

    html = SemanticHTML()
    html.feed("\n".join(rendered_html(isolated)))
    rich = render_rich_report(isolated)[0].payload
    details = next(block for block in rich["blocks"] if block["type"] == "details")

    def text_of(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "".join(map(text_of, value))
        return text_of(value["text"])

    assert details["is_open"] is False
    assert text_of(details["summary"]) == html.text.splitlines()[0]
    assert [text_of(block["text"]) for block in details["blocks"]] == html.text.splitlines()[1:]
    assert [part["url"] for block in details["blocks"] for part in block["text"]
            if isinstance(part, dict) and part["type"] == "url"] == html.links


def test_all_time_insights_are_read_only_and_preserve_partial_report(monkeypatch):
    stats = storage._empty_stats_all()
    stats["anime"]["aggregates"] = None
    stats["anime"]["titles"] = {
        "1": {"status": "completed", "kind": "tv", "title": "Kept",
              "episodes_total": 24},
        "2": {"status": "completed", "kind": "tv", "title": "Invalid",
              "episodes_total": 2.5},
    }
    stats["manga"]["titles"] = {
        "3": [],
        "4": {**_manga_record("Novel", "light_novel", chapters_read=10),
              "volumes_read": 2},
    }
    before = copy.deepcopy(stats)
    for target in ("stats.save_stats_all", "stats._atomic_write", "stats.fetch_meta_batch",
                   "stats.fetch_list_export", "favourites.fetch_favourites"):
        monkeypatch.setattr(target, lambda *a, **k: pytest.fail("Побочный I/O отчёта"))

    report = smod.build_stats_all_messages(stats)
    html = "\n".join(rendered_html(report))

    assert "Не удалось прочитать статистику аниме" in html
    assert "Не удалось прочитать данные тайтлов" in html
    assert "Kept" in _line_text(_insight_lines(report, 0)[0])
    assert "Novel" in _line_text(_insight_lines(report, 1)[0])
    assert _insight_section(report, 2) is None
    assert stats == before


def test_stats_all_normalizes_aware_updated_at_to_utc_date():
    stats = _populated_stats()
    stats["updated_at"] = "2026-08-06T01:30:00+03:00"

    message = rendered_html(smod.build_stats_all_messages(stats))[0]

    assert "актуально на 05.08.2026" in message
    assert "актуально на 06.08.2026" not in message


@pytest.mark.parametrize("kind", ["light_novel", "ranobe"])
def test_stats_all_translates_ranobe_kinds(kind):
    stats = _populated_stats()
    stats["manga"]["titles"] = {"1": _manga_record("Novel", kind)}

    manga_message = rendered_html(smod.build_stats_all_messages(stats))[1]

    assert "Ранобэ" in manga_message
    assert "light_novel" not in manga_message
    assert "ranobe" not in manga_message


@pytest.fixture
def q2_report_clock(monkeypatch):
    monkeypatch.setattr("stats.current_quarter", lambda: "2026-Q2")


@pytest.mark.usefixtures("q2_report_clock")
def test_smoke_build_current_returns_report():
    cur = {"period": "2026-Q2", "period_start": "2026-04-01T00:00:00",
           "tracking_since": "2026-04-01T00:00:00", "events": []}
    assert isinstance(smod.build_current_stats_messages(cur, _populated_stats()), Report)


@pytest.mark.usefixtures("q2_report_clock")
def test_current_and_quarterly_reports_keep_distinct_structure():
    cur = {"period": "2026-Q2", "period_start": "2026-04-01T00:00:00",
           "tracking_since": "2026-04-01T00:00:00", "events": []}

    current = smod.build_current_stats_messages(cur, _populated_stats())
    quarterly = smod.build_quarterly_report_messages(
        cur,
        _populated_stats(),
        {"period": "2026-Q1", "anime_completed": 1, "manga_completed": 0},
    )

    assert len(current.units) == 1
    assert current.units[0].sections[0].items[0].parts == (
        Text("📊 "),
        Bold("СТАТИСТИКА С 01.04.2026 ПО 30.06.2026"),
    )
    assert len(quarterly.units) == 2
    assert quarterly.units[0].sections[0].items[0].parts == (
        Text("📊 "),
        Bold("КВАРТАЛЬНЫЙ ОТЧЁТ"),
    )
    assert quarterly.units[1].sections[0].items[0].parts == (
        Text("📈 "),
        Bold("Сравнение с январь — март 2026:"),
    )


@pytest.mark.usefixtures("q2_report_clock")
def test_quarter_report_links_contain_canonical_domain_once():
    stats = _populated_stats()
    stats["anime"]["titles"] = {
        "1": {
            **_anime_rec(score=9),
            "title": "Эрго Прокси",
            "url": "https://shikimori.io/animes/790-ergo-proxy",
        },
    }
    cur = {
        "period": "2026-Q2",
        "period_start": "2026-04-01T00:00:00",
        "tracking_since": "2026-04-01T00:00:00",
        "events": [{
            "id": "1",
            "media": "anime",
            "event": "completed",
            "score": 9,
        }],
    }

    reports = (
        rendered_html(smod.build_current_stats_messages(cur, stats)),
        rendered_html(smod.build_quarterly_report_messages(cur, stats, prev_quarter=None)),
    )

    for messages_list in reports:
        hrefs = re.findall(r'href="([^"]*)"', "\n".join(messages_list))
        assert hrefs == [
            "https://shikimori.io/animes/790-ergo-proxy",
        ]


@pytest.mark.usefixtures("q2_report_clock")
def test_quarter_top_marks_ranked_titles_with_saved_poster_slots():
    stats = _populated_stats()
    stats["anime"]["titles"] = {
        str(index): {
            **_anime_rec(score=score),
            "title": title,
            "url": f"/animes/{index}",
            "poster_url": poster_url,
        }
        for index, score, title, poster_url in (
            (1, 8, "Eight", "https://cdn.example.test/eight.jpg"),
            (2, 10, "Ten", "https://cdn.example.test/ten.jpg"),
            (3, 9, "Nine", None),
        )
    }
    cur = {
        "period": "2026-Q2",
        "events": [
            {
                "id": str(index),
                "media": "anime",
                "event": "completed",
                "score": score,
            }
            for index, score in ((1, 8), (2, 10), (3, 9))
        ],
    }

    report = smod.build_current_stats_messages(cur, stats)
    titles = [
        part
        for logical_section in report.units[0].sections
        for item in logical_section.items
        if hasattr(item, "parts")
        for part in item.parts
        if isinstance(part, Title)
    ]

    assert titles == [
        Title(
            "Ten",
            "https://shikimori.io/animes/2",
            Poster("https://cdn.example.test/ten.jpg"),
        ),
        Title(
            "Nine",
            "https://shikimori.io/animes/3",
            Poster(None),
        ),
        Title(
            "Eight",
            "https://shikimori.io/animes/1",
            Poster("https://cdn.example.test/eight.jpg"),
        ),
    ]


def test_prepare_quarter_report_collects_each_media_and_event_type():
    anime_completed = {"title": "Anime completed", "score": 2}
    anime_dropped = {"title": "Anime dropped", "score": 0}
    manga_completed = {"title": "Manga completed", "score": 3}
    manga_dropped = {"title": "Manga dropped", "score": 0}
    stats = {
        "anime": {"titles": {
            "a-completed": anime_completed,
            "a-dropped": anime_dropped,
        }},
        "manga": {"titles": {
            "101": manga_completed,
            "102": manga_dropped,
        }},
    }
    cur = {"events": [
        {"id": "a-completed", "media": "anime", "event": "completed", "score": 9},
        {"id": "a-dropped", "media": "anime", "event": "dropped"},
        {"media": "anime", "event": "planned"},
        {"id": "101", "media": "manga", "event": "completed", "score": 8},
        {"id": "102", "media": "manga", "event": "dropped"},
        {"media": "manga", "event": "planned"},
        None,
        "broken",
        {},
    ]}

    report = smod._prepare_quarter_report(cur, stats)

    assert {key: report[key] for key in ("anime", "manga")} == {
        "anime": {
            "completed": [{"title": "Anime completed", "score": 9}],
            "dropped": [{"title": "Anime dropped", "score": 0}],
            "planned": 1,
        },
        "manga": {
            "completed": [{"title": "Manga completed", "score": 8}],
            "dropped": [{"title": "Manga dropped", "score": 0}],
            "planned": 1,
        },
    }


@pytest.mark.parametrize("invalid_events", [
    None,
    "broken",
    {"media": "anime", "event": "planned"},
    42,
    True,
])
@pytest.mark.usefixtures("q2_report_clock")
def test_quarter_reports_treat_non_list_events_as_empty(invalid_events):
    cur = {"period": "2026-Q2", "period_start": "2026-04-01T00:00:00",
           "tracking_since": "2026-04-01T00:00:00", "events": invalid_events}

    prepared = smod._prepare_quarter_report(cur, _populated_stats())
    current = rendered_html(smod.build_current_stats_messages(cur, _populated_stats()))
    quarterly = rendered_html(smod.build_quarterly_report_messages(
        cur, _populated_stats(), prev_quarter=None,
    ))

    assert {key: prepared[key] for key in ("anime", "manga")} == {
        "anime": {"completed": [], "dropped": [], "planned": 0},
        "manga": {"completed": [], "dropped": [], "planned": 0},
    }
    assert len(current) == 1
    assert len(quarterly) == 1


@pytest.mark.usefixtures("q2_report_clock")
def test_quarter_reports_normalize_event_id_and_score_fields():
    stats = _populated_stats()
    stats["anime"]["titles"] = {
        "1": {
            **_anime_rec(score=2),
            "title": "Valid completed",
            "url": "/animes/1",
        },
    }
    cur = {
        "period": "2026-Q2",
        "period_start": "2026-04-01T00:00:00",
        "tracking_since": "2026-04-01T00:00:00",
        "events": [
            {
                "id": ["1"],
                "media": "anime",
                "event": "completed",
                "score": 10,
            },
            {
                "id": 1,
                "media": "anime",
                "event": "completed",
                "score": "9",
            },
        ],
    }

    prepared = smod._prepare_quarter_report(cur, stats)
    reports = (
        rendered_html(smod.build_current_stats_messages(cur, stats)),
        rendered_html(smod.build_quarterly_report_messages(cur, stats, prev_quarter=None)),
    )

    assert prepared["anime"]["completed"] == [{
        **stats["anime"]["titles"]["1"],
        "score": 9,
    }]
    for messages_list in reports:
        assert "⭐ Средняя: <b>9.0</b>" in messages_list[0]

def test_smoke_empty_stats_no_crash():
    # Пустая структура не должна ронять билдеры
    empty = storage._empty_stats_all()
    assert isinstance(smod.build_stats_all_messages(empty), Report)

@pytest.mark.asyncio
async def test_smoke_async_report_builders(monkeypatch):
    monkeypatch.setattr("handlers.load_stats_all", lambda: _populated_stats())
    monkeypatch.setattr("handlers.load_stats_current", lambda **kwargs: {
        "period": "2026-Q2", "period_start": "2026-04-01T00:00:00",
        "tracking_since": "2026-04-01T00:00:00", "events": []})
    for builder in (handlers._stats_report_all, handlers._stats_report_current):
        report = await builder()
        assert isinstance(report, Report)


# ════════════════════════════════════════════════════════════════
#  favourites-fix (unit 2): metadata-retry в sync_stats_all
#  Битая мета (пустой kind) дозапрашивается, ваншот пересобирается и
#  вычищается самоочисткой (43→39 в проде). Полностью повторный пустой ответ
#  остаётся no-op; впервые полученный release_status сохраняется отдельно.
# ════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_sync_refreshes_legacy_planned_record_for_pick(monkeypatch):
    stats = storage._empty_stats_all()
    stats["manga"]["titles"] = {
        "111": _manga_record(
            "Запланированная манга",
            "manga",
            status="planned",
            chapters_read=0,
        ),
    }
    monkeypatch.setattr(
        "stats.load_stats_all",
        lambda *args, **kwargs: copy.deepcopy(stats),
    )

    async def fake_export(session, media):
        if media == "manga":
            return [_export_manga_row("111", status="planned", chapters=0)]
        return []

    calls = []

    async def fake_meta(media, ids, session=None):
        calls.append((media, list(ids)))
        return {
            "111": {
                "url": "/mangas/111",
                "poster_url": "https://cdn.example/new.jpg",
                "kind": "manga",
                "release_status": "released",
                "year": 2026,
                "shiki_score": 7.5,
                "genres": ["Драма"],
                "themes": [],
                "demographic": [],
                "chapters_total": 20,
                "volumes_total": 3,
                "publishers": ["Example"],
            },
        }

    async def fake_collect(session, value, fav=None):
        return value

    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    now = datetime(2026, 9, 2, 12, 0, 0)
    monkeypatch.setattr("stats._utcnow", lambda: now)

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    assert calls == [("manga", ["111"])]
    refreshed = result["manga"]["titles"]["111"]
    assert refreshed["meta_updated_at"] == now.isoformat()
    assert refreshed["poster_url"] == "https://cdn.example/new.jpg"
    assert refreshed["release_status"] == "released"
    catalog = smod.build_pick_catalog(result)
    assert catalog is not None
    assert [candidate.id for candidate in catalog.manga] == ["111"]


@pytest.mark.asyncio
async def test_sync_keeps_correctness_fetches_outside_maintenance_limit(monkeypatch):
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {
        str(title_id): _anime_rec(status="planned")
        for title_id in range(1, 61)
    }
    stats["anime"]["titles"]["900"] = _anime_rec(
        status="planned",
        kind="",
    )
    stats["manga"]["titles"] = {
        str(title_id): _manga_record(
            f"Манга {title_id}",
            "manga",
            status="planned",
            chapters_read=0,
        )
        for title_id in range(1001, 1052)
    }

    anime_rows = [
        {
            "target_id": title_id,
            "target_title": f"Anime {title_id}",
            "target_title_ru": f"Аниме {title_id}",
            "score": 0,
            "status": "planned",
            "rewatches": 0,
            "episodes": 0,
        }
        for title_id in range(1, 61)
    ]
    anime_rows.extend([
        {
            "target_id": 900,
            "target_title": "Broken",
            "target_title_ru": "Битая мета",
            "score": 0,
            "status": "planned",
            "rewatches": 0,
            "episodes": 0,
        },
        {
            "target_id": 901,
            "target_title": "New",
            "target_title_ru": "Новая запись",
            "score": 0,
            "status": "planned",
            "rewatches": 0,
            "episodes": 0,
        },
    ])
    manga_rows = [
        _export_manga_row(str(title_id), status="planned", chapters=0)
        for title_id in range(1001, 1052)
    ]

    async def fake_export(session, media):
        return anime_rows if media == "anime" else manga_rows

    calls = []

    async def fake_meta(media, ids, session=None):
        calls.append((media, list(ids)))
        kind = "tv" if media == "anime" else "manga"
        prefix = "animes" if media == "anime" else "mangas"
        return {
            title_id: {
                "kind": kind,
                "url": f"/{prefix}/{title_id}",
                "release_status": "released",
            }
            for title_id in ids
        }

    async def fake_collect(session, value, fav=None):
        return value

    now = datetime(2026, 9, 2, 12, 0, 0)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(stats))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    monkeypatch.setattr("stats._utcnow", lambda: now)

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    assert calls == [
        ("anime", ["901", "900"]),
        ("anime", [str(title_id) for title_id in range(1, 51)]),
        ("manga", [str(title_id) for title_id in range(1001, 1051)]),
    ]
    anime_titles = result["anime"]["titles"]
    manga_titles = result["manga"]["titles"]
    assert anime_titles["900"]["meta_updated_at"] == now.isoformat()
    assert anime_titles["901"]["meta_updated_at"] == now.isoformat()
    assert sum("meta_updated_at" in anime_titles[str(i)] for i in range(1, 61)) == 50
    assert sum("meta_updated_at" in manga_titles[str(i)] for i in range(1001, 1052)) == 50


@pytest.mark.asyncio
async def test_sync_refreshes_full_metadata_aggregates_and_preserves_user_state(
    monkeypatch,
):
    now = datetime(2026, 9, 2, 12, 0, 0)
    old_stamp = (now - timedelta(days=31)).isoformat()
    stats = storage._empty_stats_all()
    anime = _anime_rec(
        score=4,
        rewatches=1,
        episodes_watched=2,
        meta_updated_at=old_stamp,
    )
    anime.update({
        "title": "Старое аниме",
        "title_en": "Old anime",
        "url": "/animes/1",
        "poster_url": "https://cdn.example/old-anime.jpg",
        "release_status": "ongoing",
    })
    manga = _manga_record("Старая манга", "manga")
    manga.update({
        "score": 3,
        "rewatches": 1,
        "volumes_read": 1,
        "meta_updated_at": old_stamp,
        "poster_url": "https://cdn.example/old-manga.jpg",
        "release_status": "ongoing",
    })
    stats["anime"]["titles"] = {"1": anime}
    stats["manga"]["titles"] = {"2": manga}

    exports = {
        "anime": [{
            "target_id": 1,
            "target_title": "Current anime",
            "target_title_ru": "Актуальное аниме",
            "score": 9,
            "status": "completed",
            "rewatches": 4,
            "episodes": 11,
        }],
        "manga": [{
            "target_id": 2,
            "target_title": "Current manga",
            "target_title_ru": "Актуальная манга",
            "score": 8,
            "status": "completed",
            "rewatches": 3,
            "chapters": 22,
            "volumes": 5,
        }],
    }
    metadata = {
        "anime": {
            "1": {
                "url": "/animes/1-current",
                "poster_url": "https://cdn.example/new-anime.jpg",
                "kind": "movie",
                "release_status": "released",
                "year": 2025,
                "shiki_score": 8.8,
                "genres": ["Драма"],
                "themes": ["Взросление"],
                "demographic": ["Сэйнэн"],
                "episodes_total": 1,
                "duration": 120,
                "rating": "R-17",
                "origin": "Оригинал",
                "studios": ["New Studio"],
            },
        },
        "manga": {
            "2": {
                "url": "/mangas/2-current",
                "poster_url": "https://cdn.example/new-manga.jpg",
                "kind": "manhwa",
                "release_status": "released",
                "year": 2024,
                "shiki_score": 8.2,
                "genres": ["Триллер"],
                "themes": ["Выживание"],
                "demographic": ["Сэйнэн"],
                "chapters_total": 50,
                "volumes_total": 8,
                "publishers": ["New Publisher"],
            },
        },
    }

    async def fake_export(session, media):
        return exports[media]

    async def fake_meta(media, ids, session=None):
        assert ids == (["1"] if media == "anime" else ["2"])
        return metadata[media]

    async def fake_collect(session, value, fav=None):
        return value

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(stats))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    monkeypatch.setattr("stats._utcnow", lambda: now)

    result, ok = await smod.sync_stats_all(session=object())

    assert ok is True
    refreshed_anime = result["anime"]["titles"]["1"]
    assert (
        refreshed_anime["score"],
        refreshed_anime["status"],
        refreshed_anime["episodes_watched"],
        refreshed_anime["rewatches"],
    ) == (9, "completed", 11, 4)
    assert refreshed_anime["poster_url"] == "https://cdn.example/new-anime.jpg"
    assert refreshed_anime["release_status"] == "released"
    assert refreshed_anime["meta_updated_at"] == now.isoformat()
    anime_aggregates = result["anime"]["aggregates"]
    assert anime_aggregates["by_year"] == {"2025": 1}
    assert anime_aggregates["genres"] == {"Драма": 1}
    assert anime_aggregates["themes"] == {"Взросление": 1}
    assert anime_aggregates["demographic"] == {"Сэйнэн": 1}
    assert anime_aggregates["studios"] == {"New Studio": 1}

    refreshed_manga = result["manga"]["titles"]["2"]
    assert (
        refreshed_manga["score"],
        refreshed_manga["status"],
        refreshed_manga["chapters_read"],
        refreshed_manga["volumes_read"],
        refreshed_manga["rewatches"],
    ) == (8, "completed", 22, 5, 3)
    assert refreshed_manga["poster_url"] == "https://cdn.example/new-manga.jpg"
    assert refreshed_manga["release_status"] == "released"
    assert refreshed_manga["meta_updated_at"] == now.isoformat()
    manga_aggregates = result["manga"]["aggregates"]
    assert manga_aggregates["by_year"] == {"2024": 1}
    assert manga_aggregates["genres"] == {"Триллер": 1}
    assert manga_aggregates["publishers"] == {"New Publisher": 1}


@pytest.mark.asyncio
async def test_partial_and_failed_maintenance_responses_preserve_retry_state(
    monkeypatch,
):
    now = datetime(2026, 9, 2, 12, 0, 0)
    old_stamp = (now - timedelta(days=8)).isoformat()
    state = storage._empty_stats_all()
    state["anime"]["titles"] = {
        title_id: {
            **_anime_rec(
                status="planned",
                score=0,
                rewatches=0,
                episodes_watched=0,
            ),
            "title": f"Аниме {title_id}",
            "title_en": f"Anime {title_id}",
            "url": f"/animes/{title_id}",
            "poster_url": f"https://cdn.example/old-{title_id}.jpg",
            "release_status": "anons",
            "meta_updated_at": old_stamp,
        }
        for title_id in ("1", "2")
    }
    rows = [{
        "target_id": int(title_id),
        "target_title": f"Anime {title_id}",
        "target_title_ru": f"Аниме {title_id}",
        "score": 0,
        "status": "planned",
        "rewatches": 0,
        "episodes": 0,
    } for title_id in ("1", "2")]

    async def fake_export(session, media):
        return rows if media == "anime" else []

    calls = []

    async def fake_meta(media, ids, session=None):
        calls.append(list(ids))
        if len(calls) == 1:
            return {
                "1": {
                    "kind": "tv",
                    "url": "/animes/1",
                    "poster_url": "https://cdn.example/new-1.jpg",
                },
            }
        if len(calls) == 2:
            return {}
        return {
            "2": {
                "kind": "tv",
                "url": "/animes/2",
                "poster_url": "https://cdn.example/new-2.jpg",
                "release_status": "released",
            },
        }

    async def fake_collect(session, value, fav=None):
        return value

    saves = []

    def save(value):
        nonlocal state
        state = copy.deepcopy(value)
        saves.append(copy.deepcopy(value))

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: copy.deepcopy(state))
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", save)
    monkeypatch.setattr("stats._utcnow", lambda: now)

    first, _ = await smod.sync_stats_all(session=object())
    assert first["anime"]["titles"]["1"]["meta_updated_at"] == now.isoformat()
    assert first["anime"]["titles"]["1"]["release_status"] == "anons"
    assert first["anime"]["titles"]["2"]["meta_updated_at"] == old_stamp
    assert first["anime"]["titles"]["2"]["poster_url"].endswith("old-2.jpg")

    second, _ = await smod.sync_stats_all(session=object())
    assert second["anime"]["titles"]["2"]["meta_updated_at"] == old_stamp
    assert second["anime"]["titles"]["2"]["poster_url"].endswith("old-2.jpg")

    third, _ = await smod.sync_stats_all(session=object())
    assert third["anime"]["titles"]["2"]["meta_updated_at"] == now.isoformat()
    assert third["anime"]["titles"]["2"]["poster_url"].endswith("new-2.jpg")
    assert calls == [["1", "2"], ["2"], ["2"]]
    assert len(saves) == 2


@pytest.mark.asyncio
async def test_sync_repairs_empty_kind_and_filters_oneshot(monkeypatch):
    # stats_all: один нормальный completed-тайтл + один с битой метой (пустой kind)
    stats = storage._empty_stats_all()
    stats["manga"]["titles"] = {
        "111":    _manga_record("Нормальная манга", "manga"),
        "120393": _manga_record("Elfen Lied Tokubetsu-hen", ""),   # битая мета
    }

    monkeypatch.setattr("stats.load_stats_all",
                        lambda *a, **k: copy.deepcopy(stats))

    async def fake_export(session, media):
        if media == "manga":
            return [_export_manga_row("111"), _export_manga_row("120393")]
        return []   # аниме пусто
    monkeypatch.setattr("stats.fetch_list_export", fake_export)

    # GraphQL теперь возвращает настоящий вид ваншота
    async def fake_meta(media, ids, session=None):
        if media == "manga" and "120393" in ids:
            return {"120393": {"kind": "one_shot", "url": "/mangas/120393",
                               "year": 2005}}
        return {}
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)

    # избранное не трогаем (без сети)
    async def fake_collect(session, st, fav=None):
        return st
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    saved = {}
    monkeypatch.setattr("stats.save_stats_all", lambda data: saved.update(data))

    result, ok = await smod.sync_stats_all()

    assert ok is True
    titles = result["manga"]["titles"]
    # Ваншот починен (kind заполнен) и вычищен самоочисткой
    assert "120393" not in titles
    assert "111" in titles
    # «Прочитано» = 1, а не 2 (ваншот больше не считается)
    assert result["manga"]["aggregates"]["total_completed"] == 1


@pytest.mark.asyncio
async def test_sync_announced_empty_kind_stores_status_and_remains_retryable(
    monkeypatch,
):
    stats = storage._empty_stats_all()
    # planned-тайтл с пустым kind (анонс — вид ещё неизвестен)
    stats["manga"]["titles"] = {
        "999": _manga_record("Анонс", "", status="planned", chapters_read=0),
    }
    monkeypatch.setattr("stats.load_stats_all",
                        lambda *a, **k: copy.deepcopy(stats))

    async def fake_export(session, media):
        if media == "manga":
            return [_export_manga_row("999", status="planned", chapters=0)]
        return []
    monkeypatch.setattr("stats.fetch_list_export", fake_export)

    meta_calls = []

    async def fake_meta(media, ids, session=None):
        meta_calls.append((media, list(ids)))
        # Анонс: GraphQL вернул статус, но kind по-прежнему пустой.
        if media == "manga" and "999" in ids:
            return {
                "999": {
                    "kind": "",
                    "release_status": "anons",
                    "url": "",
                    "year": None,
                },
            }
        return {}
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)

    async def fake_collect(session, st, fav=None):
        return st
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda *a, **k: None)

    result, ok = await smod.sync_stats_all()

    # retry БЫЛ предпринят для безвидового анонса (это и есть фикс Codacy)
    assert ("manga", ["999"]) in meta_calls
    # Запись цела, kind остался пустым (не выдумали вид), а точный статус
    # сохранён для чистой фильтрации /pick.
    assert "999" in result["manga"]["titles"]
    assert result["manga"]["titles"]["999"]["kind"] == ""
    assert result["manga"]["titles"]["999"]["release_status"] == "anons"
    catalog = smod.build_pick_catalog(result)
    assert catalog is not None
    assert catalog.manga == ()
    assert catalog.ranobe == ()
    assert catalog.unresolved_count == 0


@pytest.mark.asyncio
async def test_sync_kind_repair_preserves_known_release_status(monkeypatch):
    stats = storage._empty_stats_all()
    announced = _manga_record(
        "Анонс",
        "",
        status="planned",
        chapters_read=0,
    )
    announced["release_status"] = "anons"
    stats["manga"]["titles"] = {"999": announced}
    monkeypatch.setattr(
        "stats.load_stats_all",
        lambda *args, **kwargs: copy.deepcopy(stats),
    )

    async def fake_export(session, media):
        if media == "manga":
            return [_export_manga_row("999", status="planned", chapters=0)]
        return []

    async def fake_meta(media, ids, session=None):
        if media == "manga" and "999" in ids:
            return {
                "999": {
                    "kind": "manga",
                    "url": "/mangas/999",
                    "year": 2027,
                },
            }
        return {}

    collect_calls = []
    fav_marker = object()

    async def fake_collect(session, current, fav):
        collect_calls.append((session, current, fav))
        return current

    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda *args, **kwargs: None)

    result, ok = await smod.sync_stats_all(fav=fav_marker)

    assert ok is True
    repaired = result["manga"]["titles"]["999"]
    assert repaired["kind"] == "manga"
    assert repaired["release_status"] == "anons"
    assert len(collect_calls) == 1
    assert collect_calls[0][2] is fav_marker
    catalog = smod.build_pick_catalog(result)
    assert catalog is not None
    assert catalog.manga == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken_value",
    [None, "secret scalar", ["secret list"]],
)
async def test_sync_recovers_non_dict_title_values_without_crashing(
    monkeypatch,
    caplog,
    broken_value,
):
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {"101": broken_value}
    row = {
        "target_id": 101,
        "target_title": "Current title",
        "target_title_ru": "Актуальное название",
        "score": 9,
        "status": "watching",
        "rewatches": 2,
        "episodes": 7,
    }
    session = object()
    fetch_meta = AsyncMock(return_value={})

    async def fake_export(current_session, media):
        assert current_session is session
        return [row] if media == "anime" else []

    async def fake_collect(current_session, value, fav=None):
        return value

    monkeypatch.setattr(
        "stats.load_stats_all",
        lambda **kwargs: copy.deepcopy(stats),
    )
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fetch_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)

    caplog.set_level(logging.INFO)
    result, ok = await smod.sync_stats_all(session=session)

    assert ok is True
    fetch_meta.assert_awaited_once_with("anime", ["101"], session=session)
    assert result["anime"]["titles"]["101"] == {
        "title": "Актуальное название",
        "title_en": "Current title",
        "score": 9,
        "status": "watching",
        "rewatches": 2,
        "url": "",
        "poster_url": "",
        "kind": "",
        "release_status": "",
        "year": None,
        "shiki_score": None,
        "genres": [],
        "themes": [],
        "demographic": [],
        "episodes_watched": 7,
        "episodes_total": None,
        "duration": None,
        "rating": None,
        "origin": None,
        "studios": [],
    }
    assert "повреждённых title-записей: 1" in caplog.text
    assert "secret scalar" not in caplog.text
    assert "secret list" not in caplog.text


@pytest.mark.asyncio
async def test_sync_fully_recovers_malformed_record_outside_maintenance_limit(
    monkeypatch,
):
    now = datetime(2026, 9, 3, 10, 0, 0)
    current_stamp = now.isoformat()
    stats = storage._empty_stats_all()
    maintenance_ids = [str(title_id) for title_id in range(100, 151)]
    stats["anime"]["titles"] = {
        "10": ["broken"],
        "11": {
            **_anime_rec(
                status="planned",
                score=1,
                rewatches=0,
                episodes_watched=0,
                meta_updated_at=current_stamp,
            ),
            "title": "Сосед",
        },
        "999": "obsolete broken record",
        **{
            title_id: _anime_rec(
                status="planned",
                score=0,
                rewatches=0,
                episodes_watched=0,
            )
            for title_id in maintenance_ids
        },
    }
    stats["manga"]["titles"] = {
        "20": {
            **_manga_record("Соседняя манга", "manga", status="watching"),
            "meta_updated_at": current_stamp,
            "reading_evidence": {"chapters": None, "year": None, "taxonomy": []},
        },
    }
    anime_rows = [
        {
            "target_id": 10,
            "target_title": "Recovered",
            "target_title_ru": "Восстановлено",
            "score": 9,
            "status": "completed",
            "rewatches": 3,
            "episodes": 12,
        },
        {
            "target_id": 11,
            "target_title": "Neighbour",
            "target_title_ru": "Сосед",
            "score": 7,
            "status": "watching",
            "rewatches": 1,
            "episodes": 6,
        },
        *[
            {
                "target_id": int(title_id),
                "target_title": f"Anime {title_id}",
                "target_title_ru": f"Аниме {title_id}",
                "score": 0,
                "status": "planned",
                "rewatches": 0,
                "episodes": 0,
            }
            for title_id in maintenance_ids
        ],
    ]
    manga_rows = [{
        "target_id": 20,
        "target_title": "Manga neighbour",
        "target_title_ru": "Соседняя манга",
        "score": 8,
        "status": "completed",
        "rewatches": 2,
        "chapters": 40,
        "volumes": 5,
    }]
    full_metadata = {
        "url": "/animes/10",
        "poster_url": "https://cdn.example/10.jpg",
        "kind": "tv",
        "release_status": "released",
        "year": 2024,
        "shiki_score": 8.5,
        "genres": ["Драма"],
        "themes": ["Музыка"],
        "demographic": ["Сэйнэн"],
        "episodes_total": 12,
        "duration": 24,
        "rating": "R-17",
        "origin": "Оригинал",
        "studios": ["Recovery Studio"],
    }
    session = object()

    async def fake_export(current_session, media):
        assert current_session is session
        return anime_rows if media == "anime" else manga_rows

    fetch_meta = AsyncMock(side_effect=[
        {"10": full_metadata},
        {
            title_id: {
                "kind": "tv",
                "url": f"/animes/{title_id}",
            }
            for title_id in maintenance_ids[:50]
        },
    ])

    async def fake_collect(current_session, value, fav=None):
        return value

    monkeypatch.setattr(
        "stats.load_stats_all",
        lambda **kwargs: copy.deepcopy(stats),
    )
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fetch_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    monkeypatch.setattr("stats._utcnow", lambda: now)

    result, ok = await smod.sync_stats_all(session=session)

    assert ok is True
    assert fetch_meta.await_args_list == [
        call("anime", ["10"], session=session),
        call("anime", maintenance_ids[:50], session=session),
    ]
    recovered = result["anime"]["titles"]["10"]
    assert recovered == {
        "title": "Восстановлено",
        "title_en": "Recovered",
        "score": 9,
        "status": "completed",
        "rewatches": 3,
        "url": "/animes/10",
        "poster_url": "https://cdn.example/10.jpg",
        "kind": "tv",
        "release_status": "released",
        "year": 2024,
        "shiki_score": 8.5,
        "genres": ["Драма"],
        "themes": ["Музыка"],
        "demographic": ["Сэйнэн"],
        "episodes_watched": 12,
        "episodes_total": 12,
        "duration": 24,
        "rating": "R-17",
        "origin": "Оригинал",
        "studios": ["Recovery Studio"],
        "meta_updated_at": current_stamp,
    }
    assert "999" not in result["anime"]["titles"]
    assert result["anime"]["titles"]["11"]["score"] == 7
    assert result["anime"]["titles"]["11"]["episodes_watched"] == 6
    assert result["anime"]["titles"]["11"]["rewatches"] == 1
    manga = result["manga"]["titles"]["20"]
    assert (
        manga["score"],
        manga["status"],
        manga["chapters_read"],
        manga["volumes_read"],
        manga["rewatches"],
    ) == (8, "completed", 40, 5, 2)
    aggregates = result["anime"]["aggregates"]
    assert aggregates["total_completed"] == 1
    assert aggregates["genres"] == {"Драма": 1}
    assert aggregates["studios"] == {"Recovery Studio": 1}
    assert "meta_updated_at" not in result["anime"]["titles"]["150"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_result", [RuntimeError("offline"), {}])
async def test_sync_retries_malformed_record_after_failed_or_partial_metadata(
    monkeypatch,
    first_result,
):
    state = storage._empty_stats_all()
    state["manga"]["titles"] = {"30": None}
    row = {
        "target_id": 30,
        "target_title": "Current manga",
        "target_title_ru": "Актуальная манга",
        "score": 6,
        "status": "watching",
        "rewatches": 4,
        "chapters": 18,
        "volumes": 3,
    }
    session = object()
    full_metadata = {
        "kind": "manga",
        "url": "/mangas/30",
        "year": 2020,
        "genres": ["Приключения"],
    }
    fetch_meta = AsyncMock(side_effect=[first_result, {"30": full_metadata}])

    async def fake_export(current_session, media):
        return [row] if media == "manga" else []

    async def fake_collect(current_session, value, fav=None):
        return value

    def save(value):
        nonlocal state
        state = copy.deepcopy(value)

    monkeypatch.setattr(
        "stats.load_stats_all",
        lambda **kwargs: copy.deepcopy(state),
    )
    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fetch_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr("stats.save_stats_all", save)

    first, first_ok = await smod.sync_stats_all(session=session)
    second, second_ok = await smod.sync_stats_all(session=session)

    safe = first["manga"]["titles"]["30"]
    assert first_ok is True
    assert safe["kind"] == ""
    assert "meta_updated_at" not in safe
    assert (
        safe["score"],
        safe["status"],
        safe["chapters_read"],
        safe["volumes_read"],
        safe["rewatches"],
    ) == (6, "watching", 18, 3, 4)
    assert second_ok is True
    repaired = second["manga"]["titles"]["30"]
    assert repaired["kind"] == "manga"
    assert repaired["genres"] == ["Приключения"]
    assert "meta_updated_at" in repaired
    assert fetch_meta.await_args_list == [
        call("manga", ["30"], session=session),
        call("manga", ["30"], session=session),
    ]


@pytest.mark.asyncio
async def test_sync_malformed_record_privacy_failure_preserves_file_and_cache(
    monkeypatch,
    tmp_path,
):
    initial = storage._empty_stats_all()
    initial["anime"]["titles"] = {"40": ["broken", "private"]}
    stats_file = tmp_path / "stats_all.json"
    stats_file.write_text(
        json.dumps(initial, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(storage, "STATS_ALL_FILE", stats_file)
    monkeypatch.setattr(storage, "_stats_all_cache", None)
    monkeypatch.setattr(storage, "_stats_all_cache_ts", 0.0)
    row = {
        "target_id": 40,
        "target_title": "Private",
        "target_title_ru": "Приватный",
        "score": 8,
        "status": "completed",
        "rewatches": 0,
        "episodes": 12,
    }

    async def fake_export(session, media):
        return [row] if media == "anime" else []

    async def private_meta(media, ids, session=None):
        raise shiki_api.ProfilePrivacyError("fetch_meta_batch(anime)")

    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", private_meta)
    monkeypatch.setattr(
        "stats.save_stats_all",
        lambda value: pytest.fail("privacy failure опубликовал recovery"),
    )

    with pytest.raises(shiki_api.ProfilePrivacyError):
        await smod.sync_stats_all(session=object())

    assert json.loads(stats_file.read_text(encoding="utf-8")) == initial
    assert storage.load_stats_all() == initial


# ════════════════════════════════════════════════════════════════
#  record_current_event + sync_stats_all (перенесено из test_polling)
# ════════════════════════════════════════════════════════════════

def _completed_event(tid, score, media="anime"):
    return {"id": str(tid), "media": media, "event": "completed",
            "score": score, "recorded_at": "2026-04-01T00:00:00+00:00"}


# ── коррекция оценки в том же квартале ──

def test_score_change_updates_existing_completed_event():
    """score_changed по тайтлу с completed-событием квартала ⇒ обновляет его score.
    Кейс «Атака титанов: случайно 3 → исправил»."""
    cur = storage._empty_stats_current(utils.current_quarter())
    cur["events"].append(_completed_event(123, 3))

    out = smod.record_current_event(cur, {"target": {"id": 123}}, "score_changed", "anime", 9)

    completed = [e for e in out["events"] if e["id"] == "123" and e["event"] == "completed"]
    assert len(completed) == 1
    assert completed[0]["score"] == 9
    assert all(e["event"] != "score_changed" for e in out["events"])


def test_score_set_updates_existing_completed_event_without_duplicate():
    """Первая оценка после завершения обновляет запись, но не создаёт completed."""
    cur = storage._empty_stats_current(utils.current_quarter())
    cur["events"].append(_completed_event(123, None))

    out = smod.record_current_event(cur, {"target": {"id": 123}}, "score_set", "anime", 8)

    assert out["events"] == [_completed_event(123, 8)]


def test_score_change_without_completed_is_noop():
    """score_changed по тайтлу вне событий квартала ⇒ ничего не добавляем/не меняем."""
    cur = storage._empty_stats_current(utils.current_quarter())
    out = smod.record_current_event(cur, {"target": {"id": 999}}, "score_changed", "anime", 9)
    assert out["events"] == []


def test_score_removed_clears_existing_completed_without_duplicate():
    """Отмена оценки очищает score завершения текущего квартала без нового события."""
    cur = storage._empty_stats_current(utils.current_quarter())
    cur["events"].append(_completed_event(123, 5))

    out = smod.record_current_event(
        cur, {"target": {"id": 123}}, "score_removed", "anime", None,
    )

    assert out["events"] == [_completed_event(123, None)]


def test_score_removed_without_completed_is_noop():
    """Отмена оценки вне завершений текущего квартала не создаёт событие."""
    cur = storage._empty_stats_current(utils.current_quarter())

    out = smod.record_current_event(
        cur, {"target": {"id": 999}}, "score_removed", "anime", None,
    )

    assert out["events"] == []


def test_record_current_event_distinguishes_same_id_across_media():
    """Одинаковые числовые ID аниме и манги не считаются одним событием."""
    cur = storage._empty_stats_current(utils.current_quarter())
    entry = {"target": {"id": 123}}

    smod.record_current_event(cur, entry, "completed", "anime", 7)
    smod.record_current_event(cur, entry, "completed", "manga", 8)

    assert [
        (event["id"], event["media"], event["event"], event["score"])
        for event in cur["events"]
    ] == [
        ("123", "anime", "completed", 7),
        ("123", "manga", "completed", 8),
    ]


@pytest.mark.parametrize(
    ("event_type", "score", "expected_manga_score"),
    [
        ("score_set", 8, 8),
        ("score_changed", 9, 9),
        ("score_removed", None, None),
    ],
)
def test_score_event_updates_only_matching_media(
    event_type,
    score,
    expected_manga_score,
):
    """Оценка меняется у совпавшей пары media + id, а не у первого такого ID."""
    cur = storage._empty_stats_current(utils.current_quarter())
    cur["events"] = [
        _completed_event(123, 3, "anime"),
        _completed_event(123, 6, "manga"),
    ]

    smod.record_current_event(
        cur,
        {"target": {"id": 123}},
        event_type,
        "manga",
        score,
    )

    assert cur["events"] == [
        _completed_event(123, 3, "anime"),
        _completed_event(123, expected_manga_score, "manga"),
    ]


@pytest.mark.asyncio
async def test_sync_stats_all_total_failure_preserves_and_flags_false(monkeypatch):
    """Оба экспорта упали (429) ⇒ возвращаем ПРЕЖНИЙ stats_all нетронутым и ok=False,
    save не вызывается. Гарантия «429 не ломает stats_all»."""
    import stats as stats_mod
    preserved = {
        "_sentinel": "keep-me",
        "anime": {"titles": {"1": {"comment": "anime preserved"}}},
        "manga": {"titles": {"2": {"comment": "manga preserved"}}},
    }
    expected = copy.deepcopy(preserved)
    saved = []

    async def fake_export(session, media):
        return None

    monkeypatch.setattr(stats_mod, "fetch_list_export", fake_export)
    monkeypatch.setattr("stats.load_stats_all", lambda use_cache=True: preserved)
    monkeypatch.setattr("stats.save_stats_all", lambda d: saved.append(d))

    result_stats, ok = await smod.sync_stats_all()

    assert ok is False
    assert result_stats is preserved
    assert preserved == expected
    assert saved == []


@pytest.mark.asyncio
async def test_sync_stats_all_private_export_dominates_partial_success(monkeypatch):
    """Один доступный экспорт не маскирует privacy failure второго."""
    import stats as stats_mod

    preserved = {"_sentinel": "keep-me"}
    saved = []

    async def fake_export(session, media):
        if media == "anime":
            return []
        raise shiki_api.ProfilePrivacyError("fetch_list_export(manga)")

    monkeypatch.setattr(stats_mod, "fetch_list_export", fake_export)
    monkeypatch.setattr("stats.load_stats_all", lambda use_cache=True: preserved)
    monkeypatch.setattr("stats.save_stats_all", lambda data: saved.append(data))

    with pytest.raises(shiki_api.ProfilePrivacyError):
        await smod.sync_stats_all()

    assert preserved == {"_sentinel": "keep-me"}
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("privacy_stage", ["metadata", "favourites"])
async def test_sync_stats_all_late_privacy_failure_preserves_process_cache(
    monkeypatch,
    tmp_path,
    privacy_stage,
):
    """Поздний privacy failure не публикует частичный sync через process cache."""
    initial = storage._empty_stats_all()
    stats_file = tmp_path / "stats_all.json"
    stats_file.write_text(
        json.dumps(initial, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(storage, "STATS_ALL_FILE", stats_file)
    monkeypatch.setattr(storage, "_stats_all_cache", None)
    monkeypatch.setattr(storage, "_stats_all_cache_ts", 0.0)

    exports = {
        "anime": [
            {
                "target_id": 1,
                "target_type": "Anime",
                "target_title": "Ergo Proxy",
                "target_title_ru": "Эрго Прокси",
                "score": 8,
                "status": "completed",
                "rewatches": 0,
                "episodes": 23,
                "text": "не публиковать anime comment",
            },
        ],
        "manga": [
            {
                "target_id": 2,
                "target_type": "Manga",
                "target_title": "Berserk",
                "target_title_ru": "Берсерк",
                "score": 9,
                "status": "completed",
                "rewatches": 0,
                "chapters": 10,
                "volumes": 2,
                "text": "не публиковать manga comment",
            },
        ],
    }

    async def fake_export(session, media):
        return exports[media]

    async def fake_meta(media, ids, session=None):
        if privacy_stage == "metadata" and media == "manga":
            raise shiki_api.ProfilePrivacyError("fetch_meta_batch(manga)")
        kind = "tv" if media == "anime" else "manga"
        return {tid: {"kind": kind} for tid in ids}

    async def fake_collect(session, stats, fav=None):
        if privacy_stage == "favourites":
            raise shiki_api.ProfilePrivacyError("fetch_favourites")
        return stats

    monkeypatch.setattr("stats.fetch_list_export", fake_export)
    monkeypatch.setattr("stats.fetch_meta_batch", fake_meta)
    monkeypatch.setattr("stats._collect_favourites", fake_collect)
    monkeypatch.setattr(
        "stats.save_stats_all",
        lambda data: pytest.fail("privacy failure сохранил частичный stats_all"),
    )

    with pytest.raises(shiki_api.ProfilePrivacyError):
        await smod.sync_stats_all(session=object())

    assert storage.load_stats_all() == initial


# Разделение статистики использует матрицу классификатора /pick выше.
def test_partition_manga_records_exactly_once_preserves_raw_values():
    kinds = ["manga", "manhwa", "manhua", "light_novel", "novel", "ranobe",
             None, 42, [], {}, "one_shot", "future_kind"]
    titles = {str(i): _manga_record(str(i), kind) for i, kind in enumerate(kinds)}
    titles["missing"] = {"status": "planned"}
    titles["broken"] = None
    before = copy.deepcopy(titles)

    split = smod.partition_manga_titles(titles)

    assert list(split["manga"]) == ["0", "1", "2"]
    assert list(split["ranobe"]) == ["3", "4", "5"]
    assert list(split["unknown"]) == ["6", "7", "8", "9", "10", "11", "missing", "broken"]
    ids = [key for records in split.values() for key in records]
    assert len(ids) == len(set(ids)) == 14
    assert all(record is titles[key] for records in split.values() for key, record in records.items() if key != "broken")
    assert split["unknown"]["broken"] == {}
    assert titles == before


def _split_stats_fixture():
    stats = _populated_stats()
    for index, kind in enumerate(("manhwa", "novel", "future_kind"), 1):
        for offset, status in enumerate(("completed", "dropped", "planned", "watching", "on_hold", "rewatching")):
            record = _manga_record(f"Title {index}-{offset}", kind, status)
            record.update(score=index + 5, shiki_score=index + 4.5,
                          chapters_read=index * 10, volumes_read=index,
                          genres=["Shared", f"Genre {index}"], themes=[f"Theme {index}"],
                          demographic=[f"Audience {index}"], publishers=[f"Publisher {index}"])
            stats["manga"]["titles"][str(index * 10 + offset)] = record
    stats["manga"]["aggregates"] = {"total_completed": 900, "genres": {"Stale": 900},
                                    "by_quarter": {"2025-Q4": {"completed": 77}}}
    return stats


def test_split_all_time_aggregates_are_independent_and_read_only(monkeypatch):
    stats = _split_stats_fixture()
    before = copy.deepcopy(stats)
    captured = []
    real_builder = smod._manga_all_unit

    def capture(category, aggregate):
        captured.append((category, aggregate))
        return real_builder(category, aggregate)

    monkeypatch.setattr("stats._manga_all_unit", capture)
    for target in ("stats.save_stats_all", "stats._atomic_write", "stats.fetch_meta_batch",
                   "stats.fetch_list_export", "favourites.fetch_favourites"):
        monkeypatch.setattr(target, lambda *a, **k: pytest.fail("Побочный I/O отчёта"))
    report = smod.build_stats_all_messages(stats)

    assert [category for category, _ in captured] == ["manga", "ranobe", "unknown"]
    for index, (_, aggregate) in enumerate(captured, 1):
        assert {key: aggregate[key] for key in (
            "total_completed", "total_dropped", "total_planned", "total_watching",
            "total_on_hold", "total_rewatching",
        )} == dict.fromkeys(("total_completed", "total_dropped", "total_planned",
                             "total_watching", "total_on_hold", "total_rewatching"), 1)
        assert aggregate["score_dist"] == {str(index + 5): 1}
        assert aggregate["avg_shiki_completed"] == index + 4.5
        assert aggregate["total_chapters_read"] == index * 10
        assert aggregate["total_volumes_read"] == index
        assert aggregate["genres"] == {"Shared": 1, f"Genre {index}": 1}
        assert aggregate["themes"] == {f"Theme {index}": 1}
        assert aggregate["demographic"] == {f"Audience {index}": 1}
        assert aggregate["publishers"] == {f"Publisher {index}": 1}
        assert aggregate["by_quarter"] == {}
        text = "\n".join(rendered_html(Report((report.units[index],))))
        assert f"Genre {index}" in text and f"Publisher {index}" in text
        assert "100%" in text and "Stale" not in text
    assert stats == before
    assert report.units[0] == smod.build_stats_all_messages(_populated_stats()).units[0]


@pytest.mark.parametrize("status", ["planned", "dropped", "watching", "on_hold", "rewatching"])
def test_all_time_reading_without_completed_is_visible(status):
    stats = storage._empty_stats_all()
    stats["manga"]["titles"] = {"1": _manga_record("Pending", None, status)}
    text = "\n".join(rendered_html(smod.build_stats_all_messages(stats)))
    assert "Не определено" in text
    assert "ещё не собрана" not in text


@pytest.mark.parametrize("event_type", ["completed", "dropped", "planned"])
@pytest.mark.usefixtures("q2_report_clock")
def test_current_split_keeps_missing_and_malformed_ids_visible(event_type, monkeypatch):
    stats = _split_stats_fixture()
    # Метаданные по повреждённому ключу не дают права угадывать категорию.
    stats["manga"]["titles"].update({"bad": {"kind": "manga"}, "99": [], "100": {"kind": None}})
    ids = [10, "20", "30", "missing", "99", "100", None, True, [], {}, 1.5, "0", "bad"]
    cur = {"period": "2026-Q2", "events": [
        {"id": tid, "media": "manga", "event": event_type, "score": 8} for tid in ids
    ]}
    before = copy.deepcopy((cur, stats))
    for target in ("stats.save_stats_all", "stats._atomic_write", "stats.fetch_meta_batch",
                   "stats.fetch_list_export", "favourites.fetch_favourites"):
        monkeypatch.setattr(target, lambda *a, **k: pytest.fail("Побочный I/O отчёта"))

    data = smod._prepare_quarter_report(cur, stats)
    values = [data["manga_split"][category][event_type] for category in ("manga", "ranobe", "unknown")]
    assert (values if event_type == "planned" else list(map(len, values))) == [1, 1, 11]
    for report in (smod.build_current_stats_messages(cur, stats),
                   smod.build_quarterly_report_messages(cur, stats, None)):
        text = "\n".join(rendered_html(Report((report.units[3],))))
        assert "Не определено" in text
        expected = {
            "completed": "✅ <b>11</b> прочитано",
            "dropped": "🗑 <b>11</b> брошено",
            "planned": "📌 Добавлено в планы: <b>11</b>",
        }
        assert expected[event_type] in text
    assert (cur, stats) == before


def test_quarter_completion_deduplication_achievements_and_progress():
    stats = _split_stats_fixture()
    cur = {"period": "2026-Q2", "events": [
        {"id": tid, "media": "manga", "event": "completed", "score": 10}
        for tid in (10, "10", "20", "30")
    ]}
    prepared = smod._prepare_quarter_report(cur, stats)
    assert len(prepared["manga"]["completed"]) == 3
    report = smod.build_quarterly_report_messages(cur, stats, None)
    texts = rendered_html(report)
    assert "Десятку поставил 3 раза" in texts[-1]
    for index in (1, 2, 3):
        volume_word = "том" if index == 1 else "тома"
        assert (
            f"Прочитано: <b>{index * 10}</b> глав  ·  "
            f"<b>{index}</b> {volume_word}"
        ) in texts[index]
        assert "✅ <b>1</b> прочитано" in texts[index]
        assert f"Genre {index}" in texts[index]


def test_all_time_reading_progress_uses_russian_count_forms():
    stats = storage._empty_stats_all()
    record = _manga_record("Novel", "novel", chapters_read=11)
    record["volumes_read"] = 4
    stats["manga"]["titles"] = {"1": record}

    report = smod.build_stats_all_messages(stats)
    ranobe = rendered_html(Report((report.units[1],)))[0]

    assert "📖 <b>11</b> глав  ·  <b>4</b> тома" in ranobe


@pytest.mark.parametrize(("category", "index", "label"), [
    ("anime", 0, "Аниме"),
    ("manga", 1, "Манга"),
    ("ranobe", 2, "Ранобэ"),
])
@pytest.mark.usefixtures("q2_report_clock")
def test_category_reports_reuse_selected_combined_sections(category, index, label):
    stats = _split_stats_fixture()
    stats["anime"]["titles"]["1"] = _anime_rec(year=2010)
    cur = {"period": "2026-Q2", "events": [
        {"id": "1", "media": "anime", "event": "completed"},
        *({"id": tid, "media": "manga", "event": event_type, "score": 8}
          for tid, event_type in (("10", "completed"), ("20", "completed"),
                                  ("22", "planned"), ("30", "completed"))),
    ]}
    before = copy.deepcopy((cur, stats))
    for build, args in (
        (smod.build_stats_all_messages, (stats,)),
        (smod.build_current_stats_messages, (cur, stats)),
    ):
        combined = build(*args)
        selected = build(*args, category=category)
        assert len(combined.units) == 4
        assert len(selected.units) == 1
        sections = combined.units[index].sections
        selected_sections = selected.units[0].sections
        if category == "anime":
            assert selected_sections == sections
        else:
            assert selected_sections[1:] == sections
        text = " ".join(rendered_html(selected))
        assert label in text and "Не определено" not in text
        assert ("Добавлено в планы" in text) == (build is smod.build_current_stats_messages and category == "ranobe")
    assert (cur, stats) == before


@pytest.mark.usefixtures("q2_report_clock")
def test_empty_selected_quarter_category_is_visible():
    cur = {"period": "2026-Q2", "events": []}
    report = smod.build_current_stats_messages(cur, storage._empty_stats_all(), category="ranobe")
    text = " ".join(rendered_html(report))
    assert len(report.units) == 1
    assert "Ранобэ" in text and "Пока ничего не завершено." in text


def test_all_time_headlines_keep_only_cumulative_completion_metrics():
    report = smod.build_stats_all_messages(_split_stats_fixture())

    anime_line = report.units[0].sections[2].items[0]
    manga_line = report.units[1].sections[1].items[0]

    assert anime_line.parts[0] == Text("✅ ")
    assert anime_line.parts[2] == Text(" завершено")
    assert len(anime_line.parts) == 3
    assert manga_line.parts[0] == Text("✅ ")
    assert manga_line.parts[2] == Text(" прочитано")
    assert len(manga_line.parts) == 3


@pytest.mark.usefixtures("q2_report_clock")
def test_empty_reading_categories_are_omitted_from_all_report_variants():
    stats = storage._empty_stats_all()
    stats["anime"]["titles"] = {"1": _anime_rec()}
    stats["anime"]["aggregates"] = smod.recompute_aggregates(
        "anime",
        stats["anime"]["titles"],
    )
    stats["manga"]["titles"] = {
        "2": _manga_record("Manga", "manga"),
        "3": _manga_record("Novel", "novel"),
    }
    cur = {"period": "2026-Q2", "events": [
        {"id": "2", "media": "manga", "event": "completed"},
        {"id": "3", "media": "manga", "event": "completed"},
    ]}

    reports = (
        smod.build_stats_all_messages(stats),
        smod.build_current_stats_messages(cur, stats),
        smod.build_quarterly_report_messages(cur, stats, None),
    )

    for report, expected_units in zip(reports, (3, 3, 4), strict=True):
        text = "\n".join(rendered_html(report))
        assert "Манга" in text
        assert "Ранобэ" in text
        assert "Не определено" not in text
        assert len(report.units) == expected_units


def test_reading_report_units_use_distinct_category_emojis():
    report = smod.build_stats_all_messages(_split_stats_fixture())

    manga = rendered_html(Report((report.units[1],)))[0]
    ranobe = rendered_html(Report((report.units[2],)))[0]
    unknown = rendered_html(Report((report.units[3],)))[0]

    assert "<b>📚 </b><b>Манга</b>" in manga
    assert "<b>📖 </b><b>Ранобэ</b>" in ranobe
    assert "<b>⚠️ </b><b>Не определено</b>" in unknown


def test_empty_detail_sections_are_not_built():
    assert smod._top_section("🎭", "Жанры", {}, 8) is None
    assert smod._score_section({}) is None
    assert smod._kinds_section({}, smod._KIND_RU_MANGA) is None
    assert smod._status_section(
        {},
        completed_label="Прочитано",
        watching_label="Читаю",
    ) is None


def test_statistical_details_are_closed_but_top_titles_are_open():
    assert smod._score_section({"8": 1}).items[0].open is False
    assert smod._kinds_section({"manga": 1}, smod._KIND_RU_MANGA).items[0].open is False
    assert smod._top_section("🎭", "Жанры", {"Драма": 1}, 8).items[0].open is False

    details = smod._build_quarter_sections([{
        "title": "Тайтл",
        "url": "",
        "score": 8,
        "shiki_score": 7,
    }], "anime")[1]
    top_heading = next(
        (
            item
            for detail in details
            for item in detail.items
            if isinstance(item, Heading) and item.parts[1] == Bold("Топ по оценке")
        ),
        None,
    )
    assert top_heading is not None, "Секция топа по оценке не построена"
    assert top_heading.open is True


def test_quarter_context_precedes_top_and_score_details():
    lead_lines, details = smod._build_quarter_sections([{
        "title": "Тайтл",
        "url": "",
        "score": 8,
        "shiki_score": 7,
        "year": 2020,
        "episodes_watched": 12,
        "duration": 24,
    }], "anime")

    assert lead_lines[0].parts[0] == Text("📺 ")
    assert lead_lines[1].parts[:2] == (Text("⭐ Средняя: "), Bold("8.0"))
    assert lead_lines[2].parts[0] == Text("📅 Год выпуска: ")
    assert details[0].items[0].parts[1] == Bold("Топ по оценке")
    assert details[1].items[0].parts[1] == Bold("Оценки")


@pytest.mark.parametrize(("user_score", "shiki_score", "operator", "difference"), [
    (6.57, 6.5, ">", "+0.1"),
    (6.0, 6.8, "<", "-0.8"),
    (7.0, 7.0, "=", "0.0"),
])
def test_average_line_distinguishes_user_and_shikimori_scores(
    user_score,
    shiki_score,
    operator,
    difference,
):
    assert smod._average_line(user_score, shiki_score).parts == (
        Text("⭐ Средняя: "),
        Bold(str(user_score)),
        Text(f"  {operator}  "),
        Bold(str(shiki_score)),
        Text(" Shikimori"),
        Italic(f" ({difference})"),
    )


def test_average_line_without_shikimori_score_keeps_user_average():
    assert smod._average_line(8.0, None).parts == (
        Text("⭐ Средняя: "),
        Bold("8.0"),
    )


def test_stored_raw_mixed_media_origin_is_localized_and_merged():
    stats = _populated_stats()
    stats["anime"]["aggregates"]["origins"] = {
        "mixed_media": 2,
        "Более одного": 1,
    }

    text = rendered_html(smod.build_stats_all_messages(stats))[0]

    assert "Более одного · 3" in text
    assert "mixed_media" not in text


@pytest.mark.parametrize(("episodes", "hours", "expected"), [
    (1, 1, ("эпизод", "1", "час")),
    (11, 23.5, ("эпизодов", "23,5", "часа")),
])
def test_episode_duration_line_uses_full_russian_forms(episodes, hours, expected):
    episode_word, hours_text, hour_word = expected

    assert smod._episode_duration_line(episodes, hours).parts == (
        Text("📺 "),
        Bold(str(episodes)),
        Text(f" {episode_word}  ·  ⏱ ≈"),
        Bold(hours_text),
        Text(f" {hour_word}"),
    )


@pytest.mark.parametrize("payload, expected", [
    ({"manga_completed": 3, "manga_titles": [{"kind": "manga"}, {"kind": "novel"}, {"kind": "future"}]}, {"manga": 1, "ranobe": 1, "unknown": 1}),
    ({"manga_completed": 0, "manga_titles": []}, {"manga": 0, "ranobe": 0, "unknown": 0}),
    ({"manga_completed": 3}, None),
    ({"manga_completed": 2, "manga_titles": [{"kind": "manga"}]}, None),
    ({"manga_completed": 1, "manga_titles": [{"kind": "manga"}, {"kind": "novel"}]}, None),
    ({"manga_completed": 2, "manga_titles": [{"kind": "manga"}, {}]}, None),
    ({"manga_completed": 1, "manga_titles": [None]}, None),
    ({"manga_completed": 1, "manga_titles": [{"kind": None}]}, None),
    ({"manga_completed": 1, "manga_titles": [{"kind": []}]}, None),
    ({"manga_completed": 1, "manga_titles": [{"kind": " "}]}, None),
    ({"manga_completed": 1, "manga_titles": {}}, None),
    ({"manga_completed": True, "manga_titles": [{"kind": "manga"}]}, None),
    ({"manga_completed": "1", "manga_titles": [{"kind": "manga"}]}, None),
    ({"manga_completed": -1, "manga_titles": []}, None),
    ({"manga_titles": []}, None),
])
def test_previous_snapshot_split_requires_complete_evidence(tmp_path, monkeypatch, payload, expected):
    monkeypatch.setattr("stats.QUARTERS_DIR", tmp_path)
    path = tmp_path / "2026-Q1.json"
    path.write_text(json.dumps({"period": "2026-Q1", **payload}), encoding="utf-8")
    before = path.read_bytes()
    summary = smod._load_prev_quarter_summary("2026-Q1")
    assert smod._snapshot_manga_counts(summary) == expected
    report = smod.build_quarterly_report_messages({"period": "2026-Q2", "events": []}, {}, summary)
    text = rendered_html(report)[-1]
    assert ("вместе, включая не определённое" in text) is (expected is None)
    assert ("недостаточно данных" in text) is (expected is None)
    if expected is not None:
        assert "📚 Манга:" in text
        assert "📖 Ранобэ:" in text
        assert "⚠️ Не определено:" in text
    assert path.read_bytes() == before


@pytest.mark.parametrize("body", ["{broken", "null", "[]", "42"])
def test_malformed_snapshot_file_is_not_rewritten(tmp_path, monkeypatch, body):
    monkeypatch.setattr("stats.QUARTERS_DIR", tmp_path)
    path = tmp_path / "2026-Q1.json"
    path.write_text(body, encoding="utf-8")
    assert smod._load_prev_quarter_summary("2026-Q1") is None
    assert path.read_text(encoding="utf-8") == body


def test_new_snapshot_roundtrip_keeps_raw_kinds_and_combined_schema(tmp_path, monkeypatch):
    monkeypatch.setattr("stats.QUARTERS_DIR", tmp_path)
    stats = _split_stats_fixture()
    before = copy.deepcopy(stats)
    cur = {"period": "2026-Q2", "events": [
        {"id": tid, "media": "manga", "event": "completed", "score": 10}
        for tid in (10, 20, 30)
    ]}
    smod._save_quarter_snapshot("2026-Q2", cur, stats)
    snapshot = json.loads((tmp_path / "2026-Q2.json").read_text(encoding="utf-8"))
    assert set(snapshot) == {"period", "anime_completed", "manga_completed", "events", "anime_titles", "manga_titles"}
    assert snapshot["manga_completed"] == 3
    assert [record["kind"] for record in snapshot["manga_titles"]] == ["manhwa", "novel", "future_kind"]
    summary = smod._load_prev_quarter_summary("2026-Q2")
    assert smod._snapshot_manga_counts(summary) == {"manga": 1, "ranobe": 1, "unknown": 1}
    assert stats == before


@pytest.mark.usefixtures("q2_report_clock")
def test_split_reports_keep_typed_links_and_long_counter_chunks():
    stats = _split_stats_fixture()
    for tid in ("10", "20", "30"):
        stats["manga"]["titles"][tid].update(
            title="A <B> & 😀", url=f"https://shikimori.io/mangas/{tid}?x=1&y=2",
            genres=[f"{index} " + "Жанр & 😀" * 300 for index in range(8)],
        )
    cur = {"period": "2026-Q2", "events": [
        {"id": tid, "media": "manga", "event": "completed", "score": 8}
        for tid in ("10", "20", "30")
    ]}
    reports = [smod.build_stats_all_messages(stats), smod.build_current_stats_messages(cur, stats),
               smod.build_quarterly_report_messages(cur, stats, None)]
    for report in reports:
        chunks = render_report(report)
        assert len(chunks) > len(report.units)
        assert all(chunk.visible_length <= 4096 for chunk in chunks)
        assert all("<B>" not in chunk.html for chunk in chunks)
    for report in reports[1:]:
        hrefs = re.findall(r'href="([^"]*)"', "\n".join(rendered_html(report)))
        assert hrefs == [f"https://shikimori.io/mangas/{tid}?x=1&amp;y=2" for tid in ("10", "20", "30")]


@pytest.mark.parametrize("payload, expected", [
    ({}, "сравнение недоступно"),
    ({"anime_completed": None}, "сравнение недоступно"),
    ({"anime_completed": "2"}, "сравнение недоступно"),
    ({"anime_completed": []}, "сравнение недоступно"),
    ({"anime_completed": {}}, "сравнение недоступно"),
    ({"anime_completed": True}, "сравнение недоступно"),
    ({"anime_completed": False}, "сравнение недоступно"),
    ({"anime_completed": -1}, "сравнение недоступно"),
    ({"anime_completed": 1.5}, "сравнение недоступно"),
    ({"anime_completed": 0}, "+1"),
    ({"anime_completed": 1}, "→ без изменений (1)"),
    ({"anime_completed": 2}, "↓ 50% (2 → 1)"),
])
def test_quarter_anime_comparison_validates_snapshot_count(tmp_path, monkeypatch, payload, expected):
    monkeypatch.setattr("stats.QUARTERS_DIR", tmp_path)
    path = tmp_path / "2026-Q1.json"
    path.write_text(json.dumps({"period": "2026-Q1", "manga_completed": 0, **payload}), encoding="utf-8")
    before = path.read_bytes()
    previous = smod._load_prev_quarter_summary("2026-Q1")
    stats = _populated_stats()
    stats["anime"]["titles"] = {"1": {**_anime_rec(), "title": "Anime title"}}
    cur = {"period": "2026-Q2", "events": [
        {"id": "1", "media": "anime", "event": "completed", "score": 10},
    ]}

    report = smod.build_quarterly_report_messages(cur, stats, previous)
    text = "\n".join(rendered_html(report))

    assert f"🎬 Аниме: {expected}" in text
    assert "Anime title" in text
    assert "Один безоговорочный шедевр" in text
    assert "Манга и ранобэ (вместе, включая не определённое): ~" in text
    assert path.read_bytes() == before


@pytest.mark.parametrize("malformed", [None, [], ["manga"], "broken", 42])
@pytest.mark.parametrize("mixed", [False, True])
def test_all_time_malformed_titles_remain_visible_without_invented_stats(monkeypatch, malformed, mixed):
    stats = storage._empty_stats_all()
    titles = {"1": malformed, "2": []}
    if mixed:
        titles.update({"3": _manga_record("Manga", "manga"),
                       "4": _manga_record("Novel", "novel"),
                       "5": _manga_record("Unknown", None)})
    stats["manga"]["titles"] = titles
    stats["manga"]["aggregates"] = {"total_completed": 999, "by_quarter": {"2025-Q1": {"completed": 7}}}
    before = copy.deepcopy(stats)
    for target in ("stats.save_stats_all", "stats._atomic_write", "stats.fetch_meta_batch",
                   "stats.fetch_list_export", "favourites.fetch_favourites"):
        monkeypatch.setattr(target, lambda *a, **k: pytest.fail("Побочный I/O отчёта"))

    split = smod.partition_manga_titles(titles)
    assert set(split["unknown"]) == ({"1", "2", "5"} if mixed else {"1", "2"})
    assert split["unknown"]["1"] == {}
    report = smod.build_stats_all_messages(stats)
    text = "\n".join(rendered_html(report))
    unknown_text = "\n".join(rendered_html(Report((report.units[-1],))))
    assert ("Манга" in text) is mixed
    assert "Не определено" in unknown_text
    assert "Не удалось прочитать данные тайтлов: <b>2</b>" in unknown_text
    assert f"✅ <b>{1 if mixed else 0}</b> прочитано" in unknown_text
    assert "ещё не собрана" not in text and "999" not in text
    assert stats == before


@pytest.mark.parametrize("field", ["genres", "themes", "demographic", "publishers"])
@pytest.mark.parametrize("value", [None, 42, True, "corrupt", {"bad": 1}, ("bad",), "missing", [], ["Valid"]])
@pytest.mark.usefixtures("q2_report_clock")
def test_manga_reports_normalize_taxonomy_lists_without_mutating_source(field, value):
    stats = storage._empty_stats_all()
    for tid, kind in enumerate(("manga", "novel", "future"), 1):
        record = _manga_record(f"Title {tid}", kind)
        record.update(score=8, genres=["Genre"], themes=["Theme"],
                      demographic=["Audience"], publishers=["Publisher"])
        if value == "missing":
            record.pop(field)
        else:
            record[field] = value
        stats["manga"]["titles"][str(tid)] = record
    before = copy.deepcopy(stats)
    expected = value if isinstance(value, list) else []
    split = smod.partition_manga_titles(stats["manga"]["titles"])
    for tid, category in enumerate(("manga", "ranobe", "unknown"), 1):
        record = split[category][str(tid)]
        assert record.get(field, []) == expected
        for other in ("genres", "themes", "demographic", "publishers"):
            if other != field:
                assert record[other] == stats["manga"]["titles"][str(tid)][other]
        aggregate = smod.recompute_aggregates("manga", split[category])
        assert aggregate[field] == ({"Valid": 1} if expected else {})
        assert aggregate["total_completed"] == 1
        assert aggregate["score_dist"] == {"8": 1}
    cur = {"period": "2026-Q2", "events": [
        {"id": str(tid), "media": "manga", "event": "completed", "score": 8}
        for tid in (1, 2, 3)
    ]}
    for report in (smod.build_stats_all_messages(stats),
                   smod.build_current_stats_messages(cur, stats),
                   smod.build_quarterly_report_messages(cur, stats, None)):
        text = "\n".join(rendered_html(report))
        assert "Манга" in text and "Ранобэ" in text and "Не определено" in text
    assert stats == before


@pytest.mark.parametrize("titles", [[{"kind": "manga"}], "broken", 42, True, [], None])
@pytest.mark.parametrize("anime_present", [False, True])
def test_all_time_non_dict_manga_titles_does_not_abort_report(monkeypatch, titles, anime_present):
    stats = _populated_stats() if anime_present else storage._empty_stats_all()
    stats["manga"]["titles"] = titles
    before = copy.deepcopy(stats)
    for target in ("stats.save_stats_all", "stats._atomic_write", "stats.fetch_meta_batch",
                   "stats.fetch_list_export", "favourites.fetch_favourites"):
        monkeypatch.setattr(target, lambda *a, **k: pytest.fail("Побочный I/O отчёта"))

    report = smod.build_stats_all_messages(stats)

    assert isinstance(report, Report)
    text = "\n".join(rendered_html(report))
    assert "Не определено" in text
    assert "Не удалось прочитать список манги и ранобэ; число тайтлов неизвестно." in text
    assert "Статистика ещё не собрана" not in text
    assert "Не удалось прочитать данные тайтлов: <b>1</b>" not in text
    assert stats == before
    if anime_present:
        assert report.units[0] == smod.build_stats_all_messages(_populated_stats()).units[0]


@pytest.mark.parametrize("manga", [{}, {"titles": {}}])
def test_absent_or_empty_manga_titles_is_not_reported_as_corrupt(manga):
    stats = storage._empty_stats_all()
    stats["manga"] = manga
    text = "\n".join(rendered_html(smod.build_stats_all_messages(stats)))
    assert "Статистика ещё не собрана" in text
    assert "Не удалось прочитать" not in text


@pytest.mark.parametrize("media", ["anime", "manga"])
@pytest.mark.parametrize("level", ["domain", "titles"])
@pytest.mark.parametrize("bad", [None, [], [1], "broken", 42, True])
@pytest.mark.usefixtures("q2_report_clock")
def test_report_domain_boundaries_are_visible_and_read_only(media, level, bad):
    stats = _split_stats_fixture()
    if level == "domain":
        stats[media] = bad
    else:
        stats[media]["titles"] = bad
    before = copy.deepcopy(stats)
    cur = {"period": "2026-Q2", "events": [
        {"id": "1", "media": media, "event": "completed", "score": 8},
        {"id": "2", "media": media, "event": "dropped"},
        {"id": "3", "media": media, "event": "planned"},
    ]}
    for index, report in enumerate((smod.build_stats_all_messages(stats),
                                    smod.build_current_stats_messages(cur, stats),
                                    smod.build_quarterly_report_messages(cur, stats, None))):
        text = "\n".join(rendered_html(report))
        # All-time аниме использует aggregates и не нуждается в titles.
        if not (media == "anime" and level == "titles" and index == 0):
            assert "Не удалось прочитать" in text
        assert "Статистика ещё не собрана" not in text
    assert stats == before


@pytest.mark.parametrize("field", ["aggregates", "genres", "score_dist", "studios", "kinds",
                                    "total_completed", "total_hours_watched", "avg_shiki_completed"])
@pytest.mark.parametrize("bad", [None, [1], "broken", {"bad": "count"}, True, -1, float("inf")])
def test_anime_aggregate_corruption_keeps_reading_report(field, bad):
    stats = _split_stats_fixture()
    if field == "aggregates":
        stats["anime"]["aggregates"] = bad
    else:
        stats["anime"]["aggregates"][field] = bad
    before = copy.deepcopy(stats)
    report = smod.build_stats_all_messages(stats)
    text = "\n".join(rendered_html(report))
    assert stats == before
    # None среднего рейтинга — штатное отсутствие оценки.
    if not (field == "avg_shiki_completed" and bad is None):
        assert "Не удалось прочитать" in text
    assert "Ранобэ" in text and "Genre 2" in text


@pytest.mark.parametrize("media", ["anime", "manga"])
@pytest.mark.parametrize("field, value", [
    ("genres", None), ("themes", 3), ("demographic", "bad"),
    ("studios", None), ("publishers", [None, {}, "Valid"]),
    ("status", []), ("score", "8"), ("score", float("inf")),
    ("shiki_score", float("nan")), ("url", [1]),
    ("episodes_watched", float("inf")), ("chapters_read", float("inf")),
])
@pytest.mark.usefixtures("q2_report_clock")
def test_quarter_record_boundary_handles_corrupt_fields(media, field, value):
    stats = storage._empty_stats_all()
    record = {"title": "Kept", "kind": "manga" if media == "manga" else "tv",
              "status": "completed", "score": 8, field: value}
    stats[media]["titles"]["1"] = record
    cur = {"period": "2026-Q2", "events": [{"id": "1", "media": media, "event": "completed"}]}
    for report in (smod.build_current_stats_messages(cur, stats),
                   smod.build_quarterly_report_messages(cur, stats, None)):
        text = "\n".join(rendered_html(report))
        assert "<b>1</b>" in text
        assert "nan" not in text and "inf" not in text
    assert stats[media]["titles"]["1"] is record


@pytest.mark.parametrize("previous", [[1], "bad", True, {"period": [], "anime_completed": 2}])
def test_quarter_bad_previous_summary_keeps_report(previous):
    report = smod.build_quarterly_report_messages({"period": "2026-Q2", "events": []}, {}, previous)
    assert "КВАРТАЛЬНЫЙ ОТЧЁТ" in "\n".join(rendered_html(report))


@pytest.mark.parametrize("media", ["anime", "manga"])
def test_unreadable_domain_without_other_statistics_stays_visible(media):
    stats = storage._empty_stats_all()
    stats[media] = [1]
    text = "\n".join(rendered_html(smod.build_stats_all_messages(stats)))
    assert "Не удалось прочитать" in text
    assert "Статистика ещё не собрана" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("media", ["anime", "manga"])
async def test_statistics_handlers_read_corrupt_domain_without_writes(tmp_path, monkeypatch, media):
    stats = storage._empty_stats_all()
    stats[media] = [1]
    path = tmp_path / "stats_all.json"
    path.write_text(json.dumps(stats), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setattr("storage.STATS_ALL_FILE", path)
    monkeypatch.setattr("storage._stats_all_cache", None)
    monkeypatch.setattr("storage._atomic_write", lambda *a: pytest.fail("Запись при чтении отчёта"))
    monkeypatch.setattr("handlers.load_stats_current", lambda **kwargs: {"period": "2026-Q2", "events": []})
    monkeypatch.setattr("stats.fetch_meta_batch", AsyncMock(side_effect=AssertionError("network")))
    for report in (await handlers._stats_report_all(), await handlers._stats_report_current()):
        assert "Не удалось прочитать" in "\n".join(rendered_html(report))
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", [[], "broken", float("inf"), float("nan"), True])
def test_manga_all_time_scalar_damage_keeps_completion(value):
    stats = storage._empty_stats_all()
    stats["manga"]["titles"] = {"1": {"kind": "manga", "status": "completed", "score": value,
                                      "chapters_read": value, "volumes_read": value, "shiki_score": value}}
    text = "\n".join(rendered_html(smod.build_stats_all_messages(stats)))
    assert "✅ <b>1</b> прочитано" in text
    assert "nan" not in text and "inf" not in text
    assert "⭐ Средняя" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [None, [], {"aggregates": {}}, {"titles": [], "aggregates": {}}, {"titles": {}, "aggregates": []}])
@pytest.mark.parametrize("export", [[], [{"target_id": 1, "status": "completed", "score": 8}]])
async def test_sync_repairs_containers_only_for_successful_export(monkeypatch, broken, export):
    state = storage._empty_stats_all()
    state["anime"] = broken
    state["manga"] = ["unavailable damaged domain"]
    before = copy.deepcopy(state)
    saved = []
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[export, None]))
    meta = AsyncMock(return_value={"1": {"kind": "tv", "title": "Recovered"}})
    monkeypatch.setattr("stats.fetch_meta_batch", meta)
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(value))
    result, ok = await smod.sync_stats_all(session=object(), fav=None)
    assert ok is True
    assert saved == [result]
    assert isinstance(result["anime"]["titles"], dict)
    assert isinstance(result["anime"]["aggregates"], dict)
    assert set(result["anime"]["titles"]) == ({"1"} if export else set())
    assert result["manga"] == before["manga"]
    assert state == before
    assert meta.await_count == (1 if export else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged", [None, [], "missing"])
async def test_sync_quarter_cache_failure_keeps_successful_export(monkeypatch, caplog, damaged):
    from event_time_stats import ensure_event_time

    state = storage._empty_stats_all()
    state["anime"]["titles"] = {"1": _anime_rec()}
    if damaged == "missing":
        state.pop("manga")
    else:
        state["manga"] = damaged
    before = copy.deepcopy(state)
    cur = {
        "period": "2026-Q1",
        "events": [{"id": "1", "media": "anime", "event": "completed", "score": 8}],
        "event_projection": {"journal_id": "a" * 32, "baseline_seq": 0, "applied_seq": 0},
    }
    ensure_event_time(cur)
    cur.update(period="2026-Q2", events=[])
    save = MagicMock()
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.load_stats_current", lambda **kwargs: cur)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[[], None]))
    monkeypatch.setattr("stats.save_stats_all", save)

    result, ok = await smod.sync_stats_all(session=object(), fav=None)

    assert ok is True
    assert result["anime"]["titles"] == {}
    assert result["anime"]["aggregates"]["by_quarter"]["2026-Q1"]["completed"] == 1
    assert result.get("manga") == before.get("manga")
    assert ("manga" in result) == ("manga" in before)
    assert state == before
    save.assert_called_once_with(result)
    assert "by_quarter не обновлён" not in caplog.text


@pytest.mark.asyncio
async def test_sync_unexpected_quarter_read_failure_keeps_export(monkeypatch, caplog):
    state = storage._empty_stats_all()
    state["anime"]["titles"] = {"1": _anime_rec()}
    save = MagicMock()

    def failed_read(**kwargs):
        raise RuntimeError("private storage detail")

    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.load_stats_current", failed_read)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[[], None]))
    monkeypatch.setattr("stats.save_stats_all", save)

    result, ok = await smod.sync_stats_all(session=object(), fav=None)

    assert ok is True
    assert result["anime"]["titles"] == {}
    save.assert_called_once_with(result)
    assert "by_quarter не обновлён (RuntimeError)" in caplog.text
    assert "private storage detail" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregates", [None, [], "broken"])
async def test_sync_aggregate_only_repair_preserves_valid_title(monkeypatch, aggregates):
    state = storage._empty_stats_all()
    rec = _anime_rec(rewatches=0)
    rec["meta_updated_at"] = utils._utcnow().isoformat()
    state["anime"]["titles"] = {"1": rec}
    state["anime"]["aggregates"] = aggregates
    before = copy.deepcopy(state)
    export = {"target_id": 1, "status": rec["status"], "score": rec["score"],
              "episodes": rec["episodes_watched"], "rewatches": rec["rewatches"]}
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[[export], None]))
    meta = AsyncMock()
    save = MagicMock()
    monkeypatch.setattr("stats.fetch_meta_batch", meta)
    monkeypatch.setattr("stats.save_stats_all", save)
    result, ok = await smod.sync_stats_all(session=object(), fav=None)
    assert ok is True
    assert result["anime"]["titles"]["1"] == rec
    save.assert_called_once_with(result)
    meta.assert_not_awaited()
    assert state == before


@pytest.mark.asyncio
async def test_sync_container_repair_is_not_published_after_privacy_failure(monkeypatch):
    state = storage._empty_stats_all()
    state["anime"] = None
    before = copy.deepcopy(state)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(return_value=[]))
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=shiki_api.ProfilePrivacyError("fetch_favourites")))
    save = AsyncMock()
    monkeypatch.setattr("stats.save_stats_all", save)
    with pytest.raises(shiki_api.ProfilePrivacyError):
        await smod.sync_stats_all(session=object())
    save.assert_not_called()
    assert state == before


@pytest.mark.parametrize(("count", "title_word", "times_word"), [
    (1, "тайтл", "раз"), (2, "тайтла", "раза"), (5, "тайтлов", "раз"),
    (11, "тайтлов", "раз"), (21, "тайтл", "раз"), (25, "тайтлов", "раз"),
])
def test_quarter_achievement_count_wording_and_thresholds(count, title_word, times_word):
    stats = storage._empty_stats_all()
    for score in (3, 10):
        stats["anime"]["titles"] = {
            str(i + 1): _anime_rec(score=score) for i in range(count)
        }
        cur = {"period": "2026-Q2", "events": [
            {"id": str(i + 1), "media": "anime", "event": "completed", "score": score}
            for i in range(count)
        ]}
        text = "\n".join(rendered_html(smod.build_quarterly_report_messages(cur, stats, None)))
        if score == 3:
            assert f"Домучил {count} {title_word} с оценкой" in text
        elif count >= 3:
            assert f"Десятку поставил {count} {times_word} —" in text
        else:
            assert "Десятку поставил" not in text
            assert ("Один безоговорочный шедевр" in text) == (count == 1)


def test_current_calendar_report_is_independent_of_delayed_delivery_period(monkeypatch):
    from event_time_stats import (
        ensure_event_time,
        project_event,
    )

    cur = {"period": "2026-Q1", "events": [], "event_projection": {"journal_id": "a" * 32, "baseline_seq": 0, "applied_seq": 0}}
    ensure_event_time(cur)
    journal = {"events": []}
    for seq, source in enumerate(("2026-01-01T00:00:00Z", "2026-10-01T00:00:00Z"), 1):
        event = messages.normalize_history_event({"id": seq, "created_at": source, "description": "Просмотрено",
                                                  "target": {"id": seq, "kind": "tv", "name": f"Source {seq}"}},
                                                 "2026-10-02T00:00:00+00:00")
        journal["events"].append(event)
        event["score"] = 8
        project_event(cur, journal, seq)
        cur["event_projection"]["applied_seq"] = seq
    before = copy.deepcopy(cur)
    monkeypatch.setattr("stats.current_quarter", lambda: "2026-Q4")
    text = "\n".join(rendered_html(smod.build_current_stats_messages(cur, storage._empty_stats_all())))
    assert "Source 2" in text and "Source 1" not in text
    assert "01.10.2026" in text
    assert cur == before


@pytest.mark.parametrize("media", ["anime", "manga"])
def test_legacy_unrated_completion_keeps_export_score_until_source_removal(backup_env, media):
    from event_time_stats import (
        ensure_event_time,
        project_event,
        validate_event_time,
    )

    state = storage._empty_stats_all()
    state[media]["titles"]["10"] = {"title": "Legacy title", "kind": "tv" if media == "anime" else "manga", "score": 9}
    cur = {
        "period": "2026-Q2",
        "events": [{"id": "10", "media": media, "event": "completed", "score": None}],
        "event_projection": {"journal_id": "a" * 32, "baseline_seq": 0, "applied_seq": 0},
    }
    before = smod._quarter_titles(cur, state, media, "completed")
    ensure_event_time(cur)
    assert smod._quarter_titles(cur, state, media, "completed") == before
    smod._update_by_quarter(state, cur["period"], cur)
    assert state[media]["aggregates"]["by_quarter"]["2026-Q2"]["avg_score"] == 9
    smod._save_quarter_snapshot(cur["period"], cur, state)
    snapshot = json.loads((backup_env / "quarters" / "2026-Q2.json").read_text(encoding="utf-8"))
    assert snapshot[f"{media}_titles"][0]["score"] == 9

    removal = messages.normalize_history_event(
        {"id": 2, "created_at": "2026-04-02T00:00:00Z", "description": "Удалена оценка",
         "target": {"id": 10, "kind": "tv", "name": "Legacy title"}},
        "2026-04-03T00:00:00+00:00",
    )
    removal.update(event_type="score_removed", media=media, score=None)
    journal = {"events": [removal]}
    project_event(cur, journal, 1)
    cur["event_projection"]["applied_seq"] = 1
    validate_event_time(cur, journal)
    assert smod._quarter_titles(cur, state, media, "completed")[0]["score"] == 0
    assert cur["event_time"]["legacy_events"][0]["score"] is None
    smod._update_by_quarter(state, cur["period"], cur)
    assert state[media]["aggregates"]["by_quarter"]["2026-Q2"]["avg_score"] is None
    storage.save_stats_current(cur, strict=True)
    assert smod._quarter_titles(storage.load_stats_current(strict=True), state, media, "completed")[0]["score"] == 0


def test_closed_quarter_correction_names_dropped_status():
    from event_time_stats import (
        ensure_event_time,
        project_event,
    )

    cur = {"period": "2026-Q2", "events": [], "event_projection": {"journal_id": "a" * 32, "baseline_seq": 0, "applied_seq": 0}}
    ensure_event_time(cur)
    event = messages.normalize_history_event(
        {"id": 1, "created_at": "2026-01-01T00:00:00Z", "description": "Брошено",
         "target": {"id": 1, "kind": "tv", "name": "Dropped title"}},
        "2026-04-02T00:00:00+00:00",
    )
    event["event_type"] = "dropped"
    project_event(cur, {"events": [event]}, 1)
    cur["event_projection"]["applied_seq"] = 1

    text = "\n".join(rendered_html(smod.build_quarterly_report_messages(cur, storage._empty_stats_all(), None)))

    assert "Корректировка за январь — март 2026" in text
    assert "Брошено: 1." in text
    assert "Добавлено в планы: 0." in text
    assert "Начато повторно: 0." in text


@pytest.mark.parametrize("damaged_media", ["anime", "manga"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("damaged", [None, [], "missing", {"aggregates": []}, {"aggregates": {"by_quarter": []}}])
def test_quarter_cache_updates_valid_media_independently(damaged_media, legacy, damaged):
    from event_time_stats import (
        ensure_event_time,
        project_event,
    )

    valid_media = "manga" if damaged_media == "anime" else "anime"
    state = storage._empty_stats_all()
    if damaged == "missing":
        state.pop(damaged_media)
    else:
        state[damaged_media] = copy.deepcopy(damaged)
    previous = {"completed": 20, "avg_score": 9.0}
    if legacy:
        state[valid_media]["aggregates"]["by_quarter"] = {"2026-Q1": dict(previous)}
    cur = {"period": "2026-Q2" if legacy else "2026-Q1", "events": [],
           "event_projection": {"journal_id": "a" * 32, "baseline_seq": 0, "applied_seq": 0}}
    ensure_event_time(cur)
    event = messages.normalize_history_event(
        {"id": 1, "created_at": "2026-01-01T00:00:00Z", "description": "Просмотрено",
         "target": {"id": 1, "kind": "tv", "name": "Source title"}},
        "2026-04-02T00:00:00+00:00",
    )
    event.update(media=valid_media, event_type="completed", score=8)
    project_event(cur, {"events": [event]}, 1)
    cur["event_projection"]["applied_seq"] = 1
    cur.update(period="2026-Q3", events=[])

    assert smod.refresh_event_time_by_quarter(state, cur)
    assert not smod.refresh_event_time_by_quarter(state, cur)
    assert (damaged_media in state) == (damaged != "missing")
    assert state.get(damaged_media) == (None if damaged == "missing" else damaged)
    cached = state[valid_media]["aggregates"]["by_quarter"]["2026-Q1"]
    if legacy:
        assert {key: cached[key] for key in previous} == previous
        cached = cached["event_time_partial"]
    assert cached["completed"] == 1
    assert cached["avg_score"] == 8


@pytest.mark.parametrize("damaged_media", ["anime", "manga"])
@pytest.mark.parametrize("damaged", [None, [], "broken"])
def test_legacy_quarter_cache_keeps_invalid_period_entry(damaged_media, damaged):
    state = storage._empty_stats_all()
    state[damaged_media]["aggregates"]["by_quarter"] = {"2026-Q1": damaged}
    valid_media = "manga" if damaged_media == "anime" else "anime"
    cur = {
        "period": "2026-Q3", "events": [],
        "event_time": {"legacy_period": "2026-Q2", "periods": {
            "2026-Q1": {"revision": 1, "events": [
                {"id": "1", "media": valid_media, "event": "completed", "score": 8}
            ]}
        }},
    }

    assert smod.refresh_event_time_by_quarter(state, cur)
    assert not smod.refresh_event_time_by_quarter(state, cur)
    assert state[damaged_media]["aggregates"]["by_quarter"]["2026-Q1"] == damaged
    cached = state[valid_media]["aggregates"]["by_quarter"]["2026-Q1"]
    assert "completed" not in cached
    assert cached["event_time_partial"]["completed"] == 1
    assert cached["event_time_partial"]["avg_score"] == 8


@pytest.mark.asyncio
async def test_reading_sync_captures_only_confirmed_reading_export(monkeypatch):
    """Общий True при anime-only не доказывает прочитанный список."""
    monkeypatch.setattr("stats.load_stats_all", lambda **kw: storage._empty_stats_all())
    monkeypatch.setattr("stats.save_stats_all", lambda data: None)
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda session, data, **kw: data))
    monkeypatch.setattr("stats.fetch_meta_batch", AsyncMock(return_value={"1": {"kind": "manga"}}))
    export = AsyncMock(side_effect=[[], None, [], [_export_manga_row(1)]])
    monkeypatch.setattr("stats.fetch_list_export", export)
    await smod.sync_stats_all(session=object())
    assert storage.load_bot_achievement_state() is None
    await smod.sync_stats_all(session=object())
    state = storage.load_bot_achievement_state()
    assert state["families"]["reader"]["current_value"] == 1
    assert state["earned"] == {"reader": 1}
    assert state["pending"] == []


@pytest.mark.parametrize("kind,eligible", [
    ("manga", True), ("manhwa", True), ("manhua", True), ("light_novel", True),
    ("novel", True), ("ranobe", True), (" Manga ", True),
    ("one_shot", False), ("doujin", False), ("future_kind", None),
    ("", None), (None, None), (True, None), ([], None),
])
def test_reading_observation_reuses_kind_policy(kind, eligible):
    rows = [_export_manga_row(1), _export_manga_row(1)]
    rows[0]["rewatches"] = 9
    assert smod.reading_observation(rows, {"1": kind}) == {"1": eligible}


@pytest.mark.parametrize("rows", [
    None, {}, [None], [{"target_id": 1}], [_export_manga_row(True)],
    [_export_manga_row(0)], [_export_manga_row(-1)], [_export_manga_row("01")],
    [_export_manga_row(1, status="future")], [_export_manga_row(1, status=None)],
    [_export_manga_row(1), _export_manga_row(1, status="planned")],
    [{**_export_manga_row(1), "target_type": "Anime"}],
])
def test_reading_observation_rejects_incomplete_export_as_whole(rows):
    assert smod.reading_observation(rows, {"1": "manga"}) is None


def test_reading_observation_empty_and_noncompleted_are_valid_zero():
    assert smod.reading_observation([], {}) == {}
    assert smod.reading_observation([_export_manga_row(1, status="planned")], {}) == {}


@pytest.fixture
def reader_sync_env(monkeypatch):
    """Настоящая синхронизация; экспорт и метаданные — границы HTTP."""
    data = storage._empty_stats_all()
    monkeypatch.setattr("stats.load_stats_all", lambda **kw: data)
    monkeypatch.setattr("stats.save_stats_all", lambda value: data.update(value))
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda session, data, **kw: data))
    export = AsyncMock(side_effect=lambda session, media: [] if media == "anime" else [])
    meta = AsyncMock(return_value={})
    monkeypatch.setattr("stats.fetch_list_export", export)
    monkeypatch.setattr("stats.fetch_meta_batch", meta)
    return data, export, meta


@pytest.mark.asyncio
async def test_reading_sync_combines_51_manga_and_ranobe_excludes_oneshots(reader_sync_env):
    _, export, meta = reader_sync_env
    rows = [_export_manga_row(i) for i in range(1, 56)]
    rows.append(_export_manga_row(1))
    export.side_effect = lambda session, media: rows if media == "manga" else []
    meta.return_value = {str(i): {"kind": "manga" if i < 50 else "novel" if i < 52 else "one_shot"} for i in range(1, 56)}
    await smod.sync_stats_all(session=object())
    state = storage.load_bot_achievement_state()
    assert state["families"]["reader"]["current_value"] == 51 and state["earned"] == {"reader": 5, "chapters": 1}
    assert state["pending"] == []
    assert sum(value is False for value in state["families"]["reader"]["checkpoint"].values()) == 4


@pytest.mark.asyncio
async def test_reading_sync_repair_then_genuine_completion(reader_sync_env):
    data, export, meta = reader_sync_env
    rows = [_export_manga_row(i) for i in range(1, 5)]
    data["manga"]["titles"] = {str(i): _manga_record("x", "manga") for i in range(1, 5)}
    export.side_effect = lambda session, media: rows if media == "manga" else []
    await smod.sync_stats_all(session=object())
    rows.append(_export_manga_row(5))
    await smod.sync_stats_all(session=object())
    state = storage.load_bot_achievement_state()
    assert state["families"]["reader"]["current_value"] is None and state["earned"] == {"reader": 1}
    meta.return_value = {"5": {"kind": "novel"}}
    await smod.sync_stats_all(session=object())
    state = storage.load_bot_achievement_state()
    assert state["families"]["reader"]["current_value"] == 5 and state["earned"] == {"reader": 2}
    assert state["pending"] == []
    rows.extend(_export_manga_row(i) for i in range(6, 11))
    meta.return_value = {str(i): {"kind": "manga"} for i in range(6, 11)}
    await smod.sync_stats_all(session=object())
    state = storage.load_bot_achievement_state()
    assert state["pending"][0]["awards"] == {"reader": 3}


@pytest.mark.asyncio
async def test_reading_sync_stale_cache_failures_and_incomplete_input_do_not_reset(reader_sync_env):
    _, export, _ = reader_sync_env
    await smod.sync_stats_all(session=object())
    original = storage.BOT_ACHIEVEMENTS_FILE.read_bytes()
    for reading in [None, [{"target_id": 1}], [_export_manga_row(1, status="future")]]:
        export.side_effect = lambda session, media: reading if media == "manga" else []
        _, success = await smod.sync_stats_all(session=object())
        assert success is True
        assert storage.BOT_ACHIEVEMENTS_FILE.read_bytes() == original


@pytest.mark.asyncio
async def test_reading_sync_late_privacy_and_restore_cannot_capture_old_export(reader_sync_env):
    _, export, _ = reader_sync_env
    from shiki_api import ProfilePrivacyError
    export.side_effect = lambda session, media: []
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr("stats._collect_favourites", AsyncMock(side_effect=ProfilePrivacyError("favourites")))
        with pytest.raises(ProfilePrivacyError):
            await smod.sync_stats_all(session=object())
        assert storage.load_bot_achievement_state() is None
        async def restored(session, data, **kw):
            storage.mark_restorable_state_restored()
            return data
        monkey.setattr("stats._collect_favourites", restored)
        await smod.sync_stats_all(session=object())
        assert storage.load_bot_achievement_state() is None
    finally:
        monkey.undo()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("PRIVATE_READER_ERROR"), OSError("PRIVATE_READER_PATH")])
async def test_reading_capture_failure_keeps_successful_list_sync(reader_sync_env, monkeypatch, caplog, error):
    _, export, meta = reader_sync_env
    await smod.sync_stats_all(session=object())
    original = storage.BOT_ACHIEVEMENTS_FILE.read_bytes()
    export.side_effect = lambda session, media: [_export_manga_row(1)] if media == "manga" else []
    meta.return_value = {"1": {"kind": "manga"}}
    saved = []
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(copy.deepcopy(value)))
    monkeypatch.setattr("stats.capture_bot_achievement_sync", AsyncMock(side_effect=error))
    caplog.set_level(logging.WARNING, logger="shikiupdatesbot")

    state, success = await smod.sync_stats_all(session=object())

    assert success is True
    assert state["manga"]["titles"]["1"]["status"] == "completed"
    assert saved == [state]
    assert storage.BOT_ACHIEVEMENTS_FILE.read_bytes() == original
    assert "Достижения бота: наблюдение не опубликовано" in caplog.text
    assert type(error).__name__ in caplog.text and "PRIVATE_READER" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), shiki_api.ProfilePrivacyError("reader_capture")])
async def test_reading_capture_propagates_cancellation_and_privacy(reader_sync_env, monkeypatch, caplog, error):
    monkeypatch.setattr("stats.capture_bot_achievement_sync", AsyncMock(side_effect=error))

    with pytest.raises(type(error)):
        await smod.sync_stats_all(session=object())

    assert "Достижения бота: наблюдение не опубликовано" not in caplog.text


@pytest.mark.parametrize("kind,eligible", [("manga", True), ("novel", True), ("one_shot", False), ("doujin", False), (None, None)])
def test_catalog_shares_reader_eligibility_and_canonical_ids(kind, eligible):
    rows = [_export_manga_row(1, status="watching", chapters=10), _export_manga_row("1", status="watching", chapters=10)]
    inputs = smod.reading_catalog_observation(rows, {"1": {"kind": kind}})
    assert inputs["reader"] == {}
    assert inputs["chapters"] == {"1": {"eligible": eligible, "marks": 10}}
    assert inputs["fantasy"] == {}


def test_conflicting_duplicate_progress_is_unavailable_only_for_its_metric():
    rows = [_export_manga_row(1, chapters=1), _export_manga_row("1", chapters=True)]
    inputs = smod.reading_catalog_observation(rows, {"1": {"kind": "manga"}})
    assert inputs["reader"] == {"1": True}
    assert inputs["chapters"] == {"1": {"eligible": True, "marks": None}}
    assert inputs["volumes"] == {"1": {"eligible": True, "marks": 0}}


@pytest.mark.asyncio
async def test_catalog_backfills_new_evidence_in_shared_bounded_batches(reader_sync_env, monkeypatch):
    data, export, meta = reader_sync_env
    now = datetime(2026, 10, 17, 12)
    monkeypatch.setattr("stats._utcnow", lambda: now)
    rows = [_export_manga_row(index) for index in range(1, 52)]
    data["manga"]["titles"] = {str(index): {
        **_manga_record("x", "manga"), "meta_updated_at": now.isoformat(),
    } for index in range(1, 52)}
    export.side_effect = lambda session, media: rows if media == "manga" else []

    async def acquired(media, ids, **kwargs):
        assert media == "manga" and len(ids) <= 50
        return {key: {"kind": "manga", "reading_evidence": {"chapters": 100, "year": None, "taxonomy": []}}
                for key in ids}

    meta.side_effect = acquired
    await smod.sync_stats_all(session=object())
    first = storage.load_bot_achievement_state()
    assert first["families"]["reader"]["current_value"] == 51
    assert first["families"]["long_works"]["current_value"] is None
    assert len(meta.await_args_list) == 1 and len(meta.await_args.args[1]) == 50
    await smod.sync_stats_all(session=object())
    second = storage.load_bot_achievement_state()
    assert second["families"]["long_works"]["current_value"] == 51 and second["pending"] == []
    assert len(meta.await_args_list) == 2 and meta.await_args.args[1] == ["51"]
    await smod.sync_stats_all(session=object())
    assert len(meta.await_args_list) == 2


@pytest.mark.asyncio
async def test_catalog_marks_use_export_while_report_aggregates_stay_completed_only(reader_sync_env):
    _, export, meta = reader_sync_env
    export.side_effect = lambda session, media: [
        _export_manga_row(1, chapters=10), _export_manga_row(2, status="watching", chapters=50),
    ] if media == "manga" else []
    meta.return_value = {str(index): {"kind": "manga", "chapters_total": 999,
                                    "reading_evidence": {"chapters": 999, "year": None, "taxonomy": []}}
                         for index in (1, 2)}
    result, _ = await smod.sync_stats_all(session=object())
    assert result["manga"]["aggregates"]["total_chapters_read"] == 10
    saved = storage.load_bot_achievement_state()
    assert saved["families"]["chapters"]["current_value"] == 60
    assert saved["families"]["long_works"]["current_value"] == 1


def _taste_export_row(title_id=1, score=8):
    return {"target_id": title_id, "status": "completed", "score": score}


@pytest.mark.asyncio
async def test_partial_unchanged_sync_publishes_only_successful_domain_time(monkeypatch):
    state = storage._empty_stats_all()
    old = "2026-01-01T00:00:00+00:00"
    for media in ("anime", "manga"):
        state[media]["list_synced_at"] = old
    before = copy.deepcopy(state)
    now = datetime(2026, 11, 18, 12)
    monkeypatch.setattr("stats._utcnow", lambda: now)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[[], None]))
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda _, value, **kwargs: value))
    monkeypatch.setattr("stats.refresh_event_time_by_quarter", lambda *args: False)
    monkeypatch.setattr("stats.load_stats_current", lambda **kwargs: {})
    saved = []
    monkeypatch.setattr("stats.save_stats_all", lambda value: saved.append(copy.deepcopy(value)))
    result, ok = await smod.sync_stats_all(session=object(), fav=None)
    assert ok and saved == [result]
    assert result["anime"]["list_synced_at"] == now.replace(tzinfo=timezone.utc).isoformat()
    assert result["manga"] == before["manga"]
    assert state == before


@pytest.mark.parametrize("raw", [True, float("inf")])
def test_sync_does_not_coerce_invalid_owner_rating_into_a_rating(raw):
    assert smod._merge_title_record("anime", _taste_export_row(score=raw), {"kind": "tv"})["score"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_rows", [[_taste_export_row(True)], [_taste_export_row("bad")], [_taste_export_row(), _taste_export_row(score=9)]])
async def test_unusable_export_cannot_refresh_or_remove_domain(monkeypatch, bad_rows):
    state = storage._empty_stats_all()
    state["anime"]["titles"]["42"] = {
        "title": "Сохранённый тайтл", "kind": "tv", "status": "completed", "score": 8,
    }
    state["anime"]["list_synced_at"] = "2026-01-01T00:00:00+00:00"
    before = copy.deepcopy(state)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[bad_rows, None]))
    monkeypatch.setattr("stats.save_stats_all", lambda value: pytest.fail("unusable export saved"))
    result, ok = await smod.sync_stats_all(session=object(), fav=None)
    assert not ok and result == before
    assert state == before


def test_validated_export_preserves_per_metric_duplicate_progress_uncertainty():
    rows = [
        {**_taste_export_row(1), "chapters": 10, "volumes": 2},
        {**_taste_export_row("01", "8"), "chapters": 20, "volumes": 2},
    ]
    before = copy.deepcopy(rows)
    validated = smod._validated_list_export(rows, "manga")
    assert [row["target_id"] for row in validated] == ["1", "1"]
    reading_rows = smod._reading_rows(validated)
    assert reading_rows["1"]["chapters"] is None
    assert reading_rows["1"]["volumes"] == 2
    assert rows == before


@pytest.mark.asyncio
async def test_failed_sync_publication_cannot_freshen_the_next_card_snapshot(tmp_path, monkeypatch):
    state = storage._empty_stats_all()
    old = "2020-01-01T00:00:00+00:00"
    state["anime"]["list_synced_at"] = old
    path = tmp_path / "stats_all.json"
    original = json.dumps(state).encode("utf-8")
    path.write_bytes(original)
    monkeypatch.setattr("storage.STATS_ALL_FILE", path)
    monkeypatch.setattr("storage._stats_all_cache", None)
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=[[], None]))
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda _, value, **kwargs: value))
    monkeypatch.setattr("stats.refresh_event_time_by_quarter", lambda *args: False)
    monkeypatch.setattr("stats.load_stats_current", lambda **kwargs: {})

    def fail_write(*args):
        raise OSError("write failed")

    monkeypatch.setattr("storage._atomic_write", fail_write)
    candidate, _ = await smod.sync_stats_all(session=object(), fav=None)
    assert candidate["anime"]["list_synced_at"] != old
    published = storage.load_stats_all_snapshot(use_cache=False)
    assert published.data["anime"]["list_synced_at"] == old
    assert path.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical_record", ["absent", "valid", "malformed"])
@pytest.mark.parametrize("media", ["anime", "manga"])
async def test_sync_preserves_aliased_metadata_when_fetch_fails(monkeypatch, canonical_record, media):
    state = storage._empty_stats_all()
    record = _anime_rec() if media == "anime" else _manga_record("Сохранённый тайтл", "manga")
    alias = {**record, "title": "Сохранённый тайтл", "url": "/animes/1",
             "poster_url": "https://cdn.example/old.jpg", "meta_updated_at": "2020-01-01T00:00:00"}
    state[media]["titles"] = {"01": alias}
    expected = alias
    if canonical_record == "valid":
        expected = {**alias, "title": "Канонический тайтл"}
        state[media]["titles"]["1"] = expected
    elif canonical_record == "malformed":
        state[media]["titles"]["1"] = None
    before = copy.deepcopy(state)
    monkeypatch.setattr("stats.load_stats_all", lambda **kwargs: state)
    exports = {"anime": None, "manga": None, media: [_taste_export_row("01", 9)]}
    monkeypatch.setattr("stats.fetch_list_export", AsyncMock(side_effect=lambda _, key: exports[key]))
    meta = AsyncMock(side_effect=OSError("metadata unavailable"))
    monkeypatch.setattr("stats.fetch_meta_batch", meta)
    monkeypatch.setattr("stats._collect_favourites", AsyncMock(side_effect=lambda _, value, **kwargs: value))
    monkeypatch.setattr("stats.load_stats_current", lambda **kwargs: {})
    monkeypatch.setattr("stats.save_stats_all", lambda value: None)
    monkeypatch.setattr("stats.capture_bot_achievement_sync", AsyncMock())

    result, ok = await smod.sync_stats_all(session=object(), fav=None)

    assert ok and set(result[media]["titles"]) == {"1"}
    record = result[media]["titles"]["1"]
    for field in ("title", "url", "poster_url", "kind", "genres", "shiki_score", "meta_updated_at"):
        assert record[field] == expected[field]
    assert record["score"] == 9
    meta.assert_awaited_once()
    assert state == before


def test_quarter_cards_use_existing_event_counts_and_quarter_scores(monkeypatch):
    stats = _split_stats_fixture()
    stats["anime"]["titles"] = {
        "1": {"genres": ["Драма", "драма", "Комедия"], "score": 10},
        "2": {"score": 9}, "3": {"genres": ["Жанр брошенного"], "score": 2},
        "4": {"genres": ["Жанр из всего списка"], "score": 10},
    }
    events = [
        {"id": "1", "media": "anime", "event": "completed", "score": 7},
        {"id": "2", "media": "anime", "event": "completed", "score": 0},
        {"id": "1", "media": "anime", "event": "completed", "score": 7},
        {"id": "3", "media": "anime", "event": "dropped", "score": 2},
        {"id": "4", "media": "anime", "event": "planned"},
        {"id": "4", "media": "anime", "event": "planned"},
        {"id": "20", "media": "manga", "event": "completed", "score": 8},
    ]
    closed = {
        "period": "2026-Q1", "events": events,
        "event_time": {"periods": {
            "2026-Q2": {"events": [{"id": "10", "media": "manga", "event": "planned"}]},
        }},
    }
    monkeypatch.setattr("stats.current_quarter", lambda: "2026-Q2")
    categories = ("anime", "manga", "ranobe")
    anime, manga, ranobe = smod.build_quarter_cards(closed, stats, categories)
    assert (anime.period, anime.completed, anime.dropped, anime.planned) == ("2026-Q1", 2, 1, 2)
    assert (anime.mean, anime.rated, anime.known_genres, anime.partial_history) == (7, 1, 1, True)
    assert anime.genres == (("Драма", 1), ("Комедия", 1))
    assert not manga.available and ranobe.available and ranobe.mean == 8

    anime, manga, ranobe = smod.build_quarter_cards(closed, stats, categories, current=True)
    assert {card.period for card in (anime, manga, ranobe)} == {"2026-Q2"}
    assert not anime.available and not ranobe.available
    assert (manga.completed, manga.planned, manga.mean) == (0, 1, None)


@pytest.mark.parametrize(("calendar", "start", "end", "has_data"), [
    ("2026-Q3", "10.07.2026", "30.09.2026", True),
    ("2026-Q4", "01.10.2026", "31.12.2026", False),
])
def test_legacy_current_report_and_card_use_the_same_calendar_quarter(monkeypatch, calendar, start, end, has_data):
    monkeypatch.setattr("stats.current_quarter", lambda: calendar)
    cur = {
        "period": "2026-Q3",
        "period_start": "2026-07-01T00:00:00+00:00",
        "tracking_since": "2026-07-10T00:00:00+00:00",
        "events": [{"id": "1", "media": "anime", "event": "completed", "score": 8}],
    }
    before = copy.deepcopy(cur)
    stats_all = storage._empty_stats_all()
    stats_all["anime"]["titles"]["1"] = _anime_rec(title="Legacy completion")

    (card,) = smod.build_quarter_cards(cur, stats_all, ("anime",), current=True)
    current_report = "".join(rendered_html(smod.build_current_stats_messages(cur, stats_all)))
    closed_report = "".join(rendered_html(smod.build_quarterly_report_messages(cur, stats_all, None)))

    assert (card.period, card.completed, card.available) == (calendar, int(has_data), has_data)
    assert f"С {start} ПО {end}" in current_report
    assert f"✅ <b>{int(has_data)}</b> завершено" in current_report
    assert ("Legacy completion" in current_report) is has_data
    assert "Legacy completion" in closed_report
    assert cur == before
