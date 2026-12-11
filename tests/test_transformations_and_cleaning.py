"""Tests for SKU mapping, training flag filtering, Chinese calendar, and data cleaning."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from replenish.config import ForecastingConfig
from replenish.data.cleaning import (
    get_lightgbm_training_mask,
    identify_discontinued_and_cold_start,
    impute_stockout_days,
    prepare_daily_demand_panel,
)
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType, MovementReason
from replenish.domain.schemas import empty_table, validate_unified_dataset
from replenish.domain.transformations import (
    apply_sku_mapping,
    build_chinese_calendar,
    filter_sales_for_training,
)


def test_apply_sku_mapping_prefers_source_system() -> None:
    """Source-specific SKU mappings override generic mappings cleanly."""
    sku_map = pd.DataFrame(
        [
            {"raw_code": "OLD_1", "sku": "SKU_GEN", "source_system": None},
            {"raw_code": "OLD_1", "sku": "SKU_POS", "source_system": "pos_a"},
            {"raw_code": "OLD_2", "sku": "SKU_2", "source_system": None},
        ]
    )
    df = pd.DataFrame({"sku": ["OLD_1", "OLD_2", "CANON"]})
    mapped, applied = apply_sku_mapping(df, sku_map, source_system="pos_a")
    assert mapped["sku"].tolist() == ["SKU_POS", "SKU_2", "CANON"]
    assert applied == {"OLD_1": "SKU_POS", "OLD_2": "SKU_2"}


def test_filter_sales_for_training_respects_flags_and_config() -> None:
    """Returns, gifts, and confirmed bulk orders are excluded by default and configurable."""
    sales = pd.DataFrame(
        [
            {"sku": "A", "is_return": False, "is_gift": False, "is_bulk_order": False},
            {"sku": "A", "is_return": True, "is_gift": False, "is_bulk_order": False},
            {"sku": "A", "is_return": False, "is_gift": True, "is_bulk_order": False},
            {"sku": "A", "is_return": False, "is_gift": False, "is_bulk_order": True},
        ]
    )
    assert len(filter_sales_for_training(sales)) == 1
    cfg = ForecastingConfig(exclude_returns=True, exclude_gifts=False, exclude_bulk_orders=False)
    assert len(filter_sales_for_training(sales, cfg)) == 3


def test_build_chinese_calendar_holidays_makeup_days_and_unsupported_year() -> None:
    """Chinese calendar captures moving Spring Festival, Sunday make-up workday, and rejects bad years."""
    cal = build_chinese_calendar(dt.date(2025, 1, 1), dt.date(2025, 2, 5)).set_index("date")
    # 2025-01-29 is Spring Festival (statutory holiday)
    assert bool(cal.loc[pd.Timestamp("2025-01-29"), "is_holiday"]) is True
    assert cal.loc[pd.Timestamp("2025-01-29"), "holiday_name"] == "Spring Festival"
    assert bool(cal.loc[pd.Timestamp("2025-01-29"), "is_makeup_workday"]) is False
    # 2025-01-26 is Sunday make-up workday
    assert bool(cal.loc[pd.Timestamp("2025-01-26"), "is_makeup_workday"]) is True
    assert bool(cal.loc[pd.Timestamp("2025-01-26"), "is_holiday"]) is False
    # 2025-01-04 is ordinary Saturday (not statutory holiday, not make-up workday)
    assert bool(cal.loc[pd.Timestamp("2025-01-04"), "is_holiday"]) is False
    assert bool(cal.loc[pd.Timestamp("2025-01-04"), "is_makeup_workday"]) is False

    # Unsupported year raises clear ValueError
    with pytest.raises(ValueError, match="does not support year"):
        build_chinese_calendar(dt.date(2099, 1, 1), dt.date(2099, 1, 5))


def test_cleaning_zero_fill_stockout_mask_causal_imputation_and_cold_start() -> None:
    """Cleaning zero-fills gaps, flags stockout-zeros, exposes LightGBM mask & causal 28d median."""
    products = pd.DataFrame(
        [
            {
                "sku": "SKU_ACTIVE",
                "name": "Active SKU",
                "category": "Bottles",
                "cost": 10.0,
                "price": 30.0,
                "lead_time_days": 7.0,
                "pack_size": 1,
                "moq": 1,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
            {
                "sku": "SKU_DISC",
                "name": "Discontinued SKU",
                "category": "Bottles",
                "cost": 10.0,
                "price": 30.0,
                "lead_time_days": 7.0,
                "pack_size": 1,
                "moq": 1,
                "successor_of": None,
                "is_active": False,
                "is_purchasable": False,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
            {
                "sku": "SKU_NEW",
                "name": "New Successor SKU",
                "category": "Bottles",
                "cost": 12.0,
                "price": 35.0,
                "lead_time_days": 7.0,
                "pack_size": 1,
                "moq": 1,
                "successor_of": "SKU_DISC",
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
        ]
    )

    # SKU_ACTIVE sells on Jan 1..5 (qtys: 2, 4, 6, 8, 10 -> median=6),
    # Jan 6 has stock > 0 and 0 sales (true zero demand),
    # Jan 7..8 have stock == 0 and 0 sales (stockout!),
    # Jan 9..10 restocked with huge sales (100, 100) -> must NOT leak into Jan 7..8 imputation!
    sales = pd.DataFrame(
        [
            {"date": pd.Timestamp("2025-01-01"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 2.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            {"date": pd.Timestamp("2025-01-02"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 4.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            {"date": pd.Timestamp("2025-01-03"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 6.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            {"date": pd.Timestamp("2025-01-04"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 8.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            {"date": pd.Timestamp("2025-01-05"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 10.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            # Missing Jan 6, 7, 8 intentionally -> zero-filled by cleaning
            {"date": pd.Timestamp("2025-01-09"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 100.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            {"date": pd.Timestamp("2025-01-10"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity": 100.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            # Discontinued SKU sale
            {"date": pd.Timestamp("2025-01-02"), "sku": "SKU_DISC", "store_id": "S1", "quantity": 5.0, "price": 30.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
            # New cold-start SKU launched only on Jan 9
            {"date": pd.Timestamp("2025-01-09"), "sku": "SKU_NEW", "store_id": "S1", "quantity": 3.0, "price": 35.0, "discount_rate": None, "is_return": False, "is_resalable": False, "is_gift": False, "is_unpriced": False, "is_bulk_order": False, "promo_id": None},
        ]
    )

    ledger = pd.DataFrame(
        [
            {"event_id": "L1", "timestamp": pd.Timestamp("2025-01-01"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity_change": 50.0, "reason": MovementReason.OPENING_BALANCE.value, "operator": "m", "ref_id": None, "is_synthetic": False},
            # Stock drops to 0 on Jan 7 morning (stock=50 on Jan 6 -> true zero demand on Jan 6!)
            {"event_id": "L2", "timestamp": pd.Timestamp("2025-01-07"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity_change": -50.0, "reason": MovementReason.STOCKTAKE_ADJUSTMENT.value, "operator": "m", "ref_id": None, "is_synthetic": False},
            # Restock on Jan 9
            {"event_id": "L3", "timestamp": pd.Timestamp("2025-01-09"), "sku": "SKU_ACTIVE", "store_id": "S1", "quantity_change": 300.0, "reason": MovementReason.RECEIPT.value, "operator": "m", "ref_id": None, "is_synthetic": False},
        ]
    )

    ds = validate_unified_dataset(
        UnifiedDataset(
            products=products,
            product_barcodes=empty_table("product_barcodes"),
            sku_mapping=empty_table("sku_mapping"),
            bundle_components=empty_table("bundle_components"),
            sales=sales,
            inventory_ledger=ledger,
            purchase_orders=empty_table("purchase_orders"),
            calendar=build_chinese_calendar("2025-01-01", "2025-01-10"),
            promotions=empty_table("promotions"),
            promotion_scopes=empty_table("promotion_scopes"),
            source_name="clean_test",
            is_synthetic=False,
        )
    )

    panel = prepare_daily_demand_panel(ds)
    # Discontinued SKU_DISC excluded
    assert "SKU_DISC" not in set(panel["sku"])
    # New SKU_NEW starts at Jan 9 (no fabricated zeros Jan 1..8)
    new_dates = panel.loc[panel["sku"] == "SKU_NEW", "date"]
    assert new_dates.min() == pd.Timestamp("2025-01-09")
    assert len(new_dates) == 2

    active = panel.loc[panel["sku"] == "SKU_ACTIVE"].set_index("date")
    assert len(active) == 10  # Zero-filled Jan 1..10
    # Jan 6: true zero demand (stock=50)
    assert active.loc[pd.Timestamp("2025-01-06"), "quantity"] == 0.0
    assert bool(active.loc[pd.Timestamp("2025-01-06"), "is_stockout"]) is False
    assert bool(active.loc[pd.Timestamp("2025-01-06"), "lightgbm_train_mask"]) is True
    # Jan 7 & 8: stockout zeros
    assert bool(active.loc[pd.Timestamp("2025-01-07"), "is_stockout"]) is True
    assert bool(active.loc[pd.Timestamp("2025-01-08"), "is_stockout"]) is True
    assert bool(active.loc[pd.Timestamp("2025-01-07"), "lightgbm_train_mask"]) is False

    mask = get_lightgbm_training_mask(panel)
    assert int((~mask).sum()) == 2

    # Causal median imputation: prior non-stockout days before Jan 7 are [2, 4, 6, 8, 10, 0] -> median = 5.0!
    # Future 100.0 sales on Jan 9-10 MUST NOT leak into Jan 7-8 imputation.
    imputed = impute_stockout_days(panel, window_days=28)
    imp_active = imputed.loc[imputed["sku"] == "SKU_ACTIVE"].set_index("date")
    assert imp_active.loc[pd.Timestamp("2025-01-07"), "quantity_imputed"] == pytest.approx(5.0)
    assert imp_active.loc[pd.Timestamp("2025-01-08"), "quantity_imputed"] == pytest.approx(5.0)
    # Non-stockout days remain unchanged
    assert imp_active.loc[pd.Timestamp("2025-01-06"), "quantity_imputed"] == pytest.approx(0.0)

    summary = identify_discontinued_and_cold_start(panel, products)
    assert summary["discontinued"]["sku"].tolist() == ["SKU_DISC"]
    new_cs = summary["cold_start"].loc[summary["cold_start"]["sku"] == "SKU_NEW"]
    assert new_cs.iloc[0]["successor_of"] == "SKU_DISC"
