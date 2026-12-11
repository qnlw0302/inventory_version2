"""Post-import Data Quality Report generator.

Confirmed rules:
- Suspected bulk orders, suspected promotions, suspected unrecorded
  disassembly/assembly events, primary-source issues, and heuristic discontinued
  warnings are **FLAG ONLY**; they are never auto-excluded or auto-applied.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from replenish.config import AppConfig
from replenish.domain.bundles import validate_primary_sources
from replenish.domain.dto import DataQualityIssue, DataQualityReport, UnifiedDataset
from replenish.domain.enums import IssueSeverity, MovementReason
from replenish.domain.inventory import (
    compute_on_hand_stock,
    get_open_in_transit_pos,
    reconstruct_daily_stock,
)
from replenish.domain.promotions import (
    build_daily_promo_features,
    infer_promotions_from_price_series,
)


def detect_suspected_bulk_orders(
    sales: pd.DataFrame,
    *,
    median_multiplier: float = 5.0,
    std_multiplier: float = 4.0,
    min_qty: int = 5,
) -> list[dict[str, Any]]:
    """Flag suspected bulk-order outliers without modifying or excluding them.

    Rule: Among non-return, non-gift, non-confirmed-bulk positive sales rows for a
    ``(store_id, sku)``, flag rows where:
        ``quantity > max(median_multiplier * nonzero_median, mean + std_multiplier * std)``
        AND ``quantity >= min_qty``.
    """
    if sales.empty:
        return []

    regular = sales.loc[
        (~sales["is_return"])
        & (~sales["is_gift"])
        & (~sales["is_bulk_order"])
        & (sales["quantity"] > 0)
    ].copy()
    if regular.empty:
        return []

    flagged: list[dict[str, Any]] = []
    for (store_id, sku), grp in regular.groupby(["store_id", "sku"]):
        if len(grp) < 3:
            continue
        vals = grp["quantity"].astype(float)
        nz_median = float(vals.median())
        mean_val = float(vals.mean())
        std_val = float(vals.std(ddof=0))
        threshold = max(median_multiplier * nz_median, mean_val + std_multiplier * std_val)

        outliers = grp.loc[(vals > threshold) & (vals >= min_qty)]
        for row in outliers.itertuples(index=False):
            flagged.append(
                {
                    "store_id": str(store_id),
                    "sku": str(sku),
                    "date": str(pd.Timestamp(row.date).date()),
                    "quantity": float(row.quantity),
                    "threshold": round(float(threshold), 2),
                    "nonzero_median": round(nz_median, 2),
                    "status": "suspected_unconfirmed",
                }
            )
    return flagged


def detect_suspected_promotions(
    sales: pd.DataFrame,
    products: pd.DataFrame,
    promotions: pd.DataFrame,
    promotion_scopes: pd.DataFrame,
    *,
    drop_threshold: float = 0.05,
    rolling_weeks: int = 8,
) -> list[dict[str, Any]]:
    """Infer suspected historical promotions from price drops on SKU-days WITHOUT recorded discounts.

    Excludes ``is_return``, ``is_gift``, ``is_unpriced`` (zero-price) rows, and skips
    any ``(store_id, sku, date)`` that already has a recorded ``discount_rate`` so
    recorded POS discounts are not re-detected as inferred price drops. Flag-only.
    """
    if sales.empty:
        return []

    unpriced_mask = (
        sales["is_unpriced"].astype(bool)
        if "is_unpriced" in sales.columns
        else pd.Series(False, index=sales.index)
    )
    non_return = sales.loc[
        (~sales["is_return"]) & (~sales["is_gift"]) & (~unpriced_mask) & (sales["price"] > 0)
    ].copy()
    if non_return.empty:
        return []

    non_return["date"] = pd.to_datetime(non_return["date"]).dt.normalize()

    # Track SKU-days that already carry an explicit recorded discount_rate
    recorded_discount_keys: set[tuple[str, str, pd.Timestamp]] = set()
    if "discount_rate" in non_return.columns:
        rec = non_return.loc[non_return["discount_rate"].notna()]
        for row in rec[["store_id", "sku", "date"]].drop_duplicates().itertuples(index=False):
            recorded_discount_keys.add((str(row.store_id), str(row.sku), pd.Timestamp(row.date)))

    daily_price = (
        non_return.groupby(["store_id", "sku", "date"], as_index=False)["price"]
        .mean()
        .sort_values(["store_id", "sku", "date"])
    )

    inferred_promos, inferred_scopes = infer_promotions_from_price_series(
        daily_price,
        drop_threshold=drop_threshold,
        rolling_weeks=rolling_weeks,
        is_confirmed=False,
        id_prefix="SUSP_PROMO",
        name_prefix="Suspected Promotion",
        exclude_sku_dates=recorded_discount_keys or None,
    )
    if inferred_promos.empty:
        return []

    # Exclude inferred promos already covered by confirmed merchant/inferred promos
    confirmed = promotions.loc[promotions["is_confirmed"]] if not promotions.empty else promotions
    covered_keys: set[tuple[str, str, pd.Timestamp]] = set()
    if not confirmed.empty and not products.empty:
        feats = build_daily_promo_features(
            store_skus=daily_price[["store_id", "sku"]].drop_duplicates(),
            dates=daily_price["date"].unique(),
            products=products,
            promotions=confirmed,
            promotion_scopes=promotion_scopes,
            include_unconfirmed=False,
        )
        active = feats.loc[feats["promo_flag"]]
        for row in active.itertuples(index=False):
            covered_keys.add((str(row.store_id), str(row.sku), pd.Timestamp(row.date).normalize()))

    scope_map: dict[str, dict[str, str]] = {}
    for srow in inferred_scopes.itertuples(index=False):
        scope_map.setdefault(str(srow.promo_id), {})[str(srow.scope_type)] = str(srow.scope_value)

    suspected: list[dict[str, Any]] = []
    for prow in inferred_promos.itertuples(index=False):
        pid = str(prow.promo_id)
        sc = scope_map.get(pid, {})
        store_id = sc.get("store", "")
        sku = sc.get("sku", "")
        start_d = pd.Timestamp(prow.start_date).normalize()
        end_d = pd.Timestamp(prow.end_date).normalize()
        window_days = pd.date_range(start_d, end_d, freq="D")
        if all((store_id, sku, d) in covered_keys for d in window_days):
            continue
        suspected.append(
            {
                "promo_id": pid,
                "store_id": store_id,
                "sku": sku,
                "start_date": str(start_d.date()),
                "end_date": str(end_d.date()),
                "inferred_discount_rate": float(prow.discount_rate),
                "avg_promo_price": float(prow.special_price),
                "status": "suspected_unconfirmed",
            }
        )
    return suspected


def detect_suspected_unrecorded_bundle_events(
    inventory_ledger: pd.DataFrame,
    bundle_components: pd.DataFrame,
) -> list[dict[str, Any]]:
    """Flag stocktake adjustments with opposite-sign set/component variances on the same day.

    Example: on the same ``(store_id, date)``, a factory set has a negative
    ``stocktake_adjustment`` (``-2``) while one or more of its components have a
    positive ``stocktake_adjustment`` (``+2``), suggesting an unrecorded disassembly
    (or opposite signs for unrecorded assembly).
    """
    if inventory_ledger.empty or bundle_components.empty:
        return []

    adj = inventory_ledger.loc[
        inventory_ledger["reason"] == MovementReason.STOCKTAKE_ADJUSTMENT.value
    ].copy()
    if adj.empty:
        return []

    adj["date"] = pd.to_datetime(adj["timestamp"]).dt.normalize()
    daily_adj = adj.groupby(["store_id", "date", "sku"], as_index=False)["quantity_change"].sum()
    daily_adj = daily_adj.loc[daily_adj["quantity_change"] != 0.0]
    if daily_adj.empty:
        return []

    bundle_map: dict[str, list[tuple[str, int]]] = {}
    for row in bundle_components.itertuples(index=False):
        bundle_map.setdefault(str(row.bundle_sku), []).append(
            (str(row.component_sku), int(row.quantity))
        )

    findings: list[dict[str, Any]] = []
    for (store_id, date_val), grp in daily_adj.groupby(["store_id", "date"]):
        sku_deltas = grp.set_index("sku")["quantity_change"].to_dict()
        for bundle_sku, comps in bundle_map.items():
            if bundle_sku not in sku_deltas:
                continue
            b_delta = float(sku_deltas[bundle_sku])
            opposite_comps: list[dict[str, Any]] = []
            for comp_sku, mult in comps:
                if comp_sku in sku_deltas:
                    c_delta = float(sku_deltas[comp_sku])
                    if b_delta * c_delta < 0:
                        opposite_comps.append(
                            {
                                "component_sku": comp_sku,
                                "component_delta": c_delta,
                                "expected_units_per_set": mult,
                            }
                        )
            if opposite_comps:
                suspected_type = (
                    "unrecorded_disassembly" if b_delta < 0 else "unrecorded_assembly"
                )
                findings.append(
                    {
                        "store_id": str(store_id),
                        "date": str(pd.Timestamp(date_val).date()),
                        "bundle_sku": bundle_sku,
                        "bundle_delta": b_delta,
                        "suspected_event": suspected_type,
                        "matching_components": opposite_comps,
                    }
                )
    return findings


def generate_data_quality_report(
    dataset: UnifiedDataset,
    config: AppConfig | None = None,
    *,
    as_of_date: pd.Timestamp | str | None = None,
    daily_stock: pd.DataFrame | None = None,
) -> DataQualityReport:
    """Run all data quality checks on ``dataset`` and emit a structured ``DataQualityReport``."""
    cfg = config or AppConfig()
    issues: list[DataQualityIssue] = []

    tables = dataset.tables()
    row_counts = {name: len(df) for name, df in tables.items()}

    # 1. Missing values in important optional/key columns
    for name, df in tables.items():
        if df.empty:
            continue
        null_counts = df.isna().sum()
        # Only flag columns where missing values are operationally noteworthy
        watch_cols = {
            "products": ["cost", "lead_time_days"],
            "sales": ["price"],
            "purchase_orders": ["expected_arrival_date"],
            "inventory_ledger": ["operator"],
        }.get(name, [])
        for col in watch_cols:
            if col in null_counts and int(null_counts[col]) > 0:
                issues.append(
                    DataQualityIssue(
                        code="missing_values",
                        severity=IssueSeverity.INFO,
                        table=name,
                        message=f"Column '{col}' has {int(null_counts[col])} missing value(s).",
                        count=int(null_counts[col]),
                    )
                )

    # 2. Duplicate rows
    if not dataset.sales.empty:
        dup_cols = [
            "date",
            "sku",
            "store_id",
            "quantity",
            "price",
            "is_return",
            "is_gift",
            "is_bulk_order",
        ]
        dups = dataset.sales.loc[dataset.sales.duplicated(subset=dup_cols, keep=False)]
        if not dups.empty:
            issues.append(
                DataQualityIssue(
                    code="duplicate_sales_rows",
                    severity=IssueSeverity.WARNING,
                    table="sales",
                    message=f"Found {len(dups)} duplicate sales row(s).",
                    count=len(dups),
                    sample_records=dups.head(5).astype(str).to_dict("records"),
                )
            )

    if not dataset.sku_mapping.empty:
        dup_map = dataset.sku_mapping.loc[
            dataset.sku_mapping.duplicated(subset=["raw_code", "source_system"], keep=False)
        ]
        if not dup_map.empty:
            issues.append(
                DataQualityIssue(
                    code="duplicate_sku_mapping",
                    severity=IssueSeverity.ERROR,
                    table="sku_mapping",
                    message=f"Found {len(dup_map)} conflicting duplicate sku_mapping row(s).",
                    count=len(dup_map),
                    sample_records=dup_map.head(5).astype(str).to_dict("records"),
                )
            )

    # 3. Negative quantities / prices (defensive check if raw unvalidated DF is inspected)
    if not dataset.sales.empty:
        neg_qty = dataset.sales.loc[dataset.sales["quantity"] < 0]
        if not neg_qty.empty:
            issues.append(
                DataQualityIssue(
                    code="negative_sales_quantity",
                    severity=IssueSeverity.ERROR,
                    table="sales",
                    message=f"Found {len(neg_qty)} sales row(s) with negative quantity.",
                    count=len(neg_qty),
                )
            )
        neg_price = dataset.sales.loc[dataset.sales["price"] < 0]
        if not neg_price.empty:
            issues.append(
                DataQualityIssue(
                    code="negative_sales_price",
                    severity=IssueSeverity.ERROR,
                    table="sales",
                    message=f"Found {len(neg_price)} sales row(s) with negative price.",
                    count=len(neg_price),
                )
            )

    # 4. Unmatched SKU codes across transactional/child tables
    known_skus = set(dataset.products["sku"].astype(str)) if not dataset.products.empty else set()
    unmatched_set: set[str] = set()
    ref_tables = [
        ("sales", "sku"),
        ("inventory_ledger", "sku"),
        ("purchase_orders", "sku"),
        ("product_barcodes", "sku"),
        ("bundle_components", "bundle_sku"),
        ("bundle_components", "component_sku"),
    ]
    for tname, col in ref_tables:
        df = tables[tname]
        if df.empty or col not in df.columns:
            continue
        missing_skus = sorted(set(df[col].dropna().astype(str)) - known_skus)
        if missing_skus:
            unmatched_set.update(missing_skus)
            issues.append(
                DataQualityIssue(
                    code="unmatched_skus",
                    severity=IssueSeverity.ERROR,
                    table=tname,
                    message=(
                        f"{len(missing_skus)} SKU code(s) in '{tname}.{col}' do not exist "
                        "in products."
                    ),
                    count=len(missing_skus),
                    sample_records=[{"sku": s} for s in missing_skus[:10]],
                )
            )

    # 5. Suspected stockout days (sales == 0 when derived stock <= 0)
    stockout_days_count = 0
    if not dataset.sales.empty and not dataset.inventory_ledger.empty:
        sales_dates = pd.to_datetime(dataset.sales["date"]).dt.normalize()
        min_d = sales_dates.min()
        max_d = sales_dates.max()
        pairs = dataset.sales[["store_id", "sku"]].drop_duplicates()
        full_dates = pd.date_range(min_d, max_d, freq="D")

        stock_df = (
            daily_stock
            if daily_stock is not None
            else reconstruct_daily_stock(dataset.inventory_ledger, full_dates, pairs)
        )
        daily_sales = (
            dataset.sales.loc[~dataset.sales["is_return"]]
            .assign(date=sales_dates)
            .groupby(["store_id", "sku", "date"], as_index=False)["quantity"]
            .sum()
        )
        merged = stock_df.merge(daily_sales, on=["store_id", "sku", "date"], how="left")
        merged["quantity"] = merged["quantity"].fillna(0.0)
        stockout_mask = (
            merged["stock_on_hand"].notna()
            & (merged["stock_on_hand"] <= 0.0)
            & (merged["quantity"] == 0.0)
        )
        stockout_days_count = int(stockout_mask.sum())
        if stockout_days_count > 0:
            issues.append(
                DataQualityIssue(
                    code="suspected_stockout_days",
                    severity=IssueSeverity.WARNING,
                    table="sales",
                    message=(
                        f"Detected {stockout_days_count} zero-sales day(s) where derived stock "
                        "was <= 0 (flagged as stockout, not zero demand)."
                    ),
                    count=stockout_days_count,
                )
            )

    # 6. Suspected bulk-order outliers (FLAG ONLY)
    suspected_bulk = detect_suspected_bulk_orders(
        dataset.sales,
        median_multiplier=cfg.data_quality.bulk_order_median_multiplier,
        std_multiplier=cfg.data_quality.bulk_order_std_multiplier,
        min_qty=cfg.data_quality.bulk_order_min_qty,
    )
    if suspected_bulk:
        issues.append(
            DataQualityIssue(
                code="suspected_bulk_orders",
                severity=IssueSeverity.WARNING,
                table="sales",
                message=(
                    f"Flagged {len(suspected_bulk)} suspected bulk-order outlier(s) for manual "
                    "confirmation (NOT auto-excluded)."
                ),
                count=len(suspected_bulk),
                sample_records=suspected_bulk[:10],
            )
        )

    # 7. Suspected promotions from price drops on non-recorded-discount SKU-days (FLAG ONLY)
    if not dataset.sales.empty and "discount_rate" in dataset.sales.columns:
        rec_disc_count = int(dataset.sales["discount_rate"].notna().sum())
        if rec_disc_count > 0:
            issues.append(
                DataQualityIssue(
                    code="recorded_discounts_present",
                    severity=IssueSeverity.INFO,
                    table="sales",
                    message=(
                        f"Found {rec_disc_count} sales row(s) with explicit recorded discount_rate "
                        "(excluded from price-drop promo inference; awaiting store-owner "
                        "classification into promotions vs. member/staff pricing)."
                    ),
                    count=rec_disc_count,
                )
            )

    suspected_promos = detect_suspected_promotions(
        sales=dataset.sales,
        products=dataset.products,
        promotions=dataset.promotions,
        promotion_scopes=dataset.promotion_scopes,
        drop_threshold=cfg.forecasting.m5_price_drop_threshold,
        rolling_weeks=cfg.forecasting.m5_price_rolling_weeks,
    )
    if suspected_promos:
        issues.append(
            DataQualityIssue(
                code="suspected_promotions",
                severity=IssueSeverity.WARNING,
                table="promotions",
                message=(
                    f"Inferred {len(suspected_promos)} suspected promotion(s) from unrecorded "
                    "sales price drops for merchant confirmation (NOT auto-applied)."
                ),
                count=len(suspected_promos),
                sample_records=suspected_promos[:10],
            )
        )

    # 7b. Blank/zero received lines by 支付类型 (FLAG ONLY — for store-owner review)
    blank_by_payment: list[dict[str, Any]] = []
    if "pos_blank_received_by_payment" in dataset.extra_features:
        br_df = dataset.extra_features["pos_blank_received_by_payment"]
        if not br_df.empty:
            blank_by_payment = br_df.to_dict("records")
            total_blank = int(br_df["total_lines"].sum())
            total_unpriced = int(br_df["unpriced_lines"].sum())
            issues.append(
                DataQualityIssue(
                    code="blank_received_by_payment_type",
                    severity=IssueSeverity.WARNING,
                    table="sales",
                    message=(
                        f"Found {total_blank} blank/zero-received non-return POS line(s) "
                        f"({total_unpriced} flagged is_unpriced under provisional policy) across "
                        f"{len(blank_by_payment)} payment type(s); flag-only for store-owner review."
                    ),
                    count=total_blank,
                    sample_records=blank_by_payment[:15],
                )
            )
    elif not dataset.sales.empty and "is_unpriced" in dataset.sales.columns:
        unpriced_cnt = int(dataset.sales["is_unpriced"].sum())
        if unpriced_cnt > 0:
            issues.append(
                DataQualityIssue(
                    code="unpriced_sales_rows",
                    severity=IssueSeverity.WARNING,
                    table="sales",
                    message=(
                        f"Found {unpriced_cnt} sales row(s) flagged is_unpriced=True "
                        "(kept in training under provisional policy; flag-only)."
                    ),
                    count=unpriced_cnt,
                )
            )

    # 8. Suspected unrecorded disassembly/assembly from stocktake adjustments (FLAG ONLY)
    suspected_bundle_events = detect_suspected_unrecorded_bundle_events(
        dataset.inventory_ledger, dataset.bundle_components
    )
    if suspected_bundle_events:
        issues.append(
            DataQualityIssue(
                code="suspected_unrecorded_bundle_events",
                severity=IssueSeverity.WARNING,
                table="inventory_ledger",
                message=(
                    f"Detected {len(suspected_bundle_events)} stocktake discrepancy event(s) "
                    "suggesting unrecorded disassembly or assembly (flag only)."
                ),
                count=len(suspected_bundle_events),
                sample_records=suspected_bundle_events[:10],
            )
        )

    # 9. Primary source validation for multi-set non-purchasable components
    primary_source_issues = validate_primary_sources(dataset.products, dataset.bundle_components)
    if primary_source_issues:
        issues.append(
            DataQualityIssue(
                code="primary_source_issues",
                severity=IssueSeverity.WARNING,
                table="bundle_components",
                message=(
                    f"Found {len(primary_source_issues)} non-purchasable component(s) in "
                    "multiple factory sets with missing or duplicate is_primary_source."
                ),
                count=len(primary_source_issues),
                sample_records=primary_source_issues[:10],
            )
        )

    # 10. Discontinued WARNING (FLAG ONLY): active SKU with stock <= 0 + no open POs + no sales in 90d
    discontinued_warnings: list[dict[str, Any]] = []
    if not dataset.products.empty:
        ref_date: pd.Timestamp | None = None
        if as_of_date is not None:
            ref_date = pd.Timestamp(as_of_date).normalize()
        elif not dataset.sales.empty:
            ref_date = pd.to_datetime(dataset.sales["date"]).max().normalize()
        elif not dataset.inventory_ledger.empty:
            ref_date = pd.to_datetime(dataset.inventory_ledger["timestamp"]).max().normalize()

        if ref_date is not None:
            on_hand_df = compute_on_hand_stock(dataset.inventory_ledger, as_of=ref_date)
            open_pos = get_open_in_transit_pos(dataset.purchase_orders, as_of=ref_date)
            open_po_pairs = (
                set(zip(open_pos["store_id"].astype(str), open_pos["sku"].astype(str), strict=True))
                if not open_pos.empty
                else set()
            )

            window_days = cfg.data_quality.discontinued_warning_no_sales_days
            cutoff_date = ref_date - pd.Timedelta(days=window_days)

            recent_sales_pairs: set[tuple[str, str]] = set()
            last_sale_map: dict[tuple[str, str], pd.Timestamp] = {}
            if not dataset.sales.empty:
                pos_sales = dataset.sales.loc[
                    (~dataset.sales["is_return"]) & (dataset.sales["quantity"] > 0)
                ].copy()
                if not pos_sales.empty:
                    pos_sales["date"] = pd.to_datetime(pos_sales["date"]).dt.normalize()
                    last_sale = pos_sales.groupby(["store_id", "sku"])["date"].max()
                    for (st, sk), ld in last_sale.items():
                        last_sale_map[(str(st), str(sk))] = ld
                        if ld > cutoff_date:
                            recent_sales_pairs.add((str(st), str(sk)))

            active_skus = set(dataset.products.loc[dataset.products["is_active"], "sku"].astype(str))
            candidate_pairs = set(
                zip(on_hand_df["store_id"].astype(str), on_hand_df["sku"].astype(str), strict=True)
            )
            on_hand_map = {
                (str(r.store_id), str(r.sku)): float(r.on_hand)
                for r in on_hand_df.itertuples(index=False)
            }
            for st, sk in sorted(candidate_pairs):
                if sk not in active_skus:
                    continue
                stock_val = on_hand_map.get((st, sk), 0.0)
                if stock_val <= 0.0 and (st, sk) not in open_po_pairs and (st, sk) not in recent_sales_pairs:
                    last_d = last_sale_map.get((st, sk))
                    discontinued_warnings.append(
                        {
                            "store_id": st,
                            "sku": sk,
                            "on_hand": stock_val,
                            "last_sale_date": str(last_d.date()) if last_d is not None else None,
                            "no_sales_days_threshold": window_days,
                        }
                    )

    if discontinued_warnings:
        issues.append(
            DataQualityIssue(
                code="suspected_discontinued_skus",
                severity=IssueSeverity.WARNING,
                table="products",
                message=(
                    f"Flagged {len(discontinued_warnings)} active SKU(s) with stock <= 0, no "
                    f"open POs, and no sales in {cfg.data_quality.discontinued_warning_no_sales_days} "
                    "days (WARNING — flag only)."
                ),
                count=len(discontinued_warnings),
                sample_records=discontinued_warnings[:10],
            )
        )

    # 11. Insufficient history items
    insufficient_history: list[dict[str, Any]] = []
    if not dataset.sales.empty:
        pos_sales = dataset.sales.loc[~dataset.sales["is_return"]].copy()
        pos_sales["date"] = pd.to_datetime(pos_sales["date"]).dt.normalize()
        active_sellable = set(
            dataset.products.loc[
                dataset.products["is_active"] & dataset.products["is_sellable"], "sku"
            ].astype(str)
        )
        max_global = pos_sales["date"].max()
        for (store_id, sku), grp in pos_sales.groupby(["store_id", "sku"]):
            if str(sku) not in active_sellable:
                continue
            span_days = int((max_global - grp["date"].min()).days) + 1
            nonzero_days = int((grp.groupby("date")["quantity"].sum() > 0).sum())
            if (
                span_days < cfg.forecasting.min_history_days
                or nonzero_days < cfg.forecasting.cold_start_min_nonzero_days
            ):
                insufficient_history.append(
                    {
                        "store_id": str(store_id),
                        "sku": str(sku),
                        "history_span_days": span_days,
                        "nonzero_sales_days": nonzero_days,
                    }
                )

    if insufficient_history:
        issues.append(
            DataQualityIssue(
                code="insufficient_history_skus",
                severity=IssueSeverity.INFO,
                table="sales",
                message=(
                    f"{len(insufficient_history)} active sellable store-SKU series have "
                    f"< {cfg.forecasting.min_history_days} days history or "
                    f"< {cfg.forecasting.cold_start_min_nonzero_days} nonzero sales days."
                ),
                count=len(insufficient_history),
                sample_records=insufficient_history[:10],
            )
        )

    return DataQualityReport(
        source_name=dataset.source_name,
        is_synthetic=dataset.is_synthetic,
        table_row_counts=row_counts,
        issues=issues,
        suspected_bulk_orders=suspected_bulk,
        suspected_promotions=suspected_promos,
        suspected_unrecorded_bundle_events=suspected_bundle_events,
        primary_source_issues=primary_source_issues,
        discontinued_warnings=discontinued_warnings,
        blank_received_by_payment=blank_by_payment,
        insufficient_history_skus=insufficient_history,
        unmatched_skus=sorted(unmatched_set),
        suspected_stockout_days_count=stockout_days_count,
    )
