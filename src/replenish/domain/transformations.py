"""SKU code mapping, training-row flag filtering, and generic Chinese calendar generation."""

from __future__ import annotations

import datetime as dt
from typing import Any

import chinese_calendar
import pandas as pd

from replenish.config import ForecastingConfig
from replenish.domain.enums import MappingStatus
from replenish.domain.schemas import CALENDAR_SCHEMA, empty_table


def apply_sku_mapping(
    df: pd.DataFrame,
    sku_mapping: pd.DataFrame,
    *,
    sku_col: str = "sku",
    source_system: str | None = None,
    only_confirmed: bool = True,
) -> tuple[pd.DataFrame, dict[str, str]]:
    """Replace raw SKU codes in ``df[sku_col]`` with unified SKUs from ``sku_mapping``.

    If ``sku_mapping`` includes a ``status`` column and ``only_confirmed=True``
    (default), only ``status == 'confirmed'`` rows are applied — pending or
    rejected merge candidates are never auto-applied.
    If ``source_system`` is specified, rows matching that ``source_system`` take
    precedence over generic (null ``source_system``) mappings.
    Returns ``(mapped_df, applied_mapping_dict)``.
    """
    out = df.copy()
    if out.empty or sku_mapping.empty or sku_col not in out.columns:
        return out, {}

    effective_map = sku_mapping
    if only_confirmed and "status" in effective_map.columns:
        effective_map = effective_map.loc[
            effective_map["status"].astype(str) == MappingStatus.CONFIRMED.value
        ]
        if effective_map.empty:
            return out, {}

    mapping_dict: dict[str, str] = {}
    generic = effective_map.loc[effective_map["source_system"].isna()]
    for row in generic.itertuples(index=False):
        mapping_dict[str(row.raw_code)] = str(row.sku)

    if source_system is not None:
        specific = effective_map.loc[effective_map["source_system"] == source_system]
        for row in specific.itertuples(index=False):
            mapping_dict[str(row.raw_code)] = str(row.sku)
    else:
        # Include any non-null source_system rows if no specific source_system filter was given
        # and no generic entry already exists.
        other = effective_map.loc[effective_map["source_system"].notna()]
        for row in other.itertuples(index=False):
            mapping_dict.setdefault(str(row.raw_code), str(row.sku))

    applied: dict[str, str] = {}
    original_vals = out[sku_col].astype(str)
    for raw_val in original_vals.unique():
        if raw_val in mapping_dict and mapping_dict[raw_val] != raw_val:
            applied[raw_val] = mapping_dict[raw_val]

    out[sku_col] = original_vals.replace(mapping_dict)
    return out, applied


def filter_sales_for_training(
    sales: pd.DataFrame,
    config: ForecastingConfig | None = None,
    *,
    exclude_returns: bool | None = None,
    exclude_gifts: bool | None = None,
    exclude_bulk_orders: bool | None = None,
) -> pd.DataFrame:
    """Filter ``sales`` rows for demand-model training based on explicit confirmed flags.

    By default (configurable via ``ForecastingConfig`` or keyword overrides):
    - ``is_return == True`` is excluded.
    - ``is_gift == True`` is excluded.
    - ``is_bulk_order == True`` is excluded.

    Suspected bulk orders from the Data Quality Report are **never** excluded here
    unless they have been manually confirmed into ``is_bulk_order == True``.
    """
    if sales.empty:
        return sales.copy()

    ex_ret = (
        exclude_returns
        if exclude_returns is not None
        else (config.exclude_returns if config is not None else True)
    )
    ex_gift = (
        exclude_gifts
        if exclude_gifts is not None
        else (config.exclude_gifts if config is not None else True)
    )
    ex_bulk = (
        exclude_bulk_orders
        if exclude_bulk_orders is not None
        else (config.exclude_bulk_orders if config is not None else True)
    )

    mask = pd.Series(True, index=sales.index)
    if ex_ret:
        mask &= ~sales["is_return"].astype(bool)
    if ex_gift:
        mask &= ~sales["is_gift"].astype(bool)
    if ex_bulk:
        mask &= ~sales["is_bulk_order"].astype(bool)

    return sales.loc[mask].reset_index(drop=True)


def supported_chinese_calendar_years() -> tuple[int, int]:
    """Return ``(min_year, max_year)`` supported by the installed ``chinesecalendar`` package."""
    years = {
        d.year for d in chinese_calendar.constants.holidays.keys()
    } | {
        d.year for d in chinese_calendar.constants.workdays.keys()
    }
    return min(years), max(years)


def build_chinese_calendar(
    start_date: dt.date | pd.Timestamp | str,
    end_date: dt.date | pd.Timestamp | str,
    *,
    events: dict[dt.date, str] | None = None,
    include_major_shopping_events: bool = True,
) -> pd.DataFrame:
    """Generate a generic ``calendar`` table using ``chinesecalendar`` for real data.

    Populates Chinese statutory holidays (including moving lunar holidays such as
    Spring Festival), make-up working days on weekends (``is_makeup_workday``),
    and optional e-commerce retail events (618, Double 11, Double 12).

    Raises ``ValueError`` with a clear message if any requested year is outside
    the range supported by ``chinesecalendar``.
    """
    start = pd.Timestamp(start_date).date()
    end = pd.Timestamp(end_date).date()
    if end < start:
        raise ValueError(f"end_date ({end}) cannot be before start_date ({start})")

    min_year, max_year = supported_chinese_calendar_years()
    requested_years = sorted(range(start.year, end.year + 1))
    unsupported = [y for y in requested_years if y < min_year or y > max_year]
    if unsupported:
        raise ValueError(
            f"chinese_calendar does not support year(s) {unsupported}; "
            f"supported range is {min_year}..{max_year}."
        )

    custom_events = events or {}
    rows: list[dict[str, Any]] = []
    current = start
    while current <= end:
        is_off, detail_name = chinese_calendar.get_holiday_detail(current)
        # Ordinary weekends return (True, None); statutory holidays have a non-None detail_name.
        is_statutory_holiday = bool(is_off and detail_name is not None)
        is_makeup_workday = bool(current.weekday() >= 5 and chinese_calendar.is_workday(current))

        event_name: str | None = custom_events.get(current)
        if event_name is None and include_major_shopping_events:
            if (current.month, current.day) == (6, 18):
                event_name = "618"
            elif (current.month, current.day) == (11, 11):
                event_name = "Double 11"
            elif (current.month, current.day) == (12, 12):
                event_name = "Double 12"

        rows.append(
            {
                "date": pd.Timestamp(current),
                "holiday_name": str(detail_name) if is_statutory_holiday else None,
                "is_holiday": is_statutory_holiday,
                "is_makeup_workday": is_makeup_workday,
                "event_name": event_name,
            }
        )
        current += dt.timedelta(days=1)

    if not rows:
        return empty_table("calendar")
    return CALENDAR_SCHEMA.validate(pd.DataFrame(rows))
