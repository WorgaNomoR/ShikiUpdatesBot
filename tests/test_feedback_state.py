# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Сроки токенов, восстановления и экспорта откликов."""

import io
import json
import zipfile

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
async def test_damaged_feedback_archive_cannot_overwrite_authority(backup_env):
    original = _snapshot()
    storage.save_feedback_state(original)
    raw = io.BytesIO()
    duplicate_version = '{"version":1,' + feedback.serialize(original)[1:]
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(feedback.FILE_NAME, duplicate_version)
    with pytest.raises(ValueError, match=feedback.FILE_NAME):
        await backup.restore_backup_zip(raw.getvalue())
    assert storage.load_feedback_state() == original
