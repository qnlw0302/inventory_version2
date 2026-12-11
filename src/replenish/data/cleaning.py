"""Data cleaning: calendar gap zero-fill, stockout flagging/imputation, discontinued & cold-start.

Confirmed Step 2 rules:
- Zero-fill missing dates per ``(store_id, sku)`` starting from each series'
  first observed date (avoiding fake leading zeros for newly launched SKUs).
- If derived daily stock <= 0 on a zero-sales day, set ``is_stockout = True``
  rather than treating it as true zero demand.
- Expose BOTH:
  1. ``lightgbm_train_mask`` / ``get_lightgbm_training_mask(panel)`` so LightGBM
     can exclude stockout-zero rows during training.
  2. ``impute_stockout_days(panel, window_days=28)`` imputing stockout days with
     the causal median of the last 28 non-stockout days for ``statsforecast``'s
     contiguous time series.
- Discontinued items are defined strictly by ``products.is_active == False``.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from replenish.config import AppConfig
from replenish.domain.dto import UnifiedDataset
from replenish.domain.inventory import reconstruct_daily_stock
from replenish.domain.transformations import filter_sales_for_training


def prepare_daily_demand_panel(
    dataset: UnifiedDataset,
    config: AppConfig | None = None,
    *,
    start_date: pd.Timestamp | str | None = None,
    end_date: pd.Timestamp | str | None = None,
    include_discontinued: bool = False,
) -> pd.DataFrame:
    """Build a zero-filled daily demand panel per sellable ``(store_id, sku, date)``.

    Steps:
    1. Filter ``sales`` for demand training (excludes confirmed returns, gifts,
       and bulk orders according to ``config.forecasting``).
    2. Keep sellable SKUs (``products.is_sellable == True``) and drop discontinued
       SKUs (``products.is_active == False``) unless ``include_discontinued=True``.
    3. Zero-fill missing calendar dates per ``(store_id, sku)`` from each series'
       launch date (first observed sale or ledger event, clamped to ``start_date``)
       through ``end_date``.
    4. Join reconstructed daily stock from ``inventory_ledger`` and flag
       ``is_stockout = (quantity == 0) & (stock_on_hand <= 0)``.
    5. Attach ``lightgbm_train_mask``, ``is_discontinued``, ``is_cold_start``,
       and ``successor_of``.
    """
    cfg = config or AppConfig()

    empty_panel = pd.DataFrame(
        {
            "store_id": pd.Series(dtype="str"),
            "sku": pd.Series(dtype="str"),
            "date": pd.Series(dtype="datetime64[ns]"),
            "quantity": pd.Series(dtype="float64"),
            "price": pd.Series(dtype="float64"),
            "stock_on_hand": pd.Series(dtype="float64"),
            "is_stockout": pd.Series(dtype="bool"),
            "lightgbm_train_mask": pd.Series(dtype="bool"),
            "is_discontinued": pd.Series(dtype="bool"),
            "is_cold_start": pd.Series(dtype="bool"),
            "successor_of": pd.Series(dtype="str"),
            "category": pd.Series(dtype="str"),
        }
    )

    if dataset.products.empty or dataset.sales.empty:
        return empty_panel

    prod = dataset.products.copy()
    prod["is_discontinued"] = ~prod["is_active"].astype(bool)
    sellable = prod.loc[prod["is_sellable"].astype(bool)].copy()
    if not include_discontinued:
        sellable = sellable.loc[~sellable["is_discontinued"]].copy()
    if sellable.empty:
        return empty_panel

    training_sales = filter_sales_for_training(dataset.sales, cfg.forecasting)
    if training_sales.empty:
        return empty_panel

    training_sales["date"] = pd.to_datetime(training_sales["date"]).dt.normalize()
    training_sales = training_sales.loc[training_sales["sku"].isin(sellable["sku"])]
    if training_sales.empty:
        return empty_panel

    global_min = (
        pd.Timestamp(start_date).normalize()
        if start_date is not None
        else training_sales["date"].min()
    )
    global_max = (
        pd.Timestamp(end_date).normalize()
        if end_date is not None
        else training_sales["date"].max()
    )

    training_sales = training_sales.loc[
        (training_sales["date"] >= global_min) & (training_sales["date"] <= global_max)
    ]
    if training_sales.empty:
        return empty_panel

    # Daily aggregated sales & average realized selling price (treat unpriced rows' 0 price as NaN
    # so ffill/bfill/list-price supplies a clean price feature while preserving unpriced quantities).
    ts_agg = training_sales.copy()
    if "is_unpriced" in ts_agg.columns:
        ts_agg["_paid_price"] = ts_agg["price"].where(~ts_agg["is_unpriced"].astype(bool), float("nan"))
    else:
        ts_agg["_paid_price"] = ts_agg["price"]
    daily = (
        ts_agg.groupby(["store_id", "sku", "date"], as_index=False)
        .agg(quantity=("quantity", "sum"), price=("_paid_price", "mean"))
    )

    # Determine each (store_id, sku)'s start date (respecting newly launched SKUs)
    first_sale = daily.groupby(["store_id", "sku"], as_index=False)["date"].min().rename(
        columns={"date": "first_date"}
    )

    # Build contiguous per-series date grids from each series' first date through global_max
    grid_parts: list[pd.DataFrame] = []
    for row in first_sale.itertuples(index=False):
        s_start = max(global_min, pd.Timestamp(row.first_date).normalize())
        dates = pd.date_range(s_start, global_max, freq="D")
        grid_parts.append(
            pd.DataFrame(
                {
                    "store_id": str(row.store_id),
                    "sku": str(row.sku),
                    "date": dates,
                }
            )
        )
    panel = pd.concat(grid_parts, ignore_index=True)

    panel = panel.merge(daily, on=["store_id", "sku", "date"], how="left")
    panel["quantity"] = panel["quantity"].fillna(0.0).astype("float64")

    # Fill missing daily prices by forward/back-filling observed price, then product list price
    prod_meta = sellable[
        ["sku", "price", "category", "is_discontinued", "successor_of"]
    ].rename(columns={"price": "_list_price"})
    panel = panel.merge(prod_meta, on="sku", how="left")
    panel = panel.sort_values(["store_id", "sku", "date"]).reset_index(drop=True)
    panel["price"] = (
        panel.groupby(["store_id", "sku"])["price"]
        .transform(lambda s: s.ffill().bfill())
        .fillna(panel["_list_price"])
        .astype("float64")
    )
    panel = panel.drop(columns=["_list_price"])

    # Join reconstructed daily stock from inventory_ledger
    all_dates = pd.date_range(global_min, global_max, freq="D")
    pairs = panel[["store_id", "sku"]].drop_duplicates()
    daily_stock = reconstruct_daily_stock(dataset.inventory_ledger, all_dates, pairs)
    panel = panel.merge(daily_stock, on=["store_id", "sku", "date"], how="left")

    # Zero-sales day with derived stock <= 0 -> stockout, NOT zero demand
    panel["is_stockout"] = (
        panel["stock_on_hand"].notna()
        & (panel["stock_on_hand"] <= 0.0)
        & (panel["quantity"] == 0.0)
    ).astype("bool")

    # Mask for LightGBM to exclude stockout-zero and discontinued rows during training
    panel["lightgbm_train_mask"] = (
        (~panel["is_stockout"]) & (~panel["is_discontinued"])
    ).astype("bool")

    # Cold-start classification per (store_id, sku)
    stats = panel.groupby(["store_id", "sku"], as_index=False).agg(
        _n_days=("date", "count"),
        _nz_days=("quantity", lambda s: int((s > 0).sum())),
    )
    stats["is_cold_start"] = (
        (stats["_n_days"] < cfg.forecasting.min_history_days)
        | (stats["_nz_days"] < cfg.forecasting.cold_start_min_nonzero_days)
    ).astype("bool")
    panel = panel.merge(
        stats[["store_id", "sku", "is_cold_start"]],
        on=["store_id", "sku"],
        how="left",
    )

    ordered_cols = [
        "store_id",
        "sku",
        "date",
        "quantity",
        "price",
        "stock_on_hand",
        "is_stockout",
        "lightgbm_train_mask",
        "is_discontinued",
        "is_cold_start",
        "successor_of",
        "category",
    ]
    return panel[ordered_cols].sort_values(["store_id", "sku", "date"]).reset_index(drop=True)


def get_lightgbm_training_mask(panel: pd.DataFrame) -> pd.Series:
    """Return boolean mask of rows eligible for LightGBM training (excludes stockout-zeros)."""
    if "lightgbm_train_mask" in panel.columns:
        return panel["lightgbm_train_mask"].astype("bool")
    mask = ~panel["is_stockout"].astype("bool")
    if "is_discontinued" in panel.columns:
        mask &= ~panel["is_discontinued"].astype("bool")
    return mask


def impute_stockout_days(
    panel: pd.DataFrame,
    *,
    qty_col: str = "quantity",
    out_col: str = "quantity_imputed",
    window_days: int = 28,
) -> pd.DataFrame:
    """Impute stockout-zero days with the causal median of the last ``window_days`` non-stockout days.

    Strictly causal (uses only prior non-stockout observations before each stockout
    date) so rolling-origin backtesting suffers zero future-data leakage. Intended
    for ``statsforecast`` models that require contiguous daily series without gaps.
    """
    out = panel.copy()
    if out.empty:
        out[out_col] = pd.Series(dtype="float64")
        return out

    out = out.sort_values(["store_id", "sku", "date"]).reset_index(drop=True)
    imputed_vals = out[qty_col].astype(float).to_numpy(copy=True)
    is_oos = out["is_stockout"].astype(bool).to_numpy()

    for _, grp in out.groupby(["store_id", "sku"], sort=False):
        idxs = grp.index.to_numpy()
        non_oos_history: list[float] = []
        for idx in idxs:
            if is_oos[idx]:
                if non_oos_history:
                    recent = non_oos_history[-window_days:]
                    imputed_vals[idx] = float(np.median(recent))
                else:
                    imputed_vals[idx] = 0.0
            else:
                non_oos_history.append(float(imputed_vals[idx]))

    out[out_col] = imputed_vals
    return out


def identify_discontinued_and_cold_start(
    panel: pd.DataFrame,
    products: pd.DataFrame,
) -> dict[str, pd.DataFrame]:
    """Return explicit DataFrames listing discontinued items and cold-start series."""
    discontinued = products.loc[~products["is_active"].astype(bool)][
        ["sku", "name", "category", "is_active"]
    ].reset_index(drop=True)

    if panel.empty:
        cold_start = pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "category": pd.Series(dtype="str"),
                "successor_of": pd.Series(dtype="str"),
            }
        )
    else:
        cold_start = (
            panel.loc[panel["is_cold_start"].astype(bool)][
                ["store_id", "sku", "category", "successor_of"]
            ]
            .drop_duplicates()
            .sort_values(["store_id", "sku"])
            .reset_index(drop=True)
        )

    return {
        "discontinued": discontinued,
        "cold_start": cold_start,
    }
