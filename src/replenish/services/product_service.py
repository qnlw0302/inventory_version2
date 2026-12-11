"""IMS Milestone I1: Product Master, Brand/Category Config, Aliases, Re-base & POS Seeder.

Design invariants:
- Pure business service; NEVER imports ``streamlit``, ``plotly``,
  ``replenish.forecasting``, or ``replenish.evaluation``.
- All brand/category/UoM/merge rules are loaded from
  ``configs/product_classification.yaml`` (never hardcoded in Python).
- SKUs use system-generated stable brand-prefixed codes (``TW-0001``,
  ``ZBF-0001``, ``WP-0001``, ``HM-0001``, ``SV-0001``) editable before first
  use; product names are NEVER used as SKU codes.
- ``products.status`` is authoritative (``is_active = int(status == 'active')``).
- Amendment B: ``sku``, ``pieces_per_set``, and ``unit_of_measure`` are locked
  once a SKU has any ``inventory_ledger`` entry; changing them requires explicit
  ``rebase_product_units()`` posting a traceable converting adjustment with a note.
  ``pieces_per_set_confirmed == 1`` is required before the first stock movement.
- Amendment I: ``sku_mapping`` carries ``alias_unit`` (``set`` | ``piece`` |
  ``base``) and ``status`` (``pending`` | ``confirmed`` | ``rejected``); pending
  aliases are NEVER auto-applied.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import openpyxl
import pandas as pd
import yaml
from openpyxl.styles import Font, PatternFill
from pydantic import BaseModel, Field

from replenish.config import AppConfig, load_config
from replenish.data.file_adapter import FileImportError, load_column_mapping
from replenish.data.pos_sales_adapter import _clean_dash, _read_single_pos_excel
from replenish.domain.enums import (
    AliasUnit,
    BundleType,
    MappingStatus,
    MovementReason,
    ProductStatus,
    RecordSource,
    StockStatus,
)
from replenish.domain.units import (
    DEFAULT_TIMEZONE,
    is_weight_volume_unit,
    now_local_iso,
    to_base_int,
)
from replenish.storage.sqlite_store import SQLiteStore

_VALID_SKU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SET_JIANTAO_RE = re.compile(r"(\d+)\s*件套")
_SET_PAREN_RE = re.compile(r"[（(]\s*(\d+)\s*[）)]")
_SPEC_SUFFIX_RE = re.compile(r"_([0-9]+(?:\.[0-9]+)?(?:ml|ML|L|升|片|g|kg|斤)[^\s_]*)$")
_SPEC_INLINE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?(?:ml|ML|升|L|片))")
_MERGE_STRIP_RE = re.compile(
    r"(618|_少一瓶|单瓶|（赠品）|\(赠品\)|赠品|（赠）|\(赠\)|（送0）|\(送0\)|_斤$|_[0-9]+(?:\.[0-9]+)?(?:ml|ML|L|升|片|斤)[^\s_]*)"
)

_UNSET: Any = object()


class ProductError(ValueError):
    """Base error for IMS product master operations."""


class ProductNotFoundError(ProductError):
    """Raised when a requested SKU does not exist in ``products``."""


class DuplicateSKUError(ProductError):
    """Raised when attempting to create or rename to an already existing SKU."""


class ProductLockedError(ProductError):
    """Raised when modifying locked product fields after stock movements exist."""


class UnconfirmedSetSizeError(ProductError):
    """Raised when a stock movement is attempted before ``pieces_per_set_confirmed == 1``."""


class UntrackedProductError(ProductError):
    """Raised when a stock movement is attempted on a non-tracked product/service."""


class InactiveProductError(ProductError):
    """Raised when a stock movement is attempted on a discontinued or inactive product."""


class CatalogFrozenError(ProductError):
    """Raised when attempting to re-seed a populated or live-transaction database (I2 Fix 4)."""


class BulkSetConfirmationError(ProductError):
    """Aggregated error listing all invalid/locked rows during bulk set-size confirmation (I2 Fix 3)."""

    def __init__(self, message: str, *, row_errors: list[str]) -> None:
        super().__init__(message)
        self.row_errors = row_errors


class BulkSetConfirmationResult(BaseModel):
    confirmed_skus: list[str]
    discontinued_skus: list[str]
    skipped_blank_rows: int


def _validate_unit_and_set_size(unit_of_measure: str, pieces_per_set: int) -> None:
    """Enforce product-level UoM / pieces_per_set invariants (I1 Fix 4)."""
    clean_uom = unit_of_measure.strip()
    if not clean_uom:
        raise ProductError("unit_of_measure cannot be empty.")
    if pieces_per_set < 1:
        raise ProductError(f"pieces_per_set must be >= 1, got {pieces_per_set}.")
    if is_weight_volume_unit(clean_uom) and pieces_per_set != 1:
        raise ProductError(
            f"Weight/volume unit {clean_uom!r} cannot have pieces_per_set={pieces_per_set} "
            "(must be 1)."
        )


# ---------------------------------------------------------------------------
# Config-driven classification models (configs/product_classification.yaml)
# ---------------------------------------------------------------------------


class BrandRule(BaseModel):
    sku_prefix: str
    display_name: str


class ConfirmedAliasRule(BaseModel):
    raw_code: str
    alias_unit: Literal["set", "piece", "base"] = "base"
    note: str | None = None


class ConfirmedProductRule(BaseModel):
    name: str
    brand: str
    category: str
    spec: str | None = None
    unit_of_measure: str = "个"
    pieces_per_set: int = Field(default=1, ge=1)
    pieces_per_set_confirmed: bool = True
    status: Literal["active", "inactive", "discontinued"] = "active"
    note: str | None = None
    historical_fractional_as_one: bool = False
    default_price: float | None = Field(default=None, ge=0.0)
    default_piece_price: float | None = Field(default=None, ge=0.0)
    is_inventory_tracked: bool = True
    aliases: list[ConfirmedAliasRule] = Field(default_factory=list)


class BrandKeywordRule(BaseModel):
    brand: str
    category: str
    unit_of_measure: str = "个"
    keywords: list[str] = Field(default_factory=list)


class ProductClassificationConfig(BaseModel):
    """Typed rules loaded from ``configs/product_classification.yaml``."""

    brands: dict[str, BrandRule] = Field(default_factory=dict)
    categories: dict[str, str] = Field(default_factory=dict)
    weight_volume_units: list[str] = Field(default_factory=lambda: ["斤", "kg", "g", "ml", "L", "升"])
    set_piece_unit_labels: dict[str, str] = Field(default_factory=lambda: {"套": "件", "盒": "瓶"})
    confirmed_products: list[ConfirmedProductRule] = Field(default_factory=list)
    discontinued_pack_keywords: list[str] = Field(default_factory=list)
    service_keywords: list[str] = Field(default_factory=list)
    homemade_weight_food_names: list[str] = Field(default_factory=list)
    homemade_count_food_names: list[str] = Field(default_factory=list)
    homemade_food_keywords: list[str] = Field(default_factory=list)
    tupperware_exclude_keywords: list[str] = Field(default_factory=list)
    brand_keyword_rules: list[BrandKeywordRule] = Field(default_factory=list)

    def is_discontinued_pack_name(self, name: str) -> bool:
        """Return True if ``name`` matches any configured gift-pack/combo keyword."""
        cleaned = name.strip()
        return any(kw in cleaned for kw in self.discontinued_pack_keywords)

    def is_fractional_as_one_unit(self, name: str) -> bool:
        """Return True ONLY for the 6 confirmed count-as-1 products (Section 2.3)."""
        cleaned = name.strip()
        for rule in self.confirmed_products:
            if not rule.historical_fractional_as_one:
                continue
            if rule.name == cleaned or any(a.raw_code == cleaned for a in rule.aliases):
                return True
        return False

    def sku_prefix_for(self, brand: str) -> str:
        """Return configured SKU prefix for ``brand`` (e.g. ``Tupperware -> 'TW'``)."""
        if brand in self.brands:
            return self.brands[brand].sku_prefix
        # Allow matching by Chinese display name as well
        for rule in self.brands.values():
            if rule.display_name == brand:
                return rule.sku_prefix
        return "OT"

    def normalize_brand_code(self, brand: str) -> str:
        """Map either a brand code or Chinese display label to the canonical brand code."""
        cleaned = brand.strip()
        if cleaned in self.brands:
            return cleaned
        for code, rule in self.brands.items():
            if rule.display_name == cleaned:
                return code
        return cleaned

    def brand_label(self, brand: str) -> str:
        """Return Chinese display label for UI rendering."""
        if brand in self.brands:
            return self.brands[brand].display_name
        return brand

    def category_label(self, category: str) -> str:
        """Return Chinese display label for category."""
        return self.categories.get(category, category)

    def classify_unconfirmed_item(self, item_name: str) -> tuple[str, str, str, bool]:
        """Classify an unconfirmed item name using YAML rules.

        Returns ``(brand, category, unit_of_measure, is_inventory_tracked)``.
        """
        name = item_name.strip()

        # 1. Non-tracked services (加工费, 预存, 补差, 差价, 盲盒)
        if any(kw in name for kw in self.service_keywords):
            return ("Service", "service", "项", False)

        # 2. Confirmed homemade foods sold by weight (斤)
        if name in self.homemade_weight_food_names or name.endswith("_斤"):
            return ("Homemade", "homemade_food", "斤", True)

        # 3. Confirmed homemade foods tracked by count (瓶/壶/罐/盒)
        if name in self.homemade_count_food_names:
            uom = "壶" if "壶" in name else ("盒" if "盒" in name else "瓶")
            return ("Homemade", "homemade_food", uom, True)

        # 4. Keyword-based homemade food (guarded by Tupperware hardware exclusions)
        is_tupperware_hardware = any(ex in name for ex in self.tupperware_exclude_keywords)
        if not is_tupperware_hardware and any(kw in name for kw in self.homemade_food_keywords):
            return ("Homemade", "homemade_food", "份", True)

        # 5. Brand/category keyword rules (蜗品, 佐不凡, Tupperware nutrition/cleaning/etc.)
        for rule in self.brand_keyword_rules:
            if any(kw in name for kw in rule.keywords):
                return (rule.brand, rule.category, rule.unit_of_measure, True)

        return ("Tupperware", "uncategorized", "个", True)


def _default_classification_path() -> Path:
    return Path(__file__).resolve().parents[3] / "configs" / "product_classification.yaml"


def load_product_classification(
    path: Path | str | None = None,
) -> ProductClassificationConfig:
    """Load product brand/category/merge rules from YAML."""
    cfg_path = Path(path) if path is not None else _default_classification_path()
    if not cfg_path.exists():
        raise FileNotFoundError(f"Product classification config not found: {cfg_path}")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return ProductClassificationConfig.model_validate(raw)


def suggest_pieces_per_set_from_name(name: str) -> int | None:
    """Extract an unconfirmed ``pieces_per_set`` suggestion from a product name.

    Matches patterns such as ``"4件套"`` (2..100) and ``"（2）"`` / ``"（6）"`` (2..24).
    Returns ``None`` when no multi-piece set pattern is found.
    """
    m = _SET_JIANTAO_RE.search(name)
    if m:
        val = int(m.group(1))
        if 2 <= val <= 100:
            return val
    m = _SET_PAREN_RE.search(name)
    if m:
        val = int(m.group(1))
        if 2 <= val <= 24:
            return val
    return None


def extract_spec_from_name(name: str) -> str | None:
    """Extract size/volume/count spec text (never used as UoM) from a product name."""
    m = _SPEC_SUFFIX_RE.search(name)
    if m:
        return m.group(1)
    m = _SPEC_INLINE_RE.search(name)
    if m:
        return m.group(1)
    return None


def _validate_sku_code(sku: str) -> str:
    cleaned = sku.strip()
    if not cleaned or not _VALID_SKU_RE.match(cleaned):
        raise ProductError(
            f"Invalid SKU code {sku!r}. SKUs must be stable ASCII codes like "
            "'TW-0001' or 'ZBF-0001' (never use product names as SKUs)."
        )
    return cleaned


# ---------------------------------------------------------------------------
# Service DTOs
# ---------------------------------------------------------------------------


class ProductDTO(BaseModel):
    sku: str
    name: str
    brand: str
    category: str
    spec: str | None = None
    unit_of_measure: str = "个"
    pieces_per_set: int = 1
    pieces_per_set_confirmed: bool = True
    status: str = ProductStatus.ACTIVE.value
    is_inventory_tracked: bool = True
    cost: float | None = None
    price: float = 0.0
    default_piece_price: float | None = None
    lead_time_days: float | None = None
    pack_size: int = 1
    moq: int = 1
    successor_of: str | None = None
    is_active: bool = True
    is_purchasable: bool = True
    is_sellable: bool = True
    bundle_type: str = BundleType.NONE.value
    is_synthetic: bool = False
    note: str | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ProductDTO:
        return cls(
            sku=str(row["sku"]),
            name=str(row["name"]),
            brand=str(row["brand"]),
            category=str(row["category"]),
            spec=row["spec"],
            unit_of_measure=str(row["unit_of_measure"]),
            pieces_per_set=int(row["pieces_per_set"]),
            pieces_per_set_confirmed=bool(row["pieces_per_set_confirmed"]),
            status=str(row["status"]),
            is_inventory_tracked=bool(row["is_inventory_tracked"]),
            cost=None if row["cost"] is None else float(row["cost"]),
            price=float(row["price"]),
            default_piece_price=(
                None if row["default_piece_price"] is None else float(row["default_piece_price"])
            ),
            lead_time_days=(
                None if row["lead_time_days"] is None else float(row["lead_time_days"])
            ),
            pack_size=int(row["pack_size"]),
            moq=int(row["moq"]),
            successor_of=row["successor_of"],
            is_active=bool(row["is_active"]),
            is_purchasable=bool(row["is_purchasable"]),
            is_sellable=bool(row["is_sellable"]),
            bundle_type=str(row["bundle_type"]),
            is_synthetic=bool(row["is_synthetic"]),
            note=row["note"] if "note" in row.keys() else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


class AliasDTO(BaseModel):
    raw_code: str
    sku: str
    source_system: str
    alias_unit: str
    status: str
    note: str | None = None
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> AliasDTO:
        return cls(
            raw_code=str(row["raw_code"]),
            sku=str(row["sku"]),
            source_system=str(row["source_system"]),
            alias_unit=str(row["alias_unit"]),
            status=str(row["status"]),
            note=row["note"],
            updated_at=str(row["updated_at"]),
        )


class RebaseResult(BaseModel):
    sku: str
    store_id: str
    ref_id: str
    old_unit_of_measure: str
    new_unit_of_measure: str
    old_pieces_per_set: int
    new_pieces_per_set: int
    old_sellable_base_qty: int
    new_sellable_base_qty: int
    sellable_adjustment_base_qty: int
    sellable_ledger_event_id: str | None = None
    old_damaged_base_qty: int
    new_damaged_base_qty: int
    damaged_adjustment_base_qty: int
    damaged_ledger_event_id: str | None = None
    note: str


class UnitDecisionItem(BaseModel):
    sku: str
    name: str
    brand: str
    category: str
    proposed_unit_of_measure: str
    proposed_pieces_per_set: int
    pieces_per_set_confirmed: bool
    fractional_quantities: list[float]
    pos_row_count: int
    reason: str


class UnconfirmedSetItem(BaseModel):
    sku: str
    name: str
    brand: str
    category: str
    suggested_pieces_per_set: int
    has_fractional_pos_history: bool
    fractional_quantities: list[float]
    pos_aliases: list[str]


class PendingAliasCandidate(BaseModel):
    raw_code: str
    sku: str
    candidate_sku: str
    candidate_name: str
    reason: str


class SeedCatalogReport(BaseModel):
    total_pos_rows: int
    unique_pos_item_names: int
    total_skus: int
    active_skus: int
    discontinued_skus: int
    tracked_skus: int
    untracked_skus: int
    counts_by_brand: dict[str, int]
    counts_by_category: dict[str, int]
    confirmed_alias_count: int
    pending_alias_count: int
    confirmed_multi_alias_merges: int
    discontinued_pack_skus: list[dict[str, str]]
    needs_unit_decision: list[UnitDecisionItem]
    unconfirmed_set_products: list[UnconfirmedSetItem]
    pending_alias_candidates: list[PendingAliasCandidate]
    scoped_shortage_rows: list[dict[str, Any]]
    output_excel_path: str | None = None


# ---------------------------------------------------------------------------
# ProductService
# ---------------------------------------------------------------------------


class ProductService:
    """Manages IMS product master, barcodes, POS aliases, unit re-basing, and seeding."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        config: AppConfig | None = None,
        classification: ProductClassificationConfig | None = None,
    ) -> None:
        self.store = store
        self.config = config if config is not None else load_config()
        if classification is not None:
            self.classification = classification
        else:
            cls_path = self.config.paths.product_classification_path
            self.classification = load_product_classification(
                cls_path if cls_path.exists() else None
            )
        self.tz_name = self.config.ims.timezone or DEFAULT_TIMEZONE
        self.default_store_id = self.config.ims.default_store_id

    # --- Helpers ---

    def brand_label(self, brand: str) -> str:
        return self.classification.brand_label(brand)

    def category_label(self, category: str) -> str:
        return self.classification.category_label(category)

    def generate_next_sku(
        self,
        brand: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> str:
        """Generate the next sequential prefixed SKU for ``brand`` (e.g. ``TW-0001``)."""
        norm_brand = self.classification.normalize_brand_code(brand)
        prefix = self.classification.sku_prefix_for(norm_brand)
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")

        def _query(c: sqlite3.Connection) -> int:
            rows = c.execute(
                "SELECT sku FROM products WHERE sku LIKE ?",
                (f"{prefix}-%",),
            ).fetchall()
            max_seq = 0
            for r in rows:
                m = pattern.match(str(r["sku"]))
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
            return max_seq

        if conn is not None:
            next_seq = _query(conn) + 1
        else:
            with self.store.read_connection() as c:
                next_seq = _query(c) + 1
        return f"{prefix}-{next_seq:04d}"

    def _get_product_conn(self, conn: sqlite3.Connection, sku: str) -> ProductDTO:
        row = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            raise ProductNotFoundError(f"Product SKU not found: {sku!r}")
        return ProductDTO.from_row(row)

    def has_ledger_entries(self, sku: str, *, conn: sqlite3.Connection | None = None) -> bool:
        """Return True if ``sku`` has at least one row in ``inventory_ledger``."""

        def _check(c: sqlite3.Connection) -> bool:
            row = c.execute(
                "SELECT 1 FROM inventory_ledger WHERE sku = ? LIMIT 1", (sku,)
            ).fetchone()
            return row is not None

        if conn is not None:
            return _check(conn)
        with self.store.read_connection() as c:
            return _check(c)

    def has_transactions(self, sku: str, *, conn: sqlite3.Connection | None = None) -> bool:
        """Return True if ``sku`` is referenced by any operational transaction table."""

        def _check(c: sqlite3.Connection) -> bool:
            for table in ("inventory_ledger", "sales", "stocktake_lines", "purchase_orders"):
                row = c.execute(f"SELECT 1 FROM {table} WHERE sku = ? LIMIT 1", (sku,)).fetchone()
                if row is not None:
                    return True
            return False

        if conn is not None:
            return _check(conn)
        with self.store.read_connection() as c:
            return _check(c)

    # --- CRUD ---

    def create_product(
        self,
        *,
        name: str,
        sku: str | None = None,
        brand: str = "Tupperware",
        category: str = "uncategorized",
        spec: str | None = None,
        unit_of_measure: str = "个",
        pieces_per_set: int = 1,
        pieces_per_set_confirmed: bool | None = None,
        status: str = ProductStatus.ACTIVE.value,
        is_inventory_tracked: bool = True,
        cost: float | None = None,
        price: float = 0.0,
        default_piece_price: float | None = None,
        lead_time_days: float | None = None,
        pack_size: int = 1,
        moq: int = 1,
        successor_of: str | None = None,
        is_purchasable: bool = True,
        is_sellable: bool = True,
        bundle_type: str = BundleType.NONE.value,
        is_synthetic: bool = False,
        note: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> ProductDTO:
        """Create a product row in SQLite with validated status, SKU, and defaults."""
        clean_name = name.strip()
        if not clean_name:
            raise ProductError("Product name cannot be empty.")
        norm_brand = self.classification.normalize_brand_code(brand)
        clean_uom = unit_of_measure.strip()
        _validate_unit_and_set_size(clean_uom, int(pieces_per_set))
        if status not in {e.value for e in ProductStatus}:
            raise ProductError(f"Invalid product status: {status!r}")
        if bundle_type not in {e.value for e in BundleType}:
            raise ProductError(f"Invalid bundle_type: {bundle_type!r}")
        if price < 0:
            raise ProductError(f"price must be >= 0, got {price}")
        if cost is not None and cost < 0:
            raise ProductError(f"cost must be >= 0, got {cost}")
        if default_piece_price is not None and default_piece_price < 0:
            raise ProductError(f"default_piece_price must be >= 0, got {default_piece_price}")

        clean_note = None if note is None or not str(note).strip() else str(note).strip()
        confirmed = (
            bool(pieces_per_set_confirmed)
            if pieces_per_set_confirmed is not None
            else (pieces_per_set == 1)
        )
        is_active = int(status == ProductStatus.ACTIVE.value)
        ts = now_local_iso(self.tz_name)

        def _insert(c: sqlite3.Connection) -> ProductDTO:
            final_sku = (
                _validate_sku_code(sku)
                if sku is not None
                else self.generate_next_sku(norm_brand, conn=c)
            )
            try:
                c.execute(
                    """
                    INSERT INTO products (
                        sku, name, brand, category, spec, unit_of_measure,
                        pieces_per_set, pieces_per_set_confirmed, status,
                        is_inventory_tracked, cost, price, default_piece_price,
                        lead_time_days, pack_size, moq, successor_of,
                        is_active, is_purchasable, is_sellable, bundle_type,
                        is_synthetic, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        final_sku,
                        clean_name,
                        norm_brand,
                        category.strip() or "uncategorized",
                        None if spec is None or not str(spec).strip() else str(spec).strip(),
                        clean_uom,
                        int(pieces_per_set),
                        int(confirmed),
                        status,
                        int(bool(is_inventory_tracked)),
                        cost,
                        float(price),
                        default_piece_price,
                        lead_time_days,
                        int(pack_size),
                        int(moq),
                        successor_of,
                        is_active,
                        int(bool(is_purchasable)),
                        int(bool(is_sellable)),
                        bundle_type,
                        int(bool(is_synthetic)),
                        clean_note,
                        ts,
                        ts,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateSKUError(f"Product SKU already exists: {final_sku!r}") from exc
            return self._get_product_conn(c, final_sku)

        if conn is not None:
            return _insert(conn)
        with self.store.transaction() as c:
            return _insert(c)

    def get_product(self, sku: str) -> ProductDTO:
        with self.store.read_connection() as conn:
            return self._get_product_conn(conn, sku)

    def list_products(
        self,
        *,
        brand: str | None = None,
        category: str | None = None,
        status: str | None = None,
        is_inventory_tracked: bool | None = None,
        only_unconfirmed_sets: bool = False,
    ) -> list[ProductDTO]:
        clauses: list[str] = []
        params: list[Any] = []
        if brand is not None:
            clauses.append("brand = ?")
            params.append(self.classification.normalize_brand_code(brand))
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if is_inventory_tracked is not None:
            clauses.append("is_inventory_tracked = ?")
            params.append(int(bool(is_inventory_tracked)))
        if only_unconfirmed_sets:
            clauses.append("pieces_per_set_confirmed = 0")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM products {where} ORDER BY brand, sku"
        with self.store.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [ProductDTO.from_row(r) for r in rows]

    def search_products(
        self,
        query: str,
        *,
        include_inactive: bool = False,
        include_untracked: bool = True,
        limit: int = 50,
    ) -> list[ProductDTO]:
        """Fast lookup by SKU, name, brand, spec, barcode, or confirmed POS alias."""
        q = query.strip()
        if not q:
            return self.list_products(
                status=None if include_inactive else ProductStatus.ACTIVE.value,
                is_inventory_tracked=None if include_untracked else True,
            )[:limit]

        like = f"%{q}%"
        filters = [
            """(
                p.sku LIKE ? COLLATE NOCASE
                OR p.name LIKE ? COLLATE NOCASE
                OR p.brand LIKE ? COLLATE NOCASE
                OR p.category LIKE ? COLLATE NOCASE
                OR COALESCE(p.spec, '') LIKE ? COLLATE NOCASE
                OR EXISTS (
                    SELECT 1 FROM product_barcodes b
                    WHERE b.sku = p.sku AND b.barcode LIKE ? COLLATE NOCASE
                )
                OR EXISTS (
                    SELECT 1 FROM sku_mapping m
                    WHERE m.sku = p.sku
                      AND m.status = 'confirmed'
                      AND m.raw_code LIKE ? COLLATE NOCASE
                )
            )"""
        ]
        params: list[Any] = [like, like, like, like, like, like, like]
        if not include_inactive:
            filters.append("p.status = 'active'")
        if not include_untracked:
            filters.append("p.is_inventory_tracked = 1")

        sql = f"""
            SELECT p.*
            FROM products p
            WHERE {' AND '.join(filters)}
            ORDER BY
                CASE WHEN LOWER(p.sku) = LOWER(?) THEN 0
                     WHEN LOWER(p.name) = LOWER(?) THEN 1
                     WHEN p.name LIKE ? COLLATE NOCASE THEN 2
                     ELSE 3 END,
                p.sku
            LIMIT ?
        """
        params.extend([q, q, f"{q}%", int(limit)])
        with self.store.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [ProductDTO.from_row(r) for r in rows]

    def update_product(
        self,
        sku: str,
        *,
        new_sku: str | None = None,
        name: Any = _UNSET,
        brand: Any = _UNSET,
        category: Any = _UNSET,
        spec: Any = _UNSET,
        unit_of_measure: Any = _UNSET,
        pieces_per_set: Any = _UNSET,
        pieces_per_set_confirmed: Any = _UNSET,
        status: Any = _UNSET,
        is_inventory_tracked: Any = _UNSET,
        cost: Any = _UNSET,
        price: Any = _UNSET,
        default_piece_price: Any = _UNSET,
        lead_time_days: Any = _UNSET,
        pack_size: Any = _UNSET,
        moq: Any = _UNSET,
        successor_of: Any = _UNSET,
        is_purchasable: Any = _UNSET,
        is_sellable: Any = _UNSET,
        bundle_type: Any = _UNSET,
        note: Any = _UNSET,
    ) -> ProductDTO:
        """Update product fields, locking unit/set fields once ANY transaction exists."""
        with self.store.transaction() as conn:
            current = self._get_product_conn(conn, sku)
            # I1 Fix 3: lock sku, pieces_per_set, unit_of_measure once ANY transaction exists
            # (inventory_ledger, sales, purchase_orders, or stocktake_lines incl. drafts).
            locked = self.has_transactions(sku, conn=conn)

            if new_sku is not None and new_sku.strip() != sku:
                if locked:
                    raise ProductLockedError(
                        f"Cannot rename SKU {sku!r} after ledger/transaction records exist."
                    )
                validated_new_sku = _validate_sku_code(new_sku)
            else:
                validated_new_sku = None

            if unit_of_measure is not _UNSET and str(unit_of_measure).strip() != current.unit_of_measure:
                if locked:
                    raise ProductLockedError(
                        f"Cannot directly change unit_of_measure for {sku!r} after "
                        "transactions exist; use rebase_product_units() instead."
                    )

            if pieces_per_set is not _UNSET and int(pieces_per_set) != current.pieces_per_set:
                if locked:
                    raise ProductLockedError(
                        f"Cannot directly change pieces_per_set for {sku!r} after "
                        "transactions exist; use rebase_product_units() instead."
                    )

            # I1 Fix 4: enforce weight/volume UoM requires pieces_per_set == 1 on resulting state
            eff_uom = (
                str(unit_of_measure).strip()
                if unit_of_measure is not _UNSET
                else current.unit_of_measure
            )
            eff_pps = (
                int(pieces_per_set) if pieces_per_set is not _UNSET else current.pieces_per_set
            )
            _validate_unit_and_set_size(eff_uom, eff_pps)

            updates: dict[str, Any] = {}
            if validated_new_sku is not None:
                updates["sku"] = validated_new_sku
            if name is not _UNSET:
                clean_name = str(name).strip()
                if not clean_name:
                    raise ProductError("Product name cannot be empty.")
                updates["name"] = clean_name
            if brand is not _UNSET:
                updates["brand"] = self.classification.normalize_brand_code(str(brand))
            if category is not _UNSET:
                updates["category"] = str(category).strip() or "uncategorized"
            if spec is not _UNSET:
                updates["spec"] = None if spec is None or not str(spec).strip() else str(spec).strip()
            if unit_of_measure is not _UNSET:
                updates["unit_of_measure"] = eff_uom
            if pieces_per_set is not _UNSET:
                updates["pieces_per_set"] = eff_pps
            if pieces_per_set_confirmed is not _UNSET:
                updates["pieces_per_set_confirmed"] = int(bool(pieces_per_set_confirmed))
            if status is not _UNSET:
                if status not in {e.value for e in ProductStatus}:
                    raise ProductError(f"Invalid product status: {status!r}")
                updates["status"] = status
                updates["is_active"] = int(status == ProductStatus.ACTIVE.value)
            if is_inventory_tracked is not _UNSET:
                if locked and not bool(is_inventory_tracked):
                    raise ProductLockedError(
                        f"Cannot disable inventory tracking for {sku!r} after transactions exist."
                    )
                updates["is_inventory_tracked"] = int(bool(is_inventory_tracked))
            if cost is not _UNSET:
                if cost is not None and float(cost) < 0:
                    raise ProductError(f"cost must be >= 0, got {cost}")
                updates["cost"] = None if cost is None else float(cost)
            if price is not _UNSET:
                if float(price) < 0:
                    raise ProductError(f"price must be >= 0, got {price}")
                updates["price"] = float(price)
            if default_piece_price is not _UNSET:
                if default_piece_price is not None and float(default_piece_price) < 0:
                    raise ProductError(f"default_piece_price must be >= 0, got {default_piece_price}")
                updates["default_piece_price"] = (
                    None if default_piece_price is None else float(default_piece_price)
                )
            if lead_time_days is not _UNSET:
                updates["lead_time_days"] = None if lead_time_days is None else float(lead_time_days)
            if pack_size is not _UNSET:
                updates["pack_size"] = int(pack_size)
            if moq is not _UNSET:
                updates["moq"] = int(moq)
            if successor_of is not _UNSET:
                updates["successor_of"] = successor_of
            if is_purchasable is not _UNSET:
                updates["is_purchasable"] = int(bool(is_purchasable))
            if is_sellable is not _UNSET:
                updates["is_sellable"] = int(bool(is_sellable))
            if bundle_type is not _UNSET:
                if bundle_type not in {e.value for e in BundleType}:
                    raise ProductError(f"Invalid bundle_type: {bundle_type!r}")
                updates["bundle_type"] = bundle_type
            if note is not _UNSET:
                updates["note"] = None if note is None or not str(note).strip() else str(note).strip()

            if not updates:
                return current

            updates["updated_at"] = now_local_iso(self.tz_name)
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            params = [*updates.values(), sku]
            try:
                conn.execute(f"UPDATE products SET {set_clause} WHERE sku = ?", params)
            except sqlite3.IntegrityError as exc:
                raise DuplicateSKUError(f"SKU update conflict: {exc}") from exc

            target_sku = validated_new_sku or sku
            return self._get_product_conn(conn, target_sku)

    def confirm_pieces_per_set(
        self,
        sku: str,
        *,
        pieces_per_set: int | None = None,
    ) -> ProductDTO:
        """Confirm ``pieces_per_set`` so the SKU is eligible for stock movements."""
        kwargs: dict[str, Any] = {"pieces_per_set_confirmed": True}
        if pieces_per_set is not None:
            kwargs["pieces_per_set"] = int(pieces_per_set)
        return self.update_product(sku, **kwargs)

    def assert_ready_for_stock_movement(
        self,
        sku: str,
        *,
        allow_inactive: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> ProductDTO:
        """Gate required before ANY stock movement (including opening stocktake)."""
        if conn is not None:
            prod = self._get_product_conn(conn, sku)
        else:
            prod = self.get_product(sku)

        if not prod.is_inventory_tracked:
            raise UntrackedProductError(
                f"Product {sku!r} ({prod.name}) is not inventory-tracked (is_inventory_tracked=0)."
            )
        if not allow_inactive and prod.status != ProductStatus.ACTIVE.value:
            raise InactiveProductError(
                f"Product {sku!r} ({prod.name}) has status={prod.status!r} and cannot accept stock movements."
            )
        if not prod.pieces_per_set_confirmed:
            raise UnconfirmedSetSizeError(
                f"Product {sku!r} ({prod.name}) has unconfirmed pieces_per_set={prod.pieces_per_set}. "
                "Confirm pieces_per_set before posting any stock movement."
            )
        return prod

    def rebase_product_units(
        self,
        sku: str,
        *,
        new_unit_of_measure: str,
        new_pieces_per_set: int,
        new_sellable_base_qty: int,
        new_damaged_base_qty: int,
        note: str,
        store_id: str | None = None,
        operator: str | None = None,
    ) -> RebaseResult:
        """Explicitly change ``unit_of_measure`` / ``pieces_per_set`` after transactions exist.

        I1 Fixes 1, 2 & 4:
        - No automatic quantity inference: caller MUST pass explicit target quantities
          in the new base unit for BOTH ``sellable`` and ``damaged`` stock (what the
          owner physically holds now), plus a required non-empty ``note``.
        - Atomically updates the product master and posts a separate traceable
          ``manual_adjustment`` entry per ``stock_status`` whose quantity changes,
          sharing one ``ref_id`` inside the same SQLite transaction.
        """
        clean_note = note.strip()
        if not clean_note:
            raise ProductError("A non-empty note is required for rebase_product_units().")
        clean_uom = new_unit_of_measure.strip()
        _validate_unit_and_set_size(clean_uom, int(new_pieces_per_set))

        if isinstance(new_sellable_base_qty, bool) or not isinstance(new_sellable_base_qty, int):
            raise ProductError("new_sellable_base_qty must be an integer.")
        if isinstance(new_damaged_base_qty, bool) or not isinstance(new_damaged_base_qty, int):
            raise ProductError("new_damaged_base_qty must be an integer.")
        if new_sellable_base_qty < 0:
            raise ProductError(
                f"new_sellable_base_qty must be >= 0, got {new_sellable_base_qty}"
            )
        if new_damaged_base_qty < 0:
            raise ProductError(
                f"new_damaged_base_qty must be >= 0, got {new_damaged_base_qty}"
            )

        target_store = store_id or self.default_store_id
        ts = now_local_iso(self.tz_name)
        ref_id = f"REBASE-{sku}-{uuid.uuid4().hex[:8].upper()}"

        with self.store.transaction() as conn:
            current = self._get_product_conn(conn, sku)
            bal_rows = conn.execute(
                """
                SELECT stock_status, COALESCE(SUM(quantity_change), 0) AS qty
                FROM inventory_ledger
                WHERE store_id = ? AND sku = ?
                GROUP BY stock_status
                """,
                (target_store, sku),
            ).fetchall()
            balances = {str(r["stock_status"]): int(r["qty"]) for r in bal_rows}
            old_sellable = balances.get(StockStatus.SELLABLE.value, 0)
            old_damaged = balances.get(StockStatus.DAMAGED.value, 0)

            sellable_delta = new_sellable_base_qty - old_sellable
            damaged_delta = new_damaged_base_qty - old_damaged

            conn.execute(
                """
                UPDATE products
                SET unit_of_measure = ?,
                    pieces_per_set = ?,
                    pieces_per_set_confirmed = 1,
                    updated_at = ?
                WHERE sku = ?
                """,
                (clean_uom, int(new_pieces_per_set), ts, sku),
            )

            def _post_adj(stock_status_val: str, delta: int) -> str | None:
                if delta == 0:
                    return None
                ev_id = f"REBASE-{uuid.uuid4().hex[:12].upper()}"
                full_note = (
                    f"REBASE {stock_status_val} "
                    f"({current.unit_of_measure}/{current.pieces_per_set} -> "
                    f"{clean_uom}/{new_pieces_per_set}): {clean_note}"
                )
                conn.execute(
                    """
                    INSERT INTO inventory_ledger (
                        event_id, timestamp, store_id, sku, quantity_change,
                        reason, stock_status, expiry_date, operator, ref_id,
                        note, source, import_batch_id, is_synthetic
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                    """,
                    (
                        ev_id,
                        ts,
                        target_store,
                        sku,
                        int(delta),
                        MovementReason.MANUAL_ADJUSTMENT.value,
                        stock_status_val,
                        operator,
                        ref_id,
                        full_note,
                        RecordSource.SYSTEM.value,
                    ),
                )
                return ev_id

            sellable_event_id = _post_adj(StockStatus.SELLABLE.value, sellable_delta)
            damaged_event_id = _post_adj(StockStatus.DAMAGED.value, damaged_delta)

        return RebaseResult(
            sku=sku,
            store_id=target_store,
            ref_id=ref_id,
            old_unit_of_measure=current.unit_of_measure,
            new_unit_of_measure=clean_uom,
            old_pieces_per_set=current.pieces_per_set,
            new_pieces_per_set=int(new_pieces_per_set),
            old_sellable_base_qty=old_sellable,
            new_sellable_base_qty=new_sellable_base_qty,
            sellable_adjustment_base_qty=sellable_delta,
            sellable_ledger_event_id=sellable_event_id,
            old_damaged_base_qty=old_damaged,
            new_damaged_base_qty=new_damaged_base_qty,
            damaged_adjustment_base_qty=damaged_delta,
            damaged_ledger_event_id=damaged_event_id,
            note=clean_note,
        )

    def merge_duplicate_sku(
        self,
        *,
        kept_sku: str,
        merged_sku: str,
        note: str | None = None,
    ) -> ProductDTO:
        """Merge a duplicate SKU into ``kept_sku`` without leaving two active SKUs.

        Transfers barcodes and POS aliases from ``merged_sku`` onto ``kept_sku`` as
        ``status='confirmed'``, adds ``merged_sku``'s name as a confirmed alias of
        ``kept_sku``, and marks ``merged_sku`` ``status='discontinued'`` with a note
        pointing to ``kept_sku`` (Section 2.2).
        """
        if kept_sku == merged_sku:
            raise ProductError("kept_sku and merged_sku must be distinct.")
        ts = now_local_iso(self.tz_name)
        with self.store.transaction() as conn:
            kept = self._get_product_conn(conn, kept_sku)
            merged = self._get_product_conn(conn, merged_sku)
            if self.has_transactions(merged_sku, conn=conn):
                raise ProductLockedError(
                    f"Cannot merge {merged_sku!r} after transactions already exist on it."
                )

            # Re-point barcodes to kept_sku
            conn.execute(
                "UPDATE product_barcodes SET sku = ?, is_primary = 0 WHERE sku = ?",
                (kept.sku, merged.sku),
            )
            # Re-point existing sku_mapping rows from merged_sku to kept_sku (confirmed)
            conn.execute(
                """
                UPDATE sku_mapping
                SET sku = ?, status = 'confirmed', updated_at = ?
                WHERE sku = ?
                """,
                (kept.sku, ts, merged.sku),
            )
            # Remove stale pending merge-candidate rows pointing to either SKU for merged.name
            conn.execute(
                """
                DELETE FROM sku_mapping
                WHERE raw_code = ? AND source_system = 'pos_merge_candidate'
                """,
                (merged.name,),
            )
            # Ensure merged product's name is a confirmed POS alias of kept_sku
            self.add_alias(
                raw_code=merged.name,
                sku=kept.sku,
                source_system="pos",
                alias_unit=AliasUnit.BASE.value,
                status=MappingStatus.CONFIRMED.value,
                note=f"merged from {merged.sku}",
                conn=conn,
            )
            merge_note = f"merged into {kept.sku}"
            if note and note.strip():
                merge_note = f"{merge_note}; {note.strip()}"
            conn.execute(
                """
                UPDATE products
                SET status = 'discontinued', is_active = 0, note = ?, updated_at = ?
                WHERE sku = ?
                """,
                (merge_note, ts, merged.sku),
            )
            return self._get_product_conn(conn, kept.sku)

    # --- Barcodes & Aliases ---

    def add_barcode(
        self,
        sku: str,
        barcode: str,
        *,
        is_primary: bool = False,
    ) -> None:
        clean_bc = barcode.strip()
        if not clean_bc:
            raise ProductError("Barcode cannot be empty.")
        with self.store.transaction() as conn:
            self._get_product_conn(conn, sku)
            if is_primary:
                conn.execute(
                    "UPDATE product_barcodes SET is_primary = 0 WHERE sku = ?",
                    (sku,),
                )
            try:
                conn.execute(
                    """
                    INSERT INTO product_barcodes (barcode, sku, is_primary, is_synthetic)
                    VALUES (?, ?, ?, 0)
                    """,
                    (clean_bc, sku, int(bool(is_primary))),
                )
            except sqlite3.IntegrityError as exc:
                raise ProductError(f"Barcode {clean_bc!r} is already assigned.") from exc

    def list_barcodes(self, sku: str) -> list[dict[str, Any]]:
        with self.store.read_connection() as conn:
            rows = conn.execute(
                "SELECT barcode, sku, is_primary FROM product_barcodes WHERE sku = ? ORDER BY is_primary DESC, barcode",
                (sku,),
            ).fetchall()
        return [
            {"barcode": str(r["barcode"]), "sku": str(r["sku"]), "is_primary": bool(r["is_primary"])}
            for r in rows
        ]

    def add_alias(
        self,
        raw_code: str,
        sku: str,
        *,
        source_system: str = "pos",
        alias_unit: str = AliasUnit.BASE.value,
        status: str = MappingStatus.PENDING.value,
        note: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> AliasDTO:
        """Register a ``sku_mapping`` alias carrying ``alias_unit`` and ``status``."""
        clean_raw = raw_code.strip()
        if not clean_raw:
            raise ProductError("raw_code cannot be empty.")
        if alias_unit not in {e.value for e in AliasUnit}:
            raise ProductError(f"Invalid alias_unit: {alias_unit!r}")
        if status not in {e.value for e in MappingStatus}:
            raise ProductError(f"Invalid mapping status: {status!r}")
        ts = now_local_iso(self.tz_name)

        def _upsert(c: sqlite3.Connection) -> AliasDTO:
            self._get_product_conn(c, sku)
            c.execute(
                """
                INSERT INTO sku_mapping (raw_code, sku, source_system, alias_unit, status, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(raw_code, source_system) DO UPDATE SET
                    sku = excluded.sku,
                    alias_unit = excluded.alias_unit,
                    status = excluded.status,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (clean_raw, sku, source_system.strip(), alias_unit, status, note, ts),
            )
            row = c.execute(
                "SELECT * FROM sku_mapping WHERE raw_code = ? AND source_system = ?",
                (clean_raw, source_system.strip()),
            ).fetchone()
            assert row is not None
            return AliasDTO.from_row(row)

        if conn is not None:
            return _upsert(conn)
        with self.store.transaction() as c:
            return _upsert(c)

    def confirm_alias(
        self,
        raw_code: str,
        *,
        source_system: str = "pos",
        alias_unit: str | None = None,
        note: str | None = None,
    ) -> AliasDTO:
        ts = now_local_iso(self.tz_name)
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sku_mapping WHERE raw_code = ? AND source_system = ?",
                (raw_code.strip(), source_system.strip()),
            ).fetchone()
            if row is None:
                raise ProductNotFoundError(
                    f"Alias ({raw_code!r}, {source_system!r}) not found."
                )
            unit_val = alias_unit if alias_unit is not None else str(row["alias_unit"])
            if unit_val not in {e.value for e in AliasUnit}:
                raise ProductError(f"Invalid alias_unit: {unit_val!r}")
            note_val = note if note is not None else row["note"]
            conn.execute(
                """
                UPDATE sku_mapping
                SET status = 'confirmed', alias_unit = ?, note = ?, updated_at = ?
                WHERE raw_code = ? AND source_system = ?
                """,
                (unit_val, note_val, ts, raw_code.strip(), source_system.strip()),
            )
            updated = conn.execute(
                "SELECT * FROM sku_mapping WHERE raw_code = ? AND source_system = ?",
                (raw_code.strip(), source_system.strip()),
            ).fetchone()
            assert updated is not None
            return AliasDTO.from_row(updated)

    def reject_alias(
        self,
        raw_code: str,
        *,
        source_system: str = "pos",
        note: str | None = None,
    ) -> AliasDTO:
        ts = now_local_iso(self.tz_name)
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sku_mapping WHERE raw_code = ? AND source_system = ?",
                (raw_code.strip(), source_system.strip()),
            ).fetchone()
            if row is None:
                raise ProductNotFoundError(
                    f"Alias ({raw_code!r}, {source_system!r}) not found."
                )
            note_val = note if note is not None else row["note"]
            conn.execute(
                """
                UPDATE sku_mapping
                SET status = 'rejected', note = ?, updated_at = ?
                WHERE raw_code = ? AND source_system = ?
                """,
                (note_val, ts, raw_code.strip(), source_system.strip()),
            )
            updated = conn.execute(
                "SELECT * FROM sku_mapping WHERE raw_code = ? AND source_system = ?",
                (raw_code.strip(), source_system.strip()),
            ).fetchone()
            assert updated is not None
            return AliasDTO.from_row(updated)

    def list_aliases(
        self,
        *,
        sku: str | None = None,
        status: str | None = None,
        source_system: str | None = None,
    ) -> list[AliasDTO]:
        clauses: list[str] = []
        params: list[Any] = []
        if sku is not None:
            clauses.append("sku = ?")
            params.append(sku)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if source_system is not None:
            clauses.append("source_system = ?")
            params.append(source_system)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.store.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM sku_mapping {where} ORDER BY sku, source_system, raw_code",
                params,
            ).fetchall()
        return [AliasDTO.from_row(r) for r in rows]

    def resolve_alias(
        self,
        raw_code: str,
        *,
        source_system: str = "pos",
    ) -> tuple[ProductDTO, AliasUnit] | None:
        """Resolve a ``raw_code`` ONLY when ``status == 'confirmed'``."""
        with self.store.read_connection() as conn:
            row = conn.execute(
                """
                SELECT m.alias_unit, p.*
                FROM sku_mapping m
                JOIN products p ON p.sku = m.sku
                WHERE m.raw_code = ?
                  AND m.source_system = ?
                  AND m.status = 'confirmed'
                """,
                (raw_code.strip(), source_system.strip()),
            ).fetchone()
            if row is None:
                return None
            return ProductDTO.from_row(row), AliasUnit(str(row["alias_unit"]))

    def alias_quantity_to_base_int(
        self,
        raw_code: str,
        quantity: int | float | str | Decimal,
        *,
        source_system: str = "pos",
    ) -> tuple[ProductDTO, int]:
        """Resolve a confirmed alias and convert its entered quantity to INTEGER base units.

        Example (Section 3.3):
        - ``小鲜侣单瓶`` (``alias_unit='piece'``) qty ``1`` -> ``1`` piece.
        - ``小鲜侣`` (``alias_unit='set'``) qty ``1`` -> ``4`` pieces.
        """
        resolved = self.resolve_alias(raw_code, source_system=source_system)
        if resolved is None:
            raise ProductNotFoundError(
                f"No confirmed alias found for ({raw_code!r}, source_system={source_system!r})."
            )
        product, alias_unit = resolved
        base_qty = to_base_int(
            quantity,
            product.unit_of_measure,
            pieces_per_set=product.pieces_per_set,
            entry_unit=alias_unit.value,
        )
        return product, base_qty

    # --- Template / Excel import ---

    def import_products_from_excel(
        self,
        file_path: Path | str,
        *,
        sheet_name: str | int | None = None,
        column_mapping_path: Path | str | None = None,
        on_existing: Literal["error", "skip"] = "error",
    ) -> list[ProductDTO]:
        """Import products from ``products.xlsx`` / ``.csv`` into SQLite.

        Applies brand/category/UoM config defaults, generates stable prefixed SKUs
        when ``sku`` is blank, and pre-fills unconfirmed ``pieces_per_set``
        suggestions from names when not explicitly supplied.
        """
        path = Path(file_path)
        if not path.exists():
            raise FileImportError(f"Products file not found: {path}")

        suffix = path.suffix.lower()
        if suffix == ".csv":
            raw_df = pd.read_csv(path)
        elif suffix in (".xlsx", ".xls"):
            with pd.ExcelFile(path) as xl:
                chosen_sheet = (
                    sheet_name
                    if sheet_name is not None
                    else ("data" if "data" in xl.sheet_names else xl.sheet_names[0])
                )
            raw_df = pd.read_excel(path, sheet_name=chosen_sheet)
        else:
            raise FileImportError(f"Unsupported products file extension: {suffix}")

        raw_df.columns = [str(c).strip() for c in raw_df.columns]
        col_map_all = load_column_mapping(column_mapping_path) if column_mapping_path else {}
        col_map = col_map_all.get("products", {})
        if col_map:
            raw_df = raw_df.rename(columns={k: v for k, v in col_map.items() if k in raw_df.columns})

        if "name" not in raw_df.columns:
            raise FileImportError(
                f"Products file '{path.name}' is missing required column 'name'."
            )

        def _opt_str(val: Any) -> str | None:
            if val is None or pd.isna(val):
                return None
            txt = str(val).strip()
            return txt if txt else None

        def _opt_bool(val: Any, default: bool) -> bool:
            if val is None or pd.isna(val):
                return default
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)) and val in (0, 1):
                return bool(int(val))
            txt = str(val).strip().lower()
            if txt in ("true", "1", "yes", "y", "是"):
                return True
            if txt in ("false", "0", "no", "n", "否"):
                return False
            raise FileImportError(f"Invalid boolean value in products import: {val!r}")

        def _opt_float(val: Any, default: float | None = None) -> float | None:
            if val is None or pd.isna(val) or str(val).strip() == "":
                return default
            return float(val)

        created: list[ProductDTO] = []
        with self.store.transaction() as conn:
            for _, row in raw_df.iterrows():
                name = _opt_str(row.get("name"))
                if not name:
                    continue
                sku_raw = _opt_str(row.get("sku"))
                if sku_raw is not None:
                    existing = conn.execute(
                        "SELECT 1 FROM products WHERE sku = ?", (sku_raw,)
                    ).fetchone()
                    if existing is not None:
                        if on_existing == "skip":
                            continue
                        raise DuplicateSKUError(f"Product SKU already exists: {sku_raw!r}")

                cls_brand, cls_cat, cls_uom, cls_tracked = (
                    self.classification.classify_unconfirmed_item(name)
                )
                brand = _opt_str(row.get("brand")) or cls_brand
                category = _opt_str(row.get("category")) or cls_cat
                uom = _opt_str(row.get("unit_of_measure")) or cls_uom
                spec = _opt_str(row.get("spec")) or extract_spec_from_name(name)
                is_tracked = _opt_bool(row.get("is_inventory_tracked"), cls_tracked)

                raw_pps = row.get("pieces_per_set")
                if raw_pps is None or pd.isna(raw_pps) or str(raw_pps).strip() == "":
                    suggested = (
                        suggest_pieces_per_set_from_name(name)
                        if (is_tracked and not is_weight_volume_unit(uom))
                        else None
                    )
                    if suggested is not None:
                        pps = suggested
                        pps_confirmed = _opt_bool(row.get("pieces_per_set_confirmed"), False)
                    else:
                        pps = 1
                        pps_confirmed = _opt_bool(row.get("pieces_per_set_confirmed"), True)
                else:
                    pps = int(float(raw_pps))
                    pps_confirmed = _opt_bool(row.get("pieces_per_set_confirmed"), True)

                status_raw = _opt_str(row.get("status"))
                if status_raw is None:
                    active_flag = _opt_bool(row.get("is_active"), True)
                    status_val = (
                        ProductStatus.ACTIVE.value if active_flag else ProductStatus.INACTIVE.value
                    )
                else:
                    status_val = status_raw.lower()

                dto = self.create_product(
                    sku=sku_raw,
                    name=name,
                    brand=brand,
                    category=category,
                    spec=spec,
                    unit_of_measure=uom,
                    pieces_per_set=pps,
                    pieces_per_set_confirmed=pps_confirmed,
                    status=status_val,
                    is_inventory_tracked=is_tracked,
                    cost=_opt_float(row.get("cost"), None),
                    price=_opt_float(row.get("price"), 0.0) or 0.0,
                    default_piece_price=_opt_float(row.get("default_piece_price"), None),
                    lead_time_days=_opt_float(row.get("lead_time_days"), None),
                    pack_size=int(_opt_float(row.get("pack_size"), 1.0) or 1),
                    moq=int(_opt_float(row.get("moq"), 1.0) or 1),
                    successor_of=_opt_str(row.get("successor_of")),
                    is_purchasable=_opt_bool(row.get("is_purchasable"), True),
                    is_sellable=_opt_bool(row.get("is_sellable"), True),
                    bundle_type=_opt_str(row.get("bundle_type")) or BundleType.NONE.value,
                    note=_opt_str(row.get("note")),
                    conn=conn,
                )
                created.append(dto)
        return created

    # --- Bulk Set-Size Confirmation from Excel (I2 Fix 3) ---

    def bulk_confirm_sets_from_excel(
        self,
        file_path: Path | str,
        *,
        sheet_name: str | int | None = None,
    ) -> BulkSetConfirmationResult:
        """Import owner confirmations from ``blocked_unconfirmed_sets`` Excel sheet in ONE transaction.

        Accepts both Chinese headers (``商品编号``, ``确认每套件数``, ``停售``, ``备注``) and
        English headers (``sku``, ``confirmed_pieces_per_set``, ``discontinue``, ``note``).
        Validates ALL rows first (including transaction locks and weight/volume invariants)
        and reports all errors together without mutating the database on any failure.
        """
        path = Path(file_path)
        if not path.exists():
            raise FileImportError(f"Bulk set confirmation file not found: {path}")

        suffix = path.suffix.lower()
        if suffix == ".csv":
            raw_df = pd.read_csv(path, dtype=str)
        elif suffix in (".xlsx", ".xls"):
            with pd.ExcelFile(path) as xl:
                chosen = (
                    sheet_name
                    if sheet_name is not None
                    else (
                        "blocked_unconfirmed_sets"
                        if "blocked_unconfirmed_sets" in xl.sheet_names
                        else xl.sheet_names[0]
                    )
                )
            raw_df = pd.read_excel(path, sheet_name=chosen)
        else:
            raise FileImportError(f"Unsupported bulk confirmation file format: {suffix}")

        header_aliases = {
            "商品编号": "sku",
            "sku": "sku",
            "确认每套件数": "confirmed_pieces_per_set",
            "confirmed_pieces_per_set": "confirmed_pieces_per_set",
            "停售": "discontinue",
            "discontinue": "discontinue",
            "备注": "note",
            "note": "note",
        }
        raw_df.columns = [str(c).strip() for c in raw_df.columns]
        raw_df = raw_df.rename(
            columns={c: header_aliases[c] for c in raw_df.columns if c in header_aliases}
        )
        if "sku" not in raw_df.columns:
            raise FileImportError(
                f"Bulk confirmation file '{path.name}' is missing required column '商品编号' / 'sku'."
            )

        truthy = {"yes", "y", "true", "1", "是", "停售"}
        falsy = {"no", "n", "false", "0", "否"}

        def _blank(v: Any) -> bool:
            if v is None:
                return True
            if isinstance(v, float) and pd.isna(v):
                return True
            return isinstance(v, str) and not v.strip()

        row_errors: list[str] = []
        actions: list[dict[str, Any]] = []
        skipped_blank = 0
        seen_skus: set[str] = set()
        ts = now_local_iso(self.tz_name)

        with self.store.transaction() as conn:
            for row_num, (_, row) in enumerate(raw_df.iterrows(), start=2):
                raw_sku = row.get("sku")
                if _blank(raw_sku):
                    continue
                sku = str(raw_sku).strip()
                raw_pps = row.get("confirmed_pieces_per_set")
                raw_disc = row.get("discontinue")
                raw_note = row.get("note")

                has_pps = not _blank(raw_pps)
                has_disc = not _blank(raw_disc)
                if not has_pps and not has_disc:
                    skipped_blank += 1
                    continue

                if sku in seen_skus:
                    row_errors.append(f"Row {row_num} ({sku}): duplicate SKU in confirmation file.")
                    continue
                seen_skus.add(sku)

                try:
                    prod = self._get_product_conn(conn, sku)
                except ProductNotFoundError:
                    row_errors.append(f"Row {row_num} ({sku}): SKU does not exist in database.")
                    continue

                discontinue_flag = False
                if has_disc:
                    txt = str(raw_disc).strip().lower()
                    if txt in truthy:
                        discontinue_flag = True
                    elif txt in falsy:
                        discontinue_flag = False
                    else:
                        row_errors.append(
                            f"Row {row_num} ({sku}): invalid '停售' value {raw_disc!r} (use 是/yes or leave blank)."
                        )
                        continue

                new_pps: int | None = None
                if has_pps:
                    try:
                        dec = Decimal(str(raw_pps).strip())
                        if not dec.is_finite() or dec != dec.to_integral_value() or int(dec) < 1:
                            raise ValueError("must be integer >= 1")
                        new_pps = int(dec)
                    except Exception:
                        row_errors.append(
                            f"Row {row_num} ({sku}): '确认每套件数' must be a positive integer, got {raw_pps!r}."
                        )
                        continue

                    try:
                        _validate_unit_and_set_size(prod.unit_of_measure, new_pps)
                    except ProductError as exc:
                        row_errors.append(f"Row {row_num} ({sku}): {exc}")
                        continue

                    # Respect existing transaction lock (I1 Fix 3)
                    if new_pps != prod.pieces_per_set and self.has_transactions(sku, conn=conn):
                        row_errors.append(
                            f"Row {row_num} ({sku}): cannot change pieces_per_set from "
                            f"{prod.pieces_per_set} to {new_pps} after transactions exist; "
                            "use rebase_product_units() instead."
                        )
                        continue

                if not discontinue_flag and new_pps is None:
                    skipped_blank += 1
                    continue

                clean_note = None if _blank(raw_note) else str(raw_note).strip()
                actions.append(
                    {
                        "sku": sku,
                        "new_pps": new_pps,
                        "discontinue": discontinue_flag,
                        "note": clean_note,
                        "existing_note": prod.note,
                    }
                )

            if row_errors:
                raise BulkSetConfirmationError(
                    "Bulk set confirmation failed:\n- " + "\n- ".join(row_errors),
                    row_errors=row_errors,
                )

            confirmed_skus: list[str] = []
            discontinued_skus: list[str] = []
            for act in actions:
                updates: dict[str, Any] = {"updated_at": ts}
                if act["new_pps"] is not None:
                    updates["pieces_per_set"] = act["new_pps"]
                    updates["pieces_per_set_confirmed"] = 1
                    confirmed_skus.append(act["sku"])
                if act["discontinue"]:
                    updates["status"] = ProductStatus.DISCONTINUED.value
                    updates["is_active"] = 0
                    discontinued_skus.append(act["sku"])
                if act["note"] is not None:
                    updates["note"] = act["note"]
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE products SET {set_clause} WHERE sku = ?",
                    [*updates.values(), act["sku"]],
                )

        return BulkSetConfirmationResult(
            confirmed_skus=confirmed_skus,
            discontinued_skus=discontinued_skus,
            skipped_blank_rows=skipped_blank,
        )

    # --- POS Draft Catalog Seeding (Section 3.1 - 3.5) ---

    def seed_draft_catalog_from_pos(
        self,
        *,
        pos_dir: Path | str | None = None,
        file_paths: Iterable[Path | str] | None = None,
        include_all_confirmed: bool = True,
        force: bool = False,
        output_excel_path: Path | str | None = None,
    ) -> SeedCatalogReport:
        """Seed SQLite ``products`` and ``sku_mapping`` from raw 2023–2025 POS exports.

        Applies:
        - Customer PII stripping immediately on read (via ``_read_single_pos_excel``).
        - All 16 confirmed merges (Section 3.2), 3 ``佐不凡`` box-vs-bottle sets
          (Section 3.3), and ``蜗品浴巾`` from ``configs/product_classification.yaml``.
        - Homemade foods as inventory-tracked SKUs (``HM-xxxx``); services as
          non-tracked SKUs (``SV-xxxx``).
        - System-generated stable SKUs (``TW-xxxx``, ``ZBF-xxxx``, ``WP-xxxx``,
          ``HM-xxxx``, ``SV-xxxx``) — never product names as SKU codes.
        - Default ``price`` = confirmed price override or highest non-gift POS price.
        - Name-suggested ``pieces_per_set`` flagged ``pieces_per_set_confirmed = 0``.
        - Pending duplicate-name review candidates in ``sku_mapping`` with
          ``status = 'pending'`` (never auto-merged).
        - Fractional POS history check (Section 3.5) flagging ``needs_unit_decision``
          items instead of guessing.
        """
        if (pos_dir is None) == (file_paths is None):
            raise ValueError("Provide exactly one of 'pos_dir' or 'file_paths'.")

        if file_paths is not None:
            resolved_files = sorted(Path(p) for p in file_paths)
            for p in resolved_files:
                if not p.exists():
                    raise FileImportError(f"POS file not found: {p}")
        else:
            assert pos_dir is not None
            d = Path(pos_dir)
            if not d.exists():
                raise FileImportError(f"POS directory not found: {d}")
            resolved_files = sorted(p for p in d.glob("*.xlsx") if not p.name.startswith("~$"))
            if not resolved_files:
                raise FileImportError(f"No .xlsx POS files found in {d}")

        raw_frames = [_read_single_pos_excel(p) for p in resolved_files]
        raw = pd.concat(raw_frames, ignore_index=True)

        # Collect per-raw-name observations (non-destructive; never mutates source files)
        item_stats: dict[str, dict[str, Any]] = {}
        scoped_shortage_rows: list[dict[str, Any]] = []

        raw_names = raw["商品名称"].astype(str).str.strip()
        raw_qty = pd.to_numeric(raw["数量"], errors="coerce")
        raw_list_price = pd.to_numeric(raw["单价"].map(_clean_dash), errors="coerce")
        raw_received = pd.to_numeric(raw["实收"].map(_clean_dash), errors="coerce")
        raw_cost = (
            pd.to_numeric(raw["进价"].map(_clean_dash), errors="coerce")
            if "进价" in raw.columns
            else pd.Series([float("nan")] * len(raw))
        )
        raw_status = (
            raw["订单状态"].map(_clean_dash)
            if "订单状态" in raw.columns
            else pd.Series([None] * len(raw))
        )
        raw_spec = (
            raw["规格"].map(_clean_dash)
            if "规格" in raw.columns
            else pd.Series([None] * len(raw))
        )
        raw_order_id = raw["订单编号"].astype(str).str.strip()
        raw_time = raw["销售时间"].astype(str).str.strip()

        for idx in range(len(raw)):
            item_name = str(raw_names.iat[idx])
            qty_val = float(raw_qty.iat[idx]) if not pd.isna(raw_qty.iat[idx]) else 0.0
            status_val = None if pd.isna(raw_status.iat[idx]) else str(raw_status.iat[idx])

            if qty_val == -1.0 and status_val != "退货":
                scoped_shortage_rows.append(
                    {
                        "sale_time": str(raw_time.iat[idx]),
                        "order_id": str(raw_order_id.iat[idx]),
                        "item_name": item_name,
                        "raw_qty": qty_val,
                        "applied_qty": 0.0,
                        "raw_received": (
                            None if pd.isna(raw_received.iat[idx]) else float(raw_received.iat[idx])
                        ),
                        "order_status": status_val,
                        "note": "scoped_minus_one_shortage_zeroed",
                    }
                )

            st = item_stats.setdefault(
                item_name,
                {
                    "row_count": 0,
                    "regular_prices": [],
                    "costs": [],
                    "specs": [],
                    "frac_qtys": set(),
                },
            )
            st["row_count"] += 1

            qty_abs = abs(qty_val)
            if qty_abs > 0 and abs(qty_abs - round(qty_abs)) > 1e-9:
                st["frac_qtys"].add(round(qty_abs, 4))

            cost_v = raw_cost.iat[idx]
            if not pd.isna(cost_v) and float(cost_v) > 0:
                st["costs"].append(float(cost_v))

            spec_v = raw_spec.iat[idx]
            if spec_v is not None and not pd.isna(spec_v):
                st["specs"].append(str(spec_v))

            # Non-gift price observation: paid lines (实收 > 0) or positive list price (单价)
            recv_v = raw_received.iat[idx]
            lp_v = raw_list_price.iat[idx]
            is_paid = not pd.isna(recv_v) and abs(float(recv_v)) > 0.0
            if is_paid and status_val != "退货":
                if not pd.isna(lp_v) and float(lp_v) > 0:
                    st["regular_prices"].append(round(float(lp_v), 2))
                elif qty_abs > 0:
                    st["regular_prices"].append(round(abs(float(recv_v)) / qty_abs, 2))
            elif not pd.isna(lp_v) and float(lp_v) > 0:
                # Fallback list price if an item only ever appeared as a gift/return
                st.setdefault("fallback_list_prices", []).append(round(float(lp_v), 2))

        confirmed_alias_to_rule: dict[str, ConfirmedProductRule] = {}
        for rule in self.classification.confirmed_products:
            for al in rule.aliases:
                confirmed_alias_to_rule[al.raw_code] = rule

        seeded_products: list[ProductDTO] = []
        sku_to_pos_aliases: dict[str, list[tuple[str, str]]] = {}
        confirmed_multi_alias_merges = 0
        discontinued_pack_skus: list[dict[str, str]] = []

        with self.store.transaction() as conn:
            # I2 Fix 4 (Catalog Freeze): ALWAYS refuse when ANY operational transaction exists,
            # and refuse when products already exist unless force=True on an empty-transaction draft DB.
            for tx_table in (
                "inventory_ledger",
                "sales",
                "stocktakes",
                "stocktake_lines",
                "purchase_orders",
            ):
                if conn.execute(f"SELECT 1 FROM {tx_table} LIMIT 1").fetchone() is not None:
                    raise CatalogFrozenError(
                        f"[CATALOG_FROZEN] 数据库已存在业务记录（{tx_table}），禁止重新初始化商品目录（重新初始化会改变商品编号）。"
                    )

            existing_prod = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
            if existing_prod is not None and int(existing_prod["cnt"]) > 0:
                if not force:
                    raise CatalogFrozenError(
                        f"[CATALOG_ALREADY_SEEDED] 数据库中已有 {int(existing_prod['cnt'])} 个商品；正式库仅允许初始化一次。"
                        "如确定要清空并重生成空草稿库，请显式传入 force=True。"
                    )
                # Explicit force=True on an empty-transaction draft DB: wipe catalog tables cleanly
                conn.execute("DELETE FROM sku_mapping")
                conn.execute("DELETE FROM product_barcodes")
                conn.execute("DELETE FROM stock_thresholds")
                conn.execute("DELETE FROM products")

            # Pass 1: Seed all confirmed products & confirmed aliases from YAML
            for rule in self.classification.confirmed_products:
                alias_names = [a.raw_code for a in rule.aliases]
                appears_in_pos = any(a in item_stats for a in alias_names)
                if not include_all_confirmed and not appears_in_pos:
                    continue

                # Default price = YAML confirmed override OR highest non-gift regular POS price
                # (preferring non-'piece' aliases for set products)
                if rule.default_price is not None:
                    price_val = float(rule.default_price)
                else:
                    reg_prices: list[float] = []
                    fb_prices: list[float] = []
                    for al in rule.aliases:
                        if al.alias_unit == AliasUnit.PIECE.value:
                            continue
                        st = item_stats.get(al.raw_code)
                        if st:
                            reg_prices.extend(st["regular_prices"])
                            fb_prices.extend(st.get("fallback_list_prices", []))
                    price_val = (
                        max(reg_prices)
                        if reg_prices
                        else (max(fb_prices) if fb_prices else 0.0)
                    )

                costs: list[float] = []
                for al in rule.aliases:
                    st = item_stats.get(al.raw_code)
                    if st:
                        costs.extend(st["costs"])
                cost_val = round(float(pd.Series(costs).median()), 2) if costs else None

                dto = self.create_product(
                    name=rule.name,
                    brand=rule.brand,
                    category=rule.category,
                    spec=rule.spec,
                    unit_of_measure=rule.unit_of_measure,
                    pieces_per_set=rule.pieces_per_set,
                    pieces_per_set_confirmed=rule.pieces_per_set_confirmed,
                    status=rule.status,
                    is_inventory_tracked=rule.is_inventory_tracked,
                    cost=cost_val,
                    price=price_val,
                    default_piece_price=rule.default_piece_price,
                    note=rule.note,
                    conn=conn,
                )
                seeded_products.append(dto)
                sku_to_pos_aliases[dto.sku] = []
                if len(rule.aliases) > 1:
                    confirmed_multi_alias_merges += 1
                if dto.status == ProductStatus.DISCONTINUED.value and self.classification.is_discontinued_pack_name(dto.name):
                    discontinued_pack_skus.append({"sku": dto.sku, "name": dto.name})

                for al in rule.aliases:
                    self.add_alias(
                        raw_code=al.raw_code,
                        sku=dto.sku,
                        source_system="pos",
                        alias_unit=al.alias_unit,
                        status=MappingStatus.CONFIRMED.value,
                        note=al.note,
                        conn=conn,
                    )
                    sku_to_pos_aliases[dto.sku].append((al.raw_code, al.alias_unit))

            # Pass 2: Seed all remaining POS item names (never auto-merging unconfirmed names)
            for raw_name in sorted(item_stats.keys()):
                if raw_name in confirmed_alias_to_rule:
                    continue

                st = item_stats[raw_name]
                brand, category, uom, is_tracked = self.classification.classify_unconfirmed_item(
                    raw_name
                )
                spec_val = (
                    st["specs"][0] if st["specs"] else extract_spec_from_name(raw_name)
                )

                is_pack = self.classification.is_discontinued_pack_name(raw_name)
                status_val = (
                    ProductStatus.DISCONTINUED.value if is_pack else ProductStatus.ACTIVE.value
                )
                note_val = "discontinued historical gift pack / combo" if is_pack else None

                if is_tracked and not is_weight_volume_unit(uom):
                    suggested_pps = suggest_pieces_per_set_from_name(raw_name)
                else:
                    suggested_pps = None

                if suggested_pps is not None:
                    pps = suggested_pps
                    pps_confirmed = False
                    if uom == "个":
                        uom = "套"
                else:
                    pps = 1
                    pps_confirmed = True

                reg_prices = st["regular_prices"]
                fb_prices = st.get("fallback_list_prices", [])
                price_val = (
                    max(reg_prices)
                    if reg_prices
                    else (max(fb_prices) if fb_prices else 0.0)
                )
                cost_val = (
                    round(float(pd.Series(st["costs"]).median()), 2) if st["costs"] else None
                )

                dto = self.create_product(
                    name=raw_name,
                    brand=brand,
                    category=category,
                    spec=spec_val,
                    unit_of_measure=uom,
                    pieces_per_set=pps,
                    pieces_per_set_confirmed=pps_confirmed,
                    status=status_val,
                    is_inventory_tracked=is_tracked,
                    cost=cost_val,
                    price=price_val,
                    note=note_val,
                    conn=conn,
                )
                seeded_products.append(dto)
                if is_pack:
                    discontinued_pack_skus.append({"sku": dto.sku, "name": dto.name})
                self.add_alias(
                    raw_code=raw_name,
                    sku=dto.sku,
                    source_system="pos",
                    alias_unit=AliasUnit.BASE.value,
                    status=MappingStatus.CONFIRMED.value,
                    conn=conn,
                )
                sku_to_pos_aliases[dto.sku] = [(raw_name, AliasUnit.BASE.value)]

            # Pass 3: Detect suspected duplicate-name merge candidates -> PENDING queue ONLY
            stem_groups: dict[str, list[ProductDTO]] = {}
            for prod in seeded_products:
                stem = _MERGE_STRIP_RE.sub("", prod.name).strip().lower()
                stem = re.sub(r"[\s_\-（）()]+", "", stem)
                if stem:
                    stem_groups.setdefault(stem, []).append(prod)

            pending_candidates: list[PendingAliasCandidate] = []
            for _stem, group in sorted(stem_groups.items()):
                if len(group) < 2:
                    continue
                # Pick shortest/earliest SKU as candidate canonical target; others flagged pending
                group_sorted = sorted(group, key=lambda p: (len(p.name), p.sku))
                canonical = group_sorted[0]
                for other in group_sorted[1:]:
                    reason = (
                        f"Normalized name matches {canonical.sku} ({canonical.name}); "
                        "awaiting owner merge confirmation"
                    )
                    self.add_alias(
                        raw_code=other.name,
                        sku=canonical.sku,
                        source_system="pos_merge_candidate",
                        alias_unit=AliasUnit.BASE.value,
                        status=MappingStatus.PENDING.value,
                        note=reason,
                        conn=conn,
                    )
                    pending_candidates.append(
                        PendingAliasCandidate(
                            raw_code=other.name,
                            sku=other.sku,
                            candidate_sku=canonical.sku,
                            candidate_name=canonical.name,
                            reason=reason,
                        )
                    )

        # Pass 4: Build Section 3.5 fractional-history check & unconfirmed-sets summary
        needs_unit_decision: list[UnitDecisionItem] = []
        unconfirmed_sets: list[UnconfirmedSetItem] = []

        for prod in seeded_products:
            if not prod.is_inventory_tracked or prod.status != ProductStatus.ACTIVE.value:
                continue

            aliases_info = sku_to_pos_aliases.get(prod.sku, [])
            alias_names = [a for a, _ in aliases_info]
            frac_qtys: set[float] = set()
            row_count = 0
            for al_name, _al_unit in aliases_info:
                st = item_stats.get(al_name)
                if st:
                    row_count += st["row_count"]
                    frac_qtys.update(st["frac_qtys"])
            sorted_fracs = sorted(frac_qtys)

            if not prod.pieces_per_set_confirmed and prod.pieces_per_set > 1:
                unconfirmed_sets.append(
                    UnconfirmedSetItem(
                        sku=prod.sku,
                        name=prod.name,
                        brand=prod.brand,
                        category=prod.category,
                        suggested_pieces_per_set=prod.pieces_per_set,
                        has_fractional_pos_history=bool(sorted_fracs),
                        fractional_quantities=sorted_fracs,
                        pos_aliases=alias_names,
                    )
                )

            if (
                not sorted_fracs
                or is_weight_volume_unit(prod.unit_of_measure)
                or self.classification.is_fractional_as_one_unit(prod.name)
            ):
                continue

            if prod.pieces_per_set == 1:
                needs_unit_decision.append(
                    UnitDecisionItem(
                        sku=prod.sku,
                        name=prod.name,
                        brand=prod.brand,
                        category=prod.category,
                        proposed_unit_of_measure=prod.unit_of_measure,
                        proposed_pieces_per_set=prod.pieces_per_set,
                        pieces_per_set_confirmed=prod.pieces_per_set_confirmed,
                        fractional_quantities=sorted_fracs,
                        pos_row_count=row_count,
                        reason=(
                            "Fractional POS quantity on count-based SKU with pieces_per_set=1; "
                            "confirm whether weight/volume unit or set pieces_per_set."
                        ),
                    )
                )
            else:
                non_int = [
                    q
                    for q in sorted_fracs
                    if abs(q * prod.pieces_per_set - round(q * prod.pieces_per_set)) > 0.05
                ]
                if non_int:
                    needs_unit_decision.append(
                        UnitDecisionItem(
                            sku=prod.sku,
                            name=prod.name,
                            brand=prod.brand,
                            category=prod.category,
                            proposed_unit_of_measure=prod.unit_of_measure,
                            proposed_pieces_per_set=prod.pieces_per_set,
                            pieces_per_set_confirmed=prod.pieces_per_set_confirmed,
                            fractional_quantities=non_int,
                            pos_row_count=row_count,
                            reason=(
                                f"Fractional POS qty {non_int} x pieces_per_set={prod.pieces_per_set} "
                                "is not a whole number of pieces; confirm set size or historical entry."
                            ),
                        )
                    )

        counts_by_brand: dict[str, int] = {}
        counts_by_category: dict[str, int] = {}
        for prod in seeded_products:
            counts_by_brand[prod.brand] = counts_by_brand.get(prod.brand, 0) + 1
            counts_by_category[prod.category] = counts_by_category.get(prod.category, 0) + 1

        all_confirmed = self.list_aliases(status=MappingStatus.CONFIRMED.value)
        all_pending = self.list_aliases(status=MappingStatus.PENDING.value)

        excel_out: str | None = None
        if output_excel_path is not None:
            out_path = self._export_seed_review_workbook(
                Path(output_excel_path),
                products=seeded_products,
                aliases=self.list_aliases(),
                needs_unit_decision=needs_unit_decision,
                unconfirmed_sets=unconfirmed_sets,
                pending_candidates=pending_candidates,
            )
            excel_out = str(out_path)

        return SeedCatalogReport(
            total_pos_rows=len(raw),
            unique_pos_item_names=len(item_stats),
            total_skus=len(seeded_products),
            active_skus=sum(1 for p in seeded_products if p.status == ProductStatus.ACTIVE.value),
            discontinued_skus=sum(
                1 for p in seeded_products if p.status == ProductStatus.DISCONTINUED.value
            ),
            tracked_skus=sum(1 for p in seeded_products if p.is_inventory_tracked),
            untracked_skus=sum(1 for p in seeded_products if not p.is_inventory_tracked),
            counts_by_brand=dict(sorted(counts_by_brand.items())),
            counts_by_category=dict(sorted(counts_by_category.items())),
            confirmed_alias_count=len(all_confirmed),
            pending_alias_count=len(all_pending),
            confirmed_multi_alias_merges=confirmed_multi_alias_merges,
            discontinued_pack_skus=sorted(discontinued_pack_skus, key=lambda x: x["sku"]),
            needs_unit_decision=needs_unit_decision,
            unconfirmed_set_products=unconfirmed_sets,
            pending_alias_candidates=pending_candidates,
            scoped_shortage_rows=scoped_shortage_rows,
            output_excel_path=excel_out,
        )

    def _export_seed_review_workbook(
        self,
        output_path: Path,
        *,
        products: list[ProductDTO],
        aliases: list[AliasDTO],
        needs_unit_decision: list[UnitDecisionItem],
        unconfirmed_sets: list[UnconfirmedSetItem],
        pending_candidates: list[PendingAliasCandidate],
    ) -> Path:
        """Write a multi-sheet owner review workbook for the seeded draft catalog."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)

        def _write_sheet(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
            ws.append(headers)
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
            for r in rows:
                ws.append(r)
            for col_cells in ws.columns:
                max_len = max((len(str(c.value or "")) for c in col_cells), default=10)
                ws.column_dimensions[col_cells[0].column_letter].width = min(
                    max(max_len + 3, 12), 45
                )

        ws_prod = wb.active
        ws_prod.title = "products"
        _write_sheet(
            ws_prod,
            [
                "sku",
                "name",
                "brand",
                "brand_label",
                "category",
                "category_label",
                "spec",
                "unit_of_measure",
                "pieces_per_set",
                "pieces_per_set_confirmed",
                "status",
                "is_inventory_tracked",
                "cost",
                "price",
                "default_piece_price",
                "note",
            ],
            [
                [
                    p.sku,
                    p.name,
                    p.brand,
                    self.brand_label(p.brand),
                    p.category,
                    self.category_label(p.category),
                    p.spec,
                    p.unit_of_measure,
                    p.pieces_per_set,
                    p.pieces_per_set_confirmed,
                    p.status,
                    p.is_inventory_tracked,
                    p.cost,
                    p.price,
                    p.default_piece_price,
                    p.note,
                ]
                for p in products
            ],
        )

        ws_alias = wb.create_sheet("sku_mapping")
        _write_sheet(
            ws_alias,
            ["raw_code", "sku", "source_system", "alias_unit", "status", "note"],
            [
                [a.raw_code, a.sku, a.source_system, a.alias_unit, a.status, a.note]
                for a in aliases
            ],
        )

        ws_unit = wb.create_sheet("needs_unit_decision")
        _write_sheet(
            ws_unit,
            [
                "sku",
                "name",
                "brand",
                "category",
                "proposed_unit_of_measure",
                "proposed_pieces_per_set",
                "fractional_quantities",
                "pos_row_count",
                "reason",
            ],
            [
                [
                    u.sku,
                    u.name,
                    u.brand,
                    u.category,
                    u.proposed_unit_of_measure,
                    u.proposed_pieces_per_set,
                    ", ".join(str(x) for x in u.fractional_quantities),
                    u.pos_row_count,
                    u.reason,
                ]
                for u in needs_unit_decision
            ],
        )

        ws_sets = wb.create_sheet("unconfirmed_sets")
        _write_sheet(
            ws_sets,
            [
                "sku",
                "name",
                "brand",
                "category",
                "suggested_pieces_per_set",
                "has_fractional_pos_history",
                "fractional_quantities",
                "pos_aliases",
            ],
            [
                [
                    s.sku,
                    s.name,
                    s.brand,
                    s.category,
                    s.suggested_pieces_per_set,
                    s.has_fractional_pos_history,
                    ", ".join(str(x) for x in s.fractional_quantities),
                    ", ".join(s.pos_aliases),
                ]
                for s in unconfirmed_sets
            ],
        )

        ws_pending = wb.create_sheet("pending_merges")
        _write_sheet(
            ws_pending,
            ["raw_code", "current_sku", "candidate_sku", "candidate_name", "reason"],
            [
                [c.raw_code, c.sku, c.candidate_sku, c.candidate_name, c.reason]
                for c in pending_candidates
            ],
        )

        wb.save(output_path)
        return output_path
