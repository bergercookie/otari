from collections.abc import Callable
from typing import Annotated

from fastapi import Depends

from gateway.api.deps._base import get_config, get_unit_of_work
from gateway.api.deps.api_keys import get_api_key_service
from gateway.api.deps.organizations import get_user_access
from gateway.core.config import GatewayConfig
from gateway.core.unit_of_work import UnitOfWork
from gateway.models.usage import UsageLog
from gateway.repositories.usage_and_telemetry import (
    TaskContextRepository,
    UsageLogRepository,
    UsageRollupRepository,
    new_usage_row,
)
from gateway.services.usage_and_telemetry import SummaryReads, UsageService


def get_usage_service(uow: UnitOfWork, *, summary_reads: SummaryReads = "rows") -> UsageService:
    return UsageService(
        uow,
        UsageLogRepository(uow),
        TaskContextRepository(uow),
        rollup=UsageRollupRepository(uow),
        keys=get_api_key_service(uow),
        users=get_user_access(uow),
        summary_reads=summary_reads,
    )


def _request_usage_service(
    uow: Annotated[UnitOfWork, Depends(get_unit_of_work)], config: Annotated[GatewayConfig, Depends(get_config)]
) -> UsageService:
    return get_usage_service(uow, summary_reads=config.usage_summary_reads)


UsageServiceDep = Annotated[UsageService, Depends(_request_usage_service)]


def get_usage_row_builder() -> Callable[..., UsageLog]:
    return new_usage_row


UsageRowBuilderDep = Annotated[Callable[..., UsageLog], Depends(get_usage_row_builder)]
