# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Локальная карточка статистики и её подпись."""

from collections.abc import Iterable
from dataclasses import (
    dataclass,
    replace,
)
from datetime import (
    datetime,
    timezone,
)
from fractions import Fraction
from html import escape
from io import BytesIO
from math import ceil
from pathlib import Path

from PIL import (
    Image,
    ImageDraw,
    ImageFont,
    ImageOps,
)

from report_plan import (
    QUARTER_PHOTO_FILENAME,
    QUARTER_PHOTO_MAX_BYTES,
)
from runtime import RESOURCE_ROOT
from taste_card import (
    CATEGORY_LABELS,
    QuarterCard,
    TasteCard,
    TasteInput,
    TasteTitle,
    build_taste_card,
)
from utils import (
    quarter_label,
    russian_count_word,
)

WIDTH = 1200
MAX_HEIGHT = 2400
MAX_BYTES = 5 * 1024 * 1024
CAPTION_LIMIT = 950
FONT_NAME = "NotoSansCJKjp-Regular.otf"
PROJECT_ADDRESS = "github.com/WorgaNomoR/ShikiUpdatesBot"
PROJECT_URL = "https://" + PROJECT_ADDRESS

_BG, _PAPER, _INK, _MUTED = "#FBF0E0", "#FFFFFF", "#101817", "#6A5C50"
_LINE, _TRACK = "#E1D5C6", "#ECE8E2"
_BLUE, _DARK_BLUE, _RED = "#41647B", "#234659", "#A3382C"
_SAND, _SLATE = "#AA8D67", "#779197"
_FORMAT_COLORS = (_BLUE, _SAND, _SLATE, "#565968")
_STATUS_COLORS = (_BLUE, _SLATE, "#57576F", "#C6AA83", "#736762", "#AD493D")
_LEFT, _RIGHT, _TEXT_LEFT, _TEXT_RIGHT = 52, 1148, 78, 1122
_PANEL_GAP = 12
_AXIS_LABELS = {"genre": "Жанр", "theme": "Тема", "format": "Формат"}
_AXIS_HEADINGS = {
    "genre": "Средние оценки по жанрам",
    "theme": "Средние оценки по темам",
    "format": "Средние оценки по форматам",
}


class TasteRenderError(ValueError):
    """Локальный макет или ресурсы не позволяют сформировать фото."""


@dataclass(frozen=True)
class RenderedTasteCard:
    """Замороженная пара фото и подписи до первой попытки Telegram."""

    image: bytes
    caption: str
    width: int
    height: int
    filename: str = "profile-statistics.jpg"


@dataclass(frozen=True)
class _Layout:
    rare_example: bool = True
    two_line_titles: bool = True
    drop_example: bool = True
    years: bool = True


def _number(value: Fraction | int, *, signed: bool = False, compact: bool = False) -> str:
    label = format(float(value), "+.1f" if signed else ".1f").replace(".", ",").replace("-", "−")
    return label.removesuffix(",0") if compact else label


def _percent(value: Fraction) -> str:
    if 0 < value < Fraction(1, 1000):
        return "<0,1%"
    return _number(value * 100, compact=True) + "%"


def _utf16(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _short(value: str, budget: int) -> str:
    """Сократить подпись ссылки, не разрывая Unicode-символ."""
    if _utf16(value) <= budget:
        return value
    result = []
    used = 0
    for char in value:
        size = _utf16(char)
        if used + size > budget - 1:
            break
        result.append(char)
        used += size
    return "".join(result).rstrip() + "…"


def caption_for(examples: Iterable[TasteTitle]) -> str:
    """Включить проект и только действительно показанные примеры."""
    unique = {}
    for title in examples:
        unique.setdefault(title.id, title)
    link = f'<a href="{PROJECT_URL}">ShikiUpdatesBot на GitHub</a>'
    if not unique:
        return link
    lines = ["Тайтлы из карточки:"]
    visible = [*lines, "", "ShikiUpdatesBot на GitHub"]
    for index, title in enumerate(tuple(unique.values())[:6], 1):
        suffix = " · брошено" if title.status == "dropped" else ""
        label = _short(title.title, 90)
        lines.append(f'{index}. <a href="{escape(title.url, quote=True)}">{escape(label)}</a>{suffix}')
        visible.append(f"{index}. {label}{suffix}")
    if _utf16("\n".join(visible)) > CAPTION_LIMIT:
        raise TasteRenderError("caption_limit")
    return "\n".join((*lines, "", link))


def _footer_notes(card: TasteCard) -> tuple[str, ...]:
    source = card.source
    notes = []
    if card.rated:
        sample = f"Оценено {card.rated}."
        if card.paired < card.rated:
            sample += f" Рейтинг Shikimori — у {card.paired} из них."
        notes.append(sample)
        if card.paired:
            notes.append("Рейтинги Shikimori могут быть старше списка.")
        missing = [
            f"{label} {count}/{card.rated}"
            for label, count in zip(
                ("жанры", "темы", "годы"), (*card.preferences.coverage[:2], len(card.diversity.years)),
            )
            if count < card.rated
        ]
        if missing:
            notes.append("Данные об оценённых: " + " · ".join(missing) + ".")
    drop = card.dropping
    if drop.pattern:
        missing = [
            f"{label} {count}/{drop.total}"
            for label, count in zip(("жанры", "темы"), drop.coverage)
            if count < drop.total
        ]
        if missing:
            notes.append("Данные о завершённых и брошенных: " + " · ".join(missing) + ".")
    gaps = []
    if source.unresolved:
        gaps.append(f"тип не определён у {source.unresolved}")
    if source.excluded:
        gaps.append(f"непригодных записей {source.excluded}")
    if gaps:
        notes.append("В исходном списке: " + " · ".join(gaps) + ".")
    notes.append("Только тайтлы из текущего списка.")
    generated = source.generated_at
    synced = source.synced_at
    if synced is None:
        notes.append(f"Дата списка неизвестна · создано {generated:%d.%m.%Y %H:%M} UTC.")
    elif synced.date() == generated.date():
        notes.append(f"{generated:%d.%m.%Y} UTC · список проверен в {synced:%H:%M}, создано в {generated:%H:%M}.")
    else:
        notes.append(f"Список проверен {synced:%d.%m.%Y %H:%M} · создано {generated:%d.%m.%Y %H:%M} UTC.")
    return tuple(notes)


class _Canvas:
    """Рисование в масштабе 2× с одинаковым измерением и выводом глифов."""

    def __init__(self, font_path: Path):
        self.image = Image.new("RGB", (1, 1))
        self.draw = ImageDraw.Draw(self.image)
        self.font_path = font_path
        self.fonts = {}
        self.examples = []

    def allocate(self, height: int) -> None:
        """Выделить только холст уже измеренной высоты."""
        self.image = Image.new("RGB", (WIDTH * 2, height * 2), _BG)
        self.draw = ImageDraw.Draw(self.image)
        self.examples.clear()

    def font(self, size):
        if size not in self.fonts:
            self.fonts[size] = ImageFont.truetype(
                str(self.font_path), size * 2, layout_engine=ImageFont.Layout.BASIC,
            )
        return self.fonts[size]

    def bounds(self, text, size, bold=False, *, anchor="lt"):
        return self.draw.textbbox((0, 0), text, font=self.font(size), anchor=anchor, stroke_width=int(bold))

    def width(self, text, size, bold=False):
        left, _, right, _ = self.bounds(text, size, bold)
        return (right - left) / 2

    def height(self, text, size, bold=False):
        _, top, _, bottom = self.bounds(text, size, bold)
        return (bottom - top) / 2

    def _prefix(self, text, size, width, *, bold=False, suffix=""):
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if self.width(text[:middle].rstrip() + suffix, size, bold) <= width:
                low = middle
            else:
                high = middle - 1
        return low

    def wrap(self, text, size, width, lines, *, bold=False):
        result = []
        for index in range(lines):
            if self.width(text, size, bold) <= width:
                result.append(text)
                break
            last = index == lines - 1
            suffix = "…" if last else ""
            cut = self._prefix(text, size, width, bold=bold, suffix=suffix)
            if not last:
                space = text.rfind(" ", 0, cut + 1)
                if space > cut * 0.65:
                    cut = space
            result.append(text[:cut].rstrip() + suffix)
            text = text[cut:].lstrip()
        return result

    def text(
        self, x, y, text, size=34, color=_INK, *,
        align="left", bold=False, width=None, middle=False, baseline=False,
    ):
        if width is not None and self.width(text, size, bold) > width:
            text = self.wrap(text, size, width, 1, bold=bold)[0]
        anchor = "ls" if baseline else "lt"
        left, top, right, bottom = self.bounds(text, size, bold, anchor=anchor)
        height = (bottom - top) / 2
        x_offset = left if align == "left" else right if align == "right" else (left + right) / 2
        if middle:
            y -= height / 2
        y_offset = 0 if baseline else top
        self.draw.text(
            (round(x * 2 - x_offset), round(y * 2 - y_offset)), text, font=self.font(size), fill=color,
            anchor=anchor, stroke_width=int(bold), stroke_fill=color,
        )
        return y + (bottom / 2 if baseline else height)

    def block_height(self, lines, size, bold=False):
        return sum(self.height(line, size, bold) for line in lines) + 4 * (len(lines) - 1)

    def centered_block(self, x, center, lines, size, color=_INK, *, align="left", bold=False):
        top = center - self.block_height(lines, size, bold) / 2
        for line in lines:
            top = self.text(x, top, line, size, color, align=align, bold=bold) + 4

    def box(self, left, top, right, bottom, color, radius=0, outline=None):
        if right <= left or bottom <= top:
            return
        self.draw.rounded_rectangle(
            (left * 2, top * 2, right * 2 - 1, bottom * 2 - 1),
            radius=radius * 2, fill=color, outline=outline, width=2,
        )

    def dot(self, x, y, radius, fill, outline=None):
        self.draw.ellipse(
            ((x - radius) * 2, (y - radius) * 2, (x + radius) * 2, (y + radius) * 2),
            fill=fill, outline=outline, width=4,
        )

    def panel(self, y, end, left=_LEFT, right=_RIGHT):
        self.box(left, y, right, end, _PAPER, 22, _LINE)

    def bar(self, left, right, y, ratio, color, height=14):
        self.box(left, y, right, y + height, _TRACK, height // 2)
        fill = round((right - left) * ratio)
        if ratio:
            fill = max(1, fill)
            self.box(left, y, left + fill, y + height, color, min(height // 2, fill // 2))

    def header(self, card, statuses):
        source = card.source
        self.text(52, 31, f"{CATEGORY_LABELS[source.category]} · За всё время", 37, _DARK_BLUE, bold=True)
        self.text(52, 88, "Статистика профиля", 76, bold=True, width=889)
        self.text(52, 184, f"{source.profile} в Shikimori", 35, _MUTED, width=889)
        baseline = card.preferences.baseline
        return self.summary((
            ("В списке", len(source.titles)), (statuses[0], card.overview.statuses[0]),
            ("Брошено", card.dropping.dropped), ("Средний балл", _number(baseline) if baseline else "—"),
        ))

    def summary(self, columns):
        self.panel(233, 361)
        for i, (label, value) in enumerate(columns):
            left = _TEXT_LEFT + i * 270
            if i:
                self.box(left - 17, 255, left - 16, 338, _LINE)
            self.text(left, 297, str(value), 57, _RED if label == "Брошено" and value else _DARK_BLUE,
                      bold=True, width=248, baseline=True)
            self.text(left, 337, label, 32, width=250, baseline=True)
        return 361 + _PANEL_GAP

    def charts(self, y, card):
        formats = card.overview.formats
        end = y + (264 if card.rated else 252)
        self.panel(y, end, _LEFT, 580)
        self.panel(y, end, 602, _RIGHT)
        self.text(78, y + 22, "Форматы", 42, bold=True)
        self.text(628, y + 22, "Личные оценки", 42, bold=True)
        total = len(card.source.titles)
        center = (y + 72 + end) // 2
        start = 0
        for index, ((label, count), color) in enumerate(zip(formats, _FORMAT_COLORS)):
            finish = start + count
            self.draw.pieslice(
                (164, (center - 86) * 2, 508, (center + 86) * 2),
                start=360 * start / total - 90, end=360 * finish / total - 90, fill=color,
            )
            start = finish
            row = center + (2 * index + 1 - len(formats)) * 21
            self.box(279, row - 10, 299, row + 10, color, 4)
            self.text(310, row, label, 33, width=148, middle=True)
            self.text(552, row, _percent(Fraction(count, total)), 31, _DARK_BLUE,
                      align="right", width=94, middle=True)
        self.dot(168, center, 56, _PAPER)
        if not card.rated:
            self.text(628, center, "Пока нет личных оценок", 35, _MUTED, width=494, middle=True)
            return end + _PANEL_GAP

        top, bottom, left, step = y + 100, y + 211, 694, 42
        maximum = max(card.histogram)
        ceiling = (maximum + 4) // 5 * 5
        for count in (0, ceiling // 2, ceiling):
            level = bottom - round((bottom - top) * count / ceiling)
            self.box(left, level, left + step * 10, level + 1, _LINE)
            if count:
                self.text(left - 5, level, str(count), 21, _MUTED, align="right", middle=True, width=64)
        for index, count in enumerate(card.histogram):
            x = left + step * index
            if count:
                height = max(1, round((bottom - top) * count / ceiling))
                self.box(x + 6, bottom - height, x + 36, bottom, _RED if index < 4 else _BLUE, 3)
            self.text(x + step / 2, y + 229, str(index + 1), 29, _MUTED, align="center")
        return end + _PANEL_GAP

    def statuses(self, y, card, labels):
        rows = [(count, label, color) for count, label, color in zip(
            card.overview.statuses, labels, _STATUS_COLORS,
        ) if count]
        end = y + 108 + 42 * ((len(rows) + 2) // 3)
        self.panel(y, end)
        self.text(_TEXT_LEFT, y + 21, "Что в списке", 42, bold=True)
        seen = 0
        for i, (count, label, color) in enumerate(rows):
            left = _TEXT_LEFT + round(1044 * seen / len(card.source.titles))
            seen += count
            right = _TEXT_LEFT + round(1044 * seen / len(card.source.titles))
            self.box(left, y + 77, right, y + 94, color)
            x, center = _TEXT_LEFT + 351 * (i % 3), y + 121 + 42 * (i // 3)
            self.box(x, center - 9, x + 18, center + 9, color, 3)
            self.text(x + 27, center, f"{label} {count}", 32, width=314, middle=True)
        return end + _PANEL_GAP

    def _single(self, y, title, detail):
        heading_size = 39
        heading_width = 500
        detail_width = _TEXT_RIGHT - _TEXT_LEFT - heading_width - 18
        title = self.wrap(title, heading_size, heading_width, 2, bold=True)
        detail = self.wrap(detail, 32, detail_width, 2)
        height = ceil(max(self.block_height(title, heading_size, True), self.block_height(detail, 32)))
        end = y + height + 44
        self.panel(y, end)
        center = y + 22 + height / 2
        self.centered_block(_TEXT_LEFT, center, title, heading_size, bold=True)
        self.centered_block(_TEXT_RIGHT, center, detail, 32, _MUTED, align="right")
        return end + _PANEL_GAP

    def genres(self, y, category, total, genres, known_genres):
        title = "Жанры просмотренного" if category == "anime" else "Жанры прочитанного"
        coverage = f"Жанры известны у {known_genres} из {total} тайтлов"
        if not genres:
            return self._single(y, title, coverage if total else "Пока нет завершённых тайтлов")
        end = y + 72 + 39 * len(genres)
        self.panel(y, end)
        self.text(_TEXT_LEFT, y + 36, title, 39, bold=True, width=505, middle=True)
        overlap = "У тайтла может быть несколько жанров"
        if known_genres < total:
            self.text(_TEXT_RIGHT, y + 25, coverage, 23, _MUTED, align="right", width=525, middle=True)
            self.text(_TEXT_RIGHT, y + 49, overlap, 23, _MUTED, align="right", width=525, middle=True)
        else:
            self.text(_TEXT_RIGHT, y + 36, overlap, 25, _MUTED, align="right", width=525, middle=True)
        for index, (label, count) in enumerate(genres):
            center = y + 76 + index * 39
            ratio = Fraction(count, known_genres)
            self.text(_TEXT_LEFT, center, label, 34, bold=True, width=296, middle=True)
            self.bar(397, 804, center - 7, ratio, _BLUE)
            unit = russian_count_word(count, "тайтл", "тайтла", "тайтлов")
            self.text(997, center, f"{count} {unit}", 28, _MUTED, align="right", width=183, middle=True)
            self.text(_TEXT_RIGHT, center, _percent(ratio), 33, _DARK_BLUE, bold=True,
                      align="right", width=119, middle=True)
        return end + _PANEL_GAP

    def preferences(self, y, card):
        data = card.preferences
        rows = tuple(row for row in (data.higher, data.lower) if row is not None)
        if not rows:
            message = ("Заметной разницы между группами нет" if data.state == "neutral"
                       else "Пока мало оценок для сравнения")
            return self._single(y, "Предпочтения", message) if card.rated else y
        axes = {row.group.axis for row in rows}
        heading = _AXIS_HEADINGS[next(iter(axes))] if len(axes) == 1 else "Предпочтения профиля"
        end = y + 74 + 65 * len(rows)
        self.panel(y, end)
        self.text(_TEXT_LEFT, y + 39, heading, 40, bold=True, width=638, middle=True)
        self.text(_TEXT_RIGHT, y + 39, "Средний балл профиля " + _number(data.baseline),
                  28, _MUTED, align="right", width=404, middle=True)
        left, right = 398, 789
        reference = left + round((right - left) * (data.baseline - 1) / 9)
        for index, item in enumerate(rows):
            center = y + 82 + index * 65
            color = _DARK_BLUE if item.delta > 0 else _RED
            self.text(_TEXT_LEFT, center, item.group.label, 39, bold=True, width=296, middle=True)
            count = len(item.group.titles)
            label = f"{count} {russian_count_word(count, 'оценка', 'оценки', 'оценок')}"
            if len(axes) > 1:
                label = f"{_AXIS_LABELS[item.group.axis]} · {label}"
            self.text(_TEXT_LEFT, center + 32, label, 24, _MUTED, width=296, middle=True)
            mark = left + round((right - left) * (item.mean - 1) / 9)
            self.box(left, center - 4, right, center + 4, _TRACK, 4)
            self.box(min(mark, reference), center - 5, max(mark, reference), center + 5, color, 4)
            self.box(reference, center - 16, reference + 1, center + 16, _MUTED)
            self.dot(mark, center, 7, color)
            self.text(868, center, _number(item.mean), 48, color, bold=True,
                      align="center", width=126, middle=True)
            direction = "выше" if item.delta > 0 else "ниже"
            self.text(_TEXT_RIGHT, center, f"на {_number(abs(item.delta))} {direction}",
                      31, color, align="right", width=190, middle=True)
        return end + _PANEL_GAP

    def comparison(self, y, card, lines):
        rows = tuple(row for row in (card.above, card.below) if row is not None)
        if not rows:
            messages = {
                "neutral": "Заметных расхождений нет",
                "unavailable": "Пока нет пар оценок",
                "insufficient": "Пока мало пар оценок",
            }
            return self._single(y, "Расхождения оценок", messages[card.comparison_state]) if card.rated else y

        heading = "Расхождения оценок по тайтлам"
        legend_half_height = max(9, *(self.height(label, 25) / 2 for label in ("Профиль", "Shikimori")))
        head_bottom = max(y + 21 + self.height(heading, 40, True), y + 43 + legend_half_height)
        title_rows = []
        for row in rows:
            label = ("Брошено · " if row.title.status == "dropped" else "") + row.title.title
            wrapped = self.wrap(label, 29, 470, lines)
            height = ceil(self.block_height(wrapped, 29))
            title_rows.append((row, wrapped, max(53, height)))
        top = round(head_bottom + 28)
        end = top + sum(height + 13 for _, _, height in title_rows)
        self.panel(y, end)
        self.text(_TEXT_LEFT, y + 21, heading, 40, bold=True, width=707)
        marker = "#4D5053"
        center = y + 43
        for x, label, fill, outline in (
            (812, "Профиль", marker, None), (967, "Shikimori", _PAPER, marker),
        ):
            self.dot(x, center, 9, fill, outline)
            self.text(x + 17, center, label, 25, _MUTED, middle=True)
        for index, (row, wrapped, height) in enumerate(title_rows):
            center = top + height / 2
            self.centered_block(_TEXT_LEFT, center, wrapped, 29)
            color = _DARK_BLUE if row.delta > 0 else _RED
            left, right = 591, 1006
            profile = left + round((right - left) * row.title.score / 10)
            shiki = left + round((right - left) * row.title.community / 10)
            self.box(left, center - 3, right, center + 3, _TRACK, 3)
            self.box(min(profile, shiki), center - 4, max(profile, shiki), center + 4, color, 4)
            self.dot(profile, center, 24, color)
            self.dot(shiki, center, 24, _PAPER, _MUTED)
            self.text(profile, center, str(row.title.score), 27, _PAPER, align="center", middle=True, bold=True)
            self.text(shiki, center, _number(row.title.community, compact=True), 25, _INK,
                      align="center", middle=True, bold=True)
            self.text(_TEXT_RIGHT, center, _number(row.delta, signed=True, compact=True), 35, color,
                      align="right", middle=True, bold=True, width=83)
            if index + 1 < len(title_rows):
                self.box(_TEXT_LEFT, top + height + 5, _TEXT_RIGHT, top + height + 6, _TRACK)
            top += height + 13
            self.examples.append(row.title)
        return end + _PANEL_GAP

    def dropping(self, y, card, example):
        data = card.dropping
        if not data.total:
            return y
        legend = "Среди завершённых и брошенных тайтлов"
        legend_center = y + 120
        legend_height = max(self.height("0%", 23), self.height("100%", 23), self.height(legend, 25))
        detail_top = legend_center + ceil(legend_height / 2) + 15
        if data.pattern:
            group_heading = "Что доводилось бросать чаще"
            group_center = detail_top + ceil(self.height(group_heading, 33, True)) + 25
            end = group_center + 24
            if example:
                example_label = self.wrap("Пример · " + data.pattern.example.title, 29, 1044, 1)[0]
                example_top = group_center + 26
                end = example_top + ceil(self.height(example_label, 29)) + 17
        else:
            state = "Направление не выделяется" if data.state == "neutral" else "Для сравнения групп мало данных"
            end = detail_top + ceil(self.height(state, 25)) + 17

        self.panel(y, end)
        center = y + 47
        self.text(_TEXT_LEFT, center, "Доля брошенных", 40, bold=True, middle=True)
        percentage = _percent(data.rate)
        count_label = f"{data.dropped} из {data.total}"
        count_size = 30
        percentage_right = _TEXT_RIGHT - self.width(count_label, count_size) - 32
        self.text(percentage_right, center, percentage, 47, _RED, align="right", bold=True, middle=True)
        self.text(_TEXT_RIGHT, center, count_label, count_size, _MUTED, align="right", middle=True)
        left, right, axis = _TEXT_LEFT + 12, _TEXT_RIGHT - 12, y + 96
        self.bar(left, right, axis - 4, data.rate, _RED, 8)
        self.dot(left + round((right - left) * data.rate), axis, 9, _RED)
        self.text(left, legend_center, "0%", 23, _MUTED, middle=True)
        self.text(right, legend_center, "100%", 23, _MUTED, align="right", middle=True)
        self.text(WIDTH / 2, legend_center, legend, 25, _MUTED, align="center", middle=True)

        if data.pattern:
            pattern = data.pattern
            self.text(_TEXT_LEFT, detail_top, group_heading, 33, bold=True)
            total = len(pattern.group.titles)
            ratio = Fraction(pattern.dropped, total)
            center = group_center
            self.text(_TEXT_LEFT, center, pattern.group.label, 35, bold=True, width=283, middle=True)
            self.bar(379, 795, center - 8, ratio, _RED, 16)
            self.text(969, center, f"{pattern.dropped} из {total}", 31, _MUTED,
                      align="right", width=161, middle=True)
            self.text(_TEXT_RIGHT, center, _percent(ratio), 39, _RED,
                      bold=True, align="right", width=143, middle=True)
            if example:
                self.text(_TEXT_LEFT, example_top, example_label, 29, _MUTED)
                self.examples.append(pattern.example)
        else:
            self.text(_TEXT_LEFT, detail_top, state, 25, _MUTED)
        return end + _PANEL_GAP

    def decade_axis(self, center, years, decade):
        first, last = years[0] // 10 * 10, years[-1] // 10 * 10
        left, right = _TEXT_LEFT + 54, _TEXT_RIGHT - 54
        self.box(left, center - 2, right, center + 2, _LINE, 2)
        selected = left + round((right - left) * Fraction(decade - first, last - first))
        ticks = range(first, last + 1, 10) if last - first <= 70 else sorted({first, decade, last})
        for tick in ticks:
            x = left + round((right - left) * Fraction(tick - first, last - first))
            active = tick == decade
            color = _DARK_BLUE if active else _MUTED
            self.dot(x, center, 9 if active else 4, color)
            if active or abs(x - selected) >= 105:
                self.text(x, center + 21, f"{tick}-е", 25, color,
                          align="center", middle=True, bold=active)

    def diversity(self, y, card, options):
        data = card.diversity
        release_span = ""
        if data.years:
            first, last = data.years[0], data.years[-1]
            release_span = str(first) if first == last else f"{first}–{last}"
        if options.years and release_span:
            self.panel(y, y + 66)
            self.text(_TEXT_LEFT, y + 33, "Годы выпуска оценённых тайтлов", 35,
                      bold=True, width=730, middle=True)
            self.text(_TEXT_RIGHT, y + 33, release_span, 41, _DARK_BLUE,
                      align="right", width=283, middle=True)
            y += 66 + _PANEL_GAP

        rare = data.rare
        if rare is None:
            return y

        era = rare.decade is not None
        heading = "Редкое десятилетие" if era else "Редкий формат"
        label = self.wrap(rare.label, 42, 560, 2, bold=True)
        word = russian_count_word(rare.total, "оценённого", "оценённых", "оценённых")
        sample = (f"{rare.count} из {rare.total} {word}",)
        if era:
            sample += ("с известным годом",)
        readout_height = ceil(max(self.block_height(label, 42, True), self.block_height(sample, 28)))
        center = y + 51 + readout_height / 2
        axis = y + 66 + readout_height
        example_y = axis + (43 if era else 23)
        end = example_y
        if options.rare_example:
            name = ("брошено · " if rare.example.status == "dropped" else "") + rare.example.title
            lines = self.wrap(name, 31, 875, 2 if options.two_line_titles else 1)
            example_height = ceil(max(self.height("Пример", 28), self.block_height(lines, 31)))
            end += example_height + 18
        self.panel(y, end)
        self.text(_TEXT_LEFT, y + 28, heading, 34, _MUTED, bold=True, middle=True)
        if not options.years and release_span:
            self.text(_TEXT_RIGHT, y + 28, f"Годы выпуска · {release_span}", 25, _MUTED,
                      align="right", middle=True)
        self.centered_block(_TEXT_LEFT, center, label, 42, _DARK_BLUE, bold=True)
        self.centered_block(_TEXT_RIGHT, center, sample, 28, _MUTED, align="right")
        if era:
            self.decade_axis(axis, data.years, rare.decade)
        else:
            ratio = Fraction(rare.count, rare.total)
            self.bar(_TEXT_LEFT, 984, axis - 6, ratio, _BLUE, 12)
            self.text(_TEXT_RIGHT, axis, _percent(ratio), 29, _DARK_BLUE, align="right", middle=True)
        if options.rare_example:
            example_center = example_y + example_height / 2
            self.text(_TEXT_LEFT, example_center, "Пример", 28, _MUTED, middle=True)
            self.centered_block(224, example_center, lines, 31)
            self.examples.append(rare.example)
        return end + _PANEL_GAP

    def footer(self, y, notes):
        self.box(_LEFT, y, 893, y + 1, _LINE)
        cursor = y + 13
        for note in notes:
            for line in self.wrap(note, 21, 841, 2):
                cursor = self.text(_LEFT, cursor, line, 21, _MUTED) + 5
        cursor = self.text(_LEFT, cursor + 3, "Made by ShikiUpdatesBot", 27, _DARK_BLUE, bold=True) + 10
        return self.text(_LEFT, cursor, PROJECT_ADDRESS, 29)

    def layout(self, card, options, qr_height):
        self.examples.clear()
        labels = (("Просмотрено", "Смотрю", "Пересматриваю") if card.source.category == "anime"
                  else ("Прочитано", "Читаю", "Перечитываю"))
        labels += ("В планах", "Отложено", "Брошено")
        y = self.header(card, labels)
        y = self.charts(y, card)
        y = self.statuses(y, card, labels)
        data = card.overview
        y = self.genres(y, card.source.category, data.statuses[0], data.genres, data.known_genres)
        y = self.preferences(y, card)
        y = self.comparison(y, card, 2 if options.two_line_titles else 1)
        y = self.dropping(y, card, options.drop_example)
        y = self.diversity(y, card, options)
        bottom = self.footer(y, _footer_notes(card))
        qr_top = y + 5
        # Нижнее поле уже входит в тихую зону QR. Тексту нужен свой отступ.
        return round(max(qr_top + qr_height, bottom + 16)), qr_top

    def quarter_layout(self, card, qr_height):
        period = quarter_label(card.period)
        self.text(_LEFT, 31, f"{CATEGORY_LABELS[card.category]} · {period}",
                  37, _DARK_BLUE, bold=True, width=880)
        self.text(_LEFT, 88, "Статистика квартала", 76, bold=True, width=889)
        history = ("История квартала может быть неполной · UTC" if card.partial_history
                   else "История Shikimori · UTC")
        self.text(_LEFT, 184, history, 35, _MUTED, width=889)
        completed = "Просмотрено" if card.category == "anime" else "Прочитано"
        y = self.summary((
            (completed, card.completed), ("Брошено", card.dropped), ("В планы", card.planned),
            ("Средний балл", _number(card.mean) if card.mean is not None else "—"),
        ))
        y = self.genres(y, card.category, card.completed, card.genres, card.known_genres)
        notes = (f"Оценено {card.rated} из {card.completed} завершённых.",) if card.completed else ()
        bottom = self.footer(y, notes)
        return round(max(y + qr_height + 8, bottom) + 16), y + 8

    def avatar(self, avatar, logo_path):
        size, y = 170, 35
        x = _RIGHT - size - 3
        self.box(x - 3, y - 3, x + size + 3, y + size + 3, _PAPER, 22, _LINE)
        art = None
        if avatar:
            try:
                with Image.open(BytesIO(avatar), formats=("PNG",)) as source:
                    if source.size == (160, 160):
                        art = source.convert("RGBA")
            except (OSError, ValueError):
                pass
        tile = Image.new("RGB", (size * 2, size * 2), _PAPER)
        if art is not None and art.getchannel("A").getbbox():
            art = ImageOps.fit(art, tile.size, Image.Resampling.BICUBIC)
        else:
            with Image.open(logo_path) as source:
                art = ImageOps.contain(source.convert("RGBA"), (size * 2 - 46, size * 2 - 46))
        tile.paste(art, ((tile.width - art.width) // 2, (tile.height - art.height) // 2), art.getchannel("A"))
        mask = Image.new("L", tile.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, tile.width - 1, tile.height - 1), radius=40, fill=255)
        self.image.paste(tile, (x * 2, y * 2), mask)


def _card_resources(resource_root):
    assets = resource_root / "assets" / "taste-card"
    with Image.open(assets / "repository-qr.png") as asset:
        qr = asset.convert("RGBA")
    ink = qr.getchannel("A").getbbox()
    if qr.size != (246, 246) or ink != (24, 24, 222, 222):
        raise TasteRenderError("qr_geometry")
    return _Canvas(assets / FONT_NAME), assets / "logo.png", qr, _RIGHT - ink[2]


def _encode_jpeg(canvas, height, qr, qr_x, qr_y, max_bytes, *, optimize=False):
    image = canvas.image.resize((WIDTH, height), Image.Resampling.LANCZOS)
    image.paste(qr, (qr_x, qr_y), qr)
    for quality in (92, 85, 78):
        with BytesIO() as output:
            image.save(output, format="JPEG", quality=quality, subsampling=0, optimize=optimize)
            content = output.getvalue()
        if len(content) <= max_bytes:
            return content
    raise TasteRenderError("image_size")


def render_taste_card(
    card: TasteCard, *, avatar: bytes | None = None, resource_root: Path = RESOURCE_ROOT,
) -> RenderedTasteCard:
    """Измерить макет, уместить его в лимит и собрать одну пару JPEG и HTML."""
    if not card.available:
        raise TasteRenderError("unavailable_card")
    try:
        canvas, logo, qr, qr_x = _card_resources(resource_root)
        options = _Layout()
        height, qr_y = canvas.layout(card, options, qr.height)
        # Второстепенные примеры, переносы и диапазон лет уступают место основным числам.
        for field in ("years", "two_line_titles", "rare_example", "drop_example"):
            if height <= MAX_HEIGHT:
                break
            options = replace(options, **{field: False})
            height, qr_y = canvas.layout(card, options, qr.height)
        if height > MAX_HEIGHT:
            raise TasteRenderError("image_height")
        canvas.allocate(height)
        canvas.layout(card, options, qr.height)
        canvas.avatar(avatar, logo)
        content = _encode_jpeg(canvas, height, qr, qr_x, qr_y, MAX_BYTES)
        return RenderedTasteCard(content, caption_for(canvas.examples), WIDTH, height)
    except (OSError, ValueError, OverflowError) as error:
        if isinstance(error, TasteRenderError):
            raise
        raise TasteRenderError("local_render") from error


def render_quarter_card(card: QuarterCard, *, resource_root: Path = RESOURCE_ROOT) -> RenderedTasteCard:
    """Сформировать короткое фото квартала, пригодное для хранения в плане доставки."""
    if not card.available:
        raise TasteRenderError("unavailable_card")
    try:
        canvas, logo, qr, qr_x = _card_resources(resource_root)
        height, qr_y = canvas.quarter_layout(card, qr.height)
        if height > MAX_HEIGHT:
            raise TasteRenderError("image_height")
        canvas.allocate(height)
        canvas.quarter_layout(card, qr.height)
        canvas.avatar(None, logo)
        content = _encode_jpeg(canvas, height, qr, qr_x, qr_y, QUARTER_PHOTO_MAX_BYTES, optimize=True)
        caption = f"{CATEGORY_LABELS[card.category]} · {quarter_label(card.period)}\n{PROJECT_URL}"
        return RenderedTasteCard(content, caption, WIDTH, height, QUARTER_PHOTO_FILENAME)
    except (OSError, ValueError, OverflowError) as error:
        if isinstance(error, TasteRenderError):
            raise
        raise TasteRenderError("local_render") from error


def smoke_card(category: str = "anime") -> TasteCard:
    """Условный плотный срез для проверки реальных ресурсов и frozen-рендера."""
    if category not in CATEGORY_LABELS:
        raise ValueError("taste_category")
    titles = []
    media = "animes" if category == "anime" else "mangas"
    formats = {
        "anime": ("tv", "movie", "ova", "ona"),
        "manga": ("manga", "manhwa", "manhua"),
        "ranobe": ("light_novel", "novel"),
    }[category]
    for index in range(1, 161):
        tags = ["Приключения"]
        if index <= 24:
            tags.append("Детектив")
        if 25 <= index <= 40:
            tags.append("Комедия")
        if 41 <= index <= 60:
            tags.append("Триллер")
        if 61 <= index <= 72:
            tags.append("Фэнтези")
        if index <= 100:
            status = "dropped" if index in {1, 25, *range(41, 51)} else "completed"
        elif index <= 120:
            status = "dropped" if index <= 108 else "completed"
        else:
            status = ("watching", "rewatching", "planned", "on_hold")[index % 4]
        score = 9 if index <= 24 else 5 if index <= 40 else 8
        if index <= 2:
            score = 10
        elif index == 25:
            score = 4
        name = {
            1: "Небо над городом / 眠らない街の空と海の物語、最初から最後まで",
            25: "Тетрадь странствий по тихим улицам несуществующего города",
            41: "Хроники города, который разучился спать и давно потерял своё название",
        }.get(index, f"История {index}")
        kind = formats[(index - 1) % len(formats)] if index <= 60 else formats[0]
        community = Fraction(5) if index == 1 else Fraction(8) if index == 25 else Fraction(score)
        titles.append(TasteTitle(
            index, name, f"https://shikimori.io/{media}/{index}", status, kind,
            score if index <= 112 else None, community if index <= 94 else None,
            1986 + index % 40, tuple(tags) if index <= 140 else (), ("Путешествие",),
        ))
    now = datetime(2026, 11, 23, 9, 30, tzinfo=timezone.utc)
    return build_taste_card(TasteInput("DEMO (условные данные)", category, now, now.replace(hour=8), tuple(titles)))
