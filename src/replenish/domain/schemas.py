"""Pandera DataFrame schemas for all 10 unified internal tables.

Pandera enforces exact column presence, types, domain value sets, and structural
invariants (such as keeping M5-specific ``snap_*`` columns out of ``calendar``
and guarding real-data pipelines against synthetic data leakage).
"""

from __future__ import annotations

import pandas as pd
import pandera.pandas as pa

from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import (
    AliasUnit,
    BundleType,
    MappingStatus,
    MovementReason,
    POStatus,
    PromoScopeType,
    PromoSource,
    PromoType,
)


class SyntheticDataLeakageError(ValueError):
    """Raised when synthetic-flagged records attempt to enter a real-data pipeline."""


PRODUCTS_SCHEMA = pa.DataFrameSchema(
    columns={
        "sku": pa.Column(pa.String, nullable=False, unique=True, coerce=True),
        "name": pa.Column(pa.String, nullable=False, coerce=True),
        "category": pa.Column(pa.String, nullable=False, coerce=True),
        "cost": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=True, coerce=True),
        "price": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=False, coerce=True),
        "lead_time_days": pa.Column(pa.Float, pa.Check.ge(1.0), nullable=True, coerce=True),
        "pack_size": pa.Column(pa.Int, pa.Check.ge(1), nullable=False, coerce=True),
        "moq": pa.Column(pa.Int, pa.Check.ge(1), nullable=False, coerce=True),
        "successor_of": pa.Column(pa.String, nullable=True, coerce=True),
        "is_active": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_purchasable": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_sellable": pa.Column(pa.Bool, nullable=False, coerce=True),
        "bundle_type": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in BundleType]),
            nullable=False,
            coerce=True,
        ),
        "is_synthetic": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    strict=True,
    coerce=True,
)

PRODUCT_BARCODES_SCHEMA = pa.DataFrameSchema(
    columns={
        "barcode": pa.Column(pa.String, nullable=False, unique=True, coerce=True),
        "sku": pa.Column(pa.String, nullable=False, coerce=True),
        "is_primary": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_synthetic": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    strict=True,
    coerce=True,
)

SKU_MAPPING_SCHEMA = pa.DataFrameSchema(
    columns={
        "raw_code": pa.Column(pa.String, nullable=False, coerce=True),
        "sku": pa.Column(pa.String, nullable=False, coerce=True),
        "source_system": pa.Column(pa.String, nullable=True, coerce=True),
        "alias_unit": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in AliasUnit]),
            nullable=False,
            coerce=True,
        ),
        "status": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in MappingStatus]),
            nullable=False,
            coerce=True,
        ),
    },
    strict=True,
    coerce=True,
)

BUNDLE_COMPONENTS_SCHEMA = pa.DataFrameSchema(
    columns={
        "bundle_sku": pa.Column(pa.String, nullable=False, coerce=True),
        "component_sku": pa.Column(pa.String, nullable=False, coerce=True),
        "quantity": pa.Column(pa.Int, pa.Check.gt(0), nullable=False, coerce=True),
        "is_primary_source": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    checks=[
        pa.Check(
            lambda df: (df["bundle_sku"] != df["component_sku"]).all(),
            name="bundle_not_self_referencing",
        ),
        pa.Check(
            lambda df: not df.duplicated(subset=["bundle_sku", "component_sku"]).any(),
            name="unique_bundle_component_pair",
        ),
    ],
    strict=True,
    coerce=True,
)

SALES_SCHEMA = pa.DataFrameSchema(
    columns={
        "date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "sku": pa.Column(pa.String, nullable=False, coerce=True),
        "store_id": pa.Column(pa.String, nullable=False, coerce=True),
        "quantity": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=False, coerce=True),
        "price": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=False, coerce=True),
        "discount_rate": pa.Column(
            pa.Float, pa.Check.in_range(0.0, 1.0), nullable=True, coerce=True
        ),
        "is_return": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_resalable": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_gift": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_unpriced": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_bulk_order": pa.Column(pa.Bool, nullable=False, coerce=True),
        "promo_id": pa.Column(pa.String, nullable=True, coerce=True),
    },
    strict=True,
    coerce=True,
)

INVENTORY_LEDGER_SCHEMA = pa.DataFrameSchema(
    columns={
        "event_id": pa.Column(pa.String, nullable=False, unique=True, coerce=True),
        "timestamp": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "sku": pa.Column(pa.String, nullable=False, coerce=True),
        "store_id": pa.Column(pa.String, nullable=False, coerce=True),
        "quantity_change": pa.Column(pa.Float, nullable=False, coerce=True),
        "reason": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in MovementReason]),
            nullable=False,
            coerce=True,
        ),
        "operator": pa.Column(pa.String, nullable=True, coerce=True),
        "ref_id": pa.Column(pa.String, nullable=True, coerce=True),
        "is_synthetic": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    strict=True,
    coerce=True,
)

PURCHASE_ORDERS_SCHEMA = pa.DataFrameSchema(
    columns={
        "po_id": pa.Column(pa.String, nullable=False, coerce=True),
        "sku": pa.Column(pa.String, nullable=False, coerce=True),
        "store_id": pa.Column(pa.String, nullable=False, coerce=True),
        "quantity": pa.Column(pa.Float, pa.Check.gt(0.0), nullable=False, coerce=True),
        "order_date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "expected_arrival_date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "actual_arrival_date": pa.Column(pa.DateTime, nullable=True, coerce=True),
        "status": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in POStatus]),
            nullable=False,
            coerce=True,
        ),
        "is_synthetic": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    checks=[
        pa.Check(
            lambda df: (df["expected_arrival_date"] >= df["order_date"]).all(),
            name="expected_arrival_not_before_order_date",
        ),
    ],
    strict=True,
    coerce=True,
)

# Generic calendar fields ONLY — M5 snap_ca/tx/wi belong in dataset.extra_features.
CALENDAR_SCHEMA = pa.DataFrameSchema(
    columns={
        "date": pa.Column(pa.DateTime, nullable=False, unique=True, coerce=True),
        "holiday_name": pa.Column(pa.String, nullable=True, coerce=True),
        "is_holiday": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_makeup_workday": pa.Column(pa.Bool, nullable=False, coerce=True),
        "event_name": pa.Column(pa.String, nullable=True, coerce=True),
    },
    strict=True,
    coerce=True,
)

PROMOTIONS_SCHEMA = pa.DataFrameSchema(
    columns={
        "promo_id": pa.Column(pa.String, nullable=False, unique=True, coerce=True),
        "name": pa.Column(pa.String, nullable=False, coerce=True),
        "start_date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "end_date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "promo_type": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in PromoType]),
            nullable=False,
            coerce=True,
        ),
        "discount_rate": pa.Column(
            pa.Float, pa.Check.in_range(0.0, 1.0), nullable=True, coerce=True
        ),
        "special_price": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=True, coerce=True),
        "threshold_amount": pa.Column(pa.Float, pa.Check.gt(0.0), nullable=True, coerce=True),
        "save_amount": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=True, coerce=True),
        "gift_sku": pa.Column(pa.String, nullable=True, coerce=True),
        "gift_qty": pa.Column(pa.Float, pa.Check.gt(0.0), nullable=True, coerce=True),
        "source": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in PromoSource]),
            nullable=False,
            coerce=True,
        ),
        "is_confirmed": pa.Column(pa.Bool, nullable=False, coerce=True),
    },
    checks=[
        pa.Check(
            lambda df: (df["end_date"] >= df["start_date"]).all(),
            name="promo_end_date_not_before_start_date",
        ),
    ],
    strict=True,
    coerce=True,
)

PROMOTION_SCOPES_SCHEMA = pa.DataFrameSchema(
    columns={
        "promo_id": pa.Column(pa.String, nullable=False, coerce=True),
        "scope_type": pa.Column(
            pa.String,
            pa.Check.isin([e.value for e in PromoScopeType]),
            nullable=False,
            coerce=True,
        ),
        "scope_value": pa.Column(pa.String, nullable=False, coerce=True),
    },
    strict=True,
    coerce=True,
)

# Dedicated schema for non-Tupperware store food / service items (explicitly NO `sku`,
# and NO raw free-text `remark` column to avoid persisting PII).
FOOD_SCHEMA = pa.DataFrameSchema(
    columns={
        "date": pa.Column(pa.DateTime, nullable=False, coerce=True),
        "order_id": pa.Column(pa.String, nullable=False, coerce=True),
        "store_id": pa.Column(pa.String, nullable=False, coerce=True),
        "item_name": pa.Column(pa.String, nullable=False, coerce=True),
        "spec": pa.Column(pa.String, nullable=True, coerce=True),
        "item_category": pa.Column(
            pa.String,
            pa.Check.isin(["food", "service"]),
            nullable=False,
            coerce=True,
        ),
        "quantity": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=False, coerce=True),
        "unit_price": pa.Column(pa.Float, pa.Check.ge(0.0), nullable=False, coerce=True),
        "received_amount": pa.Column(
            pa.Float, pa.Check.ge(0.0), nullable=True, coerce=True
        ),
        "is_return": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_gift": pa.Column(pa.Bool, nullable=False, coerce=True),
        "is_unpriced": pa.Column(pa.Bool, nullable=False, coerce=True),
        "gift_annotation": pa.Column(pa.String, nullable=True, coerce=True),
    },
    strict=True,
    coerce=True,
)

TABLE_SCHEMAS: dict[str, pa.DataFrameSchema] = {
    "products": PRODUCTS_SCHEMA,
    "product_barcodes": PRODUCT_BARCODES_SCHEMA,
    "sku_mapping": SKU_MAPPING_SCHEMA,
    "bundle_components": BUNDLE_COMPONENTS_SCHEMA,
    "sales": SALES_SCHEMA,
    "inventory_ledger": INVENTORY_LEDGER_SCHEMA,
    "purchase_orders": PURCHASE_ORDERS_SCHEMA,
    "calendar": CALENDAR_SCHEMA,
    "promotions": PROMOTIONS_SCHEMA,
    "promotion_scopes": PROMOTION_SCOPES_SCHEMA,
}

_EMPTY_DTYPES: dict[str, dict[str, str]] = {
    "products": {
        "sku": "str",
        "name": "str",
        "category": "str",
        "cost": "float64",
        "price": "float64",
        "lead_time_days": "float64",
        "pack_size": "int64",
        "moq": "int64",
        "successor_of": "str",
        "is_active": "bool",
        "is_purchasable": "bool",
        "is_sellable": "bool",
        "bundle_type": "str",
        "is_synthetic": "bool",
    },
    "product_barcodes": {
        "barcode": "str",
        "sku": "str",
        "is_primary": "bool",
        "is_synthetic": "bool",
    },
    "sku_mapping": {
        "raw_code": "str",
        "sku": "str",
        "source_system": "str",
        "alias_unit": "str",
        "status": "str",
    },
    "bundle_components": {
        "bundle_sku": "str",
        "component_sku": "str",
        "quantity": "int64",
        "is_primary_source": "bool",
    },
    "sales": {
        "date": "datetime64[ns]",
        "sku": "str",
        "store_id": "str",
        "quantity": "float64",
        "price": "float64",
        "discount_rate": "float64",
        "is_return": "bool",
        "is_resalable": "bool",
        "is_gift": "bool",
        "is_unpriced": "bool",
        "is_bulk_order": "bool",
        "promo_id": "str",
    },
    "inventory_ledger": {
        "event_id": "str",
        "timestamp": "datetime64[ns]",
        "sku": "str",
        "store_id": "str",
        "quantity_change": "float64",
        "reason": "str",
        "operator": "str",
        "ref_id": "str",
        "is_synthetic": "bool",
    },
    "purchase_orders": {
        "po_id": "str",
        "sku": "str",
        "store_id": "str",
        "quantity": "float64",
        "order_date": "datetime64[ns]",
        "expected_arrival_date": "datetime64[ns]",
        "actual_arrival_date": "datetime64[ns]",
        "status": "str",
        "is_synthetic": "bool",
    },
    "calendar": {
        "date": "datetime64[ns]",
        "holiday_name": "str",
        "is_holiday": "bool",
        "is_makeup_workday": "bool",
        "event_name": "str",
    },
    "promotions": {
        "promo_id": "str",
        "name": "str",
        "start_date": "datetime64[ns]",
        "end_date": "datetime64[ns]",
        "promo_type": "str",
        "discount_rate": "float64",
        "special_price": "float64",
        "threshold_amount": "float64",
        "save_amount": "float64",
        "gift_sku": "str",
        "gift_qty": "float64",
        "source": "str",
        "is_confirmed": "bool",
    },
    "promotion_scopes": {
        "promo_id": "str",
        "scope_type": "str",
        "scope_value": "str",
    },
}


def empty_table(table_name: str) -> pd.DataFrame:
    """Create a schema-valid empty DataFrame for ``table_name``."""
    if table_name not in _EMPTY_DTYPES:
        raise KeyError(f"Unknown unified table: {table_name}")
    cols = {col: pd.Series(dtype=dtype) for col, dtype in _EMPTY_DTYPES[table_name].items()}
    return TABLE_SCHEMAS[table_name].validate(pd.DataFrame(cols))


def empty_food_table() -> pd.DataFrame:
    """Create a schema-valid empty DataFrame for the dedicated ``food`` object."""
    cols = {
        "date": pd.Series(dtype="datetime64[ns]"),
        "order_id": pd.Series(dtype="str"),
        "store_id": pd.Series(dtype="str"),
        "item_name": pd.Series(dtype="str"),
        "spec": pd.Series(dtype="str"),
        "item_category": pd.Series(dtype="str"),
        "quantity": pd.Series(dtype="float64"),
        "unit_price": pd.Series(dtype="float64"),
        "received_amount": pd.Series(dtype="float64"),
        "is_return": pd.Series(dtype="bool"),
        "is_gift": pd.Series(dtype="bool"),
        "is_unpriced": pd.Series(dtype="bool"),
        "gift_annotation": pd.Series(dtype="str"),
    }
    return FOOD_SCHEMA.validate(pd.DataFrame(cols))


def validate_table(table_name: str, df: pd.DataFrame) -> pd.DataFrame:
    """Validate and coerce a DataFrame against its canonical Pandera schema."""
    if table_name not in TABLE_SCHEMAS:
        raise KeyError(f"Unknown unified table: {table_name}")
    return TABLE_SCHEMAS[table_name].validate(df)


def validate_unified_dataset(dataset: UnifiedDataset) -> UnifiedDataset:
    """Validate all 10 tables (and optional ``food`` table) and return a coerced ``UnifiedDataset``."""
    validated = {
        name: validate_table(name, df) for name, df in dataset.tables().items()
    }
    validated_food = (
        FOOD_SCHEMA.validate(dataset.food) if dataset.food is not None else None
    )
    return UnifiedDataset(
        products=validated["products"],
        product_barcodes=validated["product_barcodes"],
        sku_mapping=validated["sku_mapping"],
        bundle_components=validated["bundle_components"],
        sales=validated["sales"],
        inventory_ledger=validated["inventory_ledger"],
        purchase_orders=validated["purchase_orders"],
        calendar=validated["calendar"],
        promotions=validated["promotions"],
        promotion_scopes=validated["promotion_scopes"],
        source_name=dataset.source_name,
        is_synthetic=dataset.is_synthetic,
        food=validated_food,
        extra_features=dataset.extra_features,
    )


def assert_no_synthetic_data(dataset: UnifiedDataset) -> None:
    """Guard real-data pipelines against any synthetic-flagged dataset or records."""
    if dataset.is_synthetic:
        raise SyntheticDataLeakageError(
            f"Dataset '{dataset.source_name}' is flagged is_synthetic=True and cannot "
            "enter a real-data pipeline."
        )

    for table_name in ("products", "product_barcodes", "inventory_ledger", "purchase_orders"):
        df = getattr(dataset, table_name)
        if "is_synthetic" in df.columns and bool(df["is_synthetic"].any()):
            count = int(df["is_synthetic"].sum())
            raise SyntheticDataLeakageError(
                f"Table '{table_name}' contains {count} synthetic row(s) (is_synthetic=True)."
            )

    promos = dataset.promotions
    if "source" in promos.columns and bool((promos["source"] == PromoSource.SYNTHETIC.value).any()):
        count = int((promos["source"] == PromoSource.SYNTHETIC.value).sum())
        raise SyntheticDataLeakageError(
            f"Table 'promotions' contains {count} synthetic row(s) (source='synthetic')."
        )
