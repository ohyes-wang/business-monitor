from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Optional

import aiosqlite

from backend.core.history_plot import plot_history
from backend.core.plugin_fingerprints import migrate_cached_fingerprints, migrate_fingerprint
from backend.core.redaction import redact_legacy_website_alert
from backend.core.schema import AlertEvent, AlertLevel, Incident, IncidentObservation, MetricItem, ModuleCategory


_INCIDENT_CENTER_CLEARED_THROUGH = "incident_center:cleared_through_id"
_FINGERPRINT_CHECKPOINT = "migration:external-fingerprint-v1:checkpoint"


def _event_fields(row: aiosqlite.Row) -> dict:
    fields = dict(row)
    if fields["category"] == ModuleCategory.WEBSITE:
        fields["message"] = redact_legacy_website_alert(fields["message"])
    return fields


class AsyncStorage:
    """SQLite 异步存储层（指标历史、告警流水、异常事件、键值持久化）。"""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self.db_path))
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL;")
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS metric_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module_id TEXT NOT NULL,
                metric_key TEXT NOT NULL,
                numeric_value REAL,
                status TEXT NOT NULL,
                recorded_at INTEGER NOT NULL
            )
            """
        )
        await self._db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_metric_samples_lookup
            ON metric_samples(module_id, metric_key, recorded_at)
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module_id TEXT NOT NULL,
                category TEXT NOT NULL,
                level TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                acked_at INTEGER
            )
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS app_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module_id TEXT NOT NULL,
                category TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                first_seen_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                occurrences INTEGER NOT NULL,
                resolved_at INTEGER,
                dismissed_at INTEGER
            )
            """
        )
        await self._db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_incidents_active
            ON incidents(module_id, fingerprint) WHERE resolved_at IS NULL
            """
        )
        await self._db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_incidents_recent
            ON incidents((resolved_at IS NOT NULL), COALESCE(resolved_at, last_seen_at) DESC, id DESC)
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS incident_metric_scopes (
                incident_id INTEGER NOT NULL,
                started_at INTEGER NOT NULL,
                metric_keys TEXT NOT NULL,
                PRIMARY KEY (incident_id, started_at)
            )
            """
        )
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_incidents_module_time ON incidents(module_id, first_seen_at)")
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    def _require_db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("AsyncStorage has not been initialized")
        return self._db

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[aiosqlite.Connection]:
        # Writes on the shared connection must not commit another coroutine's transaction.
        async with self._write_lock:
            db = self._require_db()
            try:
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    @asynccontextmanager
    async def serialized_read(self) -> AsyncIterator[aiosqlite.Connection]:
        """Read multiple rows consistently with writes on this application connection."""
        async with self._write_lock:
            yield self._require_db()

    def transaction(self) -> AbstractAsyncContextManager[aiosqlite.Connection]:
        """Use the same write lock and transaction boundary from a feature repository."""
        return self._write()

    async def record_metrics(self, module_id: str, metrics: list[MetricItem], recorded_at: int) -> None:
        rows = [
            (module_id, m.key, m.numeric_value, m.status.value, recorded_at)
            for m in metrics
            if m.numeric_value is not None
        ]
        if not rows:
            return
        async with self._write() as db:
            await db.executemany(
                """
                INSERT INTO metric_samples (module_id, metric_key, numeric_value, status, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )

    async def query_history(
        self, module_id: str, metric_key: str, hours: int = 24
    ) -> list[dict[str, float | int | str | None]]:
        db = self._require_db()
        since = int(time.time()) - max(1, hours) * 3600
        async with db.execute(
            """
            SELECT numeric_value, status, recorded_at
            FROM metric_samples
            WHERE module_id = ? AND metric_key = ? AND recorded_at >= ?
            ORDER BY recorded_at ASC
            """,
            (module_id, metric_key, since),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "numeric_value": row["numeric_value"],
                "status": row["status"],
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    async def query_plot_history(
        self, module_id: str, keys: list[str], hours: int, limit: int,
        policy: str | None = None, max_gap: int | None = None,
    ) -> dict:
        db = self._require_db()
        end = int(time.time())
        placeholders = ",".join("?" for _ in keys)
        async with db.execute(
            f"""SELECT recorded_at, numeric_value, status, metric_key FROM metric_samples
                WHERE module_id = ? AND metric_key IN ({placeholders}) AND recorded_at BETWEEN ? AND ?
                ORDER BY recorded_at, id""",
            (module_id, *keys, end - hours * 3600, end),
        ) as cursor:
            rows = await cursor.fetchall()
        return await asyncio.to_thread(plot_history, rows, keys, limit, policy, max_gap)

    async def daily_metric_samples(
        self, module_id: str, metric_key: str, start: int, end: int
    ) -> list[tuple[int, float]]:
        db = self._require_db()
        async with db.execute(
            """
            SELECT recorded_at, numeric_value FROM metric_samples
            WHERE module_id = ? AND metric_key = ? AND recorded_at >= ? AND recorded_at < ?
            AND status IN ('ok', 'warn')
            ORDER BY recorded_at, id
            """,
            (module_id, metric_key, start, end),
        ) as cursor:
            return [(row["recorded_at"], row["numeric_value"]) for row in await cursor.fetchall()]

    async def count_daily_alerts(self, module_ids: list[str], start: int, end: int) -> tuple[int, int]:
        if not module_ids:
            return 0, 0
        placeholders = ", ".join("?" for _ in module_ids)
        async with self._require_db().execute(
            f"""
            SELECT COUNT(*), COUNT(CASE WHEN category = 'server' THEN 1 END) FROM alert_events
            WHERE module_id IN ({placeholders}) AND created_at >= ? AND created_at < ?
            AND level IN ('warn', 'error')
            """,
            (*module_ids, start, end),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0]), int(row[1])

    async def recent_daily_alerts(self, module_ids: list[str], start: int, end: int) -> list[tuple[str, str, str, int]]:
        if not module_ids:
            return []
        placeholders = ", ".join("?" for _ in module_ids)
        async with self._require_db().execute(
            f"""
            SELECT module_id, level, fingerprint, created_at FROM alert_events
            WHERE module_id IN ({placeholders}) AND created_at >= ? AND created_at < ?
            AND level IN ('warn', 'error')
            ORDER BY created_at DESC, id DESC LIMIT 6
            """,
            (*module_ids, start, end),
        ) as cursor:
            return [
                (row["module_id"], row["level"], row["fingerprint"], row["created_at"])
                for row in await cursor.fetchall()
            ]

    async def insert_alert(
        self,
        module_id: str,
        category: ModuleCategory,
        level: AlertLevel,
        fingerprint: str,
        message: str,
        created_at: Optional[int] = None,
    ) -> AlertEvent:
        ts = created_at or int(time.time())
        async with self._write() as db:
            cursor = await db.execute(
                """
                INSERT INTO alert_events (module_id, category, level, fingerprint, message, created_at, acked_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (module_id, category.value, level.value, fingerprint, message, ts),
            )
        return AlertEvent(
            id=cursor.lastrowid,
            module_id=module_id,
            category=category,
            level=level,
            fingerprint=fingerprint,
            message=message,
            created_at=ts,
            acked_at=None,
        )

    async def list_alerts(self, limit: int = 100) -> list[AlertEvent]:
        db = self._require_db()
        async with db.execute(
            """
            SELECT id, module_id, category, level, fingerprint, message, created_at, acked_at
            FROM alert_events
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (max(1, min(limit, 500)),),
        ) as cursor:
            rows = await cursor.fetchall()
        return [AlertEvent(**_event_fields(row)) for row in rows]

    async def ack_alert(self, alert_id: int) -> bool:
        now = int(time.time())
        async with self._write() as db:
            cursor = await db.execute(
                "UPDATE alert_events SET acked_at = ? WHERE id = ? AND acked_at IS NULL",
                (now, alert_id),
            )
        return cursor.rowcount > 0

    async def sync_incidents(
        self,
        module_id: str,
        category: ModuleCategory,
        observations: list[IncidentObservation],
        observed_at: int,
        *,
        resolve_missing: bool = True,
        recovered_fingerprints: set[str] | None = None,
        keep_open: set[str] | None = None,
        dismissed_at: int | None = None,
        count_observation: bool = True,
    ) -> list[Incident]:
        """Apply one poll's observations. A restored snapshot may seed a row without counting a poll."""
        by_fingerprint = {observation.fingerprint: observation for observation in observations}
        recovered = (recovered_fingerprints or set()) - by_fingerprint.keys()
        if not (by_fingerprint or resolve_missing or recovered):
            return []

        updates: list[Incident] = []
        async with self._write() as db:
            for observation in by_fingerprint.values():
                async with db.execute(
                    """
                    INSERT INTO incidents (
                        module_id, category, fingerprint, level, message,
                        first_seen_at, last_seen_at, occurrences, dismissed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(module_id, fingerprint) WHERE resolved_at IS NULL DO UPDATE SET
                        level = CASE WHEN ? AND excluded.last_seen_at >= incidents.last_seen_at
                            THEN excluded.level ELSE incidents.level END,
                        message = CASE WHEN ? AND excluded.last_seen_at >= incidents.last_seen_at
                            THEN excluded.message ELSE incidents.message END,
                        last_seen_at = CASE WHEN ? THEN MAX(incidents.last_seen_at, excluded.last_seen_at)
                            ELSE incidents.last_seen_at END,
                        occurrences = incidents.occurrences + ?,
                        dismissed_at = COALESCE(incidents.dismissed_at, excluded.dismissed_at)
                    RETURNING *
                    """,
                    (module_id, category.value, observation.fingerprint, observation.level.value,
                     observation.message, observed_at, observed_at, dismissed_at,
                     count_observation, count_observation, count_observation, int(count_observation)),
                ) as cursor:
                    incident = Incident(**_event_fields(await cursor.fetchone()))
                    updates.append(incident)
                if count_observation and observed_at == incident.last_seen_at:
                    # Only scope transitions get their own timestamp. A single incident keeps its id and dismissal.
                    keys = json.dumps(sorted(set(observation.metric_keys)))
                    async with db.execute(
                        """
                        INSERT INTO incident_metric_scopes (incident_id, started_at, metric_keys)
                        SELECT ?, ?, ? WHERE ? != COALESCE((
                            SELECT metric_keys FROM incident_metric_scopes WHERE incident_id = ?
                            ORDER BY started_at DESC LIMIT 1
                        ), '[]')
                        ON CONFLICT(incident_id, started_at) DO UPDATE SET metric_keys = excluded.metric_keys
                        """,
                        (incident.id, observed_at, keys, keys, incident.id),
                    ) as scope_update:
                        incident.metric_scope_changed = scope_update.rowcount > 0

            if resolve_missing or recovered:
                conditions = ["module_id = ?", "resolved_at IS NULL"]
                fingerprints = sorted(by_fingerprint.keys() | (keep_open or set())) if resolve_missing else sorted(recovered)
                if fingerprints:
                    operator = "NOT IN" if resolve_missing else "IN"
                    placeholders = ", ".join("?" for _ in fingerprints)
                    conditions.append(f"fingerprint {operator} ({placeholders})")
                where = " AND ".join(conditions)
                async with db.execute(
                    f"UPDATE incidents SET resolved_at = MAX(?, last_seen_at) WHERE {where} RETURNING *",
                    (observed_at, module_id, *fingerprints),
                ) as cursor:
                    updates.extend(Incident(**_event_fields(row)) for row in await cursor.fetchall())
        return updates

    async def dismiss_incidents(
        self,
        module_id: str,
        fingerprints: set[str],
        dismissed_at: int,
        *,
        reminder_key: str | None = None,
    ) -> list[Incident]:
        """Mark matching active events and, when provided, save the reminder preference atomically."""
        if not fingerprints and reminder_key is None:
            return []
        async with self._write() as db:
            if reminder_key is not None:
                await self._upsert_kv(db, f"alert-dismissed:{module_id}", reminder_key, dismissed_at)
            if not fingerprints:
                return []
            placeholders = ", ".join("?" for _ in fingerprints)
            async with db.execute(
                f"""
                UPDATE incidents SET dismissed_at = ?
                WHERE module_id = ? AND resolved_at IS NULL AND dismissed_at IS NULL
                    AND fingerprint IN ({placeholders})
                RETURNING *
                """,
                (dismissed_at, module_id, *sorted(fingerprints)),
            ) as cursor:
                return [Incident(**_event_fields(row)) for row in await cursor.fetchall()]

    async def list_incidents(self, limit: int = 100) -> list[Incident]:
        # Readers see either the previous or the completed update for the whole module.
        async with self._write_lock:
            return await self._list_incidents_after(limit, 0)

    async def list_visible_incidents(self, limit: int = 100) -> tuple[list[Incident], int]:
        async with self._write_lock:
            cleared_through_id = int(await self.get_kv(_INCIDENT_CENTER_CLEARED_THROUGH) or 0)
            return await self._list_incidents_after(limit, cleared_through_id), cleared_through_id

    async def _list_incidents_after(self, limit: int, after_id: int) -> list[Incident]:
        async with self._require_db().execute(
            """
            SELECT * FROM incidents WHERE id > ?
            ORDER BY (resolved_at IS NOT NULL), COALESCE(resolved_at, last_seen_at) DESC, id DESC
            LIMIT ?
            """,
            (after_id, max(1, min(limit, 500))),
        ) as cursor:
            return [Incident(**_event_fields(row)) for row in await cursor.fetchall()]

    async def clear_incident_center(self) -> int:
        """Hide existing incident IDs in the center while retaining each episode and its updates."""
        async with self._write() as db, db.execute(
            """
            INSERT INTO app_kv (key, value, updated_at)
            VALUES (?, COALESCE((SELECT MAX(id) FROM incidents), 0), ?)
            ON CONFLICT(key) DO UPDATE SET
                value = MAX(CAST(app_kv.value AS INTEGER), CAST(excluded.value AS INTEGER)),
                updated_at = excluded.updated_at
            RETURNING value
            """,
            (_INCIDENT_CENTER_CLEARED_THROUGH, int(time.time())),
        ) as cursor:
            return int((await cursor.fetchone())[0])

    async def incident_intervals(self, module_id: str, start: int, end: int) -> list[dict]:
        """Find overlapping episodes regardless of when they started or when a reminder was closed."""
        async with self._write_lock, self._require_db().execute(
            """
            WITH matching AS (
                SELECT * FROM incidents WHERE module_id = ? AND first_seen_at <= ?
                    AND (resolved_at IS NULL OR resolved_at >= ?)
            ), scopes AS (
                SELECT s.* FROM incident_metric_scopes s JOIN matching i ON i.id = s.incident_id
                UNION ALL
                SELECT i.id, i.first_seen_at, '[]' FROM matching i WHERE NOT EXISTS (
                    SELECT 1 FROM incident_metric_scopes s WHERE s.incident_id = i.id AND s.started_at = i.first_seen_at
                )
            ), periods AS (
                SELECT *, LEAD(started_at) OVER (PARTITION BY incident_id ORDER BY started_at) AS next_scope
                FROM scopes
            )
            SELECT i.*, p.started_at AS start_at, COALESCE(p.next_scope, i.resolved_at) AS end_at,
                   p.metric_keys AS scope_keys
            FROM matching i JOIN periods p ON i.id = p.incident_id
            WHERE p.started_at <= ? AND (p.next_scope IS NULL OR p.next_scope > ?)
            ORDER BY p.started_at, i.id
            """,
            (module_id, end, start, end, start),
        ) as cursor:
            return [
                {"incident": Incident(**_event_fields(row)), "start_at": row["start_at"], "end_at": row["end_at"],
                 "metric_keys": json.loads(row["scope_keys"])}
                for row in await cursor.fetchall()
            ]

    async def get_kv(self, key: str) -> Optional[str]:
        db = self._require_db()
        async with db.execute("SELECT value FROM app_kv WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
        return str(row["value"]) if row else None

    async def historical_plugin_types(self) -> dict[str, str]:
        db = self._require_db()
        async with db.execute("""
            SELECT substr(key, 10), json_extract(value, '$.plugin_type') FROM app_kv
            WHERE key GLOB 'snapshot:*' AND json_valid(value)
        """) as cursor:
            return {module_id: kind for module_id, kind in await cursor.fetchall() if isinstance(kind, str) and kind}

    async def prepare_external_fingerprints(self, module_id: str) -> bytes:
        """Migrate only this module's fingerprint fields and retain its salt for future polls."""
        marker = f"external-fingerprint-v1:{module_id}"
        async with self._write() as db:
            # The salt and transformed rows must become visible together, including on retry.
            await db.execute("BEGIN IMMEDIATE")
            stored = await self.get_kv(marker)
            if stored:
                return bytes.fromhex(stored)
            salt = secrets.token_bytes(32)
            changed = False
            await db.execute("PRAGMA secure_delete = ON")
            for table in ("alert_events", "incidents"):
                async with db.execute(f"SELECT DISTINCT fingerprint FROM {table} WHERE module_id = ?", (module_id,)) as cur:
                    old_values = [row[0] for row in await cur.fetchall()]
                for old in old_values:
                    new = migrate_fingerprint(salt, old)
                    if new != old:
                        await db.execute(f"UPDATE {table} SET fingerprint = ? WHERE module_id = ? AND fingerprint = ?",
                                         (new, module_id, old))
                        changed = True
            now = int(time.time())
            for prefix in ("snapshot", "suspended"):
                key = f"{prefix}:{module_id}"
                raw = await self.get_kv(key)
                try:
                    cache = json.loads(raw or "null")
                except ValueError:
                    continue
                if not isinstance(cache, dict):
                    continue
                updated, dismissal = migrate_cached_fingerprints(salt, cache)
                if not updated:
                    continue
                if dismissal:
                    old_key, new_key = dismissal
                    await db.execute("UPDATE app_kv SET value = ? WHERE key = ? AND value = ?",
                                     (new_key, f"alert-dismissed:{module_id}", old_key))
                await self._upsert_kv(db, key, json.dumps(cache, ensure_ascii=False), now)
                changed = True
            await self._upsert_kv(db, marker, salt.hex(), now)
            if changed:
                await self._upsert_kv(db, _FINGERPRINT_CHECKPOINT, "1", now)
        return salt

    async def checkpoint_migrated_fingerprints(self) -> None:
        async with self._write() as db:
            if not await self.get_kv(_FINGERPRINT_CHECKPOINT):
                return
            async with db.execute("PRAGMA busy_timeout") as cur:
                timeout = (await cur.fetchone())[0]
            try:
                await db.execute("PRAGMA busy_timeout = 0")
                async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
                    busy = (await cur.fetchone())[0]
                if not busy:
                    await db.execute("DELETE FROM app_kv WHERE key = ?", (_FINGERPRINT_CHECKPOINT,))
            except aiosqlite.OperationalError:
                logging.getLogger(__name__).warning("SQLite fingerprint migration checkpoint deferred")
            finally:
                await db.execute(f"PRAGMA busy_timeout = {int(timeout)}")

    async def set_kv(self, key: str, value: str) -> None:
        async with self._write() as db:
            await self._upsert_kv(db, key, value, int(time.time()))

    @staticmethod
    async def _upsert_kv(db: aiosqlite.Connection, key: str, value: str, now: int) -> None:
        await db.execute(
            """
            INSERT INTO app_kv (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now),
        )

    async def cleanup_old_data(
        self, retention_days: int, now_ts: Optional[int] = None
    ) -> dict[str, int]:
        """清理超期指标与已确认超期告警（未确认告警严格保留）。"""
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
            raise ValueError("retention_days must be an integer >= 1")
        now = now_ts if now_ts is not None else int(time.time())
        cutoff = now - retention_days * 86400

        async with self._write() as db:
            cur_metrics = await db.execute(
                "DELETE FROM metric_samples WHERE recorded_at < ?",
                (cutoff,),
            )
            cur_alerts = await db.execute(
                "DELETE FROM alert_events WHERE created_at < ? AND acked_at IS NOT NULL",
                (cutoff,),
            )
        return {
            "metrics_deleted": cur_metrics.rowcount if cur_metrics.rowcount >= 0 else 0,
            "alerts_deleted": cur_alerts.rowcount if cur_alerts.rowcount >= 0 else 0,
            "cutoff": cutoff,
        }
