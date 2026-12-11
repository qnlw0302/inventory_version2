"""Real-data CSV/Excel adapter driven by configurable YAML or JSON column mappings.

Strictly rejects any synthetic-flagged inputs (``is_synthetic=True`` or
``promotions.source='synthetic'``) so M5 synthetic operational data can never
leak into real-data workflows.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pandera.errors
import yaml

from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import AliasUnit, BundleType, MappingStatus, PromoSource
from replenish.domain.schemas import (
    TABLE_SCHEMAS,
    SyntheticDataLeakageError,
    assert_no_synthetic_data,
    empty_table,
    validate_table,
    validate_unified_dataset,
)
from replenish.domain.transformations import build_chinese_calendar


class FileImportError(ValueError):
    """Raised when uploaded/imported CSV or Excel files are malformed or fail validation."""


_TRUTHY_STRINGS = {"true", "1", "yes", "y", "t", "是", "对", "真"}
_FALSY_STRINGS = {"false", "0", "no", "n", "f", "否", "错", "假", ""}

_REQUIRED_REAL_TABLES = ("products", "sales")

_TABLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "products": {
        "cost": None,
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
    "product_barcodes": {
        "is_primary": False,
        "is_synthetic": False,
    },
    "sku_mapping": {
        "source_system": None,
        "alias_unit": AliasUnit.BASE.value,
        "status": MappingStatus.PENDING.value,
    },
    "bundle_components": {
        "is_primary_source": False,
    },
    "sales": {
        "discount_rate": None,
        "is_return": False,
        "is_resalable": False,
        "is_gift": False,
        "is_unpriced": False,
        "is_bulk_order": False,
        "promo_id": None,
    },
    "inventory_ledger": {
        "operator": None,
        "ref_id": None,
        "is_synthetic": False,
    },
    "purchase_orders": {
        "actual_arrival_date": None,
        "is_synthetic": False,
    },
    "calendar": {
        "holiday_name": None,
        "is_holiday": False,
        "is_makeup_workday": False,
        "event_name": None,
    },
    "promotions": {
        "discount_rate": None,
        "special_price": None,
        "threshold_amount": None,
        "save_amount": None,
        "gift_sku": None,
        "gift_qty": None,
        "source": PromoSource.MERCHANT.value,
        "is_confirmed": True,
    },
    "promotion_scopes": {},
}

_BOOL_COLUMNS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "products": ("is_active", "is_purchasable", "is_sellable", "is_synthetic"),
    "product_barcodes": ("is_primary", "is_synthetic"),
    "sku_mapping": (),
    "bundle_components": ("is_primary_source",),
    "sales": ("is_return", "is_resalable", "is_gift", "is_unpriced", "is_bulk_order"),
    "inventory_ledger": ("is_synthetic",),
    "purchase_orders": ("is_synthetic",),
    "calendar": ("is_holiday", "is_makeup_workday"),
    "promotions": ("is_confirmed",),
    "promotion_scopes": (),
}

_DATE_COLUMNS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "sales": ("date",),
    "inventory_ledger": ("timestamp",),
    "purchase_orders": ("order_date", "expected_arrival_date", "actual_arrival_date"),
    "calendar": ("date",),
    "promotions": ("start_date", "end_date"),
}


def load_column_mapping(mapping_path: Path | str | None) -> dict[str, dict[str, str]]:
    """Load table-level column mappings from a YAML or JSON file."""
    if mapping_path is None:
        return {}
    path = Path(mapping_path)
    if not path.exists():
        raise FileImportError(f"Column mapping config file not found: {path}")

    raw_text = path.read_text(encoding="utf-8")
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            data = yaml.safe_load(raw_text)
    except Exception as exc:
        raise FileImportError(f"Failed to parse column mapping config '{path}': {exc}") from exc

    if data is None:
        return {}
    if not isinstance(data, dict):
        raise FileImportError(
            f"Column mapping config '{path}' must be a mapping of table -> {{source_col: target_col}}."
        )

    cleaned: dict[str, dict[str, str]] = {}
    for table_name, col_map in data.items():
        if not isinstance(col_map, dict):
            raise FileImportError(
                f"Mapping for table '{table_name}' in '{path}' must be a key-value dict."
            )
        cleaned[str(table_name)] = {str(k): str(v) for k, v in col_map.items()}
    return cleaned


def _parse_bool_series(series: pd.Series, *, col_name: str, table_name: str) -> pd.Series:
    """Parse standard and Chinese boolean values cleanly, raising FileImportError on junk."""
    if pd.api.types.is_bool_dtype(series):
        return series

    parsed: list[bool] = []
    for val in series:
        if pd.isna(val):
            raise FileImportError(
                f"Table '{table_name}', column '{col_name}' contains null value in boolean field."
            )
        if isinstance(val, bool):
            parsed.append(val)
        elif isinstance(val, (int, float)) and val in (0, 1):
            parsed.append(bool(int(val)))
        else:
            text = str(val).strip().lower()
            if text in _TRUTHY_STRINGS:
                parsed.append(True)
            elif text in _FALSY_STRINGS:
                parsed.append(False)
            else:
                raise FileImportError(
                    f"Table '{table_name}', column '{col_name}' has invalid boolean value: {val!r}"
                )
    return pd.Series(parsed, index=series.index, dtype="bool")


def _read_tabular_file(path: Path, sheet_name: str | int = 0) -> pd.DataFrame:
    """Read a CSV or Excel sheet into a raw DataFrame."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".csv":
            return pd.read_csv(path)
        if suffix in (".xlsx", ".xls"):
            return pd.read_excel(path, sheet_name=sheet_name)
    except Exception as exc:
        raise FileImportError(f"Failed to read file '{path}': {exc}") from exc
    raise FileImportError(f"Unsupported file format '{suffix}' for '{path}'. Use .csv or .xlsx.")


def _normalize_table(
    raw_df: pd.DataFrame,
    table_name: str,
    col_map: dict[str, str],
) -> pd.DataFrame:
    """Rename columns via ``col_map``, reject synthetic rows, apply defaults, and validate."""
    df = raw_df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    if col_map:
        rename_dict = {src: dst for src, dst in col_map.items() if src in df.columns}
        df = df.rename(columns=rename_dict)

    # Guard against synthetic data BEFORE defaulting or discarding anything
    if "is_synthetic" in df.columns:
        syn_flags = _parse_bool_series(
            df["is_synthetic"].fillna(False),
            col_name="is_synthetic",
            table_name=table_name,
        )
        if bool(syn_flags.any()):
            raise SyntheticDataLeakageError(
                f"Real-data import rejected: table '{table_name}' contains is_synthetic=True rows."
            )
        df["is_synthetic"] = False

    if table_name == "promotions" and "source" in df.columns:
        src_vals = df["source"].dropna().astype(str).str.strip().str.lower()
        if bool((src_vals == PromoSource.SYNTHETIC.value).any()):
            raise SyntheticDataLeakageError(
                "Real-data import rejected: table 'promotions' contains source='synthetic' rows."
            )

    # Apply defaults for optional columns that are missing
    for col, default_val in _TABLE_DEFAULTS[table_name].items():
        if col not in df.columns:
            df[col] = default_val
        elif default_val is not None:
            df[col] = df[col].fillna(default_val)

    schema = TABLE_SCHEMAS[table_name]
    expected_cols = list(schema.columns.keys())
    missing_cols = [c for c in expected_cols if c not in df.columns]
    if missing_cols:
        raise FileImportError(
            f"Table '{table_name}' is missing required column(s): {missing_cols}. "
            f"Found columns: {list(df.columns)}"
        )

    # Keep only canonical columns (in canonical order)
    df = df[expected_cols].copy()

    # Parse booleans and dates cleanly before Pandera validation
    for bcol in _BOOL_COLUMNS_BY_TABLE[table_name]:
        df[bcol] = _parse_bool_series(df[bcol], col_name=bcol, table_name=table_name)

    for dcol in _DATE_COLUMNS_BY_TABLE.get(table_name, ()):
        try:
            df[dcol] = pd.to_datetime(df[dcol], errors="raise")
        except Exception as exc:
            raise FileImportError(
                f"Table '{table_name}', column '{dcol}' contains unparseable date values: {exc}"
            ) from exc

    # Normalize nullable string columns (empty strings -> None)
    for col_name, col_spec in schema.columns.items():
        if col_spec.nullable and str(col_spec.dtype) == "string":
            df[col_name] = df[col_name].where(df[col_name].notna(), None)
            df[col_name] = df[col_name].apply(
                lambda v: None if (v is None or str(v).strip() == "") else str(v).strip()
            )

    try:
        return validate_table(table_name, df)
    except (pandera.errors.SchemaError, pandera.errors.SchemaErrors) as exc:
        raise FileImportError(
            f"Schema validation failed for table '{table_name}': {exc}"
        ) from exc


class FileDataSource:
    """Loads real store data from CSV/Excel files using a YAML or JSON column mapping.

    Accepts either:
    - ``table_paths``: explicit ``{table_name: Path}`` mapping,
    - ``data_dir``: directory containing ``<table>.csv`` or ``<table>.xlsx`` files, or
    - ``workbook_path``: a single multi-sheet ``.xlsx`` workbook whose sheet names
      match canonical table names.

    If no ``calendar`` table is supplied, automatically generates a generic Chinese
    calendar covering the ``sales`` date range using ``chinesecalendar``.
    """

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        table_paths: dict[str, Path | str] | None = None,
        workbook_path: Path | str | None = None,
        column_mapping_path: Path | str | None = None,
        column_mapping: dict[str, dict[str, str]] | None = None,
        auto_build_chinese_calendar: bool = True,
        source_name: str | None = None,
    ) -> None:
        sources_given = sum(x is not None for x in (data_dir, table_paths, workbook_path))
        if sources_given != 1:
            raise ValueError(
                "Provide exactly one of 'data_dir', 'table_paths', or 'workbook_path'."
            )
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.table_paths = (
            {k: Path(v) for k, v in table_paths.items()} if table_paths is not None else None
        )
        self.workbook_path = Path(workbook_path) if workbook_path is not None else None
        self.column_mapping = (
            column_mapping
            if column_mapping is not None
            else load_column_mapping(column_mapping_path)
        )
        self.auto_build_chinese_calendar = auto_build_chinese_calendar
        self.source_name = source_name or self._infer_source_name()

    def _infer_source_name(self) -> str:
        if self.data_dir is not None:
            return f"files:{self.data_dir.name}"
        if self.workbook_path is not None:
            return f"workbook:{self.workbook_path.name}"
        return "files:custom"

    def _discover_raw_tables(self) -> dict[str, pd.DataFrame]:
        raw_tables: dict[str, pd.DataFrame] = {}

        if self.workbook_path is not None:
            if not self.workbook_path.exists():
                raise FileImportError(f"Excel workbook not found: {self.workbook_path}")
            try:
                with pd.ExcelFile(self.workbook_path) as xl:
                    sheet_names = list(xl.sheet_names)
            except Exception as exc:
                raise FileImportError(
                    f"Unable to open Excel workbook '{self.workbook_path}': {exc}"
                ) from exc
            for sheet in sheet_names:
                if sheet in TABLE_SCHEMAS:
                    raw_tables[sheet] = pd.read_excel(self.workbook_path, sheet_name=sheet)
            return raw_tables

        if self.table_paths is not None:
            for table_name, path in self.table_paths.items():
                if table_name not in TABLE_SCHEMAS:
                    raise FileImportError(f"Unknown table name in table_paths: '{table_name}'")
                if not path.exists():
                    raise FileImportError(f"File for table '{table_name}' not found: {path}")
                raw_tables[table_name] = _read_tabular_file(path)
            return raw_tables

        assert self.data_dir is not None
        if not self.data_dir.exists():
            raise FileImportError(f"Import directory not found: {self.data_dir}")
        for table_name in TABLE_SCHEMAS:
            for ext in (".xlsx", ".csv"):
                candidate = self.data_dir / f"{table_name}{ext}"
                if candidate.exists():
                    # If template workbook has a "data" sheet, read it; otherwise first sheet.
                    if ext == ".xlsx":
                        with pd.ExcelFile(candidate) as xl:
                            sheet = "data" if "data" in xl.sheet_names else 0
                        raw_tables[table_name] = pd.read_excel(candidate, sheet_name=sheet)
                    else:
                        raw_tables[table_name] = _read_tabular_file(candidate)
                    break
        return raw_tables

    def load(self) -> UnifiedDataset:
        """Load, map, validate, and enforce real-data synthetic-leakage guard."""
        raw_tables = self._discover_raw_tables()
        for req in _REQUIRED_REAL_TABLES:
            if req not in raw_tables:
                raise FileImportError(
                    f"Required table '{req}' was not found in import source '{self.source_name}'."
                )

        normalized: dict[str, pd.DataFrame] = {}
        for table_name in TABLE_SCHEMAS:
            if table_name in raw_tables:
                col_map = self.column_mapping.get(table_name, {})
                normalized[table_name] = _normalize_table(raw_tables[table_name], table_name, col_map)
            else:
                normalized[table_name] = empty_table(table_name)

        # Auto-build generic Chinese calendar if not explicitly provided
        if (
            "calendar" not in raw_tables
            and self.auto_build_chinese_calendar
            and not normalized["sales"].empty
        ):
            min_d = normalized["sales"]["date"].min()
            max_d = normalized["sales"]["date"].max()
            normalized["calendar"] = build_chinese_calendar(min_d, max_d)

        dataset = UnifiedDataset(
            products=normalized["products"],
            product_barcodes=normalized["product_barcodes"],
            sku_mapping=normalized["sku_mapping"],
            bundle_components=normalized["bundle_components"],
            sales=normalized["sales"],
            inventory_ledger=normalized["inventory_ledger"],
            purchase_orders=normalized["purchase_orders"],
            calendar=normalized["calendar"],
            promotions=normalized["promotions"],
            promotion_scopes=normalized["promotion_scopes"],
            source_name=self.source_name,
            is_synthetic=False,
        )
        dataset = validate_unified_dataset(dataset)
        assert_no_synthetic_data(dataset)
        return dataset
