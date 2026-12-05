"""Tests for bundle demand conversion, primary-source rules, and promotion domain logic."""

from __future__ import annotations

import pandas as pd
import pytest

from replenish.domain.bundles import (
    convert_sellable_to_purchasable_demand,
    resolve_primary_factory_set,
    validate_primary_sources,
)
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType, PromoScopeType, PromoSource, PromoType
from replenish.domain.promotions import (
    build_daily_promo_features,
    compute_buy_with_gift_demand,
    compute_effective_discount_rate,
    expand_promotion_scopes,
    infer_promotions_from_price_series,
)


def _make_multi_set_products_and_bundles() -> tuple[pd.DataFrame, pd.DataFrame]:
    products = pd.DataFrame(
        [
            # Small factory set: total 3 units (2 of COMP_NP + 1 of COMP_DIRECT)
            {
                "sku": "SET_SMALL",
                "name": "Small Set",
                "category": "Containers",
                "cost": 50.0,
                "price": 120.0,
                "lead_time_days": 7.0,
                "pack_size": 4,
                "moq": 4,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.FACTORY_SET.value,
                "is_synthetic": False,
            },
            # Large factory set: total 6 units (2 of COMP_NP + 4 of COMP_DIRECT)
            {
                "sku": "SET_LARGE",
                "name": "Large Set",
                "category": "Containers",
                "cost": 90.0,
                "price": 220.0,
                "lead_time_days": 7.0,
                "pack_size": 2,
                "moq": 2,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.FACTORY_SET.value,
                "is_synthetic": False,
            },
            # Non-purchasable component appearing in both sets
            {
                "sku": "COMP_NP",
                "name": "Component NP",
                "category": "Containers",
                "cost": 15.0,
                "price": 35.0,
                "lead_time_days": None,
                "pack_size": 1,
                "moq": 1,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": False,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
            # Directly purchasable component that is ALSO inside sets
            {
                "sku": "COMP_DIRECT",
                "name": "Component Direct",
                "category": "Containers",
                "cost": 12.0,
                "price": 30.0,
                "lead_time_days": 7.0,
                "pack_size": 6,
                "moq": 6,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
            # Virtual bundle: 1 COMP_DIRECT + 1 COMP_NP
            {
                "sku": "VB_COMBO",
                "name": "Virtual Combo",
                "category": "Bundles",
                "cost": None,
                "price": 60.0,
                "lead_time_days": None,
                "pack_size": 1,
                "moq": 1,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": False,
                "is_sellable": True,
                "bundle_type": BundleType.VIRTUAL_BUNDLE.value,
                "is_synthetic": False,
            },
        ]
    )
    bundle_components = pd.DataFrame(
        [
            {"bundle_sku": "SET_SMALL", "component_sku": "COMP_NP", "quantity": 2, "is_primary_source": False},
            {"bundle_sku": "SET_SMALL", "component_sku": "COMP_DIRECT", "quantity": 1, "is_primary_source": False},
            {"bundle_sku": "SET_LARGE", "component_sku": "COMP_NP", "quantity": 2, "is_primary_source": False},
            {"bundle_sku": "SET_LARGE", "component_sku": "COMP_DIRECT", "quantity": 4, "is_primary_source": False},
            {"bundle_sku": "VB_COMBO", "component_sku": "COMP_DIRECT", "quantity": 1, "is_primary_source": False},
            {"bundle_sku": "VB_COMBO", "component_sku": "COMP_NP", "quantity": 1, "is_primary_source": False},
        ]
    )
    return products, bundle_components


def test_primary_source_validation_and_fewest_units_fallback() -> None:
    """Missing/duplicate primary source is flagged; missing falls back to fewest-total-units set."""
    products, bc = _make_multi_set_products_and_bundles()

    # Case 1: missing primary source
    missing_issues = validate_primary_sources(products, bc)
    assert len(missing_issues) == 1
    assert missing_issues[0]["issue_type"] == "missing_primary_source"
    assert missing_issues[0]["component_sku"] == "COMP_NP"
    # Fallback selects SET_SMALL (3 total units vs SET_LARGE's 6 total units)
    assert resolve_primary_factory_set("COMP_NP", products, bc) == ("SET_SMALL", 2)

    # Case 2: duplicate primary source
    bc_dup = bc.copy()
    bc_dup.loc[bc_dup["component_sku"] == "COMP_NP", "is_primary_source"] = True
    dup_issues = validate_primary_sources(products, bc_dup)
    assert len(dup_issues) == 1
    assert dup_issues[0]["issue_type"] == "duplicate_primary_source"

    # Case 3: exactly one primary source (SET_LARGE)
    bc_ok = bc.copy()
    bc_ok.loc[
        (bc_ok["bundle_sku"] == "SET_LARGE") & (bc_ok["component_sku"] == "COMP_NP"),
        "is_primary_source",
    ] = True
    assert validate_primary_sources(products, bc_ok) == []
    assert resolve_primary_factory_set("COMP_NP", products, bc_ok) == ("SET_LARGE", 2)


def test_sellable_to_purchasable_fractional_daily_conversion() -> None:
    """Virtual bundles explode; direct components stay direct; non-purchasable keeps fractional daily set demand."""
    products, bc = _make_multi_set_products_and_bundles()
    bc.loc[
        (bc["bundle_sku"] == "SET_SMALL") & (bc["component_sku"] == "COMP_NP"),
        "is_primary_source",
    ] = True

    demand = pd.DataFrame(
        [
            {"store_id": "S1", "sku": "COMP_NP", "date": pd.Timestamp("2025-02-01"), "quantity": 1.0},
            {"store_id": "S1", "sku": "COMP_DIRECT", "date": pd.Timestamp("2025-02-01"), "quantity": 3.0},
            {"store_id": "S1", "sku": "VB_COMBO", "date": pd.Timestamp("2025-02-01"), "quantity": 2.0},
        ]
    )

    converted = convert_sellable_to_purchasable_demand(demand, products, bc).set_index("sku")["quantity"]
    # COMP_DIRECT: 3 (direct) + 2*1 (from VB_COMBO) = 5.0 (stays direct purchase, NOT rolled into set!)
    assert converted["COMP_DIRECT"] == pytest.approx(5.0)
    # COMP_NP total = 1 (direct) + 2*1 (from VB_COMBO) = 3 units -> 3 / 2 = 1.5 fractional sets on SET_SMALL!
    assert converted["SET_SMALL"] == pytest.approx(1.5)
    # Non-purchasable SKUs must not appear in output
    assert "COMP_NP" not in converted.index
    assert "VB_COMBO" not in converted.index


def test_effective_discount_all_promo_types_and_gift_retail_price() -> None:
    """All 4 promo types convert cleanly; buy_with_gift uses retail price, never cost."""
    assert compute_effective_discount_rate(
        {"promo_type": PromoType.PERCENTAGE_DISCOUNT.value, "discount_rate": 0.25}, sku_price=100.0
    ) == pytest.approx(0.25)

    assert compute_effective_discount_rate(
        {"promo_type": PromoType.FIXED_PRICE.value, "special_price": 75.0}, sku_price=100.0
    ) == pytest.approx(0.25)

    assert compute_effective_discount_rate(
        {"promo_type": PromoType.SPEND_X_SAVE_Y.value, "threshold_amount": 200.0, "save_amount": 30.0},
        sku_price=100.0,
    ) == pytest.approx(0.15)

    # buy_with_gift: sku_price=60, gift retail price=20 (cost=5 ignored), gift_qty=1 -> 20 / (60 + 20) = 0.25
    assert compute_effective_discount_rate(
        {"promo_type": PromoType.BUY_WITH_GIFT.value, "gift_qty": 1.0},
        sku_price=60.0,
        gift_retail_price=20.0,
    ) == pytest.approx(0.25)


def test_promotion_scopes_matching_and_max_discount_overlap(
    sample_real_dataset: UnifiedDataset,
) -> None:
    """Scope rule: store matches (ALL/none) AND product matches (cat/sku/whole store); max_discount wins."""
    promos = pd.DataFrame(
        [
            # Whole store, all stores, 10% off
            {
                "promo_id": "P_WHOLE",
                "name": "Whole Store 10%",
                "start_date": pd.Timestamp("2025-01-10"),
                "end_date": pd.Timestamp("2025-01-15"),
                "promo_type": PromoType.PERCENTAGE_DISCOUNT.value,
                "discount_rate": 0.10,
                "special_price": None,
                "threshold_amount": None,
                "save_amount": None,
                "gift_sku": None,
                "gift_qty": None,
                "source": PromoSource.MERCHANT.value,
                "is_confirmed": True,
            },
            # Store S1 only, category Bottles, 25% off (overlaps Jan 12-14 -> wins over 10%)
            {
                "promo_id": "P_CAT_BIG",
                "name": "S1 Bottles 25%",
                "start_date": pd.Timestamp("2025-01-12"),
                "end_date": pd.Timestamp("2025-01-14"),
                "promo_type": PromoType.PERCENTAGE_DISCOUNT.value,
                "discount_rate": 0.25,
                "special_price": None,
                "threshold_amount": None,
                "save_amount": None,
                "gift_sku": None,
                "gift_qty": None,
                "source": PromoSource.MERCHANT.value,
                "is_confirmed": True,
            },
            # Unconfirmed inferred 50% promo (must be ignored by default!)
            {
                "promo_id": "P_UNCONF",
                "name": "Unconfirmed 50%",
                "start_date": pd.Timestamp("2025-01-12"),
                "end_date": pd.Timestamp("2025-01-14"),
                "promo_type": PromoType.PERCENTAGE_DISCOUNT.value,
                "discount_rate": 0.50,
                "special_price": None,
                "threshold_amount": None,
                "save_amount": None,
                "gift_sku": None,
                "gift_qty": None,
                "source": PromoSource.INFERRED.value,
                "is_confirmed": False,
            },
        ]
    )
    scopes = pd.DataFrame(
        [
            # P_WHOLE has no rows -> all stores & whole store
            {"promo_id": "P_CAT_BIG", "scope_type": PromoScopeType.STORE.value, "scope_value": "S1"},
            {"promo_id": "P_CAT_BIG", "scope_type": PromoScopeType.CATEGORY.value, "scope_value": "Bottles"},
            {"promo_id": "P_UNCONF", "scope_type": PromoScopeType.STORE.value, "scope_value": "ALL"},
            {"promo_id": "P_UNCONF", "scope_type": PromoScopeType.SKU.value, "scope_value": "SKU_BOTTLE"},
        ]
    )

    expanded = expand_promotion_scopes(
        promos, scopes, sample_real_dataset.products, store_ids=["S1", "S2"]
    )
    # P_UNCONF excluded
    assert "P_UNCONF" not in set(expanded["promo_id"])
    # P_CAT_BIG applies to S1/SKU_BOTTLE, NOT S2/SKU_BOTTLE and NOT S1/SKU_SET_A
    cat_pairs = set(
        zip(
            expanded.loc[expanded["promo_id"] == "P_CAT_BIG", "store_id"],
            expanded.loc[expanded["promo_id"] == "P_CAT_BIG", "sku"],
            strict=True,
        )
    )
    assert ("S1", "SKU_BOTTLE") in cat_pairs
    assert ("S2", "SKU_BOTTLE") not in cat_pairs
    assert ("S1", "SKU_SET_A") not in cat_pairs

    feats = build_daily_promo_features(
        store_skus=pd.DataFrame([{"store_id": "S1", "sku": "SKU_BOTTLE"}]),
        dates=pd.date_range("2025-01-08", "2025-01-17", freq="D"),
        products=sample_real_dataset.products,
        promotions=promos,
        promotion_scopes=scopes,
    ).set_index("date")

    # Pre-promo Jan 8: 2 days until Jan 10 start
    assert feats.loc[pd.Timestamp("2025-01-08"), "promo_flag"] == False  # noqa: E712
    assert feats.loc[pd.Timestamp("2025-01-08"), "days_until_promo_start"] == 2
    assert feats.loc[pd.Timestamp("2025-01-08"), "days_since_promo_end"] == -1
    # Jan 10: P_WHOLE (10%) day 1
    assert feats.loc[pd.Timestamp("2025-01-10"), "promo_id"] == "P_WHOLE"
    assert feats.loc[pd.Timestamp("2025-01-10"), "effective_discount_rate"] == pytest.approx(0.10)
    assert feats.loc[pd.Timestamp("2025-01-10"), "day_of_promo"] == 1
    # Jan 13: overlap -> P_CAT_BIG (25%) wins over P_WHOLE (10%), day 2 of P_CAT_BIG
    assert feats.loc[pd.Timestamp("2025-01-13"), "promo_id"] == "P_CAT_BIG"
    assert feats.loc[pd.Timestamp("2025-01-13"), "effective_discount_rate"] == pytest.approx(0.25)
    assert feats.loc[pd.Timestamp("2025-01-13"), "day_of_promo"] == 2
    # Post-promo Jan 17: 2 days since Jan 15 end
    assert feats.loc[pd.Timestamp("2025-01-17"), "days_since_promo_end"] == 2


def test_buy_with_gift_demand_uses_gift_qty_per_unit(sample_real_dataset: UnifiedDataset) -> None:
    """buy_with_gift consumes gift_qty per 1 promoted unit sold (threshold_amount not used)."""
    fc = pd.DataFrame(
        [
            {"store_id": "S1", "sku": "SKU_BOTTLE", "date": pd.Timestamp("2025-01-19"), "quantity": 10.0},
            {"store_id": "S1", "sku": "SKU_BOTTLE", "date": pd.Timestamp("2025-01-20"), "quantity": 7.0},
            {"store_id": "S1", "sku": "SKU_BOTTLE", "date": pd.Timestamp("2025-01-21"), "quantity": 5.0},
        ]
    )
    gift_demand = compute_buy_with_gift_demand(
        forecast_df=fc,
        products=sample_real_dataset.products,
        promotions=sample_real_dataset.promotions,
        promotion_scopes=sample_real_dataset.promotion_scopes,
    )
    assert len(gift_demand) == 2
    assert set(gift_demand["sku"]) == {"SKU_GIFT"}
    assert gift_demand["quantity"].sum() == pytest.approx(12.0)


def test_infer_promotions_from_price_drops_threshold() -> None:
    """Weekly price drops >=5% below 8-week trailing max create inferred promos; <5% do not."""
    weeks = pd.date_range("2025-01-05", periods=12, freq="7D")
    prices = [100.0] * 6 + [97.0] + [100.0] + [85.0, 85.0] + [100.0, 100.0]
    df = pd.DataFrame(
        {
            "store_id": "S1",
            "sku": "SKU_X",
            "date": weeks,
            "period_end_date": weeks + pd.Timedelta(days=6),
            "price": prices,
        }
    )
    promos, scopes = infer_promotions_from_price_series(
        df, drop_threshold=0.05, rolling_weeks=8, source=PromoSource.INFERRED, is_confirmed=False
    )
    # 97.0 is 3% drop -> ignored; two weeks of 85.0 (15% drop) -> merged into 1 promo window
    assert len(promos) == 1
    assert promos.iloc[0]["discount_rate"] == pytest.approx(0.15, abs=1e-4)
    assert promos.iloc[0]["source"] == PromoSource.INFERRED.value
    assert bool(promos.iloc[0]["is_confirmed"]) is False
    assert set(scopes["scope_type"]) == {"store", "sku"}
