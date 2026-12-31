# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Сроки токенов, восстановления и экспорта откликов."""

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import backup
import feedback_state as feedback
import storage

NOW = 1_800_000_000
KEY = "a" * 32
MEMBERSHIP = "b" * 32


def test_token_binds_deadline_and_personal_membership():
    token = feedback.make_token(KEY, NOW + feedback.WINDOW, MEMBERSHIP, 101)
    assert feedback.read_token(token, MEMBERSHIP, 101, NOW) == (KEY, NOW + feedback.WINDOW)
    assert feedback.read_token(token, MEMBERSHIP, 102, NOW) is None
    assert feedback.read_token(token, "c" * 32, 101, NOW) is None
    assert feedback.read_token(token, MEMBERSHIP, 101, NOW + feedback.WINDOW) is None
    tampered = ("A" if token[0] != "A" else "B") + token[1:]
    assert feedback.read_token(tampered, MEMBERSHIP, 101, NOW) is None


def _snapshot():
    row = {
        "emoji": 1, "name": "Лена", "text": "Да!", "until": NOW + 100,
        "ready": NOW - 10, "prompt": None, "membership": MEMBERSHIP,
    }
    state = storage.load_feedback_state()
    state["events"][KEY] = {
        "title": "Фрирен", "kind": "completed", "score": 9, "until": NOW + 100,
        "message": 73, "due": None, "attempts": 0, "uncertain": False, "revision": 1,
        "responses": {"101": row, "102": {**row, "until": NOW}},
    }
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("full_export", [False, True])
async def test_archive_contains_only_fresh_rows_and_restore_never_renews(
    backup_env, monkeypatch, full_export,
):
    clock = [NOW]
    monkeypatch.setattr(backup.time, "time", lambda: clock[0])
    state = _snapshot()
    storage.save_feedback_state(state)

    raw, _ = await backup._build_backup_zip(full_export=full_export)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        event = json.loads(archive.read(feedback.FILE_NAME))["events"][KEY]
        assert list(event["responses"]) == ["101"]
    assert storage.load_feedback_state() == state

    clock[0] = NOW + 50
    await backup.restore_backup_zip(raw)
    event = storage.load_feedback_state()["events"][KEY]
    assert event["responses"]["101"]["until"] == NOW + 100

    clock[0] = NOW + 100
    await backup.restore_backup_zip(raw)
    assert storage.load_feedback_state()["events"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("full_export", [False, True])
@pytest.mark.parametrize("readable", [False, True])
async def test_unavailable_feedback_does_not_block_backup(backup_env, monkeypatch, full_export, readable):
    storage.save_stats_current(storage._empty_stats_current("2026-Q2"), strict=True)
    damaged = b'{"events":'
    storage.FEEDBACK_FILE.write_bytes(damaged)
    real_open = Path.open

    def open_file(path, *args, **kwargs):
        if not readable and path == storage.FEEDBACK_FILE:
            raise PermissionError("test")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as reader:
        reader.setattr(Path, "open", open_file)
        bot = AsyncMock()
        assert await backup.send_backup(bot, "Бэкап", full_export=full_export)
    upload = bot.send_document.await_args.kwargs
    assert "Отклики подписчиков пропущены" in upload["caption"]
    with zipfile.ZipFile(io.BytesIO(upload["document"].data)) as archive:
        assert archive.read("stats_current.json") == storage.STATS_CURRENT_FILE.read_bytes()
        assert feedback.FILE_NAME not in archive.namelist()
    assert storage.FEEDBACK_FILE.read_bytes() == damaged


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["duplicate_key", "duplicate_member", "too_large"])
async def test_damaged_feedback_archive_preserves_local_feedback_and_restores_healthy_files(backup_env, damage):
    original = _snapshot()
    storage.save_feedback_state(original)
    raw = io.BytesIO()
    valid = feedback.serialize(original)
    with zipfile.ZipFile(raw, "w") as archive:
        if damage == "duplicate_key":
            archive.writestr(feedback.FILE_NAME, '{"version":1,' + valid[1:])
        elif damage == "duplicate_member":
            archive.writestr(feedback.FILE_NAME, valid)
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr(feedback.FILE_NAME, valid)
        else:
            archive.writestr(feedback.FILE_NAME, b" " * (feedback.MAX_BYTES + 1), zipfile.ZIP_DEFLATED)
        archive.writestr("user_alerts.json", '{"enabled":false}')
    result = await backup.restore_backup_zip(raw.getvalue())
    assert result == {"restored": ["user_alerts.json"], "skipped": [feedback.FILE_NAME]}
    assert storage.load_feedback_state() == original


@pytest.mark.asyncio
async def test_unreadable_local_feedback_does_not_block_restoring_other_files(backup_env, monkeypatch):
    local_bytes = b"unreadable local feedback"
    state = _snapshot()
    storage.FEEDBACK_FILE.write_bytes(local_bytes)
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(feedback.FILE_NAME, feedback.serialize(state))
        archive.writestr("user_alerts.json", '{"enabled":false}')

    read_bytes = Path.read_bytes

    def read(path):
        if path == storage.FEEDBACK_FILE:
            raise PermissionError("test")
        return read_bytes(path)

    with monkeypatch.context() as reader:
        reader.setattr(Path, "read_bytes", read)
        result = await backup.restore_backup_zip(raw.getvalue())

    assert result == {"restored": ["user_alerts.json"], "skipped": [feedback.FILE_NAME]}
    assert (backup_env / "user_alerts.json").read_text() == '{"enabled":false}'
    assert storage.FEEDBACK_FILE.read_bytes() == local_bytes
