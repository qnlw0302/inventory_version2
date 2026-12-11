"""Shared pytest fixtures for Step 2+ tests."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from replenish.config import AppConfig, load_config
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import (
    BundleType,
    MovementReason,
    POStatus,
    PromoScopeType,
    PromoSource,
    PromoType,
)
from replenish.domain.schemas import empty_table, validate_unified_dataset
from replenish.domain.transformations import build_chinese_calendar


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def app_config() -> AppConfig:
    return load_config()


@pytest.fixture
def m5_sample_dir(repo_root: Path) -> Path:
    return repo_root / "data" / "samples" / "m5_sample"


@pytest.fixture
def templates_dir(repo_root: Path) -> Path:
    return repo_root / "data" / "samples" / "templates"


@pytest.fixture
def sample_real_dataset() -> UnifiedDataset:
    """Compact schema-valid real-data Tupperware dataset covering bundles, promos, and ledger."""
    products = pd.DataFrame(
        [
            {
                "sku": "SKU_BOTTLE",
                "name": "Eco Bottle 500ml",
                "category": "Bottles",
                "cost": 25.0,
                "price": 60.0,
                "lead_time_days": 8.0,
                "pack_size": 12,
                "moq": 12,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
            {
                "sku": "SKU_SET_A",
                "name": "Container Factory Set A",
                "category": "Containers",
                "cost": 80.0,
                "price": 180.0,
                "lead_time_days": 10.0,
                "pack_size": 4,
                "moq": 4,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.FACTORY_SET.value,
                "is_synthetic": False,
            },
            {
                "sku": "SKU_COMP_NP",
                "name": "Non-Purchasable Lid Component",
                "category": "Containers",
                "cost": 15.0,
                "price": 40.0,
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
            {
                "sku": "SKU_VBUNDLE",
                "name": "Bottle + Lid Virtual Bundle",
                "category": "Bundles",
                "cost": None,
                "price": 95.0,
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
            {
                "sku": "SKU_GIFT",
                "name": "Free Cleaning Brush",
                "category": "Accessories",
                "cost": 5.0,
                "price": 20.0,
                "lead_time_days": 7.0,
                "pack_size": 20,
                "moq": 20,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
        ]
    )

    bundle_components = pd.DataFrame(
        [
            {
                "bundle_sku": "SKU_SET_A",
                "component_sku": "SKU_COMP_NP",
                "quantity": 3,
                "is_primary_source": True,
            },
            {
                "bundle_sku": "SKU_VBUNDLE",
                "component_sku": "SKU_BOTTLE",
                "quantity": 1,
                "is_primary_source": False,
            },
            {
                "bundle_sku": "SKU_VBUNDLE",
                "component_sku": "SKU_COMP_NP",
                "quantity": 2,
                "is_primary_source": False,
            },
        ]
    )

    dates = pd.date_range("2025-01-01", "2025-01-31", freq="D")
    sales_rows = []
    for d in dates:
        sales_rows.append(
            {
                "date": d,
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 4.0,
                "price": 60.0,
                "discount_rate": None,
                "is_return": False,
                "is_resalable": False,
                "is_gift": False,
                "is_unpriced": False,
                "is_bulk_order": False,
                "promo_id": None,
            }
        )
    sales = pd.DataFrame(sales_rows)

    ledger = pd.DataFrame(
        [
            {
                "event_id": "EV-OPEN-1",
                "timestamp": pd.Timestamp("2025-01-01 08:00:00"),
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity_change": 200.0,
                "reason": MovementReason.OPENING_BALANCE.value,
                "operator": "mgr",
                "ref_id": "OPEN",
                "is_synthetic": False,
            }
        ]
    )

    pos = pd.DataFrame(
        [
            {
                "po_id": "PO-1",
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 24.0,
                "order_date": pd.Timestamp("2025-01-02"),
                "expected_arrival_date": pd.Timestamp("2025-01-09"),
                "actual_arrival_date": pd.Timestamp("2025-01-10"),
                "status": POStatus.RECEIVED.value,
                "is_synthetic": False,
            }
        ]
    )

    promotions = pd.DataFrame(
        [
            {
                "promo_id": "P_GIFT_1",
                "name": "Bottle Gift Promo",
                "start_date": pd.Timestamp("2025-01-20"),
                "end_date": pd.Timestamp("2025-01-25"),
                "promo_type": PromoType.BUY_WITH_GIFT.value,
                "discount_rate": None,
                "special_price": None,
                "threshold_amount": 100.0,
                "save_amount": None,
                "gift_sku": "SKU_GIFT",
                "gift_qty": 1.0,
                "source": PromoSource.MERCHANT.value,
                "is_confirmed": True,
            }
        ]
    )
    promotion_scopes = pd.DataFrame(
        [
            {"promo_id": "P_GIFT_1", "scope_type": PromoScopeType.STORE.value, "scope_value": "ALL"},
            {"promo_id": "P_GIFT_1", "scope_type": PromoScopeType.SKU.value, "scope_value": "SKU_BOTTLE"},
        ]
    )

    ds = UnifiedDataset(
        products=products,
        product_barcodes=empty_table("product_barcodes"),
        sku_mapping=empty_table("sku_mapping"),
        bundle_components=bundle_components,
        sales=sales,
        inventory_ledger=ledger,
        purchase_orders=pos,
        calendar=build_chinese_calendar("2025-01-01", "2025-01-31"),
        promotions=promotions,
        promotion_scopes=promotion_scopes,
        source_name="fixture_real",
        is_synthetic=False,
    )
    return validate_unified_dataset(ds)
