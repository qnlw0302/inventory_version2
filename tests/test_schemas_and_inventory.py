"""Tests for all 10 Pandera schemas, synthetic-leakage guard, and inventory domain logic."""

from __future__ import annotations

import pandas as pd
import pandera.errors
import pytest

from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType, MovementReason, POStatus, PromoSource
from replenish.domain.inventory import (
    build_assembly_events,
    build_disassembly_events,
    build_sale_ledger_events,
    compute_on_hand_stock,
    derive_effective_lead_times,
    reconstruct_daily_stock,
)
from replenish.domain.schemas import (
    BUNDLE_COMPONENTS_SCHEMA,
    CALENDAR_SCHEMA,
    TABLE_SCHEMAS,
    SyntheticDataLeakageError,
    assert_no_synthetic_data,
    empty_table,
)


def test_all_ten_empty_tables_validate() -> None:
    """Every unified table schema builds and validates a clean empty DataFrame."""
    assert len(TABLE_SCHEMAS) == 10
    for table_name in TABLE_SCHEMAS:
        df = empty_table(table_name)
        assert df.empty


def test_calendar_schema_rejects_m5_snap_columns() -> None:
    """Unified calendar schema is strict and rejects M5-specific snap_* columns."""
    bad_cal = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2025-01-01"),
                "holiday_name": "New Year's Day",
                "is_holiday": True,
                "is_makeup_workday": False,
                "event_name": None,
                "snap_ca": 1,
            }
        ]
    )
    with pytest.raises((pandera.errors.SchemaError, pandera.errors.SchemaErrors)):
        CALENDAR_SCHEMA.validate(bad_cal)


def test_bundle_components_rejects_self_reference() -> None:
    """A bundle cannot list itself as a component."""
    bad = pd.DataFrame(
        [{"bundle_sku": "A", "component_sku": "A", "quantity": 1, "is_primary_source": True}]
    )
    with pytest.raises(pandera.errors.SchemaError):
        BUNDLE_COMPONENTS_SCHEMA.validate(bad)


def test_assert_no_synthetic_data_blocks_leakage(sample_real_dataset: UnifiedDataset) -> None:
    """Synthetic flag on dataset, table rows, or promotions.source must raise."""
    assert_no_synthetic_data(sample_real_dataset)

    syn_flag_ds = UnifiedDataset(
        **sample_real_dataset.tables(),
        source_name="leaked",
        is_synthetic=True,
    )
    with pytest.raises(SyntheticDataLeakageError):
        assert_no_synthetic_data(syn_flag_ds)

    bad_prod = sample_real_dataset.products.copy()
    bad_prod.loc[0, "is_synthetic"] = True
    tables = sample_real_dataset.tables()
    tables["products"] = bad_prod
    with pytest.raises(SyntheticDataLeakageError):
        assert_no_synthetic_data(UnifiedDataset(**tables, source_name="row_leak", is_synthetic=False))

    bad_promos = sample_real_dataset.promotions.copy()
    bad_promos.loc[0, "source"] = PromoSource.SYNTHETIC.value
    tables2 = sample_real_dataset.tables()
    tables2["promotions"] = bad_promos
    with pytest.raises(SyntheticDataLeakageError):
        assert_no_synthetic_data(
            UnifiedDataset(**tables2, source_name="promo_leak", is_synthetic=False)
        )


def test_opening_balance_disassembly_assembly_and_daily_stock(
    sample_real_dataset: UnifiedDataset,
) -> None:
    """Ledger derives stock across opening_balance, disassembly, assembly, and daily grid."""
    open_ev = pd.DataFrame(
        [
            {
                "event_id": "EV-1",
                "timestamp": pd.Timestamp("2025-01-01 08:00:00"),
                "sku": "SKU_SET_A",
                "store_id": "S1",
                "quantity_change": 10.0,
                "reason": MovementReason.OPENING_BALANCE.value,
                "operator": "mgr",
                "ref_id": "OPEN",
                "is_synthetic": False,
            },
            {
                "event_id": "EV-2",
                "timestamp": pd.Timestamp("2025-01-01 08:00:00"),
                "sku": "SKU_COMP_NP",
                "store_id": "S1",
                "quantity_change": 0.0,
                "reason": MovementReason.OPENING_BALANCE.value,
                "operator": "mgr",
                "ref_id": "OPEN",
                "is_synthetic": False,
            },
        ]
    )
    disasm = build_disassembly_events(
        store_id="S1",
        bundle_sku="SKU_SET_A",
        quantity=2,
        bundle_components=sample_real_dataset.bundle_components,
        timestamp="2025-01-02 10:00:00",
        operator="clerk",
        ref_id="DIS-1",
    )
    asm = build_assembly_events(
        store_id="S1",
        bundle_sku="SKU_SET_A",
        quantity=1,
        bundle_components=sample_real_dataset.bundle_components,
        timestamp="2025-01-03 14:00:00",
        operator="clerk",
        ref_id="ASM-1",
    )
    ledger = pd.concat([open_ev, disasm, asm], ignore_index=True)

    # Day 1: SET=10, COMP=0
    # Day 2 (disassembly 2 sets of 3): SET=8, COMP=6
    # Day 3 (assembly 1 set of 3): SET=9, COMP=3
    stock_d2 = compute_on_hand_stock(ledger, as_of="2025-01-02").set_index("sku")["on_hand"]
    assert stock_d2["SKU_SET_A"] == pytest.approx(8.0)
    assert stock_d2["SKU_COMP_NP"] == pytest.approx(6.0)

    stock_d3 = compute_on_hand_stock(ledger, as_of="2025-01-03").set_index("sku")["on_hand"]
    assert stock_d3["SKU_SET_A"] == pytest.approx(9.0)
    assert stock_d3["SKU_COMP_NP"] == pytest.approx(3.0)

    daily = reconstruct_daily_stock(
        ledger,
        dates=["2024-12-31", "2025-01-01", "2025-01-02", "2025-01-03"],
    )
    comp_daily = daily.loc[daily["sku"] == "SKU_COMP_NP"].set_index("date")["stock_on_hand"]
    assert pd.isna(comp_daily.loc[pd.Timestamp("2024-12-31")])  # Before opening_balance
    assert comp_daily.loc[pd.Timestamp("2025-01-01")] == pytest.approx(0.0)
    assert comp_daily.loc[pd.Timestamp("2025-01-02")] == pytest.approx(6.0)
    assert comp_daily.loc[pd.Timestamp("2025-01-03")] == pytest.approx(3.0)


def test_sale_ledger_events_for_gifts_bulk_returns_and_virtual_bundles(
    sample_real_dataset: UnifiedDataset,
) -> None:
    """Gifts & bulk decrement stock; only resalable returns add back; virtual bundles decrement components."""
    sales = pd.DataFrame(
        [
            # Regular sale
            {
                "date": pd.Timestamp("2025-01-05"),
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 3.0,
                "price": 60.0,
                "is_return": False,
                "is_resalable": False,
                "is_gift": False,
                "is_bulk_order": False,
                "promo_id": None,
            },
            # Gift still decrements stock
            {
                "date": pd.Timestamp("2025-01-05"),
                "sku": "SKU_GIFT",
                "store_id": "S1",
                "quantity": 2.0,
                "price": 0.0,
                "is_return": False,
                "is_resalable": False,
                "is_gift": True,
                "is_bulk_order": False,
                "promo_id": None,
            },
            # Bulk order still decrements stock
            {
                "date": pd.Timestamp("2025-01-05"),
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 20.0,
                "price": 50.0,
                "is_return": False,
                "is_resalable": False,
                "is_gift": False,
                "is_bulk_order": True,
                "promo_id": None,
            },
            # Resalable return adds back to stock
            {
                "date": pd.Timestamp("2025-01-06"),
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 1.0,
                "price": 60.0,
                "is_return": True,
                "is_resalable": True,
                "is_gift": False,
                "is_bulk_order": False,
                "promo_id": None,
            },
            # Non-resalable return does NOT add back to sellable stock
            {
                "date": pd.Timestamp("2025-01-06"),
                "sku": "SKU_BOTTLE",
                "store_id": "S1",
                "quantity": 5.0,
                "price": 60.0,
                "is_return": True,
                "is_resalable": False,
                "is_gift": False,
                "is_bulk_order": False,
                "promo_id": None,
            },
            # Virtual bundle sale (2 bundles -> -2 SKU_BOTTLE, -4 SKU_COMP_NP)
            {
                "date": pd.Timestamp("2025-01-06"),
                "sku": "SKU_VBUNDLE",
                "store_id": "S1",
                "quantity": 2.0,
                "price": 95.0,
                "is_return": False,
                "is_resalable": False,
                "is_gift": False,
                "is_bulk_order": False,
                "promo_id": None,
            },
        ]
    )

    events = build_sale_ledger_events(
        sales=sales,
        products=sample_real_dataset.products,
        bundle_components=sample_real_dataset.bundle_components,
    )
    net = compute_on_hand_stock(events).set_index("sku")["on_hand"]
    # SKU_BOTTLE: -3 (sale) -20 (bulk) +1 (resalable return) -2 (virtual bundle) = -24
    assert net["SKU_BOTTLE"] == pytest.approx(-24.0)
    # SKU_GIFT: -2 (gift)
    assert net["SKU_GIFT"] == pytest.approx(-2.0)
    # SKU_COMP_NP: -4 (2 virtual bundles * 2 comps)
    assert net["SKU_COMP_NP"] == pytest.approx(-4.0)
    # SKU_VBUNDLE itself should have no ledger movement
    assert "SKU_VBUNDLE" not in net.index


def test_derive_effective_lead_times_median_last_10_min_3() -> None:
    """PO history requires >=3 received POs (median of last 10); else product master -> default 7."""
    products = pd.DataFrame(
        [
            {
                "sku": "SKU_12PO",
                "name": "Many POs",
                "category": "C",
                "cost": 10.0,
                "price": 20.0,
                "lead_time_days": 15.0,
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
                "sku": "SKU_2PO",
                "name": "Only 2 POs",
                "category": "C",
                "cost": 10.0,
                "price": 20.0,
                "lead_time_days": 12.0,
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
                "sku": "SKU_DEFAULT",
                "name": "No LT or PO",
                "category": "C",
                "cost": 10.0,
                "price": 20.0,
                "lead_time_days": None,
                "pack_size": 1,
                "moq": 1,
                "successor_of": None,
                "is_active": True,
                "is_purchasable": True,
                "is_sellable": True,
                "bundle_type": BundleType.NONE.value,
                "is_synthetic": False,
            },
        ]
    )

    po_rows = []
    # 12 completed POs for SKU_12PO: oldest 2 are huge outliers (50d), last 10 have median 6d
    lead_times = [50, 50, 5, 5, 6, 6, 6, 6, 7, 7, 8, 9]
    base_date = pd.Timestamp("2024-01-01")
    for idx, lt in enumerate(lead_times):
        od = base_date + pd.Timedelta(days=idx * 20)
        po_rows.append(
            {
                "po_id": f"PO-12-{idx}",
                "sku": "SKU_12PO",
                "store_id": "S1",
                "quantity": 10.0,
                "order_date": od,
                "expected_arrival_date": od + pd.Timedelta(days=7),
                "actual_arrival_date": od + pd.Timedelta(days=lt),
                "status": POStatus.RECEIVED.value,
                "is_synthetic": False,
            }
        )
    # Only 2 completed POs (+ 1 open PO that must be ignored) for SKU_2PO
    for idx, lt in enumerate([4, 5]):
        od = base_date + pd.Timedelta(days=idx * 10)
        po_rows.append(
            {
                "po_id": f"PO-2-{idx}",
                "sku": "SKU_2PO",
                "store_id": "S1",
                "quantity": 10.0,
                "order_date": od,
                "expected_arrival_date": od + pd.Timedelta(days=7),
                "actual_arrival_date": od + pd.Timedelta(days=lt),
                "status": POStatus.RECEIVED.value,
                "is_synthetic": False,
            }
        )
    po_rows.append(
        {
            "po_id": "PO-2-OPEN",
            "sku": "SKU_2PO",
            "store_id": "S1",
            "quantity": 10.0,
            "order_date": pd.Timestamp("2024-06-01"),
            "expected_arrival_date": pd.Timestamp("2024-06-08"),
            "actual_arrival_date": None,
            "status": POStatus.IN_TRANSIT.value,
            "is_synthetic": False,
        }
    )

    lt_df = derive_effective_lead_times(
        products,
        pd.DataFrame(po_rows),
        default_lead_time_days=7,
        min_completed_pos=3,
        window=10,
    ).set_index("sku")

    assert lt_df.loc["SKU_12PO", "effective_lead_time_days"] == 6
    assert lt_df.loc["SKU_12PO", "lead_time_source"] == "po_history"
    assert lt_df.loc["SKU_12PO", "completed_po_count"] == 10

    assert lt_df.loc["SKU_2PO", "effective_lead_time_days"] == 12
    assert lt_df.loc["SKU_2PO", "lead_time_source"] == "product_master"

    assert lt_df.loc["SKU_DEFAULT", "effective_lead_time_days"] == 7
    assert lt_df.loc["SKU_DEFAULT", "lead_time_source"] == "default"
