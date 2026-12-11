"""High-level data import, preparation, quality reporting, and persistence service.

Shared entry point callable from CLI, Streamlit UI, and future FastAPI endpoints.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pandas as pd

from replenish.config import AppConfig
from replenish.data.base import DataSource
from replenish.data.cleaning import impute_stockout_days, prepare_daily_demand_panel
from replenish.data.file_adapter import FileDataSource
from replenish.data.m5_adapter import M5DataSource
from replenish.data.pos_sales_adapter import PosFoodRules, PosSalesDataSource
from replenish.data.quality import generate_data_quality_report
from replenish.domain.dto import DataQualityReport, UnifiedDataset
from replenish.domain.enums import PromoScopeType
from replenish.domain.schemas import (
    TABLE_SCHEMAS,
    assert_no_synthetic_data,
    validate_unified_dataset,
)
from replenish.domain.transformations import apply_sku_mapping


@dataclass
class PreparedDatasetResult:
    """Output of importing and preparing a dataset."""

    dataset: UnifiedDataset
    demand_panel: pd.DataFrame
    quality_report: DataQualityReport
    applied_sku_mappings: dict[str, dict[str, str]]


def _apply_dataset_sku_mapping(
    dataset: UnifiedDataset,
    source_system: str | None = None,
) -> tuple[UnifiedDataset, dict[str, dict[str, str]]]:
    """Apply ``dataset.sku_mapping`` across all SKU-bearing tables cleanly."""
    sku_map_df = dataset.sku_mapping
    applied: dict[str, dict[str, str]] = {}
    if sku_map_df.empty:
        return dataset, applied

    sales_mapped, applied["sales"] = apply_sku_mapping(
        dataset.sales, sku_map_df, sku_col="sku", source_system=source_system
    )
    ledger_mapped, applied["inventory_ledger"] = apply_sku_mapping(
        dataset.inventory_ledger, sku_map_df, sku_col="sku", source_system=source_system
    )
    po_mapped, applied["purchase_orders"] = apply_sku_mapping(
        dataset.purchase_orders, sku_map_df, sku_col="sku", source_system=source_system
    )
    barcodes_mapped, applied["product_barcodes"] = apply_sku_mapping(
        dataset.product_barcodes, sku_map_df, sku_col="sku", source_system=source_system
    )

    bc_mapped, bc_bundle_applied = apply_sku_mapping(
        dataset.bundle_components, sku_map_df, sku_col="bundle_sku", source_system=source_system
    )
    bc_mapped, bc_comp_applied = apply_sku_mapping(
        bc_mapped, sku_map_df, sku_col="component_sku", source_system=source_system
    )
    applied["bundle_components"] = {**bc_bundle_applied, **bc_comp_applied}

    # Map scope_value on promotion_scopes rows where scope_type == 'sku'
    scopes_mapped = dataset.promotion_scopes.copy()
    applied["promotion_scopes"] = {}
    if not scopes_mapped.empty:
        sku_scope_mask = scopes_mapped["scope_type"] == PromoScopeType.SKU.value
        if bool(sku_scope_mask.any()):
            sub_mapped, sc_applied = apply_sku_mapping(
                scopes_mapped.loc[sku_scope_mask],
                sku_map_df,
                sku_col="scope_value",
                source_system=source_system,
            )
            scopes_mapped.loc[sku_scope_mask, "scope_value"] = sub_mapped["scope_value"].values
            applied["promotion_scopes"] = sc_applied

    updated = UnifiedDataset(
        products=dataset.products,
        product_barcodes=barcodes_mapped,
        sku_mapping=sku_map_df,
        bundle_components=bc_mapped,
        sales=sales_mapped,
        inventory_ledger=ledger_mapped,
        purchase_orders=po_mapped,
        calendar=dataset.calendar,
        promotions=dataset.promotions,
        promotion_scopes=scopes_mapped,
        source_name=dataset.source_name,
        is_synthetic=dataset.is_synthetic,
        food=dataset.food,
        extra_features=dataset.extra_features,
    )
    return validate_unified_dataset(updated), applied


def save_prepared_dataset(result: PreparedDatasetResult, output_dir: Path | str) -> Path:
    """Persist unified tables, optional ``food`` table, demand panel, extra features, and quality report."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    for table_name, df in result.dataset.tables().items():
        df.to_parquet(out / f"{table_name}.parquet", index=False)

    has_food = result.dataset.food is not None
    if has_food:
        assert result.dataset.food is not None
        result.dataset.food.to_parquet(out / "food.parquet", index=False)

    result.demand_panel.to_parquet(out / "demand_panel.parquet", index=False)

    if result.dataset.extra_features:
        extra_dir = out / "extra_features"
        extra_dir.mkdir(parents=True, exist_ok=True)
        for name, df in result.dataset.extra_features.items():
            df.to_parquet(extra_dir / f"{name}.parquet", index=False)

    meta = {
        "source_name": result.dataset.source_name,
        "is_synthetic": result.dataset.is_synthetic,
        "has_food": has_food,
        "extra_feature_names": sorted(result.dataset.extra_features.keys()),
        "applied_sku_mappings": result.applied_sku_mappings,
    }
    (out / "dataset_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out / "quality_report.json").write_text(
        result.quality_report.model_dump_json(indent=2), encoding="utf-8"
    )
    return out


def load_prepared_dataset(input_dir: Path | str) -> tuple[UnifiedDataset, pd.DataFrame, DataQualityReport]:
    """Load a previously saved prepared dataset directory back into memory."""
    in_dir = Path(input_dir)
    meta = json.loads((in_dir / "dataset_meta.json").read_text(encoding="utf-8"))
    tables = {name: pd.read_parquet(in_dir / f"{name}.parquet") for name in TABLE_SCHEMAS}

    food_path = in_dir / "food.parquet"
    food_df = pd.read_parquet(food_path) if (meta.get("has_food") and food_path.exists()) else None

    extra_features: dict[str, pd.DataFrame] = {}
    extra_dir = in_dir / "extra_features"
    for name in meta.get("extra_feature_names", []):
        extra_path = extra_dir / f"{name}.parquet"
        if extra_path.exists():
            extra_features[name] = pd.read_parquet(extra_path)

    dataset = validate_unified_dataset(
        UnifiedDataset(
            products=tables["products"],
            product_barcodes=tables["product_barcodes"],
            sku_mapping=tables["sku_mapping"],
            bundle_components=tables["bundle_components"],
            sales=tables["sales"],
            inventory_ledger=tables["inventory_ledger"],
            purchase_orders=tables["purchase_orders"],
            calendar=tables["calendar"],
            promotions=tables["promotions"],
            promotion_scopes=tables["promotion_scopes"],
            source_name=str(meta["source_name"]),
            is_synthetic=bool(meta["is_synthetic"]),
            food=food_df,
            extra_features=extra_features,
        )
    )
    demand_panel = pd.read_parquet(in_dir / "demand_panel.parquet")
    quality_report = DataQualityReport.model_validate_json(
        (in_dir / "quality_report.json").read_text(encoding="utf-8")
    )
    return dataset, demand_panel, quality_report


def import_from_source(
    source: DataSource,
    config: AppConfig | None = None,
    *,
    allow_synthetic: bool = False,
    source_system: str | None = None,
    save_dir: Path | str | None = None,
) -> PreparedDatasetResult:
    """Load via ``source``, guard synthetic leakage, map SKUs, run quality report, and clean."""
    cfg = config or AppConfig()
    dataset = source.load()
    if not allow_synthetic:
        assert_no_synthetic_data(dataset)

    dataset, applied_mappings = _apply_dataset_sku_mapping(dataset, source_system=source_system)
    quality_report = generate_data_quality_report(dataset, config=cfg)

    demand_panel = prepare_daily_demand_panel(dataset, config=cfg)
    demand_panel = impute_stockout_days(demand_panel, window_days=28)

    result = PreparedDatasetResult(
        dataset=dataset,
        demand_panel=demand_panel,
        quality_report=quality_report,
        applied_sku_mappings=applied_mappings,
    )
    if save_dir is not None:
        save_prepared_dataset(result, save_dir)
    return result


def import_m5(
    m5_dir: Path | str | None = None,
    config: AppConfig | None = None,
    *,
    category: str | None = None,
    stores: list[str] | None = None,
    sample_size: int | None = None,
    include_synthetic_ops: bool = True,
    save_dir: Path | str | None = None,
) -> PreparedDatasetResult:
    """Convenience entry point for importing Kaggle M5 (or the built-in M5 sample)."""
    cfg = config or AppConfig()
    target_dir = Path(m5_dir) if m5_dir is not None else cfg.paths.raw_m5_dir
    source = M5DataSource(
        m5_dir=target_dir,
        config=cfg,
        category=category,
        stores=stores,
        sample_size=sample_size,
        include_synthetic_ops=include_synthetic_ops,
    )
    return import_from_source(source, config=cfg, allow_synthetic=True, save_dir=save_dir)


def import_real_files(
    *,
    data_dir: Path | str | None = None,
    table_paths: dict[str, Path | str] | None = None,
    workbook_path: Path | str | None = None,
    column_mapping_path: Path | str | None = None,
    column_mapping: dict[str, dict[str, str]] | None = None,
    source_system: str | None = None,
    config: AppConfig | None = None,
    save_dir: Path | str | None = None,
) -> PreparedDatasetResult:
    """Convenience entry point for real store CSV/Excel imports (rejects synthetic data)."""
    cfg = config or AppConfig()
    source = FileDataSource(
        data_dir=data_dir,
        table_paths=table_paths,
        workbook_path=workbook_path,
        column_mapping_path=column_mapping_path,
        column_mapping=column_mapping,
    )
    return import_from_source(
        source,
        config=cfg,
        allow_synthetic=False,
        source_system=source_system,
        save_dir=save_dir,
    )


def import_pos_sales(
    *,
    data_dir: Path | str | None = None,
    file_paths: list[Path | str] | None = None,
    rules_path: Path | str | None = None,
    rules: PosFoodRules | None = None,
    store_id: str | None = None,
    blank_received_policy: Literal["unpriced", "gift"] | None = None,
    config: AppConfig | None = None,
    save_dir: Path | str | None = None,
) -> PreparedDatasetResult:
    """Convenience entry point for real Chinese POS Excel exports (rejects synthetic data)."""
    cfg = config or AppConfig()
    source = PosSalesDataSource(
        data_dir=data_dir,
        file_paths=file_paths,
        config=cfg,
        rules_path=rules_path,
        rules=rules,
        store_id=store_id,
        blank_received_policy=blank_received_policy,
    )
    return import_from_source(source, config=cfg, allow_synthetic=False, save_dir=save_dir)
