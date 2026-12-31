# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Формат откликов, сроки и компактные кнопки личной подписки."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import struct
from collections import Counter
from html import escape

from utils import _subscriber_link

FILE_NAME = "subscriber_feedback.json"
MAX_BYTES = 4 * 1024 * 1024
ADMISSION_BYTES = 3 * 1024 * 1024
WINDOW = 7 * 86400
REACTION_WAIT = 60
COMMENT_WAIT = 15 * 60
COALESCE = 10
DELIVERY_RESERVE = 25  # Оставить время на пакетное обновление, обход очереди и запрос Telegram.
COMMENT_LIMIT = 1000
TITLE_LIMIT = 200
NAME_LIMIT = 100
REACTIONS = ("🔥", "🤨", "👎")
SUMMARY_PREVIEW_LIMIT = 3
EVENT_LABELS = {
    "planned": "Добавление в планы",
    "watching": "Начало просмотра или чтения",
    "completed": "Завершение",
    "dropped": "Брошено",
    "score_set": "Оценка",
    "score_changed": "Изменение оценки",
    "broadcast": "Рассылка владельца",
}
_HEX = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_CLAIM = struct.Struct("!16sI")
_TAG_SIZE = 12


class FeedbackStateError(ValueError):
    """Файл или новое состояние откликов не прошли проверку."""


def event_key(journal_id: str, history_id: int) -> str:
    """Стабильный идентификатор события независимо от получателя и доставки."""
    return hashlib.sha256(f"history:{journal_id}:{history_id}".encode("ascii")).hexdigest()[:32]


def _signature(payload: bytes, membership: str, user_id: int) -> bytes:
    context = f"subscriber-feedback-v1:{user_id}:".encode("ascii")
    return hmac.digest(bytes.fromhex(membership), context + payload, "sha256")[:_TAG_SIZE]


def make_token(key: str, until: int, membership: str, user_id: int) -> str:
    payload = _CLAIM.pack(bytes.fromhex(key), until)
    return base64.urlsafe_b64encode(payload + _signature(payload, membership, user_id)).decode("ascii").rstrip("=")


def read_token(token: str, membership: str, user_id: int, now: int) -> tuple[str, int] | None:
    if not _TOKEN.fullmatch(token):
        return None
    try:
        raw = base64.b64decode(token + "=", altchars=b"-_", validate=True)
        payload, tag = raw[:-_TAG_SIZE], raw[-_TAG_SIZE:]
        key, until = _CLAIM.unpack(payload)
        if hmac.compare_digest(tag, _signature(payload, membership, user_id)) and now < until <= now + WINDOW:
            return key.hex(), until
    except (ValueError, binascii.Error, struct.error):
        pass
    return None


def _unique_pairs(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise FeedbackStateError("duplicate_key")
    return result


def _number(value: object, minimum: int = 0, maximum: int = 2**53 - 1) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())


def _hex(value: object) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _check_response(cid: str, row: object, until: int) -> bool:
    return (
        cid.isascii()
        and cid.isdecimal()
        and cid[0] != "0"
        and len(cid) <= 16
        and _number(int(cid), 1)
        and isinstance(row, dict)
        and set(row) - {"input_until", "input_update"} == {"emoji", "name", "text", "until", "ready", "prompt", "membership"}
        and _number(row["emoji"], 0, len(REACTIONS) - 1)
        and _text(row["name"], NAME_LIMIT)
        and (row["text"] is None or _text(row["text"], COMMENT_LIMIT))
        and _number(row["until"], 1, until)
        and _number(row["ready"], 1, row["until"])
        and (row["prompt"] is None or _number(row["prompt"], 1))
        and (
            row.get("input_until") is None
            or (
                _number(row["input_until"], 1, row["until"])
                and (row["prompt"] is not None or "input_update" in row)
            )
        )
        and (
            "input_update" not in row
            or (row.get("input_until") is not None and _number(row["input_update"], 1))
        )
        and _hex(row["membership"])
    )


def active_input(state: dict, cid: str, now: int) -> str | None:
    """Найти сообщение, которого бот ещё ждёт от подписчика."""
    for key, event in state["events"].items():
        row = event["responses"].get(cid)
        if row is not None and now < min(row.get("input_until") or 0, row["until"] - DELIVERY_RESERVE):
            return key
    return None


def input_matches(row: dict, update_id: int, message_id: int) -> bool:
    """Принять только новое сообщение после нажатия кнопки и известного приглашения."""
    return update_id > row.get("input_update", 0) and message_id > (row["prompt"] or 0)


def _clear_input(row: dict, now: int) -> bool:
    """Закрыть приглашение и вернуть признак готовой к отправке реакции."""
    row.pop("input_until", None)
    row.pop("input_update", None)
    row["prompt"] = None
    if row["ready"] > now:
        row["ready"] = now
        return True
    return False


def release_input(event: dict, row: dict, now: int, *, previous_ready: int | None = None) -> int | None:
    """Закрыть приглашение и снять ожидание с уже принятой реакции."""
    prompt = row["prompt"]
    if _clear_input(row, now if previous_ready is None else previous_ready):
        mark_changed(event, now, pending_until=previous_ready)
    return prompt


def close_restored_inputs(state: dict, now: int) -> None:
    """Вернуть принятые отклики без ожидания нового текста по архивному приглашению."""
    for event in state["events"].values():
        reschedule = False
        for row in event["responses"].values():
            if (row["prompt"] is not None or row.get("input_until") is not None) and _clear_input(row, now):
                reschedule = True
        if reschedule:
            mark_changed(event, now)


def parse(raw: bytes, *, profile: str, owner: int) -> dict:
    """Единый строгий reader для диска, экспорта и импорта."""
    if len(raw) > MAX_BYTES:
        raise FeedbackStateError("size")
    try:
        state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
        if (
            not isinstance(state, dict)
            or set(state) - {"enabled"} != {"version", "profile", "owner", "events"}
            or type(state.get("enabled", True)) is not bool
            or type(state["version"]) is not int
            or state["version"] != 1
            or state["profile"] != profile
            or not _number(state["owner"], 1)
            or state["owner"] != owner
            or not isinstance(state["events"], dict)
        ):
            raise FeedbackStateError("identity")
        for key, event in state["events"].items():
            if (
                not _hex(key)
                or not isinstance(event, dict)
                or set(event) - {"attempt_revision"} != {
                    "title", "kind", "score", "until", "message", "due",
                    "attempts", "uncertain", "revision", "responses",
                }
                or not _text(event["title"], TITLE_LIMIT)
                or not isinstance(event["kind"], str)
                or event["kind"] not in EVENT_LABELS
                or (event["score"] is not None and not _number(event["score"], 1, 10))
                or not _number(event["until"], 1, 2**32 - 1)
                or (event["message"] is not None and not _number(event["message"], 1))
                or (event["due"] is not None and not _number(event["due"], 1, event["until"]))
                or not _number(event["attempts"], 0, 6)
                or type(event["uncertain"]) is not bool
                or event["message"] is not None and event["uncertain"]
                or not _number(event["revision"])
                or not _number(event.get("attempt_revision", event["revision"]), 0, event["revision"])
                or not isinstance(event["responses"], dict)
                or not all(_check_response(cid, row, event["until"]) for cid, row in event["responses"].items())
            ):
                raise FeedbackStateError("event")
        state.setdefault("enabled", True)
        serialize(state)
        return state
    except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        raise FeedbackStateError("invalid") from exc


def serialize(state: dict, *, admission: bool = False) -> str:
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(payload.encode("utf-8")) > (ADMISSION_BYTES if admission else MAX_BYTES):
        raise FeedbackStateError("capacity")
    return payload


def prune(state: dict, now: int) -> bool:
    """Ограничить сроки события и каждого получателя отдельно."""
    changed = False
    for key, event in tuple(state["events"].items()):
        if event["until"] <= now:
            del state["events"][key]
            changed = True
            continue
        expired = [cid for cid, row in event["responses"].items() if row["until"] <= now]
        if expired:
            for cid in expired:
                del event["responses"][cid]
            changed = True
    return changed


def mark_changed(event: dict, now: int, *, pending_until: int | None = None) -> None:
    """Сгруппировать правки уже отправленной сводки в одном ближайшем обновлении."""
    if event["attempts"]:
        # У старой записи без номера попытка относится к редакции до изменения.
        event.setdefault("attempt_revision", event["revision"])
    event["revision"] += 1
    if event["message"] is not None:
        due = min(max(pending_until or now, now + COALESCE), event["until"])
    else:
        due = min((row["ready"] for row in event["responses"].values()), default=None)
    if event["attempts"] and event["due"] is not None and due is not None:
        due = max(due, event["due"])
    elif event["message"] is not None and event["due"] is not None:
        due = min(due, event["due"])
    event["due"] = due


def ready_responses(event: dict, now: int) -> list[tuple[str, dict]]:
    return [(cid, row) for cid, row in event["responses"].items() if row["ready"] <= now < row["until"]]


def summary(event: dict, now: int) -> tuple[str, int, int]:
    rows = ready_responses(event, now)
    counts = Counter(row["emoji"] for _, row in rows)
    comments = sum(row["text"] is not None for _, row in rows)
    label = EVENT_LABELS[event["kind"]]
    score = f" · {event['score']}/10" if event["score"] is not None else ""
    groups = []
    for i, emoji in enumerate(REACTIONS):
        if not counts[i]:
            continue
        group = f"{emoji} {counts[i]}"
        if len(rows) <= SUMMARY_PREVIEW_LIMIT:
            names = ", ".join(_subscriber_link(int(cid), row["name"]) for cid, row in rows if row["emoji"] == i)
            group += f" · {names}"
        groups.append(group)
    reactions = ("\n" if len(rows) <= SUMMARY_PREVIEW_LIMIT else " · ").join(groups)
    if not reactions:
        reactions = "Активных откликов пока нет."
    if event["kind"] == "broadcast":
        heading = "<b>Отклики на рассылку</b>"
    else:
        heading = f"<b>Отклики на «{escape(event['title'])}»</b>\n{label}{score}"
    return f"{heading}\n\n{reactions}", len(rows), comments
