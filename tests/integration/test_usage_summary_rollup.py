"""A usage summary read from the hourly rollup answers as one read from the usage log.

Whole hours come from the rollup and the partial hours at either end from the
rows, so every window here starts and ends inside an hour.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.api.deps.usage_and_telemetry import get_usage_service
from gateway.core.unit_of_work import UnitOfWork
from gateway.log_config import logger
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import Organization, Workspace
from gateway.models.usage import UsageHourly, UsageLog
from gateway.models.users import User
from gateway.repositories.usage_and_telemetry import (
    UsageFilters,
    UsageLogRepository,
    UsageRollupRepository,
    UsageScope,
    install_usage_rollup,
)
from gateway.repositories.usage_and_telemetry.usage_log_repository import HOUR_S
from gateway.schemas.usage_and_telemetry import SummaryDimension, UsageSummary

pytestmark = pytest.mark.asyncio

_HOUR = datetime(2026, 6, 1, 10, tzinfo=UTC)
_START = _HOUR + timedelta(minutes=20)
_END = _HOUR + timedelta(hours=3, minutes=10)
_KEY = "key-rollup"
_DIMENSIONS: list[SummaryDimension] = ["model", "user", "api_key", "source", "endpoint", "provider", "status_code"]


def usage_row(row_id: str, workspace_id: uuid.UUID, at: datetime, **fields: Any) -> UsageLog:
    values: dict[str, Any] = {
        "id": row_id,
        "timestamp": at,
        "workspace_id": workspace_id,
        "user_id": "user-a",
        "api_key_id": _KEY,
        "model": "m",
        "provider": "openai",
        "endpoint": "/v1/chat/completions",
        "status": "success",
        "latency_ms": 100,
        "counts_toward_budget": True,
        "request_group_id": row_id,
        "cost": Decimal("0.25"),
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    values.update(fields)
    return UsageLog(**values)


def rows(workspace_id: uuid.UUID) -> list[UsageLog]:
    """Rows before the window, in both partial hours, in the whole hours between, and after it."""
    at = _HOUR.__add__
    return [
        usage_row("before", workspace_id, at(timedelta(minutes=5))),
        usage_row("edge-a", workspace_id, at(timedelta(minutes=40)), model="n", latency_ms=700),
        usage_row("edge-b", workspace_id, at(timedelta(minutes=59, seconds=59)), status="error", status_code=429),
        usage_row("whole-a", workspace_id, at(timedelta(hours=1)), user_id="user-b", provider="anthropic"),
        usage_row("whole-b", workspace_id, at(timedelta(hours=1, minutes=30)), status="absorbed", latency_ms=900),
        usage_row("whole-c", workspace_id, at(timedelta(hours=2, minutes=1)), cost=None, latency_ms=None),
        usage_row("whole-d", workspace_id, at(timedelta(hours=2, minutes=2)), api_key_id=None, source="claude_code"),
        usage_row(
            "whole-e",
            workspace_id,
            at(timedelta(hours=2, minutes=3)),
            deployment_paid=True,
            billing_meters={"total_input_tokens": 40, "completion_tokens": 7},
        ),
        usage_row("whole-f", workspace_id, at(timedelta(hours=2, minutes=4)), status="error", status_code=500),
        usage_row("edge-c", workspace_id, at(timedelta(hours=3, minutes=9)), provider=None),
        usage_row("after", workspace_id, at(timedelta(hours=3, minutes=10))),
    ]


@pytest_asyncio.fixture
async def workspace(async_db: AsyncSession) -> uuid.UUID:
    install_usage_rollup()
    organization = Organization(name="Rollup", slug=f"rollup-{uuid.uuid4().hex[:8]}")
    async_db.add(organization)
    await async_db.flush()
    workspace = Workspace(name="Rollup", organization_id=organization.id)
    async_db.add_all([workspace, User(user_id="user-a"), User(user_id="user-b")])
    await async_db.flush()
    async_db.add(APIKey(id=_KEY, key_hash=uuid.uuid4().hex, workspace_id=workspace.id, key_name="Rollup"))
    await async_db.flush()
    async_db.add_all(rows(workspace.id))
    await async_db.commit()
    await UsageRollupRepository(async_db).set_covered_from(int(_HOUR.timestamp()) // HOUR_S)
    await async_db.commit()
    return workspace.id


async def summary(async_db: AsyncSession, reads: Any, workspace: uuid.UUID, **fields: Any) -> UsageSummary:
    service = get_usage_service(UnitOfWork(async_db), summary_reads=reads)
    bucket = fields.pop("bucket", "hour")
    dimensions = fields.pop("dimensions", _DIMENSIONS)
    window = {"start_date": _START, "end_date": _END} | fields
    return await service.summary(
        UsageFilters(**window),
        UsageScope(workspaces={workspace}),
        bucket=bucket,
        dimensions=dimensions,
    )


def comparable(result: UsageSummary) -> dict[str, Any]:
    dumped = result.model_dump()
    latency = dumped["totals"].pop("avg_latency_ms")
    dumped["totals"]["avg_latency_ms"] = None if latency is None else pytest.approx(latency)
    # Groups of equal spend come back in no particular order from either read.
    for name, value in dumped.items():
        if name.startswith("by_"):
            dumped[name] = sorted(value, key=lambda row: (-row["cost"], str(row.get("key"))))
    return dumped


async def _refused(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("read the summary from the usage log")


async def from_cells(async_db: AsyncSession, workspace: uuid.UUID, **fields: Any) -> UsageSummary:
    """The rollup's answer, failing if any of it came from the rows."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(UsageLogRepository, "summary_aggregates", _refused)
        patch.setattr(UsageLogRepository, "series", _refused)
        return await summary(async_db, "rollup", workspace, **fields)


async def from_rows(async_db: AsyncSession, workspace: uuid.UUID, **fields: Any) -> UsageSummary:
    """The answer with the rollup asked for, failing if any of it came from the rollup."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(UsageRollupRepository, "totals", _refused)
        return await summary(async_db, "rollup", workspace, **fields)


@pytest.mark.parametrize("bucket", ["hour", "day"])
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"user_id": ["user-b"]},
        {"model": ["m"]},
        {"status": "error"},
        {"status_code": 429},
        {"status": "absorbed"},
        {"provider": "openai", "source": "claude_code"},
        {"api_key_id": [_KEY], "deployment_paid": True},
        {"counts_toward_budget": True},
    ],
)
async def test_the_rollup_answers_as_the_rows_do(
    async_db: AsyncSession, workspace: uuid.UUID, bucket: str, fields: dict[str, Any]
) -> None:
    expected = comparable(await summary(async_db, "rows", workspace, bucket=bucket, **fields))
    assert expected == comparable(await from_cells(async_db, workspace, bucket=bucket, **fields))


async def test_a_deleted_keys_usage_reads_as_no_keys(async_db: AsyncSession, workspace: uuid.UUID) -> None:
    await async_db.delete(await async_db.get(APIKey, _KEY))
    await async_db.commit()

    expected = comparable(await summary(async_db, "rows", workspace))
    found = await from_cells(async_db, workspace)
    assert expected == comparable(found)
    assert [row.key for row in found.by_api_key] == [None]


async def test_a_filter_naming_a_deleted_key_reads_the_rows(async_db: AsyncSession, workspace: uuid.UUID) -> None:
    await async_db.delete(await async_db.get(APIKey, _KEY))
    await async_db.commit()

    found = await from_rows(async_db, workspace, api_key_id=[_KEY])
    assert found.totals.request_count == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"tags": {"team": ["a"]}},
        {"source_label": "s"},
        {"priced": True},
        {"tool": "web_search"},
        {"end_date": _START + timedelta(minutes=30)},
    ],
)
async def test_filters_no_cell_carries_and_windows_inside_an_hour_read_the_rows(
    async_db: AsyncSession, workspace: uuid.UUID, fields: dict[str, Any]
) -> None:
    await from_rows(async_db, workspace, **fields)


async def test_a_session_breakdown_reads_the_rows(async_db: AsyncSession, workspace: uuid.UUID) -> None:
    await from_rows(async_db, workspace, dimensions=["model", "source_label"])


async def test_hours_the_rollup_does_not_cover_yet_read_the_rows(async_db: AsyncSession, workspace: uuid.UUID) -> None:
    await UsageRollupRepository(async_db).set_covered_from(int(_HOUR.timestamp()) // HOUR_S + 2)
    await async_db.commit()
    await from_rows(async_db, workspace)


async def test_compare_answers_from_the_rows_and_names_what_the_rollup_gets_wrong(
    async_db: AsyncSession, workspace: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(logger, "warning", lambda message, *args: warnings.append(message % args))

    expected = await summary(async_db, "rows", workspace)
    assert (await summary(async_db, "compare", workspace)).model_dump() == expected.model_dump()
    assert warnings == []

    await async_db.execute(
        update(UsageHourly).where(UsageHourly.hour == int(_HOUR.timestamp()) // HOUR_S + 1).values(cost=9)
    )
    await async_db.commit()
    assert (await summary(async_db, "compare", workspace)).model_dump() == expected.model_dump()
    assert len(warnings) == 1
    assert "totals.cost" in warnings[0]
    assert "series" in warnings[0]


async def test_compare_answers_even_when_the_rollup_read_fails(
    async_db: AsyncSession, workspace: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        await async_db.execute(text("SELECT 1/0"))

    monkeypatch.setattr(UsageRollupRepository, "totals", broken)
    expected = await summary(async_db, "rows", workspace, dimensions=[*_DIMENSIONS, "tool"])
    found = await summary(async_db, "compare", workspace, dimensions=[*_DIMENSIONS, "tool"])
    assert found.model_dump() == expected.model_dump()
