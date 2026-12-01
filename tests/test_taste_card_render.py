# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Реальный рендер, измеренные границы текста и атрибуция карточки."""

from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from shutil import copyfile

import pytest
from PIL import (
    Image,
    ImageDraw,
)

from report_plan import QUARTER_PHOTO_MAX_BYTES
from runtime import RESOURCE_ROOT
from taste_card import (
    QuarterCard,
    build_taste_card,
)
from taste_card_render import (
    CAPTION_LIMIT,
    MAX_BYTES,
    MAX_HEIGHT,
    PROJECT_URL,
    TasteRenderError,
    _Canvas,
    _footer_notes,
    render_quarter_card,
    render_taste_card,
    smoke_card,
)


class _Caption(HTMLParser):
    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.text = ""
        self.links = []
        self.feed(markup)

    def handle_data(self, data):
        self.text += data

    def handle_starttag(self, tag, attrs):
        assert tag == "a"
        self.links.append(dict(attrs)["href"])


@pytest.fixture
def drawing(monkeypatch):
    captured = {}
    original_text = ImageDraw.ImageDraw.text
    original_panel = _Canvas.panel
    original_dot = _Canvas.dot
    original_box = _Canvas.box

    def record_text(draw, xy, text, *args, **kwargs):
        if draw._image.width > 1:
            captured.setdefault("text", []).append((text, draw.textbbox(
                xy, text, font=kwargs["font"], anchor=kwargs["anchor"], stroke_width=kwargs["stroke_width"],
            )))
            if kwargs["anchor"] == "ls":
                captured.setdefault("baselines", []).append((text, xy[1]))
        return original_text(draw, xy, text, *args, **kwargs)

    def record_panel(canvas, y, end, *args, **kwargs):
        if canvas.image.width > 1:
            captured.setdefault("panels", []).append((2 * y, 2 * end))
        return original_panel(canvas, y, end, *args, **kwargs)

    def record_dot(canvas, x, y, radius, fill, outline=None):
        if canvas.image.width > 1:
            captured.setdefault("dots", []).append((x, y, radius, fill, outline))
        return original_dot(canvas, x, y, radius, fill, outline)

    def record_box(canvas, left, top, right, bottom, color, *args, **kwargs):
        if canvas.image.width > 1 and right > left and bottom > top:
            captured.setdefault("boxes", []).append((left, top, right, bottom, color))
        return original_box(canvas, left, top, right, bottom, color, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)
    monkeypatch.setattr(_Canvas, "panel", record_panel)
    monkeypatch.setattr(_Canvas, "dot", record_dot)
    monkeypatch.setattr(_Canvas, "box", record_box)
    return captured


def _center(box):
    return (box[1] + box[3]) / 4


def _ink_center(boxes):
    return (min(box[1] for box in boxes) + max(box[3] for box in boxes)) / 4


def _bbox(drawing, text):
    return next(box for label, box in drawing["text"] if label == text)


@pytest.mark.parametrize("category", ["anime", "manga", "ranobe"])
def test_real_jpeg_fonts_caption_and_dense_category_smoke(category):
    card = smoke_card(category)
    rendered = render_taste_card(card)
    with Image.open(BytesIO(rendered.image)) as image:
        image.load()
        assert image.format == "JPEG" and image.mode == "RGB"
        assert image.size == (1200, rendered.height)
    assert rendered.height <= MAX_HEIGHT and len(rendered.image) <= MAX_BYTES
    assert rendered.width + rendered.height <= 10000
    caption = _Caption(rendered.caption)
    assert len(caption.text.encode("utf-16-le")) // 2 <= CAPTION_LIMIT
    assert caption.text.startswith("Тайтлы из карточки:\n1. ")
    assert card.source.profile not in caption.text
    assert caption.links == [card.above.title.url, card.below.title.url, card.dropping.pattern.example.url, PROJECT_URL]
    assert "眠らない街" in caption.text and "· брошено" in caption.text



@pytest.mark.parametrize(("mean", "score_label"), [(Fraction(25, 3), "8,3"), (None, "—")])
def test_quarter_card_fits_and_discloses_history_and_genre_coverage(drawing, mean, score_label):
    card = QuarterCard(
        "ranobe", "2026-Q3", 23, 1, 4, mean, 3 if mean else 0,
        (
            ("Приключения", 11), ("Фэнтези", 10), ("Экшен", 9),
            ("Мифология и старинные легенды", 8), ("不思議な冒険の物語", 6),
        ), 12, True,
    )
    rendered = render_quarter_card(card)
    with Image.open(BytesIO(rendered.image)) as jpeg:
        jpeg.load()
        assert jpeg.format == "JPEG" and jpeg.size == (1200, rendered.height)
    assert rendered.height < 1300 and len(rendered.image) <= QUARTER_PHOTO_MAX_BYTES
    assert rendered.caption == f"Ранобэ · июль — сентябрь 2026\n{PROJECT_URL}"
    words = {text for text, _ in drawing["text"]}
    assert {
        "Ранобэ · июль — сентябрь 2026", "История квартала может быть неполной · UTC",
        "Прочитано", "Брошено", "В планы", "Средний балл", score_label, "Приключения",
    } <= words
    assert any("12 из 23" in text for text in words)
    score_baseline, = [baseline for text, baseline in drawing["baselines"] if text == score_label]
    assert all((text, score_baseline) in drawing["baselines"] for text in ("23", "1", "4"))
    for _, (left, top, right, bottom) in drawing["text"]:
        assert 0 <= left < right <= 2400
        assert 0 <= top < bottom <= 2 * rendered.height


def test_planned_only_card_keeps_overview_and_project_link(drawing):
    source = smoke_card().source
    source = replace(source, titles=(replace(
        source.titles[0], status="planned", score=10, kind="tv", community=None,
    ),))
    rendered = render_taste_card(build_taste_card(source))
    assert rendered.height < 1300
    caption = _Caption(rendered.caption)
    assert caption.links == [PROJECT_URL]
    words = {text for text, _ in drawing["text"]}
    assert {"Сериалы", "100%", "В планах 1", "Пока нет личных оценок", "—"} <= words
    assert "Доля брошенных" not in words
    assert "Пока нет завершённых тайтлов" in words


def test_extreme_titles_and_labels_fit_measured_bounds_and_safe_caption(drawing):
    source = smoke_card().source
    long_title = "<b>НЕ РАЗМЕТКА</b> &lt; 😀 日本語 " + "Оченьдлинноеназвание" * 120
    long_genre = "Триллер" + "曲" * 120
    source = replace(source, profile="<Профиль> & " + "Я" * 110, titles=tuple(replace(
        item, title=long_title,
        genres=tuple(long_genre if tag == "Триллер" else tag for tag in item.genres),
    ) for item in source.titles))
    rendered = render_taste_card(build_taste_card(source))
    caption = _Caption(rendered.caption)
    assert rendered.height <= MAX_HEIGHT
    assert len(caption.text.encode("utf-16-le")) // 2 <= CAPTION_LIMIT
    assert "<b>НЕ РАЗМЕТКА</b> &lt;" in caption.text
    assert all(
        left >= 0 and top >= 0 and right <= rendered.width * 2 and bottom <= rendered.height * 2
        for _, (left, top, right, bottom) in drawing["text"]
    )
    assert any(text.endswith("…") for text, _ in drawing["text"])


@pytest.mark.parametrize("lines", [1, 2])
def test_comparison_title_and_marker_centers_with_real_font(drawing, lines):
    card = smoke_card()
    if lines == 1:
        card = replace(card, above=replace(card.above, title=replace(card.above.title, title="Короткое имя")))
    render_taste_card(card)
    entries = drawing["text"]
    heading = _bbox(drawing, "Расхождения оценок по тайтлам")
    profile = _bbox(drawing, "Профиль")
    shikimori = _bbox(drawing, "Shikimori")
    assert heading[2] < profile[0] and profile[2] < shikimori[0]
    legend_dots = [dot for dot in drawing["dots"] if dot[0] in (812, 967) and dot[2] == 9]
    assert len(legend_dots) == 2
    for (_, y, *_), legend in zip(legend_dots, (profile, shikimori), strict=True):
        assert _center(legend) == pytest.approx(y, abs=0.5)

    markers = [dot for dot in drawing["dots"] if dot[2] == 24]
    assert len(markers) == 4
    first_y, next_y = markers[0][1], markers[2][1]
    divider = (first_y + next_y) / 2
    title_rows = [
        box for _, box in entries
        if box[0] == heading[0] and max(heading[3], profile[3], shikimori[3]) < box[1] < divider * 2
    ]
    assert len(title_rows) == lines
    assert _ink_center(title_rows) == pytest.approx(first_y, abs=0.5)
    assert min(box[1] for box in title_rows) - max(heading[3], profile[3], shikimori[3]) >= 26 * 2
    if lines == 2:
        assert title_rows[1][1] > title_rows[0][3]
    for x, y, *_ in markers:
        [(left, top, right, bottom)] = [
            box for _, box in entries if abs((box[0] + box[2]) / 4 - x) <= 0.5 and abs(_center(box) - y) <= 0.5
        ]
        assert max(x - left / 2, right / 2 - x, y - top / 2, bottom / 2 - y) < 24


def test_dropping_explanation_and_example_have_real_padding(drawing):
    render_taste_card(smoke_card())
    entries = drawing["text"]
    heading = next(box for text, box in entries if text == "Что доводилось бросать чаще")
    panel_end = next(end for start, end in drawing["panels"] if start <= heading[1] < end)
    explanation = next(box for text, box in entries if text == "Среди завершённых и брошенных тайтлов")
    first = next(box for text, box in entries if text == "10 из 20")
    example = next(box for text, box in entries if text.startswith("Пример · Хроники"))
    assert heading[1] >= explanation[3] + 14 * 2
    assert first[1] >= explanation[3] + 32 * 2
    assert panel_end - example[3] >= 16 * 2


def test_degradation_keeps_both_comparisons_and_links_only_shown_examples(drawing, monkeypatch):
    card = smoke_card()
    monkeypatch.setattr("taste_card_render.MAX_HEIGHT", 2330)
    rendered = render_taste_card(card)
    links = _Caption(rendered.caption).links
    assert rendered.height <= 2330
    assert links[:2] == [card.above.title.url, card.below.title.url]
    assert (card.dropping.pattern.example.url in links) == any(
        text.startswith("Пример ·") for text, _ in drawing["text"]
    )
    assert links[-1] == PROJECT_URL


def test_unreadable_font_is_a_typed_local_error(monkeypatch):
    def unreadable_font(*args, **kwargs):
        raise OSError("font")

    monkeypatch.setattr("PIL.ImageFont.truetype", unreadable_font)
    with pytest.raises(TasteRenderError, match="local_render"):
        render_taste_card(smoke_card())


def test_missing_packaged_font_in_requested_resource_root_is_a_typed_local_error(tmp_path):
    assets = tmp_path / "assets" / "taste-card"
    assets.mkdir(parents=True)
    for name in ("repository-qr.png", "logo.png"):
        copyfile(RESOURCE_ROOT / "assets" / "taste-card" / name, assets / name)
    with pytest.raises(TasteRenderError, match="local_render"):
        render_taste_card(smoke_card(), resource_root=tmp_path)


def test_transparent_or_invalid_avatar_uses_logo_and_partial_alpha_is_composited():
    card = smoke_card()

    def png(color):
        output = BytesIO()
        Image.new("RGBA", (160, 160), color).save(output, format="PNG")
        return output.getvalue()

    baseline = render_taste_card(card).image
    assert render_taste_card(card, avatar=png((0, 0, 0, 0))).image == baseline
    assert render_taste_card(card, avatar=b"bad image").image == baseline
    translucent = render_taste_card(card, avatar=png((100, 20, 40, 128))).image
    with Image.open(BytesIO(translucent)) as image:
        rgb = image.getpixel((1063, 120))
    assert all(abs(channel - expected) < 5 for channel, expected in zip(rgb, (177, 137, 147)))


def test_qr_keeps_verified_matrix_and_clear_cream_quiet_zone(drawing):
    path = RESOURCE_ROOT / "assets" / "taste-card" / "repository-qr.png"
    with Image.open(path) as image:
        alpha = image.convert("RGBA").getchannel("A")
    # Матрица QR, декодированная в PROJECT_URL при проверке оригинала и JPEG.
    assert sha256(alpha.tobytes()).hexdigest() == "985ecdf1331defa2313e5efd75519d5e327f0f42f0b537ca2c7034be77024db6"
    rendered = render_taste_card(smoke_card())
    with Image.open(BytesIO(rendered.image)) as image:
        x = 1148 - 222
        footer_top = rendered.height - 262
        footer = image.crop((x, footer_top, x + 246, rendered.height)).convert("L")
        ink_bounds = footer.point(lambda n: 255 if n < 100 else 0).getbbox()
        assert ink_bounds is not None
        y = footer_top + ink_bounds[1] - 24
        assert y + 246 <= rendered.height
        crop = image.crop((x, y, x + 246, y + 246)).convert("L")
        dark = crop.point(lambda n: 255 if n < 100 else 0)
        assert dark.getbbox() == alpha.getbbox() == (24, 24, 222, 222)
        # Ближайший пиксель при уменьшении в 6 раз проверяет центр каждого модуля.
        modules = (41, 41)
        assert dark.resize(modules, Image.Resampling.NEAREST).tobytes() == (
            alpha.resize(modules, Image.Resampling.NEAREST).tobytes()
        )
        assert image.getpixel((x + 10, y + 40)) == image.getpixel((x - 10, y + 40))
    assert {"Made by ShikiUpdatesBot", PROJECT_URL.removeprefix("https://")} <= {text for text, _ in drawing["text"]}


def test_unrated_outcomes_keep_actual_drop_pattern(drawing):
    source = smoke_card().source
    source = replace(source, titles=tuple(replace(title, score=None, community=None) for title in source.titles))
    rendered = render_taste_card(build_taste_card(source))
    assert rendered.height < MAX_HEIGHT
    words = {text for text, _ in drawing["text"]}
    assert {"Пока нет личных оценок", "10 из 20", "20 из 120", "50%"} <= words


def test_four_format_legend_names_and_shares_stay_inside_panel(drawing):
    source = smoke_card().source
    kinds = ("tv",) * 104 + ("movie",) * 32 + ("ova",) * 16 + ("ona",) * 8
    titles = tuple(replace(title, kind=kind) for title, kind in zip(source.titles, kinds, strict=True))
    render_taste_card(build_taste_card(replace(source, titles=titles)))
    expected = {"Сериалы": "65%", "Фильмы": "20%", "OVA": "10%", "ONA": "5%"}
    rows = {text: box for text, box in drawing["text"] if text in expected and box[0] == 310 * 2}
    assert rows.keys() == expected.keys()
    for name, label_box in rows.items():
        [(share, share_box)] = [
            (text, box) for text, box in drawing["text"]
            if text.endswith("%") and abs(_center(box) - _center(label_box)) <= 0.5 and label_box[2] < box[0] < 580 * 2
        ]
        assert share == expected[name]
        assert share_box[2] < 580 * 2 and share_box[3] < drawing["panels"][1][1]
    ring_y = next(y for x, y, radius, *_ in drawing["dots"] if x == 168 and radius == 56)
    centers = sorted(_center(box) for box in rows.values())
    assert (centers[0] + centers[-1]) / 2 == pytest.approx(ring_y, abs=0.5)


def test_neutral_ratings_and_outcomes_fit_compact_sections(drawing):
    source = smoke_card().source
    source = replace(source, titles=tuple(replace(title, score=7, status="completed", community=Fraction(7))
                                         for title in source.titles))
    rendered = render_taste_card(build_taste_card(source))
    assert rendered.height < 2080
    words = " ".join(text for text, _ in drawing["text"])
    assert "Заметных расхождений нет" in words
    assert _bbox(drawing, "Расхождения оценок")
    assert "Заметной разницы между группами нет" in words
    assert "Направление не выделяется" in words


def test_footer_reports_partial_coverage_without_using_the_global_cache_date():
    source = smoke_card().source
    source = replace(source, synced_at=None, excluded=1, titles=tuple(replace(
        title, genres=() if 11 <= title.id <= 20 else title.genres,
        themes=() if title.id <= 15 else title.themes,
        year=None if 11 <= title.id <= 16 else title.year,
    ) for title in source.titles))
    notes = "\n".join(_footer_notes(build_taste_card(source)))
    assert "Оценено 112. Рейтинг Shikimori — у 94 из них." in notes
    assert "жанры 102/112 · темы 97/112 · годы 106/112" in notes
    assert "жанры 110/120 · темы 105/120" in notes
    assert "непригодных записей 1" in notes and "Дата списка неизвестна" in notes
    assert "тип не определён у 0" not in notes and "UTC" in notes


@pytest.mark.parametrize(("category", "completed", "rating", "mean"), [
    ("anime", "Просмотрено", 7, "7,5"),
    ("manga", "Прочитано", None, "—"),
])
def test_summary_baselines_and_avatar_frame_align_with_panels(drawing, category, completed, rating, mean):
    source = smoke_card(category).source
    first, second = source.titles[:2]
    titles = (replace(first, status="completed", score=rating), replace(
        second, status="dropped", score=8 if rating else None,
    ))
    render_taste_card(build_taste_card(replace(source, titles=titles)))
    baselines = drawing["baselines"]
    assert [text for text, _ in baselines[::2]] == ["2", "1", "1", mean]
    assert [text for text, _ in baselines[1::2]] == ["В списке", completed, "Брошено", "Средний балл"]
    assert len({y for _, y in baselines[::2]}) == 1
    assert len({y for _, y in baselines[1::2]}) == 1
    assert max(_bbox(drawing, value)[3] for value in ("2", "1", mean)) < min(
        _bbox(drawing, label)[1] for label in ("В списке", completed, "Брошено", "Средний балл")
    )
    frame = next(box for box in drawing["boxes"] if box[1] == 32)
    overview = next(box for box in drawing["boxes"] if box[1] == 233)
    assert frame[2] == overview[2] == 1148


@pytest.mark.parametrize("rating", [None, 7])
def test_single_format_is_one_full_ring_and_centered_key(drawing, rating):
    source = smoke_card("manga").source
    record = replace(source.titles[0], kind="manga", status="planned" if rating is None else "completed",
                     score=rating)
    rendered = render_taste_card(build_taste_card(replace(source, titles=(record,))))
    x, y, _, *_ = next(dot for dot in drawing["dots"] if dot[2] == 56)
    name = _bbox(drawing, "Манга")
    assert _bbox(drawing, "Жанры прочитанного")
    [share] = [box for text, box in drawing["text"] if text == "100%" and box[2] < 580 * 2]
    assert _center(name) == pytest.approx(y, abs=0.5)
    assert _center(share) == pytest.approx(y, abs=0.5)
    assert sum(box[0] == 279 and box[2] == 299 for box in drawing["boxes"]) == 1
    with Image.open(BytesIO(rendered.image)) as image:
        points = [image.getpixel(point) for point in ((x - 70, y), (x + 70, y), (x, y - 70), (x, y + 70))]
        assert len(set(points)) == 1 and max(points[0]) < 140
        assert min(image.getpixel((x, y))) > 245


def test_genre_preference_histogram_and_status_marks_align(drawing):
    card = smoke_card()
    render_taste_card(card)
    boxes = drawing["boxes"]
    for label, count in card.overview.genres:
        [bar] = [box for box in boxes if box[0] == 397 and box[2] == 804
                 and box[4] == "#ECE8E2" and abs((box[1] + box[3]) / 2 - _center(_bbox(drawing, label))) <= 0.5]
        center = (bar[1] + bar[3]) / 2
        assert len([box for _, box in drawing["text"] if abs(_center(box) - center) <= 0.5]) == 3
    for preference in (card.preferences.higher, card.preferences.lower):
        [track] = [box for box in boxes if box[0] == 398 and box[2] == 789 and box[4] == "#ECE8E2"
                   and any(text == preference.group.label and abs(_center(ink) - (box[1] + box[3]) / 2) <= 0.5
                           for text, ink in drawing["text"])]
        center = (track[1] + track[3]) / 2
        assert len([box for _, box in drawing["text"] if abs(_center(box) - center) <= 0.5]) == 3
        assert any("оцен" in text and _center(box) > center and _center(box) < center + 40
                   for text, box in drawing["text"])
    for text in ("Просмотрено 100", "Смотрю 10", "Пересматриваю 10", "В планах 10", "Отложено 10", "Брошено 20"):
        ink = _bbox(drawing, text)
        [mark] = [box for box in boxes if box[2] - box[0] == 18 and box[2] == ink[0] / 2 - 9
                  and abs((box[1] + box[3]) / 2 - _center(ink)) <= 0.5]
        assert mark[3] - mark[1] == 18
    start, end = drawing["panels"][2]
    for score in range(1, 11):
        center_x = 694 + 42 * (score - 0.5)
        [ink] = [box for text, box in drawing["text"] if text == str(score)
                 and abs((box[0] + box[2]) / 4 - center_x) <= 0.5 and start + 400 < box[1] < end]
        assert ink[3] < end


@pytest.mark.parametrize(("count", "percentage"), [(0, "0%"), (1, "0,7%"), (140, "100%")])
def test_compact_drop_readout_centers_and_point_uses_exact_ratio(drawing, count, percentage):
    source = smoke_card().source
    records = tuple(replace(title, score=None, status="dropped" if i < count else "completed")
                    for i, title in enumerate(source.titles[:140]))
    render_taste_card(build_taste_card(replace(source, titles=records)))
    heading = _bbox(drawing, "Доля брошенных")
    axis_x, axis_y, *_ = next(dot for dot in drawing["dots"] if dot[2:4] == (9, "#A3382C"))
    assert axis_x == 90 + round(1020 * Fraction(count, 140))
    percentage_box = next(box for text, box in drawing["text"] if text == percentage
                          and box[3] < axis_y * 2 and box[1] >= heading[1] - 50)
    count_box = _bbox(drawing, f"{count} из 140")
    assert heading[2] < percentage_box[0]
    assert count_box[0] - percentage_box[2] >= 28 * 2
    assert count_box[3] < axis_y * 2
    for box in (percentage_box, count_box):
        assert _center(box) == pytest.approx(_center(heading), abs=0.5)
    assert any(text == "0%" and box[0] == 180 and box[1] > axis_y * 2 for text, box in drawing["text"])
    assert any(text == "100%" and box[2] == 2220 and box[1] > axis_y * 2 for text, box in drawing["text"])


@pytest.mark.parametrize(("state", "label"), [
    ("insufficient", "Для сравнения групп мало данных"),
    ("neutral", "Направление не выделяется"),
])
def test_compact_drop_labels_have_visible_gap_and_bottom_padding(drawing, state, label):
    source = smoke_card().source
    records = tuple(replace(title, score=None, status="dropped" if i < 5 else "completed")
                    for i, title in enumerate(source.titles[:10]))
    card = build_taste_card(replace(source, titles=records))
    render_taste_card(replace(card, dropping=replace(card.dropping, state=state)))

    status = _bbox(drawing, label)
    heading = _bbox(drawing, "Доля брошенных")
    panel_start, panel_end = next((top, end) for top, end in drawing["panels"] if top < heading[1] < end)
    labels = {"0%", "100%", "Среди завершённых и брошенных тайтлов"}
    legend_boxes = [box for text, box in drawing["text"] if text in labels and panel_start < box[1] < status[1]]
    assert len(legend_boxes) == len(labels)
    assert status[1] - max(box[3] for box in legend_boxes) >= 14 * 2
    assert panel_end - status[3] >= 16 * 2


@pytest.mark.parametrize("era", [False, True], ids=["format", "decade"])
def test_rare_group_share_or_calendar_position_and_example(drawing, era):
    source = smoke_card().source
    years = [1978] * 4 + [1994] + [2021] * 19 + [None] * 6
    name = "Необыкновенно длинная история о странствиях среди звёзд и таинственных миров незнакомой галактики"
    records = tuple(replace(
        title, kind="ova" if not era and i in (4, 5) else "tv", score=7, community=None,
        year=2021 if not era and i == 4 else year, title=name if i == 4 else title.title, status="completed",
    ) for i, (title, year) in enumerate(zip(source.titles[:30], years, strict=True)))
    card = build_taste_card(replace(source, titles=records))
    rendered = render_taste_card(card)
    heading = _bbox(drawing, "Редкое десятилетие" if era else "Редкий формат")
    group = next(box for text, box in drawing["text"]
                 if text == ("1990-е" if era else "OVA") and box[0] == heading[0] and box[1] > heading[3])
    sample = [_bbox(drawing, "1 из 24 оценённых" if era else "2 из 30 оценённых")]
    if era:
        sample.append(_bbox(drawing, "с известным годом"))
        mark = next(dot for dot in drawing["dots"] if dot[2:4] == (9, "#234659") and dot[1] > heading[3] / 2)
        assert mark[0] == 132 + round(936 * Fraction(1990 - 1970, 2020 - 1970))
        assert {"1970-е", "1980-е", "1990-е", "2000-е", "2010-е", "2020-е"} <= {
            text for text, _ in drawing["text"]
        }
    else:
        sample_y = max(box[3] for box in sample) / 2
        [track] = [box for box in drawing["boxes"] if box[0] == 78 and box[2] == 984 and box[1] > sample_y]
        [fill] = [box for box in drawing["boxes"] if box[0:2] == track[0:2] and box[4] == "#41647B"]
        assert fill[2] - fill[0] == round((track[2] - track[0]) * Fraction(2, 30))
    assert _center(group) == pytest.approx(_ink_center(sample), abs=0.5)
    years_label = _bbox(drawing, "Годы выпуска оценённых тайтлов")
    assert _center(years_label) == pytest.approx(_center(_bbox(drawing, "1978–2021")), abs=0.5)
    example = _bbox(drawing, "Пример")
    name_lines = [box for _, box in drawing["text"] if box[0] == 224 * 2]
    assert len(name_lines) == 2 and name_lines[0][3] < name_lines[1][1]
    assert _center(example) == pytest.approx(_ink_center(name_lines), abs=0.5)
    assert _Caption(rendered.caption).links == [records[4].url, PROJECT_URL]
