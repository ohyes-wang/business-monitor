from __future__ import annotations

import json
from collections.abc import Mapping

import aiosqlite

from backend.core.storage import AsyncStorage

from .catalog import (
    PriceGroup, PriceOverview, PriceOverviewHistory, PriceOverviewIndex, build_price_overview,
    compare_price_capture, empty_price_overview_index, legacy_plan_keys, update_price_overview_index,
)
from .providers import PRICE_PROVIDERS, PriceProvider


class PriceRepository:
    def __init__(self, storage: AsyncStorage, providers: Mapping[str, PriceProvider] = PRICE_PROVIDERS):
        self.storage = storage
        self.providers = providers

    async def init(self) -> None:
        async with self.storage.transaction() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS price_captures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    module_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    collected_at INTEGER NOT NULL,
                    catalog_json TEXT NOT NULL,
                    unavailable_groups_json TEXT NOT NULL,
                    changes_json TEXT NOT NULL,
                    change_count INTEGER NOT NULL,
                    has_previous INTEGER NOT NULL
                )
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_price_captures_module
                ON price_captures(module_id, source, id DESC)
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_price_captures_changes
                ON price_captures(module_id, source, id DESC) WHERE change_count > 0
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS price_overview_index (
                    module_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    capture_id INTEGER NOT NULL,
                    index_json TEXT NOT NULL,
                    PRIMARY KEY (module_id, source)
                )
                """
            )

    async def record_price_capture(self, module_id: str, source: str, payload: dict) -> None:
        capture = self.providers[source].normalize(source, payload)
        async with self.storage.transaction() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await self._latest_price_capture(db, module_id, source)
            previous = json.loads(row["catalog_json"]) if row is not None else None
            changes, catalog = compare_price_capture(previous, capture)
            if row is not None:
                older_group_times = await self._read_older_price_group_times(
                    db, module_id, source, row["id"], catalog, capture.unavailable_group_ids,
                )
                for group_id, collected_at in older_group_times.items():
                    catalog[group_id] = {**catalog[group_id], "collected_at": collected_at}
            overview = await self._read_price_overview_index(db, module_id, source, row, previous or {})
            overview = update_price_overview_index(overview, catalog, changes, capture.collected_at, previous)
            async with db.execute(
                """
                INSERT INTO price_captures (
                    module_id, source, collected_at, catalog_json, unavailable_groups_json,
                    changes_json, change_count, has_previous
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    module_id, source, capture.collected_at, json.dumps(catalog, ensure_ascii=False),
                    json.dumps(capture.unavailable_group_ids, ensure_ascii=False),
                    json.dumps(changes, ensure_ascii=False), len(changes), int(previous is not None),
                ),
            ) as cursor:
                capture_id = cursor.lastrowid
            await db.execute(
                """
                INSERT INTO price_overview_index (module_id, source, capture_id, index_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(module_id, source) DO UPDATE SET
                    capture_id = excluded.capture_id, index_json = excluded.index_json
                """,
                (module_id, source, capture_id, json.dumps(overview, ensure_ascii=False)),
            )

    async def _latest_price_capture(self, db: aiosqlite.Connection, module_id: str, source: str) -> aiosqlite.Row | None:
        async with db.execute(
            """
            SELECT capture.id, capture.collected_at, capture.catalog_json, capture.unavailable_groups_json, overview.index_json
            FROM price_captures AS capture
            LEFT JOIN price_overview_index AS overview ON overview.module_id = capture.module_id
                AND overview.source = capture.source AND overview.capture_id = capture.id
            WHERE capture.module_id = ? AND capture.source = ?
            ORDER BY capture.id DESC LIMIT 1
            """,
            (module_id, source),
        ) as cursor:
            return await cursor.fetchone()

    async def _read_price_overview_index(
        self, db: aiosqlite.Connection, module_id: str, source: str,
        latest: aiosqlite.Row | None, catalog: dict[str, PriceGroup],
    ) -> PriceOverviewIndex:
        if latest is None:
            return empty_price_overview_index()
        if latest["index_json"] is not None:
            return json.loads(latest["index_json"])
        history = PriceOverviewHistory(catalog)
        identified = await self._first_identified_capture(db, module_id, source) if self.providers[source].adopted_plan_ids else None
        async with db.execute(
            """
            SELECT id, collected_at, changes_json, CASE WHEN id < ? THEN catalog_json END AS legacy_catalog
            FROM price_captures
            WHERE module_id = ? AND source = ? AND id <= ? AND change_count > 0
            ORDER BY id DESC
            """,
            (identified[0] if identified else 0, module_id, source, latest["id"]),
        ) as cursor:
            async for row in cursor:
                aliases = {}
                if row["legacy_catalog"] and identified:
                    legacy = json.loads(row["legacy_catalog"])
                    aliases = {key: legacy_plan_keys(group, identified[1][key])
                               for key, group in legacy.items() if key in identified[1]}
                if history.add_record(json.loads(row["changes_json"]), row["collected_at"], aliases):
                    break
        return history.index

    async def _first_identified_capture(
        self, db: aiosqlite.Connection, module_id: str, source: str,
    ) -> tuple[int, dict[str, PriceGroup]] | None:
        # Anchor old names to their first observed official SKU. A later replacement can reuse the same name.
        async with db.execute(
            """SELECT id, catalog_json FROM price_captures
               WHERE module_id = ? AND source = ? AND EXISTS (
                   SELECT 1 FROM json_tree(CASE WHEN json_valid(catalog_json) THEN catalog_json END)
                   WHERE key = 'id' AND type = 'text'
               ) ORDER BY id LIMIT 1""", (module_id, source),
        ) as cursor:
            row = await cursor.fetchone()
        return (row["id"], json.loads(row["catalog_json"])) if row else None

    async def first_identified_groups(self, module_id: str, source: str) -> dict[str, PriceGroup]:
        async with self.storage.serialized_read() as db:
            first = await self._first_identified_capture(db, module_id, source)
        return first[1] if first else {}

    async def _read_older_price_group_times(
        self, db: aiosqlite.Connection, module_id: str, source: str, capture_id: int,
        catalog: dict[str, PriceGroup], unavailable: list[str],
    ) -> dict[str, int]:
        result = {}
        for product in unavailable:
            if product not in catalog or catalog[product].get("collected_at"):
                continue
            async with db.execute(
                """
                SELECT collected_at FROM price_captures AS capture
                WHERE module_id = ? AND source = ? AND id <= ?
                    AND NOT EXISTS (SELECT 1 FROM json_each(capture.unavailable_groups_json) WHERE value = ?)
                ORDER BY id DESC LIMIT 1
                """,
                (module_id, source, capture_id, product),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                result[product] = row["collected_at"]
        return result

    async def read_price_overview(self, module_id: str, source: str, *, include_rate: bool = False) -> PriceOverview:
        async with self.storage.serialized_read() as db:
            latest = await self._latest_price_capture(db, module_id, source)
            if latest is None:
                return build_price_overview(self.providers[source].roles_for_group, {}, [], empty_price_overview_index(), None, {})
            catalog = json.loads(latest["catalog_json"])
            unavailable = json.loads(latest["unavailable_groups_json"])
            if not isinstance(catalog, dict) or not isinstance(unavailable, list):
                raise ValueError("报价记录结构无效")
            overview = await self._read_price_overview_index(db, module_id, source, latest, catalog)
            older_group_times = await self._read_older_price_group_times(
                db, module_id, source, latest["id"], catalog, unavailable,
            )
        return build_price_overview(
            self.providers[source].roles_for_group, catalog, unavailable, overview,
            latest["collected_at"], older_group_times, include_rate=include_rate,
        )

    async def list_price_captures(
        self, module_id: str, source: str, *, limit: int, before_id: int | None, changed_only: bool,
    ) -> dict:
        clauses = ["module_id = ?", "source = ?"]
        params: list[int | str] = [module_id, source]
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if changed_only:
            clauses.append("change_count > 0")
        params.append(limit + 1)
        where = " AND ".join(clauses)
        async with self.storage.serialized_read() as db, db.execute(
            f"""
            SELECT id, collected_at, unavailable_groups_json, changes_json, has_previous
            FROM price_captures WHERE {where} ORDER BY id DESC LIMIT ?
            """,
            params,
        ) as cursor:
            rows = await cursor.fetchall()
        records = [
            {
                "id": row["id"],
                "collected_at": row["collected_at"],
                "has_previous": bool(row["has_previous"]),
                "unavailable_group_ids": json.loads(row["unavailable_groups_json"]),
                "changes": json.loads(row["changes_json"]),
            }
            for row in rows[:limit]
        ]
        return {"records": records, "next_before_id": records[-1]["id"] if len(rows) > limit else None}
