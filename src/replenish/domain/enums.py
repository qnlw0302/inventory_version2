"""Domain enumerations shared across IMS, data, forecasting, and replenishment layers."""

from __future__ import annotations

from enum import StrEnum


class MovementReason(StrEnum):
    """Inventory ledger movement reasons."""

    OPENING_BALANCE = "opening_balance"
    RECEIPT = "receipt"
    SALE = "sale"
    RETURN = "return"
    STOCKTAKE_ADJUSTMENT = "stocktake_adjustment"
    DISASSEMBLY = "disassembly"
    ASSEMBLY = "assembly"
    GIFT_OUT = "gift_out"
    DAMAGED_WRITEOFF = "damaged_writeoff"
    MANUAL_ADJUSTMENT = "manual_adjustment"


class StockStatus(StrEnum):
    """Sellable vs. damaged stock buckets."""

    SELLABLE = "sellable"
    DAMAGED = "damaged"


class ProductStatus(StrEnum):
    """Authoritative product lifecycle status (``is_active`` derives from ``status == 'active'``)."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    DISCONTINUED = "discontinued"


class MappingStatus(StrEnum):
    """Review status for ``sku_mapping`` alias entries (never auto-merged unless confirmed)."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class AliasUnit(StrEnum):
    """Unit meaning carried by a ``sku_mapping`` alias."""

    SET = "set"
    PIECE = "piece"
    BASE = "base"


class RecordSource(StrEnum):
    """Origin of a ledger or sales record."""

    MANUAL = "manual"
    IMPORT = "import"
    SYSTEM = "system"


class BundleType(StrEnum):
    """Product bundle classification (stored on ``products.bundle_type``)."""

    NONE = "none"
    FACTORY_SET = "factory_set"
    VIRTUAL_BUNDLE = "virtual_bundle"


class DemandClass(StrEnum):
    """Syntetos–Boylan / cold-start demand classification (Phase 2 Deferred)."""

    REGULAR = "regular"
    INTERMITTENT = "intermittent"
    COLD_START = "cold_start"


class UrgencyLevel(StrEnum):
    """Replenishment urgency groups ordered from highest to lowest precedence (Phase 2 Deferred)."""

    OUT_OF_STOCK = "out_of_stock"
    ORDER_TODAY = "order_today"
    ORDER_WITHIN_7_DAYS = "order_within_7_days"
    DEAD_STOCK = "dead_stock"
    OVERSTOCKED = "overstocked"
    HEALTHY = "healthy"


class POStatus(StrEnum):
    """Purchase order lifecycle states."""

    OPEN = "open"
    PARTIALLY_RECEIVED = "partially_received"
    IN_TRANSIT = "in_transit"
    RECEIVED = "received"
    CANCELLED = "cancelled"


class PromoType(StrEnum):
    """Merchant-defined and inferred promotion types (Phase 2 Deferred)."""

    PERCENTAGE_DISCOUNT = "percentage_discount"
    FIXED_PRICE = "fixed_price"
    SPEND_X_SAVE_Y = "spend_x_save_y"
    BUY_WITH_GIFT = "buy_with_gift"


class PromoScopeType(StrEnum):
    """Normalized scope types in the ``promotion_scopes`` child table (Phase 2 Deferred)."""

    STORE = "store"
    CATEGORY = "category"
    SKU = "sku"


class PromoSource(StrEnum):
    """Origin of a promotion record (Phase 2 Deferred)."""

    MERCHANT = "merchant"
    INFERRED = "inferred"
    SYNTHETIC = "synthetic"


class IssueSeverity(StrEnum):
    """Severity levels for Data Quality Report findings."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
