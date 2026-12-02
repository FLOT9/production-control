from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class FoundBatch(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(strict=True, gt=0, le=2**31 - 1)
    batch_number: int = Field(strict=True, gt=0, le=2**31 - 1)
    batch_date: date
    work_center_id: int = Field(strict=True, gt=0, le=2**31 - 1)
    is_closed: bool = Field(strict=True)
    shift: str | None = None


class BatchCountResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int = Field(strict=True, ge=0)


class BatchSearchResult(BatchCountResult):
    items: list[FoundBatch] = Field(max_length=10)

    @model_validator(mode="after")
    def check_page(self) -> "BatchSearchResult":
        if self.total < len(self.items) or (self.total > 0 and not self.items):
            raise ValueError("Список партий не соответствует общему количеству")
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("В списке повторяются ID партий")
        return self


class BatchStatisticsResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    total: int = Field(ge=0)
    aggregated: int = Field(ge=0)
    remaining: int = Field(ge=0)

    @model_validator(mode="after")
    def check_counts(self) -> "BatchStatisticsResult":
        if self.aggregated + self.remaining != self.total:
            raise ValueError("Показатели партии не согласованы")
        return self


class AssistantData(BatchStatisticsResult):
    batch_id: int = Field(gt=0, le=2**31 - 1)


class BatchStatisticsToolResult(BatchStatisticsResult):
    aggregation_percent: float | None = Field(default=None, ge=0, le=100)
    products_per_hour: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class BatchComparisonToolItem(AssistantData):
    total: int = Field(ge=0, validation_alias="total_products")
    aggregated: int = Field(ge=0, validation_alias="aggregated_products")
    remaining: int = Field(ge=0, validation_alias="pending_products")
    aggregation_percent: float = Field(ge=0, le=100)
    products_per_hour: float = Field(ge=0, allow_inf_nan=False)


class DashboardToolResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    aggregated_products: int = Field(ge=0)


class AggregationDayToolResult(DashboardToolResult):
    unknown_work_center_count: int | None = Field(default=None, ge=0)


class AssistantResult(BaseModel):
    status: Literal[
        "answered",
        "not_found",
        "insufficient_data",
        "needs_clarification",
        "out_of_scope",
    ]
    answer: str
    data: AssistantData | None = None
    search: BatchSearchResult | None = None
    tools_called: list[str] = Field(default_factory=list)
    cached: bool = False
    as_of: AwareDatetime | None = None
