"""Kaggle M5 Forecasting dataset adapter -> UnifiedDataset.

Maps ``sales_train_evaluation.csv``, ``calendar.csv``, and ``sell_prices.csv`` into
the unified 10-table schema:
- Filters by category (default ``HOUSEHOLD``) and stores (1–2 locally, all on Colab).
- Performs demand-class stratified sampling (SBC: smooth / erratic / intermittent /
  lumpy / cold-start) rather than selecting top sellers only.
- Keeps M5-specific ``snap_ca`` / ``snap_tx`` / ``snap_wi`` in
  ``dataset.extra_features["m5_snap"]`` (outside the unified ``calendar`` table).
- Infers promotions strictly from weekly ``sell_price`` drops >= 5% below 8-week
  trailing max and writes them into ``promotions`` + ``promotion_scopes``
  (``source='inferred'``). Calendar events are NOT counted as promos.
- Delegates all synthetic operational tables (inventory ledger, POs, barcodes,
  lead time 5–14d, moq, pack_size, cost) to ``data/synthetic_ops.py``.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from replenish.config import AppConfig
from replenish.data.synthetic_ops import generate_synthetic_ops
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType, PromoSource
from replenish.domain.promotions import infer_promotions_from_price_series
from replenish.domain.schemas import (
    CALENDAR_SCHEMA,
    PRODUCTS_SCHEMA,
    SALES_SCHEMA,
    empty_table,
    validate_unified_dataset,
)


def _quick_sbc_stratum(values: np.ndarray, adi_thr: float = 1.32, cv2_thr: float = 0.49) -> str:
    """Assign an SBC demand stratum for stratified sampling."""
    nz = values[values > 0]
    if len(nz) < 5:
        return "cold_start"
    adi = float(len(values)) / float(len(nz))
    mean_nz = float(nz.mean())
    cv2 = float(np.var(nz, ddof=0)) / (mean_nz**2) if mean_nz > 0 else 0.0
    if adi < adi_thr and cv2 < cv2_thr:
        return "smooth"
    if adi < adi_thr and cv2 >= cv2_thr:
        return "erratic"
    if adi >= adi_thr and cv2 < cv2_thr:
        return "intermittent"
    return "lumpy"


def _stratified_sample_series(
    sales_wide: pd.DataFrame,
    day_cols: list[str],
    sample_size: int,
    *,
    random_seed: int = 42,
    adi_threshold: float = 1.32,
    cv2_threshold: float = 0.49,
) -> pd.DataFrame:
    """Sample ``sample_size`` series stratified across SBC demand classes."""
    if sample_size >= len(sales_wide):
        return sales_wide.reset_index(drop=True)

    rng = np.random.default_rng(random_seed)
    matrix = sales_wide[day_cols].to_numpy(dtype=float)
    strata = np.array(
        [_quick_sbc_stratum(matrix[i], adi_threshold, cv2_threshold) for i in range(len(matrix))]
    )

    df_idx = pd.DataFrame({"row_idx": np.arange(len(sales_wide)), "stratum": strata})
    counts = df_idx["stratum"].value_counts()

    # Proportional allocation ensuring at least 1 item per present stratum where budget allows
    alloc: dict[str, int] = {}
    remaining = sample_size
    present = sorted(counts.index.tolist())
    for st in present:
        if remaining > 0:
            alloc[st] = 1
            remaining -= 1
        else:
            alloc[st] = 0

    if remaining > 0:
        capacities = {st: int(counts[st]) - alloc[st] for st in present}
        total_cap = sum(capacities.values())
        if total_cap > 0:
            raw_shares = {st: remaining * capacities[st] / total_cap for st in present}
            for st in present:
                add = min(capacities[st], int(np.floor(raw_shares[st])))
                alloc[st] += add
                remaining -= add
            # Distribute leftover slots by largest fractional remainder
            remainders = sorted(
                present,
                key=lambda st: (-(raw_shares[st] - np.floor(raw_shares[st])), st),
            )
            for st in remainders:
                if remaining <= 0:
                    break
                if alloc[st] < int(counts[st]):
                    alloc[st] += 1
                    remaining -= 1

    chosen_indices: list[int] = []
    for st in present:
        k = alloc[st]
        if k <= 0:
            continue
        pool = df_idx.loc[df_idx["stratum"] == st, "row_idx"].to_numpy()
        picks = rng.choice(pool, size=min(k, len(pool)), replace=False)
        chosen_indices.extend(picks.tolist())

    chosen_indices.sort()
    return sales_wide.iloc[chosen_indices].reset_index(drop=True)


class M5DataSource:
    """Adapter loading Kaggle M5 CSVs (or the built-in M5 sample) into ``UnifiedDataset``."""

    def __init__(
        self,
        m5_dir: Path | str,
        config: AppConfig | None = None,
        *,
        category: str | None = None,
        stores: list[str] | None = None,
        sample_size: int | None = None,
        include_synthetic_ops: bool = True,
        sales_filename: str = "sales_train_evaluation.csv",
    ) -> None:
        self.m5_dir = Path(m5_dir)
        self.config = config or AppConfig()
        self.category = category if category is not None else self.config.m5.default_category
        self.stores = stores
        self.sample_size = sample_size
        self.include_synthetic_ops = include_synthetic_ops
        self.sales_filename = sales_filename

    def load(self) -> UnifiedDataset:
        """Read M5 files, transform to unified schema, and validate with Pandera."""
        sales_path = self.m5_dir / self.sales_filename
        cal_path = self.m5_dir / "calendar.csv"
        prices_path = self.m5_dir / "sell_prices.csv"

        for p in (sales_path, cal_path, prices_path):
            if not p.exists():
                raise FileNotFoundError(
                    f"Required M5 file not found: {p}. Download Kaggle M5 files "
                    "(sales_train_evaluation.csv, calendar.csv, sell_prices.csv) into this directory."
                )

        cal_raw = pd.read_csv(cal_path)
        sales_raw = pd.read_csv(sales_path)
        prices_raw = pd.read_csv(prices_path)

        # Filter by category & stores
        if self.category:
            sales_raw = sales_raw.loc[sales_raw["cat_id"] == self.category]
        if self.stores:
            sales_raw = sales_raw.loc[sales_raw["store_id"].isin(self.stores)]

        if sales_raw.empty:
            raise ValueError(
                f"No M5 rows matched category={self.category!r}, stores={self.stores!r}."
            )

        day_cols = [c for c in sales_raw.columns if c.startswith("d_")]
        if not day_cols:
            raise ValueError("M5 sales file contains no day columns ('d_1', 'd_2', ...).")

        if self.sample_size is not None:
            sales_raw = _stratified_sample_series(
                sales_raw,
                day_cols,
                sample_size=self.sample_size,
                random_seed=self.config.m5.random_seed,
                adi_threshold=self.config.forecasting.sbc_adi_threshold,
                cv2_threshold=self.config.forecasting.sbc_cv2_threshold,
            )

        # 1. Calendar (generic fields ONLY) + extra_features["m5_snap"]
        cal_raw["date"] = pd.to_datetime(cal_raw["date"]).dt.normalize()
        cal_used = cal_raw.loc[cal_raw["d"].isin(day_cols)].copy()

        def _combine_events(row: pd.Series) -> str | None:
            parts = [
                str(row[c])
                for c in ("event_name_1", "event_name_2")
                if c in row and pd.notna(row[c]) and str(row[c]).strip() != ""
            ]
            return " / ".join(parts) if parts else None

        event_series = cal_used.apply(_combine_events, axis=1)
        is_hol_series = pd.Series(False, index=cal_used.index)
        for col in ("event_type_1", "event_type_2"):
            if col in cal_used.columns:
                is_hol_series |= cal_used[col].isin(["National", "Religious"])

        calendar_df = CALENDAR_SCHEMA.validate(
            pd.DataFrame(
                {
                    "date": cal_used["date"],
                    "holiday_name": event_series.where(is_hol_series, None),
                    "is_holiday": is_hol_series,
                    "is_makeup_workday": False,
                    "event_name": event_series,
                }
            )
            .drop_duplicates(subset=["date"])
            .sort_values("date")
            .reset_index(drop=True)
        )

        # Store M5-specific SNAP flags strictly outside the unified calendar schema
        snap_cols = [c for c in ("snap_CA", "snap_TX", "snap_WI") if c in cal_used.columns]
        m5_snap_df = cal_used[["date", *snap_cols]].rename(
            columns={"snap_CA": "snap_ca", "snap_TX": "snap_tx", "snap_WI": "snap_wi"}
        )
        m5_snap_df = m5_snap_df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(
            drop=True
        )

        # 2. Melt wide M5 sales -> daily long format joined with calendar & sell_prices
        id_cols = ["item_id", "dept_id", "cat_id", "store_id"]
        melted = sales_raw[id_cols + day_cols].melt(
            id_vars=id_cols,
            value_vars=day_cols,
            var_name="d",
            value_name="quantity",
        )
        day_meta = cal_used[["d", "date", "wm_yr_wk"]].drop_duplicates(subset=["d"])
        melted = melted.merge(day_meta, on="d", how="inner")

        # Filter prices to selected (store_id, item_id) pairs
        selected_pairs = sales_raw[["store_id", "item_id"]].drop_duplicates()
        prices_sub = prices_raw.merge(selected_pairs, on=["store_id", "item_id"], how="inner")
        melted = melted.merge(
            prices_sub[["store_id", "item_id", "wm_yr_wk", "sell_price"]],
            on=["store_id", "item_id", "wm_yr_wk"],
            how="left",
        )
        # Drop pre-launch rows where item had no sell_price yet and zero sales
        launched = melted.loc[melted["sell_price"].notna() | (melted["quantity"] > 0)].copy()
        launched["sell_price"] = (
            launched.groupby(["store_id", "item_id"])["sell_price"]
            .transform(lambda s: s.ffill().bfill())
            .fillna(0.0)
        )

        sales_df = SALES_SCHEMA.validate(
            pd.DataFrame(
                {
                    "date": launched["date"],
                    "sku": launched["item_id"].astype(str),
                    "store_id": launched["store_id"].astype(str),
                    "quantity": launched["quantity"].astype(float),
                    "price": launched["sell_price"].astype(float),
                    "discount_rate": None,
                    "is_return": False,
                    "is_resalable": False,
                    "is_gift": False,
                    "is_unpriced": False,
                    "is_bulk_order": False,
                    "promo_id": None,
                }
            )
            .sort_values(["store_id", "sku", "date"])
            .reset_index(drop=True)
        )

        # 3. Products base table (retail price = latest/median sell_price per item)
        item_prices = (
            launched.groupby("item_id")["sell_price"].median().rename("price").reset_index()
        )
        prod_base = (
            sales_raw[["item_id", "dept_id"]]
            .drop_duplicates(subset=["item_id"])
            .merge(item_prices, on="item_id", how="left")
        )
        products_df = PRODUCTS_SCHEMA.validate(
            pd.DataFrame(
                {
                    "sku": prod_base["item_id"].astype(str),
                    "name": prod_base["item_id"].astype(str),
                    "category": prod_base["dept_id"].astype(str),
                    "cost": None,
                    "price": prod_base["price"].fillna(0.0).astype(float),
                    "lead_time_days": None,
                    "pack_size": 1,
                    "moq": 1,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": True,
                    "is_sellable": True,
                    "bundle_type": BundleType.NONE.value,
                    "is_synthetic": False,
                }
            )
            .sort_values("sku")
            .reset_index(drop=True)
        )

        # 4. Infer M5 promotions strictly from weekly sell_price drops >= 5% below 8-wk trailing max
        week_bounds = (
            cal_used.groupby("wm_yr_wk", as_index=False)["date"]
            .agg(date="min", period_end_date="max")
        )
        weekly_prices = prices_sub.merge(week_bounds, on="wm_yr_wk", how="inner").rename(
            columns={"item_id": "sku", "sell_price": "price"}
        )
        promotions_df, promotion_scopes_df = infer_promotions_from_price_series(
            weekly_prices[["store_id", "sku", "date", "period_end_date", "price"]],
            drop_threshold=self.config.forecasting.m5_price_drop_threshold,
            rolling_weeks=self.config.forecasting.m5_price_rolling_weeks,
            source=PromoSource.INFERRED,
            is_confirmed=True,
            id_prefix="M5_PROMO",
            name_prefix="M5 Inferred Price Drop",
        )

        # 5. Delegate synthetic operational tables to isolated synthetic_ops module
        if self.include_synthetic_ops:
            syn = generate_synthetic_ops(
                products=products_df,
                sales=sales_df,
                lead_time_range=self.config.m5.synthetic_lead_time_range,
                random_seed=self.config.m5.random_seed,
            )
            products_df = syn.products
            barcodes_df = syn.product_barcodes
            ledger_df = syn.inventory_ledger
            pos_df = syn.purchase_orders
            is_synthetic = True
        else:
            barcodes_df = empty_table("product_barcodes")
            ledger_df = empty_table("inventory_ledger")
            pos_df = empty_table("purchase_orders")
            is_synthetic = False

        dataset = UnifiedDataset(
            products=products_df,
            product_barcodes=barcodes_df,
            sku_mapping=empty_table("sku_mapping"),
            bundle_components=empty_table("bundle_components"),
            sales=sales_df,
            inventory_ledger=ledger_df,
            purchase_orders=pos_df,
            calendar=calendar_df,
            promotions=promotions_df,
            promotion_scopes=promotion_scopes_df,
            source_name=f"m5:{self.m5_dir.name}",
            is_synthetic=is_synthetic,
            extra_features={"m5_snap": m5_snap_df},
        )
        return validate_unified_dataset(dataset)
