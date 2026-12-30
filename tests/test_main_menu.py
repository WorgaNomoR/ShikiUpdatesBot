# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Чистая карта экранов и централизованных кнопок главного меню."""

import pytest

import main_menu


def test_owner_backup_offers_recovery_full_diagnostics_and_import():
    view = main_menu.owner_backup_view()
    assert view.text.startswith("💾 <b>Резервная копия</b>\n\n")
    assert _callbacks(view) == [
        "menu:owner:backup:recovery", "menu:owner:backup:export",
        "menu:owner:backup:import", "menu:owner",
    ]
    labels = ["💾 Скачать копию", "🧰 Скачать для диагностики", "📥 Восстановить из архива"]
    assert _texts(view)[:3] == labels
    sections = view.caption.split("\n\n")
    assert len(sections) == 3
    for label, section in zip(labels, sections, strict=True):
        emoji, title = label.split(" ", 1)
        assert section.startswith(f"{emoji} <b>{title}</b>\n")
    assert "переноса или восстановления" in sections[0]
    assert "всех кварталов" in sections[0]
    assert "Все сохранённые данные" in sections[1]
    assert "вспомогательные файлы" in sections[1]
    assert "ранее сохранённой" in sections[2]


def _callbacks(view):
    return [
        button.callback_data
        for row in view.keyboard.inline_keyboard
        for button in row
    ]


def _texts(view):
    return [
        button.text
        for row in view.keyboard.inline_keyboard
        for button in row
    ]


def test_close_is_offered_only_on_home_not_unified_submenus():
    views = [main_menu.stats_view(), main_menu.stats_format_view("anime"),
             main_menu.lists_view(), main_menu.owner_view(),
             main_menu.owner_backup_view(), main_menu.owner_broadcast_view(),
             main_menu.subscription_view(subscribed=False, target=True)]
    views.extend(main_menu.list_media_view(key) for key in main_menu.LIST_MEDIA)
    assert "menu:close" in _callbacks(_home())
    assert all("menu:close" not in _callbacks(view) for view in views)


def _home(**overrides):
    values = {
        "display_name": "WNR",
        "profile_url": "https://shikimori.io/WNR",
        "subscribed": False,
        "owner_tools": False,
        "inline_search_allowed": False,
        "private_chat": True,
    }
    values.update(overrides)
    return main_menu.home_view(**values)


def test_public_home_exact_actions_and_subscription_label():
    unsubscribed = _home()
    subscribed = _home(
        subscribed=True,
        inline_search_allowed=True,
    )

    assert _callbacks(unsubscribed) == [
        "menu:inline_search",
        "menu:subscription",
        "menu:status",
        "menu:stats",
        "menu:lists",
        "menu:favs",
        "menu:achievements",
        "menu:fact",
        "menu:info",
        "menu:close",
    ]
    assert _texts(unsubscribed)[:2] == ["🔎 Найти тайтл", "🔔 Подписаться"]
    assert _texts(subscribed)[:2] == ["🔎 Найти тайтл", "🔕 Отписаться"]
    search = subscribed.keyboard.inline_keyboard[0][0]
    assert search.switch_inline_query is None
    assert search.switch_inline_query_current_chat == ""
    assert "menu:owner" not in _callbacks(unsubscribed)


def test_home_explains_sections_search_and_links_escaped_profile():
    view = _home(
        display_name="<WNR>",
        profile_url='https://shikimori.io/WNR?x="unsafe"&y=1',
    )

    assert (
        '<a href="https://shikimori.io/WNR?x=&quot;unsafe&quot;&amp;y=1">'
        "&lt;WNR&gt;</a>"
    ) in view.text
    assert "Профиль Shikimori прямо в Telegram" in view.text
    assert "<b>Подписка</b> — уведомления" in view.text
    assert view.text.index("<b>Подписка</b>") < view.text.index("<b>Сейчас</b>")
    assert view.text.index("<b>Поиск</b>") > view.text.index("<b>О боте</b>")
    assert "<code>аниме</code> (<code>а</code>)" in view.text
    assert "<code>а Фрирен</code>" in view.text
    assert "<b>Достижения</b> — полученные достижения и прогресс" in view.text


def test_achievements_have_their_own_home_row_and_no_statistics_entry():
    home = _home()
    rows = [[button.callback_data for button in row] for row in home.keyboard.inline_keyboard]
    assert rows[4] == ["menu:achievements", "menu:fact"]
    assert rows[5] == ["menu:info"]
    assert not any("achievements" in (callback or "") for callback in _callbacks(main_menu.stats_view()))


def test_group_non_subscriber_search_uses_private_deep_link():
    view = _home(
        private_chat=False,
        private_search_url="https://t.me/WorgaTestBot?start=inline_search",
    )

    button = view.keyboard.inline_keyboard[0][0]
    assert button.callback_data is None
    assert button.url == "https://t.me/WorgaTestBot?start=inline_search"


def test_owner_home_adds_one_centralized_private_tools_entry():
    view = _home(
        owner_tools=True,
        inline_search_allowed=True,
    )

    assert _callbacks(view)[-2:] == ["menu:owner", "menu:close"]


def test_owner_tools_prioritize_useful_actions_and_omit_version():
    view = main_menu.owner_view()

    assert _texts(view) == [
        "🎲 Подбор из планов",
        "📢 Рассылка",
        "💬 Отклики подписчиков",
        "👥 Пользователи",
        "🗃 Банк фактов",
        "💾 Резервная копия",
        "⬅️ Назад",
    ]
    assert _callbacks(view) == [
        "menu:owner:pick",
        "menu:owner:broadcast",
        "menu:owner:feedback",
        "menu:owner:users",
        "menu:owner:facts",
        "menu:owner:backup",
        "menu:home",
    ]


def test_every_logical_child_has_back_to_immediate_parent():
    assert _callbacks(main_menu.subscription_view(
        subscribed=False,
        target=True,
    ))[-1] == "menu:home"
    assert _callbacks(main_menu.stats_view())[-1] == "menu:home"
    for category in (*main_menu.LIST_MEDIA, "combined"):
        assert _callbacks(main_menu.stats_period_view(category))[-1] == "menu:stats"
        for period in ("current", "all"):
            assert _callbacks(main_menu.stats_format_view(category, period))[-1] == f"menu:stats:{category}"
    assert _callbacks(main_menu.lists_view())[-1] == "menu:home"
    assert _callbacks(main_menu.list_media_view("anime"))[-1] == "menu:lists"
    assert _callbacks(main_menu.owner_view())[-1] == "menu:home"
    assert _callbacks(main_menu.owner_backup_view())[-1] == "menu:owner"
    assert _callbacks(main_menu.owner_broadcast_view())[-1] == "menu:owner"


def test_root_has_close_but_no_back():
    callbacks = _callbacks(_home())

    assert callbacks[-1] == "menu:close"
    assert "menu:home" not in callbacks


def test_every_screen_uses_one_versioned_artwork_from_central_registry():
    views = {
        "home": _home(),
        "subscription": main_menu.subscription_view(
            subscribed=False,
            target=True,
        ),
        "stats": main_menu.stats_view(),
        "lists": main_menu.lists_view(),
        "lists:anime": main_menu.list_media_view("anime"),
        "lists:manga": main_menu.list_media_view("manga"),
        "lists:ranobe": main_menu.list_media_view("ranobe"),
        "owner": main_menu.owner_view(),
        "owner:backup": main_menu.owner_backup_view(),
        "owner:broadcast": main_menu.owner_broadcast_view(),
        "owner:feedback": main_menu.owner_feedback_view(enabled=True),
    }

    assert set(views) == set(main_menu.MAIN_MENU_ASSETS)
    for key, view in views.items():
        assert view.artwork == key
        assert main_menu.MAIN_MENU_ASSETS[key].endswith("-v1.jpg")
    assert main_menu.owner_feedback_view(enabled=False).artwork == "owner:feedback"
    for category in main_menu.LIST_MEDIA:
        assert main_menu.stats_period_view(category).artwork == f"lists:{category}"
        for period in ("current", "all"):
            assert main_menu.stats_format_view(category, period).artwork == f"lists:{category}"
    assert main_menu.stats_period_view("combined").artwork == "stats"
    assert main_menu.stats_format_view("combined").artwork == "stats"


@pytest.mark.parametrize("registry", [
    main_menu.LIST_MEDIA,
    main_menu.MAIN_MENU_ASSETS,
])
def test_central_menu_registries_are_immutable(registry):
    with pytest.raises(TypeError):
        registry["foreign"] = "value"


def test_captions_keep_dynamic_or_instructional_text_only():
    home = _home()
    subscription = main_menu.subscription_view(
        subscribed=False,
        target=True,
    )

    assert home.caption == home.text
    assert subscription.caption == subscription.text
    assert main_menu.stats_view().caption is None
    for category in (*main_menu.LIST_MEDIA, "combined"):
        assert main_menu.stats_period_view(category).caption is None
        for period in ("current", "all"):
            assert main_menu.stats_format_view(category, period).caption is None
    assert main_menu.list_media_view("anime").caption is None
    assert main_menu.owner_view().caption is None
    for view in (
        main_menu.lists_view(),
        main_menu.owner_backup_view(),
        main_menu.owner_broadcast_view(),
    ):
        assert view.caption is not None
        assert view.text.endswith(view.caption)
