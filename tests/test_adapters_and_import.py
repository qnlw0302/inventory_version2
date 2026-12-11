"""Tests for M5 adapter, FileDataSource (YAML/JSON mappings & errors), Quality Report, and ImportService."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from replenish.config import AppConfig
from replenish.data.file_adapter import FileDataSource, FileImportError
from replenish.data.m5_adapter import M5DataSource
from replenish.data.quality import generate_data_quality_report
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType, IssueSeverity, MovementReason, PromoSource
from replenish.domain.schemas import (
    SyntheticDataLeakageError,
    empty_table,
    validate_unified_dataset,
)
from replenish.domain.transformations import build_chinese_calendar
from replenish.services.import_service import (
    import_m5,
    import_real_files,
    load_prepared_dataset,
)


def test_m5_adapter_on_built_in_sample(m5_sample_dir: Path, app_config: AppConfig) -> None:
    """M5DataSource loads sample, separates snap_*, infers promos from prices only, and isolates synthetic ops."""
    src = M5DataSource(
        m5_dir=m5_sample_dir,
        config=app_config,
        category="HOUSEHOLD",
        stores=["CA_1", "TX_1"],
        sample_size=12,
        include_synthetic_ops=True,
    )
    ds = src.load()

    assert ds.is_synthetic is True
    assert len(ds.sales[["store_id", "sku"]].drop_duplicates()) == 12
    # Unified calendar must have generic fields only — NO snap_*
    assert set(ds.calendar.columns) == {
        "date",
        "holiday_name",
        "is_holiday",
        "is_makeup_workday",
        "event_name",
    }
    assert "m5_snap" in ds.extra_features
    assert {"date", "snap_ca", "snap_tx", "snap_wi"}.issubset(set(ds.extra_features["m5_snap"].columns))

    # Synthetic ops tables all flagged is_synthetic=True and lead_time_days in [5, 14]
    assert bool(ds.products["is_synthetic"].all()) is True
    assert bool(ds.product_barcodes["is_synthetic"].all()) is True
    assert bool(ds.inventory_ledger["is_synthetic"].all()) is True
    assert bool(ds.purchase_orders["is_synthetic"].all()) is True
    assert ds.products["lead_time_days"].min() >= 5.0
    assert ds.products["lead_time_days"].max() <= 14.0

    # M5 promos inferred strictly from >=5% price drops (source='inferred'), NOT calendar events
    assert not ds.promotions.empty
    assert set(ds.promotions["source"]) == {PromoSource.INFERRED.value}
    assert not ds.promotions["name"].str.contains("SuperBowl|NewYear|Easter", case=False).any()


def test_file_adapter_loads_store_owner_excel_templates(
    templates_dir: Path, app_config: AppConfig, tmp_path: Path
) -> None:
    """All 10 committed store-owner Excel templates import cleanly with zero errors."""
    result = import_real_files(
        data_dir=templates_dir,
        config=app_config,
        save_dir=tmp_path / "prepared_tpl",
    )
    assert result.dataset.is_synthetic is False
    assert not result.quality_report.has_errors
    assert len(result.dataset.products) == 4

    # Verify save/load round-trip
    loaded_ds, loaded_panel, loaded_qr = load_prepared_dataset(tmp_path / "prepared_tpl")
    assert len(loaded_ds.products) == len(result.dataset.products)
    assert len(loaded_panel) == len(result.demand_panel)
    assert loaded_qr.source_name == result.quality_report.source_name


def test_file_adapter_chinese_yaml_and_json_column_mapping(
    repo_root: Path, tmp_path: Path
) -> None:
    """FileDataSource maps Chinese column names via YAML and JSON configs and auto-builds Chinese calendar."""
    # Write Chinese-header CSVs
    pd.DataFrame(
        [
            {
                "货号": "TW-001",
                "品名": "保温杯",
                "品类": "水杯",
                "进货价": 30.0,
                "零售价": 89.0,
                "箱规": 6,
                "起订量": 6,
                "是否在售": "是",
                "可采购": "是",
                "可单独销售": "是",
                "套装类型": "none",
            }
        ]
    ).to_csv(tmp_path / "products.csv", index=False)

    pd.DataFrame(
        [
            {
                "销售日期": "2025-01-26",
                "货号": "TW-001",
                "门店编码": "SH_01",
                "销售数量": 3,
                "成交单价": 89.0,
                "是否退货": "否",
                "是否赠品": "否",
                "是否团购大单": "否",
            },
            {
                "销售日期": "2025-01-29",
                "货号": "TW-001",
                "门店编码": "SH_01",
                "销售数量": 5,
                "成交单价": 89.0,
                "是否退货": "否",
                "是否赠品": "否",
                "是否团购大单": "否",
            },
        ]
    ).to_csv(tmp_path / "sales.csv", index=False)

    # 1. YAML mapping
    zh_yaml = repo_root / "configs" / "column_mappings" / "example_zh.yaml"
    ds_yaml = FileDataSource(data_dir=tmp_path, column_mapping_path=zh_yaml).load()
    assert ds_yaml.products.iloc[0]["sku"] == "TW-001"
    assert len(ds_yaml.sales) == 2
    # Auto-generated Chinese calendar covers Jan 26 (makeup workday) through Jan 29 (Spring Festival)
    cal = ds_yaml.calendar.set_index("date")
    assert bool(cal.loc[pd.Timestamp("2025-01-26"), "is_makeup_workday"]) is True
    assert bool(cal.loc[pd.Timestamp("2025-01-29"), "is_holiday"]) is True

    # 2. JSON mapping
    json_map_path = tmp_path / "mapping.json"
    json_map_path.write_text(
        json.dumps(
            {
                "products": {"货号": "sku", "品名": "name", "品类": "category", "零售价": "price", "是否在售": "is_active"},
                "sales": {"销售日期": "date", "货号": "sku", "门店编码": "store_id", "销售数量": "quantity", "成交单价": "price"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ds_json = FileDataSource(data_dir=tmp_path, column_mapping_path=json_map_path).load()
    assert ds_json.products.iloc[0]["sku"] == "TW-001"


def test_file_adapter_rejects_synthetic_data_and_malformed_inputs(tmp_path: Path) -> None:
    """Real-data import rejects is_synthetic=True and raises clear FileImportError on bad files."""
    # 1. Synthetic data leakage must raise SyntheticDataLeakageError
    syn_dir = tmp_path / "syn"
    syn_dir.mkdir()
    pd.DataFrame(
        [{"sku": "S1", "name": "Fake", "category": "C", "price": 10.0, "is_synthetic": True}]
    ).to_csv(syn_dir / "products.csv", index=False)
    pd.DataFrame(
        [{"date": "2025-01-01", "sku": "S1", "store_id": "ST1", "quantity": 1, "price": 10.0}]
    ).to_csv(syn_dir / "sales.csv", index=False)
    with pytest.raises(SyntheticDataLeakageError):
        import_real_files(data_dir=syn_dir)

    # 2. Missing required table ('sales')
    miss_tbl = tmp_path / "miss_tbl"
    miss_tbl.mkdir()
    pd.DataFrame([{"sku": "S1", "name": "A", "category": "C", "price": 10.0}]).to_csv(
        miss_tbl / "products.csv", index=False
    )
    with pytest.raises(FileImportError, match="Required table 'sales'"):
        FileDataSource(data_dir=miss_tbl).load()

    # 3. Missing required column ('price')
    miss_col = tmp_path / "miss_col"
    miss_col.mkdir()
    pd.DataFrame([{"sku": "S1", "name": "A", "category": "C"}]).to_csv(
        miss_col / "products.csv", index=False
    )
    pd.DataFrame(
        [{"date": "2025-01-01", "sku": "S1", "store_id": "ST1", "quantity": 1, "price": 10.0}]
    ).to_csv(miss_col / "sales.csv", index=False)
    with pytest.raises(FileImportError, match="missing required column"):
        FileDataSource(data_dir=miss_col).load()

    # 4. Unparseable date in sales
    bad_date = tmp_path / "bad_date"
    bad_date.mkdir()
    pd.DataFrame([{"sku": "S1", "name": "A", "category": "C", "price": 10.0}]).to_csv(
        bad_date / "products.csv", index=False
    )
    pd.DataFrame(
        [{"date": "not-a-date", "sku": "S1", "store_id": "ST1", "quantity": 1, "price": 10.0}]
    ).to_csv(bad_date / "sales.csv", index=False)
    with pytest.raises(FileImportError, match="unparseable date"):
        FileDataSource(data_dir=bad_date).load()

    # 5. Malformed JSON mapping
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken json", encoding="utf-8")
    with pytest.raises(FileImportError, match="Failed to parse column mapping"):
        FileDataSource(data_dir=bad_date, column_mapping_path=bad_json)


def test_quality_report_flags_bulk_promos_disassembly_primary_source_and_discontinued(
    app_config: AppConfig,
) -> None:
    """Suspected bulk orders, suspected promos, unrecorded disassembly, primary-source, and discontinued warning are flagged only."""
    products = pd.DataFrame(
        [
            {"sku": "SET_1", "name": "Set 1", "category": "C", "cost": 50.0, "price": 100.0, "lead_time_days": 7.0, "pack_size": 1, "moq": 1, "successor_of": None, "is_active": True, "is_purchasable": True, "is_sellable": True, "bundle_type": BundleType.FACTORY_SET.value, "is_synthetic": False},
            {"sku": "SET_2", "name": "Set 2", "category": "C", "cost": 70.0, "price": 150.0, "lead_time_days": 7.0, "pack_size": 1, "moq": 1, "successor_of": None, "is_active": True, "is_purchasable": True, "is_sellable": True, "bundle_type": BundleType.FACTORY_SET.value, "is_synthetic": False},
            {"sku": "COMP_1", "name": "Comp 1", "category": "C", "cost": 20.0, "price": 40.0, "lead_time_days": None, "pack_size": 1, "moq": 1, "successor_of": None, "is_active": True, "is_purchasable": False, "is_sellable": True, "bundle_type": BundleType.NONE.value, "is_synthetic": False},
            {"sku": "SKU_ZOMBIE", "name": "Zombie SKU", "category": "C", "cost": 10.0, "price": 20.0, "lead_time_days": 7.0, "pack_size": 1, "moq": 1, "successor_of": None, "is_active": True, "is_purchasable": True, "is_sellable": True, "bundle_type": BundleType.NONE.value, "is_synthetic": False},
        ]
    )
    # COMP_1 in 2 factory sets with NO is_primary_source=True -> primary_source_issues
    bc = pd.DataFrame(
        [
            {"bundle_sku": "SET_1", "component_sku": "COMP_1", "quantity": 2, "is_primary_source": False},
            {"bundle_sku": "SET_2", "component_sku": "COMP_1", "quantity": 3, "is_primary_source": False},
        ]
    )

    # 40 days of SET_1 sales (normal qty=2, price=100), with:
    # - Day 30: suspected bulk order qty=50 (is_bulk_order=False)
    # - Days 20..22: price drop to 80 (20% off, no merchant promo -> suspected promotion)
    # Plus 1 old sale of SKU_ZOMBIE 120 days ago -> discontinued WARNING!
    base_days = pd.date_range("2025-04-01", periods=40, freq="D")
    sales_rows = [
        {
            "date": pd.Timestamp("2025-01-01"),
            "sku": "SKU_ZOMBIE",
            "store_id": "S1",
            "quantity": 1.0,
            "price": 20.0,
            "discount_rate": None,
            "is_return": False,
            "is_resalable": False,
            "is_gift": False,
            "is_unpriced": False,
            "is_bulk_order": False,
            "promo_id": None,
        }
    ]
    for i, d in enumerate(base_days):
        qty = 50.0 if i == 30 else 2.0
        price = 80.0 if 20 <= i <= 22 else 100.0
        sales_rows.append(
            {
                "date": d,
                "sku": "SET_1",
                "store_id": "S1",
                "quantity": qty,
                "price": price,
                "discount_rate": None,
                "is_return": False,
                "is_resalable": False,
                "is_gift": False,
                "is_unpriced": False,
                "is_bulk_order": False,
                "promo_id": None,
            }
        )

    # Stocktake adjustment on same day: SET_1 -2 and COMP_1 +4 (suspected unrecorded disassembly)
    # Plus SKU_ZOMBIE has 0 stock and 0 open POs
    ledger = pd.DataFrame(
        [
            {"event_id": "E1", "timestamp": pd.Timestamp("2025-01-01"), "sku": "SKU_ZOMBIE", "store_id": "S1", "quantity_change": 0.0, "reason": MovementReason.OPENING_BALANCE.value, "operator": "m", "ref_id": None, "is_synthetic": False},
            {"event_id": "E2", "timestamp": pd.Timestamp("2025-04-15"), "sku": "SET_1", "store_id": "S1", "quantity_change": -2.0, "reason": MovementReason.STOCKTAKE_ADJUSTMENT.value, "operator": "m", "ref_id": None, "is_synthetic": False},
            {"event_id": "E3", "timestamp": pd.Timestamp("2025-04-15"), "sku": "COMP_1", "store_id": "S1", "quantity_change": 4.0, "reason": MovementReason.STOCKTAKE_ADJUSTMENT.value, "operator": "m", "ref_id": None, "is_synthetic": False},
        ]
    )

    ds = validate_unified_dataset(
        UnifiedDataset(
            products=products,
            product_barcodes=empty_table("product_barcodes"),
            sku_mapping=empty_table("sku_mapping"),
            bundle_components=bc,
            sales=pd.DataFrame(sales_rows),
            inventory_ledger=ledger,
            purchase_orders=empty_table("purchase_orders"),
            calendar=build_chinese_calendar("2025-01-01", "2025-05-15"),
            promotions=empty_table("promotions"),
            promotion_scopes=empty_table("promotion_scopes"),
            source_name="qr_test",
            is_synthetic=False,
        )
    )

    report = generate_data_quality_report(ds, config=app_config)

    # 1. Suspected bulk order flagged (and NOT mutated on ds.sales!)
    assert len(report.suspected_bulk_orders) == 1
    assert report.suspected_bulk_orders[0]["quantity"] == pytest.approx(50.0)
    assert bool(ds.sales["is_bulk_order"].any()) is False

    # 2. Suspected promo flagged (and NOT added to ds.promotions!)
    assert len(report.suspected_promotions) == 1
    assert ds.promotions.empty

    # 3. Suspected unrecorded disassembly flagged
    assert len(report.suspected_unrecorded_bundle_events) == 1
    assert report.suspected_unrecorded_bundle_events[0]["suspected_event"] == "unrecorded_disassembly"

    # 4. Missing primary source flagged
    assert len(report.primary_source_issues) == 1

    # 5. Discontinued WARNING for SKU_ZOMBIE (stock 0 + no open POs + no sales in 90d)
    assert len(report.discontinued_warnings) == 1
    assert report.discontinued_warnings[0]["sku"] == "SKU_ZOMBIE"
    disc_issues = report.issues_by_code("suspected_discontinued_skus")
    assert len(disc_issues) == 1
    assert disc_issues[0].severity == IssueSeverity.WARNING


def test_import_m5_service_end_to_end_step2(
    m5_sample_dir: Path, app_config: AppConfig, tmp_path: Path
) -> None:
    """import_m5 prepares validated dataset, demand panel with stockout imputation, and persists Parquet."""
    res = import_m5(
        m5_dir=m5_sample_dir,
        config=app_config,
        stores=["CA_1", "TX_1"],
        sample_size=12,
        save_dir=tmp_path / "m5_prepared",
    )
    assert res.dataset.is_synthetic is True
    assert "quantity_imputed" in res.demand_panel.columns
    assert "lightgbm_train_mask" in res.demand_panel.columns
    assert (tmp_path / "m5_prepared" / "extra_features" / "m5_snap.parquet").exists()

    # Round-trip reload works
    ds2, panel2, qr2 = load_prepared_dataset(tmp_path / "m5_prepared")
    assert "m5_snap" in ds2.extra_features
    assert len(panel2) == len(res.demand_panel)
    assert qr2.is_synthetic is True
