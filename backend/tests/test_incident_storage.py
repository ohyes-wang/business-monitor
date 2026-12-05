from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from backend.core.schema import AlertLevel, IncidentObservation, ModuleCategory
from backend.core.storage import AsyncStorage


def _warning(fingerprint: str, message: str = "发现异常") -> IncidentObservation:
    return IncidentObservation(fingerprint=fingerprint, level=AlertLevel.WARN, message=message)


@pytest.mark.asyncio
async def test_intersecting_intervals_keep_original_episode_and_scope_changes(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "timeline.db")
    await storage.init()
    try:
        async def observe(module: str, ts: int, keys: list[str] | None):
            obs = [] if keys is None else [_warning("finance_metrics_partial").model_copy(update={"metric_keys": keys})]
            return await storage.sync_incidents(module, ModuleCategory.WEBSITE, obs, ts)

        await observe("jy", 1, [])
        await observe("jy", 5, None)
        original, = await observe("jy", 10, [])  # Old event without a known metric.
        await observe("jy", 20, ["finance_gateway_balance"])
        await observe("jy", 25, ["finance_gateway_balance"])
        await storage.dismiss_incidents("jy", {"finance_metrics_partial"}, 26)
        await observe("jy", 30, ["finance_recharge_today"])
        await observe("jy", 40, None)
        ongoing, = await observe("jy", 50, ["finance_gateway_balance"])
        await observe("cs", 50, [])
        intervals = await storage.incident_intervals("jy", 15, 53)
        assert [(i["start_at"], i["end_at"], i["metric_keys"]) for i in intervals] == [
            (10, 20, []), (20, 30, ["finance_gateway_balance"]), (30, 40, ["finance_recharge_today"]),
            (50, None, ["finance_gateway_balance"]),
        ]
        assert [(i["incident"].id, i["incident"].dismissed_at) for i in intervals] == [
            (original.id, 26), (original.id, 26), (original.id, 26), (ongoing.id, None),
        ]
        assert (await storage.incident_intervals("jy", 30, 35))[0]["start_at"] == 30
        assert not await storage.incident_intervals("jy", 41, 49)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_observations_dismissal_and_recurrence_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "incidents.db"
    storage = AsyncStorage(path)
    category = ModuleCategory.AGENCY
    await storage.init()
    try:
        original_alert = await storage.insert_alert("agency", category, AlertLevel.WARN, "need_visit", "回访", 100)
        opened, = await storage.sync_incidents("agency", category, [_warning("need_visit", "回访 3 人")], 100)
        repeated, = await storage.sync_incidents("agency", category, [_warning("need_visit", "回访 4 人")], 100)
        assert (repeated.id, repeated.first_seen_at, repeated.last_seen_at, repeated.occurrences) == (opened.id, 100, 100, 2)
        assert repeated.message == "回访 4 人"

        closed_notice, = await storage.dismiss_incidents("agency", {"need_visit"}, 105, reminder_key="reminder-key")
        assert closed_notice.dismissed_at == 105
        assert closed_notice.resolved_at is None
    finally:
        await storage.close()

    restored = AsyncStorage(path)
    await restored.init()
    try:
        assert await restored.get_kv("alert-dismissed:agency") == "reminder-key"
        persisted, = await restored.sync_incidents(
            "agency", category, [_warning("need_visit")], 108, dismissed_at=108, count_observation=False,
        )
        assert (persisted.id, persisted.occurrences, persisted.last_seen_at, persisted.dismissed_at) == (opened.id, 2, 100, 105)
        assert persisted.message == "回访 4 人"
        recovered, = await restored.sync_incidents("agency", category, [], 110)
        assert (recovered.id, recovered.last_seen_at, recovered.resolved_at, recovered.dismissed_at) == (opened.id, 100, 110, 105)

        reopened, = await restored.sync_incidents("agency", category, [_warning("need_visit")], 120)
        assert reopened.id != opened.id
        assert (reopened.first_seen_at, reopened.occurrences, reopened.dismissed_at) == (120, 1, None)
        assert [item.id for item in await restored.list_incidents()] == [reopened.id, opened.id]
        assert (await restored.list_alerts())[0].id == original_alert.id
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_parallel_updates_only_resolve_independently_observed_sites(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "parallel.db")
    category = ModuleCategory.SERVER
    await storage.init()
    try:
        cs = _warning("site_cs_failed")
        jy = _warning("site_jy_failed")
        await asyncio.gather(*[storage.sync_incidents("server", category, [cs, jy, cs], 100) for _ in range(8)])
        active = await storage.list_incidents()
        assert {item.fingerprint: item.occurrences for item in active} == {cs.fingerprint: 8, jy.fingerprint: 8}

        still_active, recovered = await storage.sync_incidents(
            "server", category, [jy], 130, resolve_missing=False, recovered_fingerprints={cs.fingerprint},
        )
        assert recovered.fingerprint == cs.fingerprint and recovered.resolved_at == 130
        assert still_active.fingerprint == jy.fingerprint and still_active.resolved_at is None
        assert still_active.occurrences == 9
        assert (await storage.list_incidents(1))[0].id == still_active.id
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_dismissal_and_reminder_preference_roll_back_together(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "atomic.db")
    await storage.init()
    try:
        await storage.sync_incidents("agency", ModuleCategory.AGENCY, [_warning("need_visit")], 100)
        await storage.set_kv("alert-dismissed:agency", "old-key")
        async with storage._write() as db:
            await db.execute(
                """
                CREATE TRIGGER fail_dismissal BEFORE UPDATE OF dismissed_at ON incidents
                BEGIN SELECT RAISE(ABORT, 'test write failed'); END
                """
            )

        with pytest.raises(sqlite3.IntegrityError):
            await storage.dismiss_incidents("agency", {"need_visit"}, 105, reminder_key="new-key")

        assert await storage.get_kv("alert-dismissed:agency") == "old-key"
        incident, = await storage.list_incidents()
        assert incident.dismissed_at is None
    finally:
        await storage.close()
