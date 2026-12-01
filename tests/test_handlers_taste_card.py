# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Публичная навигация карточки, session guards и жизненный цикл прогресса."""

from unittest.mock import (
    AsyncMock,
    MagicMock,
    Mock,
)

import pytest
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat

import handlers
from report_delivery import ReportDeliveryResult
from report_model import rendered_html
from taste_card_delivery import TasteDeliveryResult


class _State:
    def __init__(self, screen="stats"):
        self.state = handlers.MainMenuStates.active.state
        self.data = {
            "main_menu_user_id": 777, "main_menu_chat_id": 55,
            "main_menu_message_id": 200, "main_menu_screen": screen,
            "main_menu_origin": "stats",
        }

    async def get_state(self):
        return self.state

    async def set_state(self, value):
        self.state = value

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def clear(self):
        self.state = None
        self.data.clear()


def _callback(action):
    callback = MagicMock()
    callback.data = action
    callback.from_user.id = 777
    callback.answer = AsyncMock()
    message = callback.message
    message.chat = Chat(id=55, type=ChatType.PRIVATE)
    message.message_id = 200
    message.photo = []
    message.delete = AsyncMock()
    message.edit_text = AsyncMock(return_value=message)
    message.edit_caption = AsyncMock(return_value=message)
    message.edit_reply_markup = AsyncMock(return_value=message)
    message.answer = AsyncMock()
    return callback


def _buttons(markup):
    return {button.callback_data for row in markup.inline_keyboard for button in row}


@pytest.mark.asyncio
async def test_category_period_format_and_back_do_not_read_subscriptions(monkeypatch):
    state = _State()
    callback = _callback("menu:stats:manga")
    monkeypatch.setattr("handlers.load_subscribers", lambda: pytest.fail("subscription read"))
    for action, screen, buttons in (
        ("menu:stats:manga", "stats:manga",
         {"menu:stats:manga:current", "menu:stats:manga:all", "menu:stats"}),
        ("menu:stats:manga:all", "stats:manga:all",
         {"menu:stats:manga:short", "menu:stats:manga:detail", "menu:stats:manga"}),
        ("menu:stats:manga", "stats:manga",
         {"menu:stats:manga:current", "menu:stats:manga:all", "menu:stats"}),
        ("menu:stats", "stats",
         {"menu:stats:anime", "menu:stats:manga", "menu:stats:ranobe", "menu:stats:combined", "menu:home"}),
    ):
        callback.data = action
        await handlers.main_menu_cb(callback, state)
        assert state.data["main_menu_screen"] == screen
        assert _buttons(callback.message.edit_text.await_args.kwargs["reply_markup"]) == buttons


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["anime", "manga", "ranobe"])
async def test_selection_is_consumed_before_work_and_replay_is_inert(monkeypatch, category):
    state = _State(f"stats:{category}:all")
    callback = _callback(f"menu:stats:{category}:short")
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())
    monkeypatch.setattr("handlers.load_subscribers", lambda: pytest.fail("subscription read"))

    async def deliver(*args):
        assert state.state is None
        assert "карточку статистики" in callback.message.edit_text.await_args.args[0]
        callback.message.delete.assert_not_awaited()
        return TasteDeliveryResult("sent")

    delivery = AsyncMock(side_effect=deliver)
    monkeypatch.setattr("handlers.deliver_taste_card", delivery)
    await handlers.main_menu_cb(callback, state)
    delivery.assert_awaited_once_with(callback.message.bot, 55, category)
    callback.message.delete.assert_awaited_once()
    await handlers.main_menu_cb(callback, state)
    delivery.assert_awaited_once()
    assert "Меню устарело" in callback.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["sender", "chat", "control", "expired", "screen", "category"])
async def test_invalid_controls_cannot_read_data_or_change_session(monkeypatch, invalid):
    state = _State("stats:anime:all")
    callback = _callback("menu:stats:anime:short")
    if invalid == "sender":
        callback.from_user.id = 778
    elif invalid == "chat":
        callback.message.chat = Chat(id=56, type=ChatType.PRIVATE)
    elif invalid == "control":
        callback.message.message_id = 201
    elif invalid == "expired":
        state.state = None
    elif invalid == "screen":
        state.data["main_menu_screen"] = "stats"
    else:
        callback.data = "menu:stats:manga:short"
    before_state = state.state
    before_data = state.data.copy()
    delivery = AsyncMock()
    monkeypatch.setattr("handlers.deliver_taste_card", delivery)
    await handlers.main_menu_cb(callback, state)
    assert state.state == before_state
    assert state.data == before_data
    delivery.assert_not_awaited()
    callback.message.delete.assert_not_awaited()
    callback.message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_progress_failure_does_not_suppress_delivery(monkeypatch):
    callback = _callback("menu:stats:anime:short")
    callback.message.edit_text.side_effect = RuntimeError("edit failed")
    callback.message.answer.side_effect = RuntimeError("progress failed")
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())
    delivery = AsyncMock(return_value=TasteDeliveryResult("sent"))
    monkeypatch.setattr("handlers.deliver_taste_card", delivery)
    await handlers.main_menu_cb(callback, _State("stats:anime:all"))
    delivery.assert_awaited_once()
    callback.message.edit_reply_markup.assert_awaited_once()


@pytest.mark.asyncio
async def test_callback_acknowledgement_failure_does_not_suppress_selected_card(monkeypatch):
    callback = _callback("menu:stats:anime:short")
    callback.answer.side_effect = RuntimeError("expired callback")
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())
    delivery = AsyncMock(return_value=TasteDeliveryResult("sent"))
    monkeypatch.setattr("handlers.deliver_taste_card", delivery)
    state = _State("stats:anime:all")
    await handlers.main_menu_cb(callback, state)
    delivery.assert_awaited_once()
    assert state.state is None
    callback.message.delete.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["anime", "manga", "ranobe", "combined"])
@pytest.mark.parametrize("period", ["current", "all"])
async def test_category_artwork_starts_at_period_and_back_restores_parent(monkeypatch, category, period):
    state = _State()
    route = f"menu:stats:{category}"
    callback = _callback(route)
    callback.message.photo = [MagicMock()]
    callback.message.edit_media = AsyncMock(return_value=callback.message)
    assets = {"stats": "generic-photo", f"lists:{category}": f"{category}-photo"}
    selected = assets["stats"] if category == "combined" else assets[f"lists:{category}"]
    monkeypatch.setattr("handlers._load_main_menu_artwork", lambda view: assets[view.artwork])
    monkeypatch.setattr("handlers._main_menu_file_ids", {})
    for action, artwork in (
        (route, selected),
        (f"{route}:{period}", selected),
        (route, selected),
        ("menu:stats", "generic-photo"),
    ):
        callback.data = action
        await handlers.main_menu_cb(callback, state)
        media = callback.message.edit_media.await_args.kwargs["media"]
        assert media.media == artwork
        assert media.caption is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True], ids=["missing", "rejected"])
async def test_unavailable_category_artwork_rebinds_text_menu(monkeypatch, tmp_path, reject):
    state = _State()
    callback = _callback("menu:stats:anime")
    callback.message.photo = [MagicMock(file_id="cached-stats")]
    callback.message.edit_media = AsyncMock(side_effect=TelegramBadRequest(
        method=MagicMock(), message="wrong file identifier",
    ))
    callback.message.bot = AsyncMock()
    callback.message.bot.send_message.return_value = MagicMock(message_id=201)
    cached = {"stats": "cached-stats"}
    if reject:
        cached["lists:anime"] = "cached-anime"
    monkeypatch.setattr("handlers._main_menu_file_ids", cached)
    monkeypatch.setattr("handlers._main_menu_artwork_bytes", {})
    monkeypatch.setattr("handlers.MAIN_MENU_ASSET_DIR", tmp_path)

    await handlers.main_menu_cb(callback, state)
    assert state.data["main_menu_screen"] == "stats:anime"
    control = callback.message.bot.send_message.await_args
    assert "Аниме" in control.args[1] and "период" in control.args[1]
    assert state.data["main_menu_message_id"] == 201
    assert cached == {"stats": "cached-stats"}
    assert callback.message.edit_media.await_count == int(reject)
    callback.message.bot.delete_message.assert_awaited_once_with(55, 200)
    assert _buttons(control.kwargs["reply_markup"]) == {
        "menu:stats:anime:all", "menu:stats:anime:current", "menu:stats",
    }
    callback.data = "menu:stats:anime:all"
    await handlers.main_menu_cb(callback, state)
    assert state.data["main_menu_screen"] == "stats:anime"
    callback.message.message_id = 201
    callback.message.photo = []
    await handlers.main_menu_cb(callback, state)
    assert state.data["main_menu_screen"] == "stats:anime:all"
    assert "Аниме" in callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "period"), [
    (category, period)
    for category in ("anime", "manga", "ranobe", "combined")
    for period in ("current", "all")
])
async def test_period_and_format_dispatch_the_selected_report_once(monkeypatch, category, period):
    stats = {
        "anime": {"titles": {}, "aggregates": {}},
        "manga": {"titles": {
            "1": {"kind": "manga", "status": "completed"},
            "2": {"kind": "novel", "status": "completed"},
        }},
    }
    current = {"period": "2026-Q2", "events": [
        {"id": tid, "event": "completed", "media": "manga"} for tid in ("1", "2")
    ]}
    load_all = Mock(return_value=stats)
    load_current = Mock(return_value=current)
    monkeypatch.setattr("handlers.load_stats_all", load_all)
    monkeypatch.setattr("handlers.load_stats_current", load_current)
    monkeypatch.setattr("stats.current_quarter", lambda: current["period"])
    delivery = AsyncMock(return_value=ReportDeliveryResult(True, 1, 1))
    monkeypatch.setattr("handlers.deliver_report", delivery)
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())

    is_current = period == "current"
    state = _State()
    action = "current:detail" if is_current else "detail"
    terminal = f"menu:stats:{category}:{action}"
    callback = _callback(terminal)
    callback.message.bot.send_message = AsyncMock()
    await handlers.main_menu_cb(callback, state)
    load_all.assert_not_called()
    load_current.assert_not_called()
    delivery.assert_not_awaited()

    callback.data = f"menu:stats:{category}"
    await handlers.main_menu_cb(callback, state)
    callback.data = f"menu:stats:{category}:{period}"
    await handlers.main_menu_cb(callback, state)
    assert state.data["main_menu_screen"] == f"stats:{category}:{period}"
    delivery.assert_not_awaited()
    load_all.assert_not_called()
    load_current.assert_not_called()
    callback.data = terminal
    await handlers.main_menu_cb(callback, state)

    delivery.assert_awaited_once()
    bot, chat_id, report = delivery.await_args.args
    assert (bot, chat_id) == (callback.message.bot, 55)
    assert delivery.await_args.kwargs == {"disable_preview": False, "notify_partial": True}
    text = "\n".join(rendered_html(report))
    labels = {"anime": "Аниме", "manga": "Манга", "ranobe": "Ранобэ"}
    shown = {key for key, label in labels.items() if f"<b>{label}</b>" in text}
    assert shown == (set(labels) if category == "combined" else {category})
    assert ("СТАТИСТИКА ЗА ВСЁ ВРЕМЯ" in text) == (not is_current)

    await handlers.main_menu_cb(callback, state)
    load_all.assert_called_once_with()
    if is_current:
        load_current.assert_called_once_with(strict=True, initialize_missing=True)
    else:
        load_current.assert_not_called()
    delivery.assert_awaited_once()
    callback.message.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_combined_cards_follow_the_format_screen_and_share_one_progress(monkeypatch):
    state = _State()
    route = "menu:stats:combined"
    callback = _callback(f"{route}:short")
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())
    monkeypatch.setattr("handlers.load_subscribers", lambda: pytest.fail("subscription read"))

    async def deliver(*args):
        assert state.state is None
        assert "карточки статистики" in callback.message.edit_text.await_args.args[0]
        callback.message.delete.assert_not_awaited()

    batch = AsyncMock(side_effect=deliver)
    monkeypatch.setattr("handlers.deliver_taste_cards", batch)

    await handlers.main_menu_cb(callback, state)
    assert state.data["main_menu_screen"] == "stats"
    batch.assert_not_awaited()
    for action, expected_screen in (
        (route, "stats:combined"),
        (f"{route}:all", "stats:combined:all"),
        (route, "stats:combined"),
        (f"{route}:all", "stats:combined:all"),
    ):
        callback.data = action
        await handlers.main_menu_cb(callback, state)
        assert state.data["main_menu_screen"] == expected_screen
    keyboard = callback.message.edit_text.await_args.kwargs["reply_markup"]
    assert [(row[0].text, row[0].callback_data) for row in keyboard.inline_keyboard] == [
        ("🖼 Краткие карточки", f"{route}:short"),
        ("📄 Подробный отчёт", f"{route}:detail"),
        ("⬅️ Назад", route),
    ]

    callback.data = f"{route}:short"
    callback.from_user.id = 778
    await handlers.main_menu_cb(callback, state)
    batch.assert_not_awaited()
    assert state.data["main_menu_screen"] == "stats:combined:all"
    callback.from_user.id = 777
    await handlers.main_menu_cb(callback, state)
    batch.assert_awaited_once_with(callback.message.bot, 55, ("anime", "manga", "ranobe"))
    callback.message.delete.assert_awaited_once()
    await handlers.main_menu_cb(callback, state)
    batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("category, expected", [
    ("manga", ("manga",)), ("combined", ("anime", "manga", "ranobe")),
])
async def test_quarter_card_dispatch_reads_quarter_only_after_format_choice(monkeypatch, category, expected):
    cur = {"period": "2026-Q4", "events": []}
    load = Mock(return_value=cur)
    delivery = AsyncMock()
    monkeypatch.setattr("handlers.load_stats_current", load)
    monkeypatch.setattr("handlers.deliver_current_quarter_cards", delivery)
    monkeypatch.setattr("handlers._cleanup_inline_command", AsyncMock())
    state = _State()
    route = f"menu:stats:{category}"
    callback = _callback(route)

    for action, screen in (
        (route, f"stats:{category}"),
        (f"{route}:current", f"stats:{category}:current"),
        (route, f"stats:{category}"),
        (f"{route}:current", f"stats:{category}:current"),
    ):
        callback.data = action
        await handlers.main_menu_cb(callback, state)
        assert state.data["main_menu_screen"] == screen
        load.assert_not_called()
    buttons = _buttons(callback.message.edit_text.await_args.kwargs["reply_markup"])
    assert buttons == {f"{route}:current:short", f"{route}:current:detail", route}
    callback.data = f"{route}:short"
    await handlers.main_menu_cb(callback, state)
    delivery.assert_not_awaited()
    load.assert_not_called()

    callback.data = f"{route}:current:short"
    await handlers.main_menu_cb(callback, state)
    load.assert_called_once_with(strict=True, initialize_missing=True)
    delivery.assert_awaited_once_with(callback.message.bot, 55, cur, expected)
    assert state.state is None
    callback.message.delete.assert_awaited_once()
