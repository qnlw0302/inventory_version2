"""Pydantic DTOs and unified dataset container.

Pydantic is strictly used for configuration and DTOs; tabular DataFrame
validation is handled by Pandera in ``replenish.domain.schemas``.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, Field

from replenish.domain.enums import IssueSeverity, UrgencyLevel


class DataQualityIssue(BaseModel):
    """Single finding emitted by the Data Quality Report."""

    code: str
    severity: IssueSeverity
    table: str
    message: str
    count: int = Field(ge=0)
    sample_records: list[dict[str, Any]] = Field(default_factory=list)


class DataQualityReport(BaseModel):
    """Post-import data quality report.

    Suspected bulk orders, suspected promotions, suspected unrecorded
    disassembly/assembly events, primary-source conflicts, and heuristic
    discontinued warnings are **flag-only**; they are never auto-excluded or
    auto-applied without manual confirmation.
    """

    generated_at: dt.datetime = Field(default_factory=lambda: dt.datetime.now(dt.UTC))
    source_name: str
    is_synthetic: bool = False
    table_row_counts: dict[str, int] = Field(default_factory=dict)
    issues: list[DataQualityIssue] = Field(default_factory=list)
    suspected_bulk_orders: list[dict[str, Any]] = Field(default_factory=list)
    suspected_promotions: list[dict[str, Any]] = Field(default_factory=list)
    suspected_unrecorded_bundle_events: list[dict[str, Any]] = Field(default_factory=list)
    primary_source_issues: list[dict[str, Any]] = Field(default_factory=list)
    discontinued_warnings: list[dict[str, Any]] = Field(default_factory=list)
    blank_received_by_payment: list[dict[str, Any]] = Field(default_factory=list)
    insufficient_history_skus: list[dict[str, Any]] = Field(default_factory=list)
    unmatched_skus: list[str] = Field(default_factory=list)
    suspected_stockout_days_count: int = 0

    @property
    def has_errors(self) -> bool:
        return any(issue.severity == IssueSeverity.ERROR for issue in self.issues)

    def issues_by_code(self, code: str) -> list[DataQualityIssue]:
        return [issue for issue in self.issues if issue.code == code]


class ForecastRunMeta(BaseModel):
    """Metadata persisted alongside each batch forecast Parquet run."""

    run_id: str
    created_at: dt.datetime = Field(default_factory=lambda: dt.datetime.now(dt.UTC))
    data_start_date: dt.date
    data_end_date: dt.date
    horizon_days: int = Field(ge=1)
    models_by_sku: dict[str, str] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    backtest_metrics: dict[str, Any] = Field(default_factory=dict)
    is_synthetic: bool = False


class ReplenishmentItem(BaseModel):
    """Single purchasable SKU replenishment recommendation for one store."""

    store_id: str
    sku: str
    name: str
    category: str
    urgency: UrgencyLevel
    on_hand: float
    in_transit: float
    lead_time_days: int = Field(ge=1)
    safety_stock: float = Field(ge=0.0)
    reorder_point: float = Field(ge=0.0)
    expected_stockout_date: dt.date | None = None
    recommended_order_date: dt.date | None = None
    recommended_order_qty: int = Field(ge=0)
    days_of_supply: float | None = None
    next_7d_forecast: float = Field(ge=0.0)
    po_arrival_note: str | None = None
    promo_stock_up_alert: bool = False


class WhatIfResult(BaseModel):
    """Output of a single promotion what-if simulation."""

    store_id: str
    sku: str
    effective_discount_rate: float = Field(ge=0.0, le=1.0)
    model_used: str
    forecast_dates: list[dt.date]
    forecast_daily: list[float]
    lower_95_daily: list[float]
    upper_95_daily: list[float]
    total_forecast: float = Field(ge=0.0)
    total_lower_95: float = Field(ge=0.0)
    total_upper_95: float = Field(ge=0.0)
    required_stock: float = Field(ge=0.0)
    uncertainty_warning: str | None = None
    category_avg_uplift: float | None = None


class FoodRecord(BaseModel):
    """Non-Tupperware store food or service line item (explicitly has NO ``sku``).

    Distinct from regular Tupperware products and regular product gifts. When a
    food item is given as a gift, ``is_gift=True`` and ``gift_annotation`` stores
    only the matched gift marker (never raw free-text POS remarks).
    """

    date: dt.date
    order_id: str
    store_id: str
    item_name: str
    spec: str | None = None
    item_category: Literal["food", "service"] = "food"
    quantity: float = Field(ge=0.0)
    unit_price: float = Field(ge=0.0)
    received_amount: float | None = Field(default=None, ge=0.0)
    is_return: bool = False
    is_gift: bool = False
    is_unpriced: bool = False
    gift_annotation: str | None = None


@dataclass
class UnifiedDataset:
    """In-memory container for all 10 unified tables, optional ``food`` records, and extra features."""

    products: pd.DataFrame
    product_barcodes: pd.DataFrame
    sku_mapping: pd.DataFrame
    bundle_components: pd.DataFrame
    sales: pd.DataFrame
    inventory_ledger: pd.DataFrame
    purchase_orders: pd.DataFrame
    calendar: pd.DataFrame
    promotions: pd.DataFrame
    promotion_scopes: pd.DataFrame
    source_name: str = "unknown"
    is_synthetic: bool = False
    food: pd.DataFrame | None = None
    extra_features: dict[str, pd.DataFrame] = field(default_factory=dict)

    def tables(self) -> dict[str, pd.DataFrame]:
        """Return mapping of canonical table names to DataFrames."""
        return {
            "products": self.products,
            "product_barcodes": self.product_barcodes,
            "sku_mapping": self.sku_mapping,
            "bundle_components": self.bundle_components,
            "sales": self.sales,
            "inventory_ledger": self.inventory_ledger,
            "purchase_orders": self.purchase_orders,
            "calendar": self.calendar,
            "promotions": self.promotions,
            "promotion_scopes": self.promotion_scopes,
        }
