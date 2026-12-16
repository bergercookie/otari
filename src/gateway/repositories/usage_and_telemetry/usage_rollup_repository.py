"""Data access for ``usage_hourly``, the usage log summed by hour. Flushes, never commits.

The cells are kept exact as the usage log changes:

* every ORM insert of a usage row adds it to its cell in the same flush
  (:func:`install_usage_rollup`), so a row and its cell commit or roll back together;
* an insert that bypasses the ORM adds its rows with :meth:`UsageRollupRepository.add_rows`;
* a change to rows already written (an account's rows reassigned, imported rows
  repriced or deleted) rebuilds the hours it touched with
  :meth:`UsageRollupRepository.rebuild`.

A cell is built by one ``INSERT ... SELECT ... GROUP BY`` over the usage log
(``usage_cells``), with the same per-row expressions the summaries read, so a
cell and a pass over its rows agree by construction.
"""

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Never

from sqlalchemy import (
    ColumnElement,
    Connection,
    Float,
    Select,
    case,
    delete,
    event,
    func,
    inspect,
    select,
    union_all,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, UOWTransaction

from gateway.core.sql import canonical_bucket, dialect_name, in_workspaces, match_any
from gateway.core.unit_of_work import UnitOfWork
from gateway.models.usage import ROLLUP_NO_STATUS_CODE, ROLLUP_NONE, UsageHourly, UsageHourlyCoverage
from gateway.repositories.base_repository import BaseRepository
from gateway.repositories.usage_and_telemetry.usage_log_repository import (
    HOUR_S,
    UsageFilters,
    UsageScope,
    totals_from_mapping,
    usage_cells,
    usage_conditions,
    usage_ids,
)
from gateway.schemas.usage_and_telemetry import Bucket, UsageGroupRow, UsageSeriesPoint, UsageTotals

# Rows per statement when a flush adds many: the ids go into an ``IN`` list.
_ADD_CHUNK = 500
_COVERAGE_ID = 1
# The advisory lock the rollup's refresh takes, an arbitrary constant.
_LOCK_ID = 7_394_211_603


def _upsert(dialect: str, cells: Select[Any], *, replace: bool) -> Any:
    """Write ``cells`` into ``usage_hourly``: added to what a cell holds, or replacing it."""
    insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
    statement = insert(UsageHourly).from_select(list(cells.selected_columns.keys()), cells)
    table = inspect(UsageHourly)
    key = [column.name for column in table.primary_key]
    return statement.on_conflict_do_update(
        index_elements=key,
        set_={
            column.name: statement.excluded[column.name] if replace else column + statement.excluded[column.name]
            for column in table.columns
            if column.name not in key
        },
    )


# The summary dimensions a cell is keyed by, to the column that keys them.
CELL_DIMENSIONS: dict[str, str] = {
    "model": "model",
    "user": "user_id",
    "api_key": "api_key_id",
    "source": "source",
    "endpoint": "endpoint",
    "provider": "provider",
}


def reads_cells(filters: UsageFilters) -> bool:
    """Whether every filter set is one a cell is keyed by."""
    return not (
        filters.tags
        or filters.source_label is not None
        or filters.priced is not None
        or filters.tool is not None
        or filters.request_group_id
    )


@dataclass(frozen=True)
class CellWindow:
    """A summary's rows as cells: whole hours from ``first_hour`` up to ``last_hour`` from the
    rollup, and the partial hours on either side summed from the usage log.
    """

    filters: UsageFilters
    scope: UsageScope
    start: datetime
    end: datetime
    first_hour: int
    last_hour: int


def _kept_conditions(filters: UsageFilters, scope: UsageScope) -> list[ColumnElement[bool]]:
    cell = UsageHourly
    conditions: list[ColumnElement[bool]] = []
    if scope.workspaces is not None:
        conditions.append(in_workspaces(cell.workspace_id, scope.workspaces))
    if scope.api_key_id is not None:
        conditions.append(cell.api_key_id == scope.api_key_id)
    if filters.workspace_id is not None:
        conditions.append(cell.workspace_id == filters.workspace_id)
    if filters.user_id:
        conditions.append(match_any(cell.user_id, filters.user_id))
    if filters.status is not None:
        conditions.append(cell.status == filters.status)
    if filters.status_code is not None:
        conditions.append(cell.status_code == filters.status_code)
        if filters.status is None:
            conditions.append(cell.status == "error")
    if filters.model:
        conditions.append(match_any(cell.model, filters.model))
    if filters.endpoint is not None:
        conditions.append(cell.endpoint == filters.endpoint)
    if filters.provider is not None:
        conditions.append(cell.provider == filters.provider)
    if filters.source is not None:
        conditions.append(cell.source == filters.source)
    if filters.api_key_id:
        conditions.append(match_any(cell.api_key_id, filters.api_key_id))
    if filters.counts_toward_budget is not None:
        conditions.append(cell.counts_toward_budget == filters.counts_toward_budget)
    if filters.deployment_paid is not None:
        conditions.append(cell.deployment_paid == filters.deployment_paid)
    return conditions


def _counted(cells: Any, status_filter: str | None) -> Any:
    """Rows that are requests, as the summaries count them: not the absorbed attempts, unless those are asked for."""
    if status_filter == "absorbed":
        return cells.c.rows
    return case((cells.c.status != "absorbed", cells.c.rows), else_=0)


def _sum(expr: Any, zero: Any = 0) -> Any:
    return func.coalesce(func.sum(expr), zero)


def _key(value: Any) -> Any:
    return None if value in (ROLLUP_NONE, ROLLUP_NO_STATUS_CODE) else value


def _chunks(ids: Sequence[str]) -> list[Sequence[str]]:
    return [ids[start : start + _ADD_CHUNK] for start in range(0, len(ids), _ADD_CHUNK)]


def _hour_start(hour: int) -> datetime:
    return datetime.fromtimestamp(hour * HOUR_S, UTC)


class UsageRollupRepository(BaseRepository[UsageHourly, Never, Never]):
    def __init__(self, db: AsyncSession | UnitOfWork) -> None:
        super().__init__(db, UsageHourly)

    async def add_rows(self, ids: Sequence[str]) -> None:
        """Add usage rows already written, by id, to their cells. For an insert that bypasses the ORM."""
        dialect = dialect_name(self.db)
        for chunk in _chunks(ids):
            await self.db.execute(_upsert(dialect, usage_cells(dialect, ids=chunk), replace=False))

    async def rebuild(
        self, start_hour: int, end_hour: int, *, workspace_ids: Collection[uuid.UUID] | None = None
    ) -> None:
        """Build the cells of the hours from ``start_hour`` up to ``end_hour`` again from the usage log.

        Replaces rather than adds, so a concurrent writer's row lands once: a row
        committed before the read is in the rebuilt cell, and one committed after it
        adds to the rebuilt cell. A cell whose rows are all gone is removed.
        ``workspace_ids`` narrows the rebuild to those workspaces.
        """
        if workspace_ids is not None and not workspace_ids:
            return
        dialect = dialect_name(self.db)
        cells = [UsageHourly.hour >= start_hour, UsageHourly.hour < end_hour]
        if workspace_ids is not None:
            cells.append(UsageHourly.workspace_id.in_(list(workspace_ids)))
        await self.db.execute(delete(UsageHourly).where(*cells))
        rows = usage_cells(
            dialect, start=_hour_start(start_hour), end=_hour_start(end_hour), workspace_ids=workspace_ids
        )
        await self.db.execute(_upsert(dialect, rows, replace=True))

    async def rebuild_hours(self, spans: dict[uuid.UUID, tuple[int, int]]) -> None:
        """Rebuild each workspace's cells across the first to the last hour given for it."""
        for workspace_id, (first, last) in spans.items():
            await self.rebuild(first, last + 1, workspace_ids=[workspace_id])

    def _cells(self, window: CellWindow) -> Any:
        dialect = dialect_name(self.db)
        names = list(usage_cells(dialect).selected_columns.keys())
        parts: list[Select[Any]] = [
            select(*(getattr(UsageHourly, name).label(name) for name in names)).where(
                UsageHourly.hour >= window.first_hour,
                UsageHourly.hour < window.last_hour,
                *_kept_conditions(window.filters, window.scope),
            )
        ]
        for start, end in ((window.start, _hour_start(window.first_hour)), (_hour_start(window.last_hour), window.end)):
            if start < end:
                edge = replace(window.filters, start_date=start, end_date=end)
                conditions = usage_conditions(edge, window.scope, dialect)
                parts.append(usage_cells(dialect, conditions=conditions).order_by(None))
        return union_all(*parts).subquery("cells")

    async def totals(self, window: CellWindow) -> UsageTotals:
        cells = self._cells(window)
        c = cells.c
        served = c.status != "absorbed"
        latency_sum = sa_cast(_sum(case((served, c.latency_ms_sum), else_=0)), Float)
        latency_count = _sum(case((served, c.latency_ms_count), else_=0))
        row = (
            await self.db.execute(
                select(
                    _sum(c.cost, 0.0).label("cost"),
                    _sum(c.prompt_tokens).label("prompt_tokens"),
                    _sum(c.completion_tokens).label("completion_tokens"),
                    _sum(c.total_tokens).label("total_tokens"),
                    _sum(c.cache_read_tokens).label("cache_read_tokens"),
                    _sum(c.cache_write_tokens).label("cache_write_tokens"),
                    _sum(c.cache_write_1h_tokens).label("cache_write_1h_tokens"),
                    _sum(_counted(cells, window.filters.status)).label("request_count"),
                    _sum(case((c.status == "error", c.rows), else_=0)).label("error_count"),
                    (latency_sum / func.nullif(latency_count, 0)).label("avg_latency_ms"),
                    _sum(case((c.status == "success", c.needs_pricing), else_=0)).label("unpriced_requests"),
                    _sum(c.billed_input_tokens).label("billed_input_tokens"),
                    _sum(c.billed_output_tokens).label("billed_output_tokens"),
                    _sum(c.reasoning_tokens).label("reasoning_tokens"),
                    _sum(c.deployment_paid_cost, 0.0).label("deployment_paid_cost"),
                )
            )
        ).one()
        return totals_from_mapping(row._mapping)

    async def groups(self, window: CellWindow, *, dimension: str) -> list[UsageGroupRow]:
        """Every group of one dimension, by spend; an absent key reads as None."""
        cells = self._cells(window)
        column = cells.c[CELL_DIMENSIONS[dimension]]
        cost = _sum(cells.c.cost, 0.0)
        rows = (
            await self.db.execute(
                select(
                    column,
                    cost,
                    _sum(cells.c.billed_input_tokens + cells.c.billed_output_tokens),
                    _sum(_counted(cells, window.filters.status)),
                )
                .group_by(column)
                .order_by(cost.desc())
            )
        ).all()
        return [
            UsageGroupRow(key=_key(row[0]), cost=float(row[1]), tokens=int(row[2]), requests=int(row[3]))
            for row in rows
        ]

    async def errors_by_status_code(self, window: CellWindow, *, limit: int) -> list[tuple[int | None, int]]:
        cells = self._cells(window)
        requests = _sum(cells.c.rows)
        rows = (
            await self.db.execute(
                select(cells.c.status_code, requests)
                .where(cells.c.status == "error")
                .group_by(cells.c.status_code)
                .order_by(requests.desc())
                .limit(limit)
            )
        ).all()
        return [(_key(row[0]), int(row[1])) for row in rows]

    async def series(self, window: CellWindow, *, bucket: Bucket) -> list[UsageSeriesPoint]:
        cells = self._cells(window)
        c = cells.c
        # Epoch hours and days both start on a UTC hour or midnight, the grid the
        # usage log's own series buckets on.
        hours = 1 if bucket == "hour" else 24
        slot = c.hour // hours if hours > 1 else c.hour
        rows = (
            await self.db.execute(
                select(
                    slot,
                    _sum(c.cost, 0.0),
                    _sum(c.total_tokens),
                    _sum(_counted(cells, window.filters.status)),
                    _sum(case((c.status == "error", c.rows), else_=0)),
                    _sum(c.billed_input_tokens),
                    _sum(c.billed_cache_read_tokens),
                    _sum(c.billed_cache_write_tokens),
                    _sum(c.billed_output_tokens),
                ).group_by(slot)
            )
        ).all()
        return [
            UsageSeriesPoint(
                bucket_start=canonical_bucket(_hour_start(int(row[0]) * hours), bucket),
                cost=float(row[1]),
                tokens=int(row[2]),
                requests=int(row[3]),
                errors=int(row[4]),
                input_tokens=int(row[5]),
                cache_read_tokens=int(row[6]),
                cache_write_tokens=int(row[7]),
                output_tokens=int(row[8]),
            )
            for row in rows
        ]

    async def try_lock(self) -> bool:
        """Take the rollup's lock for this transaction, or say another holds it.

        One deployment runs several workers, and two rebuilding the same hours at
        once would each wait on the other's cells. SQLite has one writer at a time,
        so there is nothing to take there.
        """
        if dialect_name(self.db) != "postgresql":
            return True
        return bool((await self.db.execute(select(func.pg_try_advisory_xact_lock(_LOCK_ID)))).scalar_one())

    async def covered_from(self) -> int | None:
        """The hour from which every usage row is in a cell, or None before any is built."""
        row = await self.db.get(UsageHourlyCoverage, _COVERAGE_ID)
        return row.from_hour if row is not None else None

    async def set_covered_from(self, hour: int) -> None:
        row = await self.db.get(UsageHourlyCoverage, _COVERAGE_ID)
        if row is None:
            self.db.add(UsageHourlyCoverage(id=_COVERAGE_ID, from_hour=hour))
        else:
            row.from_hour = hour
        await self.db.flush()


def _add_flushed(session: Session, _flush_context: UOWTransaction) -> None:
    # After the flush, so the new rows are in the table to be read back, and on the
    # flush's own connection, so the cells commit or roll back with them.
    ids = usage_ids(session.new)
    if not ids:
        return
    connection: Connection = session.connection()
    dialect = connection.dialect.name
    for chunk in _chunks(ids):
        connection.execute(_upsert(dialect, usage_cells(dialect, ids=chunk), replace=False))


def install_usage_rollup() -> None:
    """Add every usage row an ORM session inserts to its cell. Idempotent."""
    if not event.contains(Session, "after_flush", _add_flushed):
        event.listen(Session, "after_flush", _add_flushed)
