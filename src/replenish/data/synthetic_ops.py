"""Isolated synthetic operational data generator for M5 development ONLY.

Every generated table and record is explicitly stamped ``is_synthetic=True`` so
real-data import pipelines can strictly reject synthetic data leakage.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from replenish.domain.enums import MovementReason, POStatus
from replenish.domain.schemas import (
    INVENTORY_LEDGER_SCHEMA,
    PRODUCT_BARCODES_SCHEMA,
    PRODUCTS_SCHEMA,
    PURCHASE_ORDERS_SCHEMA,
    empty_table,
)


@dataclass
class SyntheticOpsBundle:
    """Operational tables synthesized strictly for M5 development/testing."""

    products: pd.DataFrame
    product_barcodes: pd.DataFrame
    inventory_ledger: pd.DataFrame
    purchase_orders: pd.DataFrame


def generate_synthetic_ops(
    products: pd.DataFrame,
    sales: pd.DataFrame,
    *,
    lead_time_range: tuple[int, int] = (5, 14),
    random_seed: int = 42,
    stockout_sku_fraction: float = 0.25,
) -> SyntheticOpsBundle:
    """Synthesize operational metadata, barcodes, inventory ledger, and POs for M5.

    Generated fields (all stamped ``is_synthetic=True``):
    - ``products``: ``cost`` (50–65% of retail price), randomized ``lead_time_days``
      in ``[lead_time_range[0], lead_time_range[1]]`` (default 5–14), ``pack_size``,
      and ``moq``.
    - ``product_barcodes``: 1–2 synthetic EAN-like barcodes per SKU.
    - ``inventory_ledger``: ``opening_balance`` stocktake + daily ``sale`` movements
      + periodic ``receipt`` replenishments, with deterministic simulated stockout
      windows on a subset of SKUs so cleaning/stockout detection is exercised.
    - ``purchase_orders``: historical ``received`` POs (3–5 for most SKUs to exercise
      PO-derived median lead times; fewer for a subset to exercise fallback) plus
      open ``in_transit`` POs arriving after the final sales date.
    """
    rng = np.random.default_rng(random_seed)
    low_lt, high_lt = lead_time_range
    if low_lt < 1 or high_lt < low_lt:
        raise ValueError(f"Invalid lead_time_range={lead_time_range}; expected 1 <= min <= max.")

    if products.empty:
        return SyntheticOpsBundle(
            products=empty_table("products"),
            product_barcodes=empty_table("product_barcodes"),
            inventory_ledger=empty_table("inventory_ledger"),
            purchase_orders=empty_table("purchase_orders"),
        )

    prod = products.copy().reset_index(drop=True)
    n_prods = len(prod)
    margin_factors = rng.uniform(0.50, 0.65, size=n_prods)
    prod["cost"] = np.round(prod["price"].astype(float) * margin_factors, 2)
    prod["lead_time_days"] = rng.integers(low_lt, high_lt + 1, size=n_prods).astype(float)
    pack_choices = np.array([4, 6, 12], dtype=int)
    prod["pack_size"] = rng.choice(pack_choices, size=n_prods)
    moq_multipliers = rng.choice(np.array([1, 2], dtype=int), size=n_prods)
    prod["moq"] = (prod["pack_size"] * moq_multipliers).astype(int)
    prod["is_synthetic"] = True
    prod = PRODUCTS_SCHEMA.validate(prod)

    # 1. Synthetic barcodes (1-2 per SKU)
    barcode_rows: list[dict[str, Any]] = []
    for idx, sku in enumerate(prod["sku"].astype(str).tolist(), start=1):
        base_code = f"6900000{idx:05d}"
        barcode_rows.append(
            {
                "barcode": f"{base_code}1",
                "sku": sku,
                "is_primary": True,
                "is_synthetic": True,
            }
        )
        if idx % 3 == 0:
            barcode_rows.append(
                {
                    "barcode": f"{base_code}2",
                    "sku": sku,
                    "is_primary": False,
                    "is_synthetic": True,
                }
            )
    barcodes_df = PRODUCT_BARCODES_SCHEMA.validate(pd.DataFrame(barcode_rows))

    if sales.empty:
        return SyntheticOpsBundle(
            products=prod,
            product_barcodes=barcodes_df,
            inventory_ledger=empty_table("inventory_ledger"),
            purchase_orders=empty_table("purchase_orders"),
        )

    lt_map = prod.set_index("sku")["lead_time_days"].to_dict()
    pack_map = prod.set_index("sku")["pack_size"].to_dict()

    sales_norm = sales.copy()
    sales_norm["date"] = pd.to_datetime(sales_norm["date"]).dt.normalize()
    min_date = sales_norm["date"].min()
    max_date = sales_norm["date"].max()

    daily_sales = (
        sales_norm.loc[~sales_norm["is_return"]]
        .groupby(["store_id", "sku", "date"], as_index=False)["quantity"]
        .sum()
    )

    pairs = daily_sales[["store_id", "sku"]].drop_duplicates().sort_values(["store_id", "sku"])
    n_pairs = len(pairs)
    n_stockout_pairs = max(1, int(round(n_pairs * stockout_sku_fraction))) if n_pairs > 0 else 0
    stockout_pair_indices = set(
        rng.choice(n_pairs, size=min(n_pairs, n_stockout_pairs), replace=False).tolist()
    )

    ledger_rows: list[dict[str, Any]] = []
    po_rows: list[dict[str, Any]] = []
    event_seq = 0
    po_seq = 0

    all_dates = pd.date_range(min_date, max_date, freq="D")

    for pair_idx, pair in enumerate(pairs.itertuples(index=False)):
        store_id = str(pair.store_id)
        sku = str(pair.sku)
        lt_days = int(round(float(lt_map.get(sku, 7))))
        pack_size = int(pack_map.get(sku, 6))

        sub = daily_sales.loc[
            (daily_sales["store_id"] == store_id) & (daily_sales["sku"] == sku)
        ].set_index("date")["quantity"]

        avg_daily = max(0.2, float(sub.reindex(all_dates, fill_value=0.0).mean()))
        target_stock = max(float(pack_size * 2), round(avg_daily * (lt_days + 14)))
        opening_qty = max(float(pack_size), round(target_stock * float(rng.uniform(0.6, 1.1))))

        # Find a zero-sales window to deterministically simulate a stockout if selected
        zero_run_dates: set[pd.Timestamp] = set()
        if pair_idx in stockout_pair_indices and len(all_dates) >= 21:
            series = sub.reindex(all_dates, fill_value=0.0)
            # Locate a contiguous zero-sales stretch of >= 3 days in the middle of history
            mid_start = len(all_dates) // 4
            mid_end = (3 * len(all_dates)) // 4
            run_len = 0
            for pos in range(mid_start, mid_end):
                if series.iloc[pos] == 0.0:
                    run_len += 1
                    if run_len >= 3:
                        zero_run_dates = set(all_dates[pos - run_len + 1 : pos + 1])
                        break
                else:
                    run_len = 0

        # Opening stocktake on min_date (00:00)
        event_seq += 1
        ledger_rows.append(
            {
                "event_id": f"SYN-EV-{event_seq:08d}",
                "timestamp": min_date,
                "sku": sku,
                "store_id": store_id,
                "quantity_change": float(opening_qty),
                "reason": MovementReason.OPENING_BALANCE.value,
                "operator": "synthetic_stocktake",
                "ref_id": f"OPEN-{store_id}",
                "is_synthetic": True,
            }
        )

        stock = float(opening_qty)
        reorder_trigger = max(float(pack_size), round(avg_daily * lt_days))
        first_stockout_day = min(zero_run_dates) if zero_run_dates else None
        last_stockout_day = max(zero_run_dates) if zero_run_dates else None

        # Simulate daily sales + receipts across history
        for d in all_dates:
            # Force stock down to 0 right before the simulated stockout window
            if first_stockout_day is not None and d == first_stockout_day and stock > 0:
                event_seq += 1
                ledger_rows.append(
                    {
                        "event_id": f"SYN-EV-{event_seq:08d}",
                        "timestamp": d,
                        "sku": sku,
                        "store_id": store_id,
                        "quantity_change": -float(stock),
                        "reason": MovementReason.STOCKTAKE_ADJUSTMENT.value,
                        "operator": "synthetic_stockout_sim",
                        "ref_id": "SIM-OOS",
                        "is_synthetic": True,
                    }
                )
                stock = 0.0

            qty_sold = float(sub.get(d, 0.0))
            if qty_sold > 0.0:
                # Ensure stock stays non-negative outside simulated stockouts
                if stock < qty_sold:
                    top_up = float(
                        max(pack_size, int(np.ceil((qty_sold - stock + target_stock * 0.5) / pack_size)) * pack_size)
                    )
                    po_seq += 1
                    order_d = max(min_date, d - pd.Timedelta(days=lt_days))
                    actual_d = d
                    po_id = f"SYN-PO-{po_seq:06d}"
                    po_rows.append(
                        {
                            "po_id": po_id,
                            "sku": sku,
                            "store_id": store_id,
                            "quantity": top_up,
                            "order_date": order_d,
                            "expected_arrival_date": order_d + pd.Timedelta(days=lt_days),
                            "actual_arrival_date": actual_d,
                            "status": POStatus.RECEIVED.value,
                            "is_synthetic": True,
                        }
                    )
                    event_seq += 1
                    ledger_rows.append(
                        {
                            "event_id": f"SYN-EV-{event_seq:08d}",
                            "timestamp": d + pd.Timedelta(hours=8),
                            "sku": sku,
                            "store_id": store_id,
                            "quantity_change": top_up,
                            "reason": MovementReason.RECEIPT.value,
                            "operator": "synthetic_receiver",
                            "ref_id": po_id,
                            "is_synthetic": True,
                        }
                    )
                    stock += top_up

                event_seq += 1
                ledger_rows.append(
                    {
                        "event_id": f"SYN-EV-{event_seq:08d}",
                        "timestamp": d + pd.Timedelta(hours=18),
                        "sku": sku,
                        "store_id": store_id,
                        "quantity_change": -qty_sold,
                        "reason": MovementReason.SALE.value,
                        "operator": "synthetic_pos",
                        "ref_id": None,
                        "is_synthetic": True,
                    }
                )
                stock -= qty_sold

            # Replenish after stockout window ends or when stock dips below trigger
            in_stockout = d in zero_run_dates
            if not in_stockout and (
                (last_stockout_day is not None and d == last_stockout_day + pd.Timedelta(days=1))
                or (stock <= reorder_trigger and d < max_date - pd.Timedelta(days=3))
            ):
                receipt_qty = float(
                    max(pack_size, int(np.ceil(max(1.0, target_stock - stock) / pack_size)) * pack_size)
                )
                jitter = int(rng.integers(-1, 3))
                actual_lt = max(1, lt_days + jitter)
                order_d = max(min_date, d - pd.Timedelta(days=actual_lt))
                po_seq += 1
                po_id = f"SYN-PO-{po_seq:06d}"
                po_rows.append(
                    {
                        "po_id": po_id,
                        "sku": sku,
                        "store_id": store_id,
                        "quantity": receipt_qty,
                        "order_date": order_d,
                        "expected_arrival_date": order_d + pd.Timedelta(days=lt_days),
                        "actual_arrival_date": d,
                        "status": POStatus.RECEIVED.value,
                        "is_synthetic": True,
                    }
                )
                event_seq += 1
                ledger_rows.append(
                    {
                        "event_id": f"SYN-EV-{event_seq:08d}",
                        "timestamp": d + pd.Timedelta(hours=9),
                        "sku": sku,
                        "store_id": store_id,
                        "quantity_change": receipt_qty,
                        "reason": MovementReason.RECEIPT.value,
                        "operator": "synthetic_receiver",
                        "ref_id": po_id,
                        "is_synthetic": True,
                    }
                )
                stock += receipt_qty

        # Add an open in-transit PO arriving after max_date for ~40% of pairs
        if pair_idx % 5 in (0, 2):
            po_seq += 1
            open_qty = float(max(pack_size, int(np.ceil(avg_daily * 14 / pack_size)) * pack_size))
            order_d = max_date - pd.Timedelta(days=max(1, lt_days // 2))
            expected_d = order_d + pd.Timedelta(days=lt_days)
            if expected_d <= max_date:
                expected_d = max_date + pd.Timedelta(days=max(2, lt_days // 2))
            po_rows.append(
                {
                    "po_id": f"SYN-PO-{po_seq:06d}",
                    "sku": sku,
                    "store_id": store_id,
                    "quantity": open_qty,
                    "order_date": order_d,
                    "expected_arrival_date": expected_d,
                    "actual_arrival_date": None,
                    "status": POStatus.IN_TRANSIT.value,
                    "is_synthetic": True,
                }
            )

    ledger_df = (
        INVENTORY_LEDGER_SCHEMA.validate(pd.DataFrame(ledger_rows))
        if ledger_rows
        else empty_table("inventory_ledger")
    )
    pos_df = (
        PURCHASE_ORDERS_SCHEMA.validate(pd.DataFrame(po_rows))
        if po_rows
        else empty_table("purchase_orders")
    )
    return SyntheticOpsBundle(
        products=prod,
        product_barcodes=barcodes_df,
        inventory_ledger=ledger_df,
        purchase_orders=pos_df,
    )
