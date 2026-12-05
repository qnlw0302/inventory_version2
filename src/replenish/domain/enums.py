"""Domain enumerations shared across data, forecasting, and replenishment layers."""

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


class BundleType(StrEnum):
    """Product bundle classification (stored on ``products.bundle_type``)."""

    NONE = "none"
    FACTORY_SET = "factory_set"
    VIRTUAL_BUNDLE = "virtual_bundle"


class DemandClass(StrEnum):
    """Syntetos–Boylan / cold-start demand classification."""

    REGULAR = "regular"
    INTERMITTENT = "intermittent"
    COLD_START = "cold_start"


class UrgencyLevel(StrEnum):
    """Replenishment urgency groups ordered from highest to lowest precedence."""

    OUT_OF_STOCK = "out_of_stock"
    ORDER_TODAY = "order_today"
    ORDER_WITHIN_7_DAYS = "order_within_7_days"
    DEAD_STOCK = "dead_stock"
    OVERSTOCKED = "overstocked"
    HEALTHY = "healthy"


class POStatus(StrEnum):
    """Purchase order lifecycle states."""

    OPEN = "open"
    IN_TRANSIT = "in_transit"
    RECEIVED = "received"
    CANCELLED = "cancelled"


class PromoType(StrEnum):
    """Merchant-defined and inferred promotion types."""

    PERCENTAGE_DISCOUNT = "percentage_discount"
    FIXED_PRICE = "fixed_price"
    SPEND_X_SAVE_Y = "spend_x_save_y"
    BUY_WITH_GIFT = "buy_with_gift"


class PromoScopeType(StrEnum):
    """Normalized scope types in the ``promotion_scopes`` child table."""

    STORE = "store"
    CATEGORY = "category"
    SKU = "sku"


class PromoSource(StrEnum):
    """Origin of a promotion record."""

    MERCHANT = "merchant"
    INFERRED = "inferred"
    SYNTHETIC = "synthetic"


class IssueSeverity(StrEnum):
    """Severity levels for Data Quality Report findings."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
