# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  WorgaNomoR
"""Публикации, restart и независимые recipient leases без реального Telegram."""

import asyncio
import io
import json
import zipfile
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import (
    ANY,
    AsyncMock,
    patch,
)

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

import backup
import feedback_state
import handlers
import notification_delivery as delivery
import storage
from event_journal_schema import EventJournalStateError
from notification_outbox import (
    LIFETIME,
    MAX_ATTEMPTS,
    begin_attempt,
    complete_attempt,
)


def _zip(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, json.dumps(value))
    return buffer.getvalue()


def _recovery():
    return _zip(
        {
            "event_journal.json": json.loads(storage.EVENT_JOURNAL_FILE.read_bytes()),
            "notification_progress.json": json.loads(storage.notification_progress_file().read_bytes()),
            "stats_current.json": storage.load_stats_current(strict=True),
            "subscribers.json": json.loads(storage.SUBS_FILE.read_text(encoding="utf-8")),
        }
    )


@pytest.fixture
def outbox_env(backup_env, monkeypatch):
    clock = [1800000000.0]
    monkeypatch.setattr("notification_delivery.time.time", lambda: clock[0])
    monkeypatch.setattr("notification_delivery.asyncio.sleep", AsyncMock())
    storage.save_stats_current({"period": "2026-Q2", "events": []}, strict=True)
    storage.save_subscribers({10: "first", 20: "second", -100: "group"})
    return clock


async def _enqueue(factory, count=2, *, digest=False):
    journal = factory(count=count)
    storage.save_event_journal(journal)
    cur = storage.load_stats_current(strict=True)
    cur["event_projection"] = {
        "journal_id": journal["journal_id"],
        "baseline_seq": 0,
        "applied_seq": 0,
    }
    storage.save_stats_current(cur, strict=True)
    if digest:
        await handlers._drain_history_journal(AsyncMock())
    else:
        # Прежние ordinary obligations остаются самостоятельным transport contract.
        with patch("handlers.render_digest", side_effect=ValueError("ordinary fixture")):
            await handlers._drain_history_journal(AsyncMock())


def _recipient(seq=1, cid="10"):
    return delivery._recipient(storage.load_event_journal(), seq, cid)


@pytest.mark.asyncio
async def test_recipient_dispatch_keeps_retained_history_bytes(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    before = storage.EVENT_JOURNAL_FILE.read_bytes()
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()
    assert _recipient()["status"] == "delivered"
    assert storage.EVENT_JOURNAL_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_enqueue_has_no_dispatch_and_freezes_every_chat(outbox_env, journal_factory):
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    assert journal["processed_seq"] == 2
    assert storage.load_stats_current(strict=True)["event_projection"]["applied_seq"] == 2
    records = journal["outbox"]["records"]
    assert all(set(record["recipients"]) == {"10", "20", "-100"} for record in records)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 6
    for call in bot.send_message.await_args_list:
        assert call.kwargs["text"] in {r["payload"]["text"] for r in records}


@pytest.mark.asyncio
async def test_partial_restart_order_and_independence(outbox_env, journal_factory):
    await _enqueue(journal_factory)
    sent = []

    async def send(**kwargs):
        sent.append(kwargs["chat_id"])
        if kwargs["chat_id"] == 10:
            raise TelegramNetworkError(SendMessage(chat_id=10, text="x"), "lost response")
        return object()

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert sent.count(10) == 1 and sent.count(20) == sent.count(-100) == 2
    assert _recipient()["status"] == "pending"
    assert _recipient(2)["attempts"] == []
    assert _recipient(cid="20")["status"] == "delivered"
    # Новый consumer использует только опубликованные clocks/acknowledgements.
    await delivery.dispatch_notifications(bot)
    assert len(sent) == 5
    outbox_env[0] += 60
    bot.send_message.side_effect = None
    bot.send_message.reset_mock()
    await delivery.dispatch_notifications(bot)
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [10, 10]
    assert _recipient()["duplicate_possible"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["rejection", "success"])
@pytest.mark.parametrize("removal", [False, True])
async def test_accepted_lost_response_then_late_outcome(outbox_env, journal_factory, removal_journal_factory, later, removal):
    storage.save_subscribers({10: "only"})
    await _enqueue(removal_journal_factory if removal else journal_factory, count=1)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramNetworkError(
        SendMessage(chat_id=10, text="x"), "lost response"
    )
    await delivery.dispatch_notifications(bot)
    outbox_env[0] += 60
    bot.send_message.side_effect = (
        TelegramBadRequest(SendMessage(chat_id=10, text="x"), "invalid")
        if later == "rejection"
        else None
    )
    await delivery.dispatch_notifications(bot)
    recipient = _recipient()
    assert recipient["attempts"][0]["outcome"] == "uncertain"
    assert recipient["status"] == ("rejected" if later == "rejection" else "delivered")
    assert recipient["duplicate_possible"] == (later == "success")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["marker", "ack"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_failed_publication_never_loses_or_falsely_confirms(
    outbox_env, journal_factory, monkeypatch, phase, legacy,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    if legacy:
        journal = storage.load_event_journal()
        storage.EVENT_JOURNAL_FILE.write_text(json.dumps(journal), encoding="utf-8")
        storage.notification_progress_file().unlink()
    original = storage.EVENT_JOURNAL_FILE.read_bytes()
    progress_before = storage.notification_progress_file().read_bytes() if not legacy else None
    write = storage._atomic_write

    def fail(path, payload):
        if path == storage.notification_progress_file():
            recipient = json.loads(payload)["outbox"]["records"][0]["recipients"]["10"]
            if (
                phase == "marker"
                and recipient["attempts"]
                or phase == "ack"
                and recipient["status"] == "delivered"
            ):
                raise OSError("write")
        return write(path, payload)

    bot = AsyncMock()
    with monkeypatch.context() as patch:
        patch.setattr("storage._atomic_write", fail)
        with pytest.raises(EventJournalStateError):
            await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == (0 if phase == "marker" else 1)
    assert _recipient()["status"] == "pending"
    if phase == "marker":
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == original
        if progress_before is not None:
            assert storage.notification_progress_file().read_bytes() == progress_before
    else:
        assert _recipient()["attempts"] == [{"at": 1800000000.0, "outcome": "uncertain"}]
    outbox_env[0] += 60
    await delivery.dispatch_notifications(bot)
    assert _recipient()["status"] == "delivered"
    assert _recipient()["duplicate_possible"] == (phase == "ack")


@pytest.mark.asyncio
async def test_cancellation_preserves_attempt_ttl_and_duplicate_risk(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    bot.send_message.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await delivery.dispatch_notifications(bot)
    assert len(_recipient()["attempts"]) == 1
    outbox_env[0] += 60
    bot.send_message.side_effect = None
    await delivery.dispatch_notifications(bot)
    assert _recipient()["duplicate_possible"]
    assert (
        storage.load_event_journal()["outbox"]["records"][0]["expires_at"] == 1800000000 + LIFETIME
    )


@pytest.mark.asyncio
async def test_retry_budget_and_expiry_survive_cycles(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(
        SendMessage(chat_id=10, text="x"), "rate", retry_after=10**9
    )
    for attempt in range(MAX_ATTEMPTS):
        await delivery.dispatch_notifications(bot)
        recipient = _recipient()
        assert len(recipient["attempts"]) == attempt + 1
        assert recipient["next_attempt_at"] - outbox_env[0] <= 21600
        outbox_env[0] = recipient["next_attempt_at"]
    assert _recipient()["status"] == "expired"
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_lifetime_expires_unsent_and_new_subscription_has_no_old_queue(
    outbox_env, journal_factory
):
    await _enqueue(journal_factory, count=1)
    await storage.mutate_subscription(30, "new", subscribed=True)
    outbox_env[0] += LIFETIME
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_not_awaited()
    assert _recipient()["status"] == "expired"
    assert "30" not in storage.load_event_journal()["outbox"]["records"][0]["recipients"]


@pytest.mark.asyncio
async def test_unsubscribe_resubscribe_and_block_cancel_old_membership(outbox_env, journal_factory):
    await _enqueue(journal_factory, count=1)
    old_token = _recipient()["membership"]
    await storage.mutate_subscription(10, "first", subscribed=False)
    await storage.mutate_subscription(10, "first", subscribed=True)
    assert storage.load_subscriber_state().notification_memberships[10] != old_token
    await storage.add_blocked_user(20)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [-100]
    assert _recipient()["status"] == _recipient(cid="20")["status"] == "cancelled"
    await storage.remove_blocked_user(20)
    await storage.mutate_subscription(20, "second", subscribed=True)
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_forbidden_removes_immediately_and_other_chats_continue(outbox_env, journal_factory):
    await _enqueue(journal_factory)

    async def send(**kwargs):
        if kwargs["chat_id"] == 10:
            raise TelegramForbiddenError(SendMessage(chat_id=10, text="x"), "forbidden")
        assert 10 not in storage.load_subscribers()

    bot = AsyncMock()
    bot.send_message.side_effect = send

    # Fairness начинает с группового chat ID; проверяем удаление после refusal.
    async def checked(**kwargs):
        if kwargs["chat_id"] == 10:
            return await send(**kwargs)
        if _recipient()["status"] == "rejected":
            assert 10 not in storage.load_subscribers()

    bot.send_message.side_effect = checked
    await delivery.dispatch_notifications(bot)
    assert 10 not in storage.load_subscribers()
    assert _recipient()["status"] == "rejected" and _recipient()["reason"] == "forbidden"
    assert _recipient(2)["status"] == "cancelled"
    assert _recipient(2, "20")["status"] == "delivered"


@pytest.mark.asyncio
async def test_cycle_count_budget(outbox_env, journal_factory):
    storage.save_subscribers({i: f"chat {i}" for i in range(1, 26)})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 20
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["identical", "older", "unrelated", "legacy"])
@pytest.mark.parametrize("removal", [False, True])
async def test_restore_during_dispatch_invalidates_ack(outbox_env, journal_factory, removal_journal_factory, kind, removal):
    await _enqueue(removal_journal_factory if removal else journal_factory, count=1)
    older = _recovery()
    bot = AsyncMock()

    async def send(**kwargs):
        if kind == "identical":
            raw = _recovery()
        elif kind == "older":
            raw = older
        elif kind == "legacy":
            raw = _zip({"stats_current.json": {"period": "2026-Q2", "events": []}})
        else:
            raw = _zip(
                {
                    "update_state.json": {
                        key: None
                        for key in (
                            "last_checked_at",
                            "latest_version",
                            "release_url",
                            "last_notified_version",
                        )
                    }
                }
            )
        await backup.restore_backup_zip(raw)

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 1
    assert all(
        r["status"] == "pending"
        for r in storage.load_event_journal()["outbox"]["records"][0]["recipients"].values()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["identical", "older", "unrelated", "legacy_quarter", "legacy_subscribers", "journal_current"])
async def test_retained_restart_restore_keeps_pending_and_generation_guards(
    outbox_env, journal_factory, kind,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    begin_attempt(recipient, outbox_env[0])
    complete_attempt(recipient, "confirmed_success", outbox_env[0])
    pending = journal["outbox"]["records"][1]["recipients"]["10"]
    begin_attempt(pending, outbox_env[0])
    complete_attempt(pending, "uncertain", outbox_env[0], retry_delay=60)
    storage.save_event_journal(journal)
    older = _recovery()
    async with storage.restorable_state_transaction():
        retained = storage.compact_event_journal(
            journal, expected_generation=storage.restorable_restore_generation(),
        )
    assert delivery._recipient(retained, 1, "10") is None
    assert delivery._recipient(retained, 0, "10") is None
    assert delivery._recipient(retained, 3, "10") is None
    assert delivery._recipient(retained, 2, "10") == pending
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_not_awaited()
    exact = storage.EVENT_JOURNAL_FILE.read_bytes()
    outbox_env[0] += 60

    async def send(**kwargs):
        if kind == "identical":
            raw = _recovery()
        elif kind == "older":
            raw = older
        elif kind == "legacy_quarter":
            raw = _zip({"stats_current.json": {"period": "2026-Q2", "events": []}})
        elif kind == "legacy_subscribers":
            raw = _zip({"subscribers.json": {"subscribers": {"10": "replacement"}}})
        elif kind == "journal_current":
            raw = _zip({
                "event_journal.json": storage.load_event_journal(),
                "stats_current.json": storage.load_stats_current(strict=True),
            })
        else:
            raw = _zip({"user_alerts.json": {"enabled": False}})
        await backup.restore_backup_zip(raw)

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()
    restored = storage.load_event_journal()
    pending_restored = delivery._recipient(restored, 2, "10")
    assert pending_restored["status"] == "pending"
    assert pending_restored["attempts"][-1]["outcome"] == "uncertain"
    assert restored["processed_seq"] == 2
    if kind == "older":
        assert "completed_seq" not in restored["outbox"]
        assert pending_restored == pending
    else:
        assert restored["outbox"]["completed_seq"] == 1
        assert len(pending_restored["attempts"]) == 2
    bot.send_message.side_effect = None
    outbox_env[0] = pending_restored["next_attempt_at"]
    await delivery.dispatch_notifications(bot)
    if kind == "legacy_subscribers":
        bot.send_message.assert_awaited_once()
        assert _recipient(2)["status"] == "cancelled"
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == exact
    else:
        assert bot.send_message.await_count == 2
        assert _recipient(2)["status"] == "delivered"
        assert _recipient(2)["duplicate_possible"]


@pytest.mark.asyncio
async def test_prefix_retired_during_send_preserves_suffix_acknowledgement(
    outbox_env, journal_factory, monkeypatch,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    begin_attempt(recipient, outbox_env[0])
    complete_attempt(recipient, "confirmed_success", outbox_env[0])
    storage.save_event_journal(journal)
    monkeypatch.setattr("notification_delivery.compact_event_journal", lambda journal, **k: journal)

    async def send(**kwargs):
        assert not storage._restorable_state_lock().locked()
        async with storage.restorable_state_transaction():
            current = storage.load_event_journal()
            lease = deepcopy(current["outbox"]["records"][1])
            retired = storage.compact_event_journal(
                current, expected_generation=storage.restorable_restore_generation(),
            )
            assert retired["outbox"]["completed_seq"] == 1
            assert retired["outbox"]["records"] == [lease]

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()
    current = storage.load_event_journal()
    assert current["outbox"]["completed_seq"] == 1
    assert current["outbox"]["records"][0]["seq"] == 2
    assert _recipient(2)["status"] == "delivered"
    assert [a["outcome"] for a in _recipient(2)["attempts"]] == ["confirmed_success"]


@pytest.mark.asyncio
async def test_full_backup_and_older_restore_replay_only_restored_work(outbox_env, journal_factory):
    await _enqueue(journal_factory, count=1)
    older = _recovery()
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    raw, _ = await backup._build_backup_zip()
    await backup.restore_backup_zip(raw)
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 3
    await backup.restore_backup_zip(older)
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 6


@pytest.mark.asyncio
async def test_corrupt_recovery_rejects_before_any_publication(outbox_env, journal_factory):
    await _enqueue(journal_factory, count=1)
    journal = deepcopy(storage.load_event_journal())
    journal["outbox"]["records"][0]["recipients"]["10"]["attempts"] = [True]
    before = storage.EVENT_JOURNAL_FILE.read_bytes()
    with pytest.raises(ValueError):
        await backup.restore_backup_zip(
            _zip(
                {
                    "event_journal.json": journal,
                    "stats_current.json": storage.load_stats_current(strict=True),
                }
            )
        )
    assert storage.EVENT_JOURNAL_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_eligibility_change_after_marker_is_proven_non_dispatch(
    outbox_env, journal_factory, monkeypatch
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    original = delivery.notification_memberships
    calls = 0

    def change():
        nonlocal calls
        calls += 1
        if calls == 2:
            storage.save_subscribers({})
        return original()

    monkeypatch.setattr("notification_delivery.notification_memberships", change)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_not_awaited()
    recipient = _recipient()
    assert recipient["status"] == "cancelled"
    assert recipient["attempts"][0]["outcome"] == "not_dispatched"


@pytest.mark.asyncio
async def test_late_forbidden_cannot_remove_new_subscription(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)

    async def send(**kwargs):
        assert not storage._restorable_state_lock().locked()
        await storage.mutate_subscription(10, "only", subscribed=False)
        await storage.mutate_subscription(10, "new", subscribed=True)
        raise TelegramForbiddenError(SendMessage(chat_id=10, text="x"), "forbidden")

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert storage.load_subscribers() == {10: "new"}
    assert _recipient()["status"] == "rejected"
    assert (
        storage.load_subscriber_state().notification_memberships[10] != _recipient()["membership"]
    )


@pytest.mark.asyncio
async def test_request_timeout_is_uncertain_and_work_time_is_bounded(
    outbox_env, journal_factory, monkeypatch
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    monkeypatch.setattr("notification_delivery.REQUEST_SECONDS", 0.01)
    started = asyncio.Event()

    async def send(**kwargs):
        assert not storage._restorable_state_lock().locked()
        started.set()
        await asyncio.Event().wait()

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert started.is_set()
    assert _recipient()["status"] == "pending"
    assert _recipient()["attempts"][0]["outcome"] == "uncertain"
    outbox_env[0] += 60
    monkeypatch.setattr("notification_delivery.DISPATCH_SECONDS", 0)
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [0.05, 9.95, 10.0])
async def test_cycle_starts_only_with_full_request_window(
    outbox_env, journal_factory, monkeypatch, remaining
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    original = storage.EVENT_JOURNAL_FILE.read_bytes()
    calls = 0

    def monotonic():
        nonlocal calls
        calls += 1
        return 0 if calls == 1 else delivery.DISPATCH_SECONDS - remaining

    monkeypatch.setattr(
        "notification_delivery.time",
        SimpleNamespace(time=lambda: outbox_env[0], monotonic=monotonic),
    )
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    if remaining < delivery.REQUEST_SECONDS:
        bot.send_message.assert_not_awaited()
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == original
        assert _recipient()["attempts"] == []
    else:
        bot.send_message.assert_awaited_once()
        assert _recipient()["status"] == "delivered"


@pytest.mark.asyncio
async def test_guard_wait_does_not_consume_request_timeout(
    outbox_env, journal_factory, monkeypatch
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    monkeypatch.setattr("notification_delivery.REQUEST_SECONDS", 0.01)
    transaction = delivery.restorable_state_transaction
    gate = asyncio.Event()
    calls = 0

    @asynccontextmanager
    async def delayed_guard():
        nonlocal calls
        calls += 1
        if calls == 3:
            asyncio.get_running_loop().call_later(0.03, gate.set)
            await gate.wait()
        async with transaction():
            yield

    monkeypatch.setattr("notification_delivery.restorable_state_transaction", delayed_guard)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()
    assert _recipient()["attempts"][0]["outcome"] == "confirmed_success"
    assert _recipient()["status"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("clock_boundary", ["creation", "attempt"])
@pytest.mark.parametrize("reason", ["unsubscribe", "block", "budget"])
async def test_maintenance_clamps_terminal_time_after_clock_rollback(
    outbox_env, journal_factory, clock_boundary, reason
):
    original_time = outbox_env[0]
    if clock_boundary == "creation":
        outbox_env[0] += 60
    await _enqueue(journal_factory, count=1)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    if clock_boundary == "attempt" or reason == "budget":
        for _ in range(MAX_ATTEMPTS if reason == "budget" else 1):
            begin_attempt(recipient, original_time + 60)
        storage.save_event_journal(journal)
    attempts = deepcopy(recipient["attempts"])
    outbox_env[0] = original_time + 10
    if reason == "unsubscribe":
        await storage.mutate_subscription(10, "first", subscribed=False)
    elif reason == "block":
        await storage.add_blocked_user(10)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    current = _recipient()
    assert current["status"] == ("expired" if reason == "budget" else "cancelled")
    assert current["terminal_at"] == original_time + 60
    assert current["attempts"] == attempts
    if clock_boundary == "attempt":
        assert _recipient(cid="20")["status"] == "delivered"


@pytest.mark.asyncio
async def test_two_consumers_do_not_repeat_confirmed_recipient(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    started, resume = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        assert not storage._restorable_state_lock().locked()
        started.set()
        await resume.wait()

    bot = AsyncMock()
    bot.send_message.side_effect = send
    first = asyncio.create_task(delivery.dispatch_notifications(bot))
    await started.wait()
    # Повтор уже разрешён, пока первая отправка ещё ждёт подтверждения.
    outbox_env[0] += 60
    second = asyncio.create_task(delivery.dispatch_notifications(bot))
    resume.set()
    await asyncio.gather(first, second)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_crash_on_last_marker_never_resets_attempt_budget(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    bot.send_message.side_effect = TimeoutError()
    for _ in range(MAX_ATTEMPTS - 1):
        await delivery.dispatch_notifications(bot)
        outbox_env[0] = _recipient()["next_attempt_at"]
    bot.send_message.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await delivery.dispatch_notifications(bot)
    assert len(_recipient()["attempts"]) == MAX_ATTEMPTS
    bot.send_message.side_effect = None
    await delivery.dispatch_notifications(bot)
    assert _recipient()["status"] == "expired"
    assert bot.send_message.await_count == MAX_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["journal", "privacy"])
async def test_polling_dispatches_accepted_work_despite_acquisition_failure(outbox_env, journal_factory, monkeypatch, failure):
    from shiki_api import ProfilePrivacyError

    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    monkeypatch.setattr("handlers.load_seen_favourites", lambda: {"animes_1"})
    monkeypatch.setattr("handlers.fetch_favourites", AsyncMock(return_value={}))
    monkeypatch.setattr("handlers.sync_stats_all", AsyncMock(return_value=(storage._empty_stats_all(), False)))
    monkeypatch.setattr("handlers.check_and_notify", AsyncMock(side_effect=EventJournalStateError("acquisition") if failure == "journal" else ProfilePrivacyError("history")))
    monkeypatch.setattr("handlers.check_and_notify_favourites", AsyncMock(return_value=({"animes_1"}, False)))
    monkeypatch.setattr("handlers._backup_after_subscription", AsyncMock())
    monkeypatch.setattr("handlers._weekly_backup_if_due", AsyncMock(side_effect=lambda bot, cur: cur))
    async def sleep(delay):
        if delay >= handlers._NOTIFICATION_INTERVAL:
            raise asyncio.CancelledError()
    monkeypatch.setattr("handlers.asyncio.sleep", sleep)
    bot = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await handlers.polling_loop(bot)
    assert _recipient()["status"] == "delivered"
    assert storage.load_event_journal()["processed_seq"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("audience", [20, 100, 500, 1000])
async def test_dispatch_continuation_tracks_pending_authority(outbox_env, journal_factory, audience):
    storage.save_subscribers({cid: str(cid) for cid in range(1, audience + 1)})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    assert await delivery.dispatch_notifications(bot) is (audience > 20)
    assert bot.send_message.await_count == 20
    recipients = storage.load_event_journal()["outbox"]["records"][0]["recipients"]
    assert sum(r["status"] == "pending" for r in recipients.values()) == audience - 20


@pytest.mark.asyncio
async def test_summaries_and_legacy_state_need_no_continuation(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    bot = AsyncMock()
    assert await delivery.dispatch_notifications(bot) is False
    assert await delivery.dispatch_notifications(bot) is False
    assert storage.load_event_journal()["outbox"]["completed_seq"] == 1
    storage.save_event_journal(journal_factory(count=0))
    assert await delivery.dispatch_notifications(bot) is False
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_compaction_write_failure_does_not_delay_due_delivery(
    outbox_env, journal_factory, monkeypatch,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    begin_attempt(recipient, outbox_env[0])
    complete_attempt(recipient, "confirmed_success", outbox_env[0])
    storage.save_event_journal(journal)
    original = storage.EVENT_JOURNAL_FILE.read_bytes()
    write = storage._atomic_write
    failures = []

    def fail_compaction(path, payload):
        if path == storage.notification_progress_file() and json.loads(payload)["outbox"].get("completed_seq") == 1:
            failures.append(True)
            assert storage.EVENT_JOURNAL_FILE.read_bytes() == original
            raise OSError("compaction write")
        return write(path, payload)

    monkeypatch.setattr("storage._atomic_write", fail_compaction)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    assert failures == [True]
    bot.send_message.assert_awaited_once_with(
        chat_id=10, reply_markup=ANY, **journal["outbox"]["records"][1]["payload"],
    )
    current = storage.load_event_journal()
    assert current["outbox"]["records"][0] == journal["outbox"]["records"][0]
    recipient = current["outbox"]["records"][1]["recipients"]["10"]
    assert recipient["status"] == "delivered"
    assert [attempt["outcome"] for attempt in recipient["attempts"]] == ["confirmed_success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("coherent", [True, False])
async def test_compaction_changed_revalidates_restored_authority_before_delivery(
    outbox_env, journal_factory, monkeypatch, coherent,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    begin_attempt(recipient, outbox_env[0])
    complete_attempt(recipient, "confirmed_success", outbox_env[0])
    storage.save_event_journal(journal)
    compact = storage.compact_event_journal
    published = []

    def replace_authority(snapshot, *, expected_generation, cur=None):
        restored = deepcopy(snapshot)
        restored["journal_id"] = "f" * 32
        restored["outbox"]["records"][1]["payload"]["text"] = "restored payload"
        # Имитация внешнего restore заменяет authority, а не admission delta.
        storage._atomic_write(storage.EVENT_JOURNAL_FILE, json.dumps(restored))
        cur = storage.load_stats_current(strict=True)
        if coherent:
            cur["event_projection"]["journal_id"] = restored["journal_id"]
            storage.save_stats_current(cur, strict=True)
        storage.mark_restorable_state_restored()
        published.append(storage.EVENT_JOURNAL_FILE.read_bytes())
        # Реальная защита отвергает старый snapshot; следующий проход берёт новый.
        return compact(snapshot, expected_generation=expected_generation)

    monkeypatch.setattr("notification_delivery.compact_event_journal", replace_authority)
    bot = AsyncMock()
    if coherent:
        await delivery.dispatch_notifications(bot)
        bot.send_message.assert_awaited_once_with(
            chat_id=10, reply_markup=ANY, **{**journal["outbox"]["records"][1]["payload"], "text": "restored payload"},
        )
        current = storage.load_event_journal()
        assert current["journal_id"] == "f" * 32
        assert current["outbox"]["records"][0] == journal["outbox"]["records"][0]
        assert current["outbox"]["records"][1]["recipients"]["10"]["status"] == "delivered"
    else:
        with pytest.raises(EventJournalStateError, match="^recovery_mismatch$"):
            await delivery.dispatch_notifications(bot)
        bot.send_message.assert_not_awaited()
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == published[0]


@pytest.mark.asyncio
async def test_compaction_and_admission_during_send_preserve_exact_ack_lease(
    outbox_env, journal_factory, monkeypatch,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["records"][0]["recipients"]["10"]
    begin_attempt(recipient, outbox_env[0])
    complete_attempt(recipient, "confirmed_success", outbox_env[0])
    storage.save_event_journal(journal)
    pending = deepcopy(journal["outbox"]["records"][1])
    started, resume = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        started.set()
        await resume.wait()

    bot = AsyncMock()
    bot.send_message.side_effect = send
    consumer = asyncio.create_task(delivery.dispatch_notifications(bot))
    await started.wait()
    during = storage.load_event_journal()
    assert during["outbox"]["completed_seq"] == 1
    lease = deepcopy(during["outbox"]["records"][0])
    assert lease["payload"] == pending["payload"]
    assert lease["expires_at"] == pending["expires_at"]
    assert len(lease["recipients"]["10"]["attempts"]) == 1
    # Новый admission/enqueue сохраняет чужой marker; ack сохраняет новое событие.
    entry = {"id": 4, "description": "Просмотрено", "target": {"id": 14, "kind": "tv"}}
    monkeypatch.setattr("handlers.fetch_history", AsyncMock(return_value=[entry]))
    await handlers.check_and_notify(AsyncMock(), set(), None)
    resume.set()
    await consumer
    current = storage.load_event_journal()
    assert current["processed_seq"] == 3
    assert current["outbox"]["records"][0]["seq"] == 2
    assert current["outbox"]["records"][0]["recipients"]["10"]["status"] == "delivered"
    assert len(current["outbox"]["records"][0]["recipients"]["10"]["attempts"]) == 1
    assert current["outbox"]["records"][1]["history_id"] == 4


@pytest.mark.asyncio
async def test_enqueue_merges_ack_and_compaction_since_render_snapshot(
    outbox_env, journal_factory, monkeypatch,
):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)
    original = handlers._enqueue_history_event

    async def interleave(journal, event, text, generation):
        await delivery.dispatch_notifications(AsyncMock())
        async with storage.restorable_state_transaction():
            storage.compact_event_journal(storage.load_event_journal(), expected_generation=generation)
        return await original(journal, event, text, generation)

    monkeypatch.setattr("handlers._enqueue_history_event", interleave)
    entry = {"id": 3, "description": "Просмотрено", "target": {"id": 13, "kind": "tv"}}
    monkeypatch.setattr("handlers.fetch_history", AsyncMock(return_value=[entry]))
    await handlers.check_and_notify(AsyncMock(), set(), None)
    current = storage.load_event_journal()
    assert current["processed_seq"] == 2
    assert current["outbox"]["completed_seq"] == 1
    assert current["outbox"]["records"][0]["seq"] == 2
    assert not current["outbox"].get("plans")
    assert current["outbox"]["records"][0]["recipients"]["10"]["status"] == "pending"


@pytest.mark.asyncio
async def test_terminal_compaction_during_inflight_send_rejects_stale_ack(outbox_env, journal_factory):
    storage.save_subscribers({10: "only"})
    await _enqueue(journal_factory, count=1)

    async def send(**kwargs):
        async with storage.restorable_state_transaction():
            journal = storage.load_event_journal()
            lease = deepcopy(journal["outbox"]["records"][0])
            journal = delivery._maintenance(journal, {}, set(), outbox_env[0])
            storage.save_event_journal(journal)
            current = storage.compact_event_journal(
                journal, expected_generation=storage.restorable_restore_generation(),
            )
            assert current["outbox"]["completed_seq"] == 1
            assert current["outbox"]["records"] == []
            assert lease["recipients"]["10"]["attempts"][-1]["outcome"] == "uncertain"

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()
    current = storage.load_event_journal()
    assert current["outbox"]["records"] == []
    assert current["outbox"]["completed_seq"] == 1
    storage.save_subscribers({})
    storage.save_subscribers({10: "resubscribed", 20: "new"})
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_delivery_copies_only_recipient_deltas_and_preserves_borrowed_revisions(
    outbox_env, journal_factory, monkeypatch,
):
    await _enqueue(journal_factory, count=3)
    before = storage.load_notification_journal()
    exact = deepcopy(before)
    snapshots = []
    copy = deepcopy

    def narrow(value):
        if isinstance(value, dict) and ("records" in value or "outbox" in value):
            pytest.fail("whole outbox copied per recipient")
        return copy(value)

    monkeypatch.setattr("notification_delivery.deepcopy", narrow)
    monkeypatch.setattr("notification_outbox.deepcopy", narrow)

    async def send(**kwargs):
        marked = storage.load_notification_journal()
        snapshots.append((marked, copy(marked)))

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 9
    assert before == exact
    assert all(snapshot == frozen for snapshot, frozen in snapshots)
    assert all(
        r["status"] == "delivered"
        for record in storage.load_notification_journal()["outbox"]["records"]
        for r in record["recipients"].values()
    )


def test_maintenance_copies_changed_branches_without_mutating_borrowed_progress(
    outbox_env, journal_factory,
):
    from notification_outbox import (
        enqueue,
        migrate_outbox,
    )

    journal = migrate_outbox(journal_factory(count=2), 0)
    for event in journal["events"]:
        journal = enqueue(journal, event, "frozen", {10: "b" * 32, 20: "c" * 32}, outbox_env[0])
    storage.save_event_journal(journal)
    borrowed = storage.load_notification_journal()
    exact = deepcopy(borrowed)
    assert delivery._maintenance(borrowed, {10: "b" * 32, 20: "c" * 32}, set(), outbox_env[0]) is borrowed
    maintained = delivery._maintenance(borrowed, {20: "c" * 32}, set(), outbox_env[0])
    assert borrowed == exact
    assert storage.load_notification_journal() is borrowed
    assert all(record["recipients"]["10"]["status"] == "cancelled" for record in maintained["outbox"]["records"])
    assert all(record["recipients"]["20"]["status"] == "pending" for record in maintained["outbox"]["records"])
    storage.save_event_journal(maintained)
    assert storage.load_event_journal() == maintained


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_independent_delivery_compacts_source_or_defers_failed_write_without_losing_due_work(
    outbox_env, source_history_factory, monkeypatch, failure,
):
    from source_history import prefix_seq
    storage.save_subscribers({10: "only"})
    token = storage.notification_memberships()[10]
    journal, cur = source_history_factory(count=8, pending_from=6)
    for record in journal["outbox"]["records"]:
        record.update(created_at=outbox_env[0], expires_at=outbox_env[0] + 72 * 3600)
        record["recipients"]["10"].update(membership=token, next_attempt_at=outbox_env[0])
    storage.save_event_journal(journal)
    storage.save_stats_current(cur, strict=True)
    original = storage.EVENT_JOURNAL_FILE.read_bytes()
    monkeypatch.setattr("storage.SOURCE_COMPACTION_BYTES", 0)
    write = storage._atomic_write

    def publish(path, payload):
        if failure and path == storage.EVENT_JOURNAL_FILE and json.loads(payload).get("version") == 6:
            raise OSError("defer source maintenance")
        return write(path, payload)

    monkeypatch.setattr("storage._atomic_write", publish)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 3
    recovered = storage.load_event_journal()
    assert prefix_seq(recovered) == (0 if failure else 5)
    if failure:
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == original
    for before, after in zip(journal["outbox"]["records"], recovered["outbox"]["records"], strict=True):
        assert after["seq"] == before["seq"]
        assert after["payload"] == before["payload"]
        assert after["created_at"] == before["created_at"]
        assert after["expires_at"] == before["expires_at"]
        assert after["recipients"]["10"]["membership"] == token
        assert after["recipients"]["10"]["status"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["failed_cleanup", "during_send", "restore"])
async def test_index_maintenance_preserves_inflight_recipient_ack_and_delivery_failure_policy(
    outbox_env, source_index_factory, monkeypatch, mode,
):
    storage.save_subscribers({10: "only"})
    token = storage.notification_memberships()[10]
    journal, cur = source_index_factory()
    for record in journal["outbox"]["records"]:
        record.update(created_at=outbox_env[0], expires_at=outbox_env[0] + 72 * 3600)
        record["recipients"]["10"].update(membership=token, next_attempt_at=outbox_env[0])
    storage.save_event_journal(journal)
    storage.save_stats_current(cur, strict=True)
    history_before = storage.EVENT_JOURNAL_FILE.read_bytes()
    compact = storage.compact_completed_history
    write = storage._atomic_write
    if mode == "failed_cleanup":
        def publish(path, payload):
            if path == storage.EVENT_JOURNAL_FILE:
                raise OSError("defer fingerprint cleanup")
            return write(path, payload)
        monkeypatch.setattr("storage._atomic_write", publish)
    else:
        monkeypatch.setattr("storage.compact_completed_history", lambda journal, *a, **k: journal)

    async def send(**kwargs):
        if mode != "failed_cleanup":
            compact(
                storage.load_event_journal(), storage.load_stats_current(strict=True),
                expected_generation=storage.restorable_restore_generation(),
            )
            if mode == "restore":
                storage.mark_restorable_state_restored()
        return True

    bot = AsyncMock()
    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    published = storage.load_event_journal()
    if mode == "failed_cleanup":
        assert storage.EVENT_JOURNAL_FILE.read_bytes() == history_before
        assert published["source_base"]["version"] == 1
    else:
        assert published["source_base"]["version"] == 2
    recipient = published["outbox"]["records"][0]["recipients"]["10"]
    assert recipient["membership"] == token
    assert recipient["status"] == ("pending" if mode == "restore" else "delivered")
    assert recipient["attempts"][0]["outcome"] == ("uncertain" if mode == "restore" else "confirmed_success")
    assert bot.send_message.await_count == (1 if mode == "restore" else 2)
    for record in published["outbox"]["records"]:
        assert record["payload"]["text"] == "frozen index suffix"
        assert record["expires_at"] == outbox_env[0] + 72 * 3600


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", [False, True])
async def test_digest_lost_response_retries_frozen_part_with_shared_ack(outbox_env, notification_batch_factory, monkeypatch, removal):
    storage.save_subscribers({10: "only"})
    def factory(**kwargs):
        journal = notification_batch_factory(**kwargs)
        if removal:
            journal["events"][4].update(event_type="list_removed", description="Удалено из списка", score=None)
        return journal
    await _enqueue(factory, count=10, digest=True)
    plan = storage.load_event_journal()["outbox"]["plans"][0]
    if removal:
        assert [5, 6] in plan["units"][0]["events"]
    key = plan["units"][0]["unit_id"]
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramNetworkError(SendMessage(chat_id=10, text="x"), "accepted but lost")
    await delivery.dispatch_notifications(bot)
    pending = delivery._recipient(storage.load_event_journal(), key, "10")
    assert pending["status"] == "pending" and pending["attempts"][0]["outcome"] == "uncertain"
    payload = deepcopy(plan["units"][0]["payload"])
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 1
    outbox_env[0] += 60
    bot.send_message.side_effect = None
    monkeypatch.setattr("handlers.render_digest", lambda *a, **k: pytest.fail("frozen plan rerender"))
    storage._journal_progress_cache = None
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 2
    assert all({k: v for k, v in call.kwargs.items() if k != "chat_id"} == payload for call in bot.send_message.await_args_list)
    journal = storage.load_event_journal()
    recipient = delivery._recipient(journal, key, "10")
    assert recipient["status"] == "delivered" and recipient["duplicate_possible"]
    assert len(recipient["attempts"]) == 2
    assert all(record["plan_id"] == plan["plan_id"] for record in journal["outbox"]["records"])


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["marker", "ack"])
@pytest.mark.parametrize("after", [False, True])
async def test_digest_marker_ack_publication_is_atomic_for_covered_events(outbox_env, notification_batch_factory, monkeypatch, boundary, after):
    storage.save_subscribers({10: "only"})
    await _enqueue(notification_batch_factory, count=10, digest=True)
    write = storage._atomic_write
    before = storage.notification_progress_file().read_bytes()
    bot = AsyncMock()

    def publish(path, payload):
        if path == storage.notification_progress_file():
            value = json.loads(payload)
            recipient = value["outbox"]["plans"][0]["units"][0]["recipients"]["10"]
            target = recipient["attempts"] and (recipient["status"] == "pending" if boundary == "marker" else recipient["status"] == "delivered")
            if target:
                if after:
                    write(path, payload)
                raise asyncio.CancelledError
        return write(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr("storage._atomic_write", publish)
        with pytest.raises(asyncio.CancelledError):
            await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == int(boundary == "ack")
    storage._journal_progress_cache = None
    journal = storage.load_event_journal()
    plan = journal["outbox"]["plans"][0]
    recipient = plan["units"][0]["recipients"]["10"]
    assert len(journal["outbox"]["records"]) == 10
    assert {record["plan_id"] for record in journal["outbox"]["records"]} == {plan["plan_id"]}
    if boundary == "marker" and not after:
        assert storage.notification_progress_file().read_bytes() == before
        assert recipient["attempts"] == []
    elif boundary == "ack" and after:
        assert recipient["status"] == "delivered"
    else:
        assert recipient["status"] == "pending" and recipient["attempts"][-1]["outcome"] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rate_limit", "permanent", "forbidden"])
async def test_digest_refusal_keeps_representation_and_budgets(outbox_env, notification_batch_factory, failure):
    storage.save_subscribers({10: "only"})
    await _enqueue(notification_batch_factory, count=10, digest=True)
    plan = storage.load_event_journal()["outbox"]["plans"][0]
    method = SendMessage(chat_id=10, text="x")
    errors = {"rate_limit": TelegramRetryAfter(method, "wait", retry_after=123), "permanent": TelegramBadRequest(method, "rejected"), "forbidden": TelegramForbiddenError(method, "blocked")}
    bot = AsyncMock()
    bot.send_message.side_effect = errors[failure]
    await delivery.dispatch_notifications(bot)
    journal = storage.load_event_journal()
    recipient = journal["outbox"]["plans"][0]["units"][0]["recipients"]["10"]
    assert bot.send_message.await_count == 1
    assert journal["outbox"]["plans"][0]["units"][0]["payload"] == plan["units"][0]["payload"]
    assert recipient["attempts"][0]["outcome"] == "confirmed_rejection"
    if failure == "rate_limit":
        assert recipient["status"] == "pending" and recipient["next_attempt_at"] == outbox_env[0] + 123
    else:
        assert recipient["status"] == "rejected"
    if failure == "forbidden":
        assert 10 not in storage.load_subscribers()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["unsubscribe", "resubscribe", "ttl", "attempts"])
async def test_digest_terminal_maintenance_never_sends_or_claims_success(outbox_env, notification_batch_factory, terminal):
    storage.save_subscribers({10: "only"})
    await _enqueue(notification_batch_factory, count=10, digest=True)
    journal = storage.load_event_journal()
    unit = journal["outbox"]["plans"][0]["units"][0]
    if terminal in {"unsubscribe", "resubscribe"}:
        storage.save_subscribers({})
        if terminal == "resubscribe":
            storage.save_subscribers({10: "new membership"})
    elif terminal == "ttl":
        outbox_env[0] += LIFETIME
    else:
        for index in range(MAX_ATTEMPTS):
            begin_attempt(unit["recipients"]["10"], outbox_env[0] + index)
        outbox_env[0] += MAX_ATTEMPTS
        storage.save_event_journal(journal)
    bot = AsyncMock()
    await delivery.dispatch_notifications(bot)
    bot.send_message.assert_not_awaited()
    recipient = storage.load_event_journal()["outbox"]["plans"][0]["units"][0]["recipients"]["10"]
    assert recipient["status"] == ("cancelled" if terminal in {"unsubscribe", "resubscribe"} else "expired")


@pytest.mark.asyncio
@pytest.mark.parametrize("identical", [False, True])
async def test_digest_restore_during_acceptance_invalidates_shared_ack(outbox_env, notification_batch_factory, identical):
    storage.save_subscribers({10: "only"})
    await _enqueue(notification_batch_factory, count=10, digest=True)
    bot = AsyncMock()

    async def send(**kwargs):
        archive = _recovery() if identical else _zip({"known_users.json": {"version": 1, "users": {}}})
        await backup.restore_backup_zip(archive)
        return object()

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    unit = storage.load_event_journal()["outbox"]["plans"][0]["units"][0]
    assert unit["recipients"]["10"]["status"] == "pending"
    assert unit["recipients"]["10"]["attempts"][-1]["outcome"] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["uncertain", "forbidden"])
async def test_multifragment_digest_partial_success_preserves_order_and_stops_chat(outbox_env, journal_factory, outcome):
    storage.save_subscribers({10: "first", 20: "second"})

    def factory(count):
        journal = journal_factory(count=count)
        journal["events"][0]["title"].update(name="😀" * 10000, url="/animes/11")
        return journal

    await _enqueue(factory, count=10, digest=True)
    units = storage.load_event_journal()["outbox"]["plans"][0]["units"]
    seen = {10: [], 20: []}
    bot = AsyncMock()

    async def send(**kwargs):
        cid = kwargs["chat_id"]
        seen[cid].append(kwargs["text"])
        if cid == 10 and len(seen[cid]) == 2:
            method = SendMessage(chat_id=10, text="x")
            if outcome == "uncertain":
                raise TelegramNetworkError(method, "lost response")
            raise TelegramForbiddenError(method, "blocked")
        return object()

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert seen[10] == [unit["payload"]["text"] for unit in units[:2]]
    assert seen[20] == [unit["payload"]["text"] for unit in units]
    journal = storage.load_event_journal()
    actual = journal["outbox"]["plans"][0]["units"]
    assert actual[0]["recipients"]["10"]["status"] == "delivered"
    assert actual[1]["recipients"]["10"]["status"] == ("pending" if outcome == "uncertain" else "rejected")
    assert all(unit["recipients"]["10"]["status"] == ("pending" if outcome == "uncertain" else "cancelled") for unit in actual[2:])
    assert all(unit["recipients"]["20"]["status"] == "delivered" for unit in actual)


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [False, True])
@pytest.mark.parametrize("outcome", ["uncertain", "forbidden"])
@pytest.mark.parametrize("status", ["watching", "completed", "dropped", "on_hold", "rewatching"])
async def test_split_coalesced_status_keeps_both_ids_owed_until_every_part_finishes(outbox_env, coalescing_journal_factory, summary, outcome, status):
    storage.save_subscribers({10: "first", 20: "second"})

    def factory(count):
        return coalescing_journal_factory(count=count, long_title=True, status=status)

    await _enqueue(factory, count=3 if summary else 2, digest=True)
    plan = storage.load_event_journal()["outbox"]["plans"][0]
    assert plan["version"] == 5 and plan["presentation"] == ("digest" if summary else "ordinary")
    units = plan["units"]
    pair_parts = [unit for unit in units if 0 in unit["entries"]]
    assert len(pair_parts) > 2 and all(unit["events"][:2] == [[1, 2], [2, 3]] for unit in pair_parts)
    seen = {10: [], 20: []}
    bot = AsyncMock()

    async def send(**kwargs):
        cid = kwargs["chat_id"]
        seen[cid].append(kwargs["text"])
        if cid == 10 and len(seen[cid]) == 2:
            method = SendMessage(chat_id=10, text="x")
            if outcome == "uncertain":
                raise TelegramNetworkError(method, "accepted but lost response")
            raise TelegramForbiddenError(method, "blocked")
        return object()

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert seen[10] == [unit["payload"]["text"] for unit in units[:2]]
    assert seen[20] == [unit["payload"]["text"] for unit in units]
    journal = storage.load_event_journal()
    actual = journal["outbox"]["plans"][0]["units"]
    assert actual[0]["recipients"]["10"]["status"] == "delivered"
    assert actual[1]["recipients"]["10"]["status"] == ("pending" if outcome == "uncertain" else "rejected")
    assert all(unit["recipients"]["10"]["status"] == ("pending" if outcome == "uncertain" else "cancelled") for unit in actual[2:])
    assert all(unit["recipients"]["20"]["status"] == "delivered" for unit in actual)
    assert journal["outbox"]["completed_seq"] == 0
    assert all(record["plan_id"] == plan["plan_id"] and "recipients" not in record for record in journal["outbox"]["records"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "coalesced"), [
    ("completed", False),
    ("completed", True),
    ("planned", False),
    ("watching", False),
    ("watching", True),
])
async def test_standalone_feedback_controls_bind_source_recipient_and_first_possible_attempt(
    outbox_env, journal_factory, coalescing_journal_factory, kind, coalesced,
):
    def factory(count):
        if coalesced:
            journal = coalescing_journal_factory(count=count, status=kind)
        else:
            journal = journal_factory(count=count)
        if kind != "completed":
            journal["events"][-1].update(event_type=kind, score=None)
        return journal

    await _enqueue(factory, count=2 if coalesced else 1, digest=coalesced)
    cutoff = int(outbox_env[0]) + feedback_state.WINDOW

    bot = AsyncMock()

    async def send(**kwargs):
        if kwargs["chat_id"] == 10 and bot.send_message.await_count < 4:
            raise TimeoutError

    bot.send_message.side_effect = send
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_count == 3
    first_calls = {call.kwargs["chat_id"]: call.kwargs for call in bot.send_message.await_args_list}
    assert "reply_markup" not in first_calls[-100]
    assert "reply_markup" in first_calls[20]
    token = first_calls[10]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    lease = storage.notification_memberships()[10]
    journal = storage.load_event_journal()
    source = journal["events"][1 if coalesced else 0]
    key = feedback_state.event_key(journal["journal_id"], source["history_id"])
    assert feedback_state.read_token(token, lease, 10, int(outbox_env[0])) == (key, cutoff)

    outbox_env[0] += 60
    await delivery.dispatch_notifications(bot)
    assert bot.send_message.await_args.kwargs["chat_id"] == 10
    assert bot.send_message.await_args.kwargs["reply_markup"] == first_calls[10]["reply_markup"]
