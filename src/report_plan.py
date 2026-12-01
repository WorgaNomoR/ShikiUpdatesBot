# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Pure-data контракт замороженных Telegram transport units отчёта."""

from base64 import (
    b64decode,
    b64encode,
)
from copy import deepcopy
from io import BytesIO

from PIL import Image

from rich_message_schema import (
    RichMessageValidationError,
    validate_rich_payload,
)

QUARTER_PHOTO_MAX_BYTES = 256 * 1024
QUARTER_PHOTO_FILENAME = "quarter-statistics.jpg"
_MAX_PHOTO_UNITS = 3


class FrozenReportPlanError(ValueError):
    """Замороженный transport plan нельзя безопасно продолжить."""


def html_transport_unit(content: str, *, disable_preview: bool) -> dict:
    """Собрать одну ordinary HTML transport unit."""
    unit = {
        "transport": "html",
        "content": content,
        "disable_preview": disable_preview,
    }
    validate_frozen_report_units([unit])
    return unit


def rich_transport_unit(
    payload: dict,
    fallback_html: list[str],
    *,
    fallback_disable_preview: bool,
) -> dict:
    """Собрать одну rich unit с заранее замороженным ordinary fallback."""
    unit = {
        "transport": "rich",
        "content": deepcopy(payload),
        "fallback_html": list(fallback_html),
        "fallback_disable_preview": fallback_disable_preview,
    }
    validate_frozen_report_units([unit])
    return unit


def photo_transport_unit(image: bytes, caption: str) -> dict:
    """Заморозить JPEG квартальной карточки и её текстовую подпись."""
    unit = {"transport": "photo", "content": b64encode(image).decode("ascii"), "caption": caption}
    _validate_photo_unit(unit)
    return unit


def frozen_photo_bytes(unit: dict) -> bytes:
    """Декодировать ограниченный JPEG из плана."""
    content = unit.get("content")
    if not isinstance(content, str) or not 0 < len(content) <= 4 * ((QUARTER_PHOTO_MAX_BYTES + 2) // 3):
        raise FrozenReportPlanError("photo_size")
    try:
        image = b64decode(content, validate=True)
    except ValueError:
        raise FrozenReportPlanError("photo_encoding") from None
    if len(image) > QUARTER_PHOTO_MAX_BYTES or not image.startswith(b"\xff\xd8\xff") or not image.endswith(b"\xff\xd9"):
        raise FrozenReportPlanError("photo_jpeg")
    return image


def _validate_photo_unit(unit: dict, *, decode: bool = False) -> None:
    caption = unit.get("caption")
    if set(unit) != {"transport", "content", "caption"} or not isinstance(caption, str) or not caption.strip():
        raise FrozenReportPlanError("photo_unit")
    try:
        caption_length = len(caption.encode("utf-16-le")) // 2
    except UnicodeError:
        raise FrozenReportPlanError("photo_caption") from None
    if caption_length > 950:
        raise FrozenReportPlanError("photo_caption")
    image = frozen_photo_bytes(unit)
    try:
        with Image.open(BytesIO(image), formats=("JPEG",)) as jpeg:
            short, long = sorted(jpeg.size)
            if 0 < short <= long <= min(2400, 20 * short):
                if decode:
                    jpeg.load()
                return
    except (OSError, ValueError, Image.DecompressionBombError):
        raise FrozenReportPlanError("photo_jpeg") from None
    raise FrozenReportPlanError("photo_dimensions")


def _valid_html(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def validate_frozen_report_units(
    units: object, *, durable: bool = False, allow_photos: bool = False, decode_photos: bool = False,
) -> list[dict]:
    """Проверить transport/content, при импорте также декодировать пиксели.

    Для durable-планов изменяемые локальные иллюстрации запрещены.
    """
    if not isinstance(units, list):
        raise FrozenReportPlanError("units_type")
    photos = 0
    for unit in units:
        if not isinstance(unit, dict):
            raise FrozenReportPlanError("unit_type")
        transport = unit.get("transport")
        if transport == "photo" and allow_photos:
            photos += 1
            if photos > _MAX_PHOTO_UNITS:
                raise FrozenReportPlanError("photo_count")
            _validate_photo_unit(unit, decode=decode_photos)
            continue
        if photos:
            raise FrozenReportPlanError("photo_order")
        if transport == "html":
            if (
                set(unit) != {"transport", "content", "disable_preview"}
                or not _valid_html(unit.get("content"))
                or type(unit.get("disable_preview")) is not bool
            ):
                raise FrozenReportPlanError("html_unit")
            continue
        if transport == "rich":
            fallbacks = unit.get("fallback_html")
            if (
                set(unit) != {
                    "transport",
                    "content",
                    "fallback_html",
                    "fallback_disable_preview",
                }
                or not isinstance(fallbacks, list)
                or not fallbacks
                or any(not _valid_html(message) for message in fallbacks)
                or type(unit.get("fallback_disable_preview")) is not bool
            ):
                raise FrozenReportPlanError("rich_unit")
            try:
                validate_rich_payload(unit.get("content"), durable=durable)
            except RichMessageValidationError as exc:
                raise FrozenReportPlanError("rich_payload") from exc
            continue
        raise FrozenReportPlanError("transport")
    return units


def downgrade_rich_units(units: list[dict], start_unit: int) -> list[dict]:
    """Заменить текущую и оставшиеся rich units их frozen HTML fallback."""
    validate_frozen_report_units(units, allow_photos=True)
    if type(start_unit) is not int or not 0 <= start_unit < len(units):
        raise FrozenReportPlanError("progress_index")
    if units[start_unit]["transport"] != "rich":
        raise FrozenReportPlanError("unsupported_not_rich")
    downgraded = deepcopy(units[:start_unit])
    for unit in units[start_unit:]:
        if unit["transport"] != "rich":
            downgraded.append(deepcopy(unit))
            continue
        downgraded.extend(
            html_transport_unit(
                message,
                disable_preview=unit["fallback_disable_preview"],
            )
            for message in unit["fallback_html"]
        )
    validate_frozen_report_units(downgraded, allow_photos=True)
    return downgraded
