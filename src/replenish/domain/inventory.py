"""Core inventory ledger, in-transit PO, and empirical lead-time business logic.

Lives in ``domain/`` (rather than ``data/`` or ``replenishment/``) because both
data cleaning (stockout-day reconstruction) and replenishment calculations depend
on it without circular imports.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

import numpy as np
import pandas as pd

from replenish.domain.enums import BundleType, MovementReason, POStatus, StockStatus
from replenish.domain.schemas import INVENTORY_LEDGER_SCHEMA, empty_table

_OPEN_PO_STATUSES = {POStatus.OPEN.value, POStatus.IN_TRANSIT.value}
_VALID_STOCK_STATUSES = {e.value for e in StockStatus}


def compute_ledger_balances_by_status(
    ledger_rows: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str, str], int]:
    """Sum exact INTEGER ``quantity_change`` per ``(store_id, sku, stock_status)``.

    Pure domain helper shared by Phase 1 IMS services (zero DB/UI coupling).
    """
    totals: dict[tuple[str, str, str], int] = {}
    for row in ledger_rows:
        store_id = str(row["store_id"])
        sku = str(row["sku"])
        status = str(row.get("stock_status") or StockStatus.SELLABLE.value)
        if status not in _VALID_STOCK_STATUSES:
            raise ValueError(f"Invalid stock_status={status!r}")
        delta = row["quantity_change"]
        if isinstance(delta, bool) or not isinstance(delta, int):
            raise TypeError(f"quantity_change must be an int base unit, got {delta!r}")
        key = (store_id, sku, status)
        totals[key] = totals.get(key, 0) + delta
    return totals


def validate_expiry_date(value: dt.date | dt.datetime | pd.Timestamp | str | None) -> str | None:
    """Validate and normalize an optional inbound ``expiry_date`` to ``YYYY-MM-DD``."""
    if value is None:
        return None
    if isinstance(value, float) and np.isnan(value):
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat()
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    if not text or text in ("-", "--", "NaT", "nan", "None"):
        return None
    try:
        # Support YYYY-MM-DD or YYYY/MM/DD
        normalized = text.replace("/", "-")
        if len(normalized) >= 10:
            parsed = dt.date.fromisoformat(normalized[:10])
            if len(normalized) == 10 or normalized[10] in (" ", "T"):
                return parsed.isoformat()
        parsed = dt.date.fromisoformat(normalized)
        return parsed.isoformat()
    except ValueError as exc:
        raise ValueError(
            f"Invalid expiry_date {value!r}; expected YYYY-MM-DD (e.g. '2027-06-30')."
        ) from exc


def compute_on_hand_stock(
    inventory_ledger: pd.DataFrame,
    as_of: pd.Timestamp | str | None = None,
) -> pd.DataFrame:
    """Derive current on-hand stock per ``(store_id, sku)`` by summing ledger deltas.

    Opening inventory enters via ``reason='opening_balance'``; every subsequent
    receipt, sale, return, adjustment, disassembly, or assembly is summed.
    """
    if inventory_ledger.empty:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "on_hand": pd.Series(dtype="float64"),
            }
        )

    ledger = inventory_ledger.copy()
    ledger["timestamp"] = pd.to_datetime(ledger["timestamp"])
    if as_of is not None:
        cutoff = pd.Timestamp(as_of)
        # If date-only timestamp is passed (midnight), include the full calendar day.
        if cutoff.hour == 0 and cutoff.minute == 0 and cutoff.second == 0 and cutoff.nanosecond == 0:
            cutoff = cutoff + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)
        ledger = ledger.loc[ledger["timestamp"] <= cutoff]

    if ledger.empty:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "on_hand": pd.Series(dtype="float64"),
            }
        )

    grouped = (
        ledger.groupby(["store_id", "sku"], as_index=False)["quantity_change"]
        .sum()
        .rename(columns={"quantity_change": "on_hand"})
    )
    grouped["on_hand"] = grouped["on_hand"].astype("float64")
    return grouped


def reconstruct_daily_stock(
    inventory_ledger: pd.DataFrame,
    dates: Iterable[pd.Timestamp | str],
    store_skus: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Reconstruct end-of-day stock per ``(store_id, sku, date)`` across ``dates``.

    Starts from the cumulative ledger balance strictly prior to ``min(dates)`` and
    accumulates daily net movements so ``cleaning.py`` can distinguish true zero
    demand from stockout days (``stock <= 0``).
    """
    date_index = pd.DatetimeIndex(sorted(pd.to_datetime(list(dates)).normalize().unique()))
    if len(date_index) == 0:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "date": pd.Series(dtype="datetime64[ns]"),
                "stock_on_hand": pd.Series(dtype="float64"),
            }
        )

    if store_skus is None:
        if inventory_ledger.empty:
            return pd.DataFrame(
                {
                    "store_id": pd.Series(dtype="str"),
                    "sku": pd.Series(dtype="str"),
                    "date": pd.Series(dtype="datetime64[ns]"),
                    "stock_on_hand": pd.Series(dtype="float64"),
                }
            )
        pairs = inventory_ledger[["store_id", "sku"]].drop_duplicates().reset_index(drop=True)
    else:
        pairs = store_skus[["store_id", "sku"]].drop_duplicates().reset_index(drop=True)

    if pairs.empty:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "date": pd.Series(dtype="datetime64[ns]"),
                "stock_on_hand": pd.Series(dtype="float64"),
            }
        )

    first_date = date_index[0]
    last_date = date_index[-1]

    # Build full Cartesian grid of (store_id, sku) x date_index
    dates_df = pd.DataFrame({"date": date_index})
    grid = pairs.merge(dates_df, how="cross")

    if inventory_ledger.empty:
        grid["stock_on_hand"] = np.nan
        return grid

    ledger = inventory_ledger.copy()
    ledger["date"] = pd.to_datetime(ledger["timestamp"]).dt.normalize()

    # Track the earliest ledger event per (store_id, sku) so dates before any
    # recorded opening_balance / movement remain NaN (unknown) instead of fake 0.
    first_event = (
        ledger.groupby(["store_id", "sku"], as_index=False)["date"]
        .min()
        .rename(columns={"date": "_first_ledger_date"})
    )

    prior = (
        ledger.loc[ledger["date"] < first_date]
        .groupby(["store_id", "sku"], as_index=False)["quantity_change"]
        .sum()
        .rename(columns={"quantity_change": "_prior_balance"})
    )

    in_window = (
        ledger.loc[(ledger["date"] >= first_date) & (ledger["date"] <= last_date)]
        .groupby(["store_id", "sku", "date"], as_index=False)["quantity_change"]
        .sum()
        .rename(columns={"quantity_change": "_daily_delta"})
    )

    grid = grid.merge(first_event, on=["store_id", "sku"], how="left")
    grid = grid.merge(prior, on=["store_id", "sku"], how="left")
    grid = grid.merge(in_window, on=["store_id", "sku", "date"], how="left")

    grid["_prior_balance"] = grid["_prior_balance"].fillna(0.0)
    grid["_daily_delta"] = grid["_daily_delta"].fillna(0.0)

    grid = grid.sort_values(["store_id", "sku", "date"]).reset_index(drop=True)
    cum_delta = grid.groupby(["store_id", "sku"])["_daily_delta"].cumsum()
    grid["stock_on_hand"] = grid["_prior_balance"] + cum_delta

    # Days before a SKU ever appeared in the ledger have unknown stock (NaN).
    unknown_mask = grid["_first_ledger_date"].isna() | (grid["date"] < grid["_first_ledger_date"])
    grid.loc[unknown_mask, "stock_on_hand"] = np.nan

    return grid[["store_id", "sku", "date", "stock_on_hand"]]


def build_disassembly_events(
    store_id: str,
    bundle_sku: str,
    quantity: float,
    bundle_components: pd.DataFrame,
    timestamp: pd.Timestamp | str,
    operator: str | None = None,
    ref_id: str | None = None,
    is_synthetic: bool = False,
) -> pd.DataFrame:
    """Create paired ``disassembly`` ledger events (set ``-qty``, components ``+qty*mult``)."""
    if quantity <= 0:
        raise ValueError(f"Disassembly quantity must be positive, got {quantity}")

    comps = bundle_components.loc[bundle_components["bundle_sku"] == bundle_sku]
    if comps.empty:
        raise ValueError(f"No bundle_components defined for bundle_sku='{bundle_sku}'")

    ts = pd.Timestamp(timestamp)
    shared_ref = ref_id or f"DISASM-{uuid.uuid4().hex[:10]}"
    rows: list[dict] = [
        {
            "event_id": f"{shared_ref}-SET",
            "timestamp": ts,
            "sku": bundle_sku,
            "store_id": store_id,
            "quantity_change": -float(quantity),
            "reason": MovementReason.DISASSEMBLY.value,
            "operator": operator,
            "ref_id": shared_ref,
            "is_synthetic": is_synthetic,
        }
    ]
    for idx, comp in enumerate(comps.itertuples(index=False), start=1):
        rows.append(
            {
                "event_id": f"{shared_ref}-C{idx}",
                "timestamp": ts,
                "sku": str(comp.component_sku),
                "store_id": store_id,
                "quantity_change": float(quantity) * float(comp.quantity),
                "reason": MovementReason.DISASSEMBLY.value,
                "operator": operator,
                "ref_id": shared_ref,
                "is_synthetic": is_synthetic,
            }
        )
    return INVENTORY_LEDGER_SCHEMA.validate(pd.DataFrame(rows))


def build_assembly_events(
    store_id: str,
    bundle_sku: str,
    quantity: float,
    bundle_components: pd.DataFrame,
    timestamp: pd.Timestamp | str,
    operator: str | None = None,
    ref_id: str | None = None,
    is_synthetic: bool = False,
) -> pd.DataFrame:
    """Create paired ``assembly`` ledger events (components ``-qty*mult``, set ``+qty``)."""
    if quantity <= 0:
        raise ValueError(f"Assembly quantity must be positive, got {quantity}")

    comps = bundle_components.loc[bundle_components["bundle_sku"] == bundle_sku]
    if comps.empty:
        raise ValueError(f"No bundle_components defined for bundle_sku='{bundle_sku}'")

    ts = pd.Timestamp(timestamp)
    shared_ref = ref_id or f"ASM-{uuid.uuid4().hex[:10]}"
    rows: list[dict] = [
        {
            "event_id": f"{shared_ref}-SET",
            "timestamp": ts,
            "sku": bundle_sku,
            "store_id": store_id,
            "quantity_change": float(quantity),
            "reason": MovementReason.ASSEMBLY.value,
            "operator": operator,
            "ref_id": shared_ref,
            "is_synthetic": is_synthetic,
        }
    ]
    for idx, comp in enumerate(comps.itertuples(index=False), start=1):
        rows.append(
            {
                "event_id": f"{shared_ref}-C{idx}",
                "timestamp": ts,
                "sku": str(comp.component_sku),
                "store_id": store_id,
                "quantity_change": -float(quantity) * float(comp.quantity),
                "reason": MovementReason.ASSEMBLY.value,
                "operator": operator,
                "ref_id": shared_ref,
                "is_synthetic": is_synthetic,
            }
        )
    return INVENTORY_LEDGER_SCHEMA.validate(pd.DataFrame(rows))


def build_sale_ledger_events(
    sales: pd.DataFrame,
    products: pd.DataFrame,
    bundle_components: pd.DataFrame,
    operator: str | None = None,
    is_synthetic: bool = False,
    event_id_prefix: str = "SALE",
) -> pd.DataFrame:
    """Translate sales rows into ``inventory_ledger`` movements.

    Confirmed business rules:
    - Gifts (``is_gift=True``) and bulk orders (``is_bulk_order=True``) still
      decrement stock (``reason='sale'``).
    - Returns (``is_return=True``): only resalable returns (``is_resalable=True``)
      add stock back (``reason='return'``); non-resalable returns do not enter
      sellable stock.
    - Virtual bundles (``products.bundle_type == 'virtual_bundle'``) sold without
      an assembly record automatically decrement component stock according to
      ``bundle_components`` (and resalable returns add component stock back).
    - Regular SKUs and factory sets affect the scanned SKU directly.
    """
    if sales.empty:
        return empty_table("inventory_ledger")

    bundle_type_map = products.set_index("sku")["bundle_type"].to_dict()
    comp_map: dict[str, list[tuple[str, float]]] = {}
    if not bundle_components.empty:
        for row in bundle_components.itertuples(index=False):
            comp_map.setdefault(str(row.bundle_sku), []).append(
                (str(row.component_sku), float(row.quantity))
            )

    ledger_rows: list[dict] = []
    seq = 0

    for row_idx, row in enumerate(sales.itertuples(index=False)):
        qty = float(row.quantity)
        if qty == 0.0:
            continue

        is_return = bool(row.is_return)
        is_resalable = bool(row.is_resalable)
        if is_return and not is_resalable:
            # Damaged / non-resalable returns do not enter sellable stock.
            continue

        sign = 1.0 if is_return else -1.0
        reason = MovementReason.RETURN.value if is_return else MovementReason.SALE.value
        sku = str(row.sku)
        store_id = str(row.store_id)
        ts = pd.Timestamp(row.date)
        ref = f"{event_id_prefix}-R{row_idx}"

        if bundle_type_map.get(sku) == BundleType.VIRTUAL_BUNDLE.value:
            components = comp_map.get(sku)
            if not components:
                raise ValueError(
                    f"Virtual bundle '{sku}' has no rows in bundle_components to decrement stock."
                )
            for comp_sku, mult in components:
                seq += 1
                ledger_rows.append(
                    {
                        "event_id": f"{event_id_prefix}-{seq:07d}",
                        "timestamp": ts,
                        "sku": comp_sku,
                        "store_id": store_id,
                        "quantity_change": sign * qty * mult,
                        "reason": reason,
                        "operator": operator,
                        "ref_id": ref,
                        "is_synthetic": is_synthetic,
                    }
                )
        else:
            seq += 1
            ledger_rows.append(
                {
                    "event_id": f"{event_id_prefix}-{seq:07d}",
                    "timestamp": ts,
                    "sku": sku,
                    "store_id": store_id,
                    "quantity_change": sign * qty,
                    "reason": reason,
                    "operator": operator,
                    "ref_id": ref,
                    "is_synthetic": is_synthetic,
                }
            )

    if not ledger_rows:
        return empty_table("inventory_ledger")
    return INVENTORY_LEDGER_SCHEMA.validate(pd.DataFrame(ledger_rows))


def get_open_in_transit_pos(
    purchase_orders: pd.DataFrame,
    as_of: pd.Timestamp | str | None = None,
) -> pd.DataFrame:
    """Return open/in-transit POs sorted by expected arrival date."""
    if purchase_orders.empty:
        return purchase_orders.copy()

    pos = purchase_orders.copy()
    pos["order_date"] = pd.to_datetime(pos["order_date"])
    pos["expected_arrival_date"] = pd.to_datetime(pos["expected_arrival_date"])
    mask = pos["status"].isin(_OPEN_PO_STATUSES)
    if as_of is not None:
        mask &= pos["order_date"] <= pd.Timestamp(as_of)

    return (
        pos.loc[mask]
        .sort_values(["store_id", "sku", "expected_arrival_date", "po_id"])
        .reset_index(drop=True)
    )


def derive_effective_lead_times(
    products: pd.DataFrame,
    purchase_orders: pd.DataFrame,
    *,
    default_lead_time_days: int = 7,
    min_completed_pos: int = 3,
    window: int = 10,
) -> pd.DataFrame:
    """Derive effective lead time per SKU from completed PO history with fallbacks.

    Precedence (confirmed business rule):
    1. Median of ``(actual_arrival_date - order_date).days`` over the last
       ``window`` (default 10) completed POs (``status == 'received'`` with a
       valid ``actual_arrival_date >= order_date``), when at least
       ``min_completed_pos`` (default 3) completed POs exist.
    2. ``products.lead_time_days`` when present.
    3. ``default_lead_time_days`` (default 7).
    """
    po_medians: dict[str, tuple[int, int]] = {}

    if not purchase_orders.empty:
        completed = purchase_orders.loc[
            (purchase_orders["status"] == POStatus.RECEIVED.value)
            & purchase_orders["actual_arrival_date"].notna()
        ].copy()
        if not completed.empty:
            completed["order_date"] = pd.to_datetime(completed["order_date"])
            completed["actual_arrival_date"] = pd.to_datetime(completed["actual_arrival_date"])
            completed["actual_lt_days"] = (
                completed["actual_arrival_date"] - completed["order_date"]
            ).dt.days
            completed = completed.loc[completed["actual_lt_days"] >= 0]

            for sku, grp in completed.groupby("sku"):
                recent = grp.sort_values("actual_arrival_date").tail(window)
                count = len(recent)
                if count >= min_completed_pos:
                    median_lt = max(1, int(round(float(recent["actual_lt_days"].median()))))
                    po_medians[str(sku)] = (median_lt, count)

    records: list[dict] = []
    for prod in products.itertuples(index=False):
        sku = str(prod.sku)
        if sku in po_medians:
            lt_days, po_count = po_medians[sku]
            source = "po_history"
        elif pd.notna(prod.lead_time_days):
            lt_days = max(1, int(round(float(prod.lead_time_days))))
            po_count = 0
            source = "product_master"
        else:
            lt_days = int(default_lead_time_days)
            po_count = 0
            source = "default"

        records.append(
            {
                "sku": sku,
                "effective_lead_time_days": lt_days,
                "lead_time_source": source,
                "completed_po_count": po_count,
            }
        )

    return pd.DataFrame(records)
