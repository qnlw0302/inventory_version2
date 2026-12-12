"""IMS Milestone I3: Manual Sales, Gifts, Returns, Exchanges & Atomic Void Order.

Design invariants:
- Pure business service; NEVER imports ``streamlit``, ``plotly``,
  ``replenish.forecasting``, or ``replenish.evaluation``.
- Every manual order writes ``sales_orders``, ``sales``, AND matching
  ``inventory_ledger`` rows in ONE atomic SQLite transaction (together or not at all).
- Idempotency: ``sales_orders.order_ref`` is a database-level ``PRIMARY KEY``;
  submitting the same ``order_ref`` a second time is strictly rejected
  (``DUPLICATE_ORDER_REF``).
- Quantities are stored strictly as INTEGER base units (pieces for count/set;
  milli-units for weight/volume). Set SKUs require explicit ``entry_unit`` of
  ``'set'`` or ``'piece'``.
- ``line_total`` (rounded to 2 decimals) is authoritative (always ``0.0`` for gifts).
  Free-form discounts are stored verbatim in ``discount_raw`` with best-effort
  ``discount_rate`` parsing and are NEVER auto-classified as promotions.
- Timestamps use local ``Asia/Shanghai`` (``+08:00``); business date = local date.
  Back-dating is allowed, never in the future and never before opening stocktake.
- Negative stock warns (``NEGATIVE_STOCK_REQUIRES_CONFIRM``) and saves only with
  explicit ``allow_negative_stock=True`` + non-empty ``note``.
- Optional ``original_order_ref`` on returns enforces cumulative returned qty <=
  original sold qty.
- ``void_order()`` atomically posts reversing ledger entries for ALL lines of the
  order (including both lines of an exchange) AND sets ``voided_at`` / ``void_reason``
  on ``sales_orders`` and ``sales``; double-voiding is rejected.
- All user-facing errors carry both a stable ``.code`` and Chinese ``.zh_message``.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel

from replenish.config import AppConfig, load_config
from replenish.domain.enums import MovementReason, ProductStatus, RecordSource, StockStatus
from replenish.domain.units import (
    DEFAULT_TIMEZONE,
    default_single_piece_price,
    format_stock_display,
    is_weight_volume_unit,
    now_local_iso,
    to_base_int,
)
from replenish.services.inventory_service import (
    InventoryError,
    InventoryService,
    NegativeStockError,
    validate_transaction_timestamp,
)
from replenish.services.product_service import ProductDTO, ProductNotFoundError, ProductService
from replenish.storage.sqlite_store import SQLiteStore

_ZHE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*折\s*$")
_PCT_OFF_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*%(?:\s*off)?\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Exceptions (all carry .code and Chinese .zh_message)
# ---------------------------------------------------------------------------


class SalesError(InventoryError):
    """Base error for manual sales, returns, exchanges, and order voiding."""


class DuplicateOrderRefError(SalesError):
    """Raised when a client-generated ``order_ref`` has already been saved (idempotency guard)."""

    def __init__(self, order_ref: str) -> None:
        super().__init__(
            f"订单编号 {order_ref!r} 已存在，请勿重复提交。",
            code="DUPLICATE_ORDER_REF",
        )


class OrderNotFoundError(SalesError):
    """Raised when looking up or voiding an unknown ``order_ref``."""

    def __init__(self, order_ref: str) -> None:
        super().__init__(
            f"未找到订单 {order_ref!r}。",
            code="ORDER_NOT_FOUND",
        )


class OrderAlreadyVoidedError(SalesError):
    """Raised when attempting to void an order that has already been voided."""

    def __init__(self, order_ref: str) -> None:
        super().__init__(
            f"订单 {order_ref!r} 已作废，不能重复作废。",
            code="ORDER_ALREADY_VOIDED",
        )


class ReturnLimitExceededError(SalesError):
    """Raised when a return referencing an original order exceeds the remaining returnable qty."""


# ---------------------------------------------------------------------------
# Discount helper (free-form; NEVER auto-classified as promotion)
# ---------------------------------------------------------------------------


def parse_freeform_discount_rate(discount_raw: str | None) -> float | None:
    """Best-effort parser for free-form Chinese/percentage discount text.

    Examples:
    - ``"8折"`` -> ``0.20`` (20% off)
    - ``"5.8折"`` -> ``0.42`` (42% off)
    - ``"20%"`` / ``"20% off"`` -> ``0.20``
    - ``"老客抹零减10元"`` -> ``None`` (stored verbatim in ``discount_raw``)

    Never raises on free-form owner notes and never classifies discounts as promotions.
    """
    if discount_raw is None:
        return None
    text = str(discount_raw).strip()
    if not text or text in ("-", "--"):
        return None

    m_zhe = _ZHE_RE.match(text)
    if m_zhe:
        zhe = float(m_zhe.group(1))
        if 0.0 <= zhe <= 10.0:
            return round(1.0 - (zhe / 10.0), 4)
        return None

    m_pct = _PCT_OFF_RE.match(text)
    if m_pct:
        pct = float(m_pct.group(1))
        if 0.0 <= pct <= 100.0:
            return round(pct / 100.0, 4)
        return None

    return None


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class OrderLineInput(BaseModel):
    """Single line inside a manual order (sale, gift, or return)."""

    sku: str
    line_type: Literal["sale", "gift", "return"] = "sale"
    quantity: int | float | str | Decimal
    entry_unit: Literal["set", "piece", "base"] | None = None
    entered_unit_price: float | None = None
    line_total: float | None = None
    discount_raw: str | None = None
    is_resalable: bool = True
    original_order_ref: str | None = None
    note: str | None = None


class SaleLineDTO(BaseModel):
    sale_id: str
    date: str
    timestamp: str
    order_ref: str
    exchange_ref: str | None = None
    original_order_ref: str | None = None
    store_id: str
    sku: str
    product_name: str
    unit_of_measure: str
    pieces_per_set: int
    quantity_base: int
    quantity_display: str
    display_unit: str
    entered_unit_price: float
    line_total: float
    discount_rate: float | None = None
    discount_raw: str | None = None
    is_return: bool
    is_resalable: bool
    is_gift: bool
    is_inventory_tracked: bool
    note: str | None = None
    voided_at: str | None = None
    void_reason: str | None = None
    ledger_event_id: str | None = None


class OrderResultDTO(BaseModel):
    order_ref: str
    order_type: str
    store_id: str
    timestamp: str
    date: str
    exchange_ref: str | None = None
    lines: list[SaleLineDTO]
    total_sales_amount: float
    total_refund_amount: float
    net_amount: float
    ledger_events_posted: int
    operator: str | None = None
    note: str | None = None
    voided_at: str | None = None
    void_reason: str | None = None


class VoidOrderResultDTO(BaseModel):
    order_ref: str
    store_id: str
    voided_at: str
    void_reason: str
    voided_sales_count: int
    reversing_ledger_events: list[str]


# ---------------------------------------------------------------------------
# SalesService
# ---------------------------------------------------------------------------


class SalesService:
    """Manual sales entry (sale/gift/return/exchange) and atomic order voiding."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        product_service: ProductService | None = None,
        inventory_service: InventoryService | None = None,
        config: AppConfig | None = None,
    ) -> None:
        self.store = store
        self.config = config if config is not None else load_config()
        self.product_service = (
            product_service
            if product_service is not None
            else ProductService(store, config=self.config)
        )
        self.inventory_service = (
            inventory_service
            if inventory_service is not None
            else InventoryService(store, product_service=self.product_service, config=self.config)
        )
        self.tz_name = self.config.ims.timezone or DEFAULT_TIMEZONE
        self.default_store_id = self.config.ims.default_store_id

    def _validate_product_for_sale(self, conn: sqlite3.Connection, sku: str) -> ProductDTO:
        try:
            prod = self.product_service._get_product_conn(conn, sku)
        except ProductNotFoundError as exc:
            raise SalesError(
                f"商品编号 {sku!r} 不存在，请检查后重试。",
                code="SKU_NOT_FOUND",
            ) from exc

        if prod.status != ProductStatus.ACTIVE.value:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）当前已停售/未启用，如需开单请先在「商品管理」页重新启用。",
                code="DISCONTINUED_PRODUCT",
            )

        if prod.is_inventory_tracked and not prod.pieces_per_set_confirmed:
            raise SalesError(
                f"套装商品 {prod.sku}（{prod.name}，建议每套{prod.pieces_per_set}件）尚未确认每套件数，"
                "请先在「商品管理」页确认后再开单。",
                code="UNCONFIRMED_SET_SIZE",
            )
        return prod

    def _resolve_line_unit_and_qty(
        self,
        prod: ProductDTO,
        line: OrderLineInput,
    ) -> tuple[int, str, Decimal]:
        """Parse and validate quantity & display_unit -> ``(qty_base_int, display_unit, qty_dec)``."""
        if isinstance(line.quantity, bool):
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）数量格式错误。",
                code="INVALID_QUANTITY",
            )
        try:
            qty_dec = (
                line.quantity
                if isinstance(line.quantity, Decimal)
                else Decimal(str(line.quantity).strip())
            )
        except InvalidOperation as exc:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）数量不是有效数字：{line.quantity!r}。",
                code="INVALID_QUANTITY",
            ) from exc

        if not qty_dec.is_finite() or qty_dec <= 0:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）数量必须大于 0。",
                code="QUANTITY_MUST_BE_POSITIVE",
            )

        uom = prod.unit_of_measure
        pps = prod.pieces_per_set

        if pps > 1:
            if line.entry_unit not in ("set", "piece"):
                raise SalesError(
                    f"套装商品 {prod.sku}（{prod.name}，每套{pps}件）开单时必须选择「整套/整盒（set）」或「单件/单瓶（piece）」。",
                    code="SET_ENTRY_UNIT_REQUIRED",
                )
            display_unit = line.entry_unit
            try:
                qty_base = to_base_int(qty_dec, uom, pieces_per_set=pps, entry_unit=display_unit)
            except ValueError as exc:
                raise SalesError(
                    f"套装商品 {prod.sku}（{prod.name}）仅支持整数数量，不允许输入小数（当前输入：{line.quantity!r}）。",
                    code="DECIMAL_NOT_ALLOWED",
                ) from exc
        else:
            if line.entry_unit == "set":
                raise SalesError(
                    f"非套装商品 {prod.sku}（{prod.name}）不支持按套销售，请使用基本单位。",
                    code="INVALID_ENTRY_UNIT",
                )
            display_unit = "base"
            try:
                qty_base = to_base_int(qty_dec, uom, pieces_per_set=1, entry_unit="base")
            except ValueError as exc:
                if is_weight_volume_unit(uom):
                    raise SalesError(
                        f"称重/体积商品 {prod.sku}（{prod.name}，单位：{uom}）最多支持 3 位小数：{line.quantity!r}。",
                        code="WEIGHT_PRECISION_EXCEEDED",
                    ) from exc
                raise SalesError(
                    f"按件计商品 {prod.sku}（{prod.name}，单位：{uom}）仅支持整数数量，不允许输入小数（当前输入：{line.quantity!r}）。",
                    code="DECIMAL_NOT_ALLOWED",
                ) from exc

        if qty_base <= 0:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）数量必须大于 0。",
                code="QUANTITY_MUST_BE_POSITIVE",
            )
        return qty_base, display_unit, qty_dec

    def _resolve_pricing(
        self,
        prod: ProductDTO,
        line: OrderLineInput,
        *,
        display_unit: str,
        qty_dec: Decimal,
    ) -> tuple[float, float, float | None, str | None]:
        """Compute ``(entered_unit_price, authoritative_line_total, discount_rate, discount_raw)``."""
        disc_raw = (
            None
            if line.discount_raw is None or not str(line.discount_raw).strip()
            else str(line.discount_raw).strip()
        )
        disc_rate = parse_freeform_discount_rate(disc_raw)

        if line.line_type == "gift":
            if line.line_total is not None and round(float(line.line_total), 2) != 0.0:
                raise SalesError(
                    f"赠品行 {prod.sku}（{prod.name}）的金额必须为 0（当前输入：{line.line_total}）。",
                    code="GIFT_MUST_BE_ZERO_REVENUE",
                )
            return 0.0, 0.0, None, disc_raw

        if line.entered_unit_price is not None:
            unit_price = round(float(line.entered_unit_price), 2)
        elif prod.pieces_per_set > 1 and display_unit == "piece":
            unit_price = default_single_piece_price(
                prod.price, prod.pieces_per_set, prod.default_piece_price
            )
        else:
            unit_price = round(float(prod.price), 2)

        if unit_price < 0:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）单价不能为负数（{unit_price}）。",
                code="NEGATIVE_PRICE",
            )

        if line.line_total is not None:
            final_total = round(float(line.line_total), 2)
        else:
            gross = Decimal(str(unit_price)) * qty_dec
            if disc_rate is not None:
                final_total = round(float(gross * Decimal(str(1.0 - disc_rate))), 2)
            else:
                final_total = round(float(gross), 2)

        if final_total < 0:
            raise SalesError(
                f"商品 {prod.sku}（{prod.name}）行金额不能为负数（{final_total}）。",
                code="NEGATIVE_LINE_TOTAL",
            )
        return unit_price, final_total, disc_rate, disc_raw

    def _derive_order_type(
        self,
        lines: Sequence[OrderLineInput],
        exchange_ref: str | None,
    ) -> str:
        if exchange_ref is not None:
            return "exchange"
        types = {ln.line_type for ln in lines}
        if len(types) == 1:
            return next(iter(types))
        return "mixed"

    def record_order(
        self,
        order_ref: str,
        lines: Sequence[OrderLineInput],
        *,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        exchange_ref: str | None = None,
        allow_negative_stock: bool = False,
        operator: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> OrderResultDTO:
        """Atomically save a multi-line order (``sales_orders`` + ``sales`` + ``inventory_ledger``)."""
        clean_order_ref = order_ref.strip()
        if not clean_order_ref:
            raise SalesError("订单编号（order_ref）不能为空。", code="ORDER_REF_REQUIRED")
        if not lines:
            raise SalesError("订单至少需要包含一条商品明细。", code="EMPTY_ORDER")
        if source not in {e.value for e in RecordSource}:
            raise SalesError(f"无效的数据来源：{source!r}。", code="INVALID_SOURCE")

        target_store = store_id or self.default_store_id
        clean_note = None if note is None or not note.strip() else note.strip()
        clean_exchange_ref = (
            None if exchange_ref is None or not exchange_ref.strip() else exchange_ref.strip()
        )
        order_type = self._derive_order_type(lines, clean_exchange_ref)

        with self.store.transaction() as conn:
            # 1. Timestamp validation (Asia/Shanghai; no future, no pre-opening)
            ts_iso, date_iso = validate_transaction_timestamp(
                conn,
                target_store,
                timestamp,
                tz_name=self.tz_name,
                now_override=now_override,
            )
            created_iso = now_local_iso(self.tz_name)

            # 2. Idempotency check (also backed by DB PRIMARY KEY on sales_orders.order_ref)
            dup = conn.execute(
                "SELECT 1 FROM sales_orders WHERE order_ref = ?", (clean_order_ref,)
            ).fetchone()
            if dup is not None:
                raise DuplicateOrderRefError(clean_order_ref)

            # 3. Validate EVERY line before any write
            prepared: list[dict[str, Any]] = []
            net_sellable_deltas: dict[str, int] = {}
            prod_by_sku: dict[str, ProductDTO] = {}
            return_claim_by_orig: dict[tuple[str, str], int] = {}

            for line in lines:
                sku = line.sku.strip()
                prod = self._validate_product_for_sale(conn, sku)
                prod_by_sku[prod.sku] = prod

                qty_base, display_unit, qty_dec = self._resolve_line_unit_and_qty(prod, line)
                unit_price, line_total, disc_rate, disc_raw = self._resolve_pricing(
                    prod, line, display_unit=display_unit, qty_dec=qty_dec
                )

                orig_ref = (
                    None
                    if line.original_order_ref is None or not line.original_order_ref.strip()
                    else line.original_order_ref.strip()
                )
                if orig_ref is not None and line.line_type != "return":
                    raise SalesError(
                        f"只有退货行才能关联原订单编号（{orig_ref!r}）。",
                        code="ORIGINAL_ORDER_RETURN_ONLY",
                    )

                if line.line_type == "return" and orig_ref is not None:
                    # Validate original order exists and is not voided
                    orig_hdr = conn.execute(
                        "SELECT order_ref, voided_at FROM sales_orders WHERE order_ref = ?",
                        (orig_ref,),
                    ).fetchone()
                    if orig_hdr is None:
                        raise ReturnLimitExceededError(
                            f"原订单编号 {orig_ref!r} 不存在，无法关联退货。",
                            code="ORIGINAL_ORDER_NOT_FOUND",
                        )
                    if orig_hdr["voided_at"] is not None:
                        raise ReturnLimitExceededError(
                            f"原订单 {orig_ref!r} 已作废，无法对其办理退货。",
                            code="ORIGINAL_ORDER_VOIDED",
                        )
                    key = (orig_ref, prod.sku)
                    return_claim_by_orig[key] = return_claim_by_orig.get(key, 0) + qty_base

                # Compute ledger delta for tracked products only (services -> sales row ONLY)
                ledger_reason: str | None = None
                ledger_status: str | None = None
                ledger_delta: int = 0
                if prod.is_inventory_tracked:
                    if line.line_type == "sale":
                        ledger_reason = MovementReason.SALE.value
                        ledger_status = StockStatus.SELLABLE.value
                        ledger_delta = -qty_base
                    elif line.line_type == "gift":
                        ledger_reason = MovementReason.GIFT_OUT.value
                        ledger_status = StockStatus.SELLABLE.value
                        ledger_delta = -qty_base
                    else:  # return
                        ledger_reason = MovementReason.RETURN.value
                        ledger_status = (
                            StockStatus.SELLABLE.value
                            if line.is_resalable
                            else StockStatus.DAMAGED.value
                        )
                        ledger_delta = qty_base

                    if ledger_status == StockStatus.SELLABLE.value:
                        net_sellable_deltas[prod.sku] = (
                            net_sellable_deltas.get(prod.sku, 0) + ledger_delta
                        )

                line_note = (
                    None
                    if line.note is None or not str(line.note).strip()
                    else str(line.note).strip()
                )
                prepared.append(
                    {
                        "prod": prod,
                        "line": line,
                        "qty_base": qty_base,
                        "display_unit": display_unit,
                        "unit_price": unit_price,
                        "line_total": line_total,
                        "disc_rate": disc_rate,
                        "disc_raw": disc_raw,
                        "orig_ref": orig_ref,
                        "ledger_reason": ledger_reason,
                        "ledger_status": ledger_status,
                        "ledger_delta": ledger_delta,
                        "line_note": line_note,
                    }
                )

            # 4. Enforce return quantity limit against optional original_order_ref
            for (orig_ref, sku), requested_return_base in return_claim_by_orig.items():
                sold_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity_base), 0) AS qty
                    FROM sales
                    WHERE order_ref = ? AND sku = ? AND is_return = 0 AND voided_at IS NULL
                    """,
                    (orig_ref, sku),
                ).fetchone()
                sold_base = int(sold_row["qty"]) if sold_row is not None else 0

                prev_ret_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity_base), 0) AS qty
                    FROM sales
                    WHERE original_order_ref = ? AND sku = ? AND is_return = 1 AND voided_at IS NULL
                    """,
                    (orig_ref, sku),
                ).fetchone()
                prev_ret_base = int(prev_ret_row["qty"]) if prev_ret_row is not None else 0
                remaining = sold_base - prev_ret_base

                if requested_return_base > remaining:
                    p = prod_by_sku[sku]
                    req_d = format_stock_display(requested_return_base, p.unit_of_measure, p.pieces_per_set)
                    rem_d = format_stock_display(max(0, remaining), p.unit_of_measure, p.pieces_per_set)
                    sold_d = format_stock_display(sold_base, p.unit_of_measure, p.pieces_per_set)
                    raise ReturnLimitExceededError(
                        f"商品 {sku}（{p.name}）退货数量（{req_d}）超过原订单 {orig_ref} 的可退数量（{rem_d}，原单售出 {sold_d}）。",
                        code="RETURN_EXCEEDS_SOLD",
                    )

            # 5. Negative sellable stock check across all tracked SKUs in the order
            shortages: list[dict[str, Any]] = []
            for sku, net_delta in net_sellable_deltas.items():
                if net_delta >= 0:
                    continue
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity_change), 0) AS qty
                    FROM inventory_ledger
                    WHERE store_id = ? AND sku = ? AND stock_status = 'sellable'
                    """,
                    (target_store, sku),
                ).fetchone()
                cur_bal = int(row["qty"]) if row is not None else 0
                proj_bal = cur_bal + net_delta
                if proj_bal < 0:
                    p = prod_by_sku[sku]
                    shortages.append(
                        {
                            "sku": sku,
                            "name": p.name,
                            "current_sellable_base": cur_bal,
                            "projected_sellable_base": proj_bal,
                            "current_display": format_stock_display(cur_bal, p.unit_of_measure, p.pieces_per_set),
                            "projected_display": format_stock_display(proj_bal, p.unit_of_measure, p.pieces_per_set),
                        }
                    )

            if shortages and not (allow_negative_stock and clean_note):
                details = "；".join(
                    f"{s['sku']}（{s['name']}）：当前 {s['current_display']} -> 扣减后 {s['projected_display']}"
                    for s in shortages
                )
                raise NegativeStockError(
                    f"以下商品库存不足，保存后将变为负库存：{details}。如确认继续开单，请勾选允许负库存并填写原因备注。",
                    shortages=shortages,
                )

            # 6. Insert sales_orders header (DB PRIMARY KEY guard against concurrent duplicates)
            hdr_orig_ref = next(
                (item["orig_ref"] for item in prepared if item["orig_ref"] is not None),
                None,
            )
            try:
                conn.execute(
                    """
                    INSERT INTO sales_orders (
                        order_ref, store_id, order_type, timestamp, date,
                        exchange_ref, original_order_ref, operator, note,
                        source, voided_at, void_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        clean_order_ref,
                        target_store,
                        order_type,
                        ts_iso,
                        date_iso,
                        clean_exchange_ref,
                        hdr_orig_ref,
                        operator,
                        clean_note,
                        source,
                        created_iso,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateOrderRefError(clean_order_ref) from exc

            # 7. Insert sales lines + matching inventory_ledger rows atomically
            result_lines: list[SaleLineDTO] = []
            ledger_events_posted = 0
            total_sales_amt = Decimal("0.00")
            total_refund_amt = Decimal("0.00")

            for item in prepared:
                prod = item["prod"]
                line = item["line"]
                sale_id = f"SALE-{uuid.uuid4().hex[:12].upper()}"
                is_return = line.line_type == "return"
                is_gift = line.line_type == "gift"
                is_resalable = bool(line.is_resalable) if is_return else False

                combined_note = item["line_note"] or clean_note
                if clean_exchange_ref is not None:
                    ex_prefix = f"换货[{clean_exchange_ref}]"
                    combined_note = f"{ex_prefix} {combined_note}" if combined_note else ex_prefix

                conn.execute(
                    """
                    INSERT INTO sales (
                        sale_id, date, timestamp, order_ref, exchange_ref,
                        original_order_ref, store_id, sku, quantity_base,
                        display_unit, entered_unit_price, line_total,
                        discount_rate, discount_raw, is_return, is_resalable,
                        is_gift, is_unpriced, is_bulk_order, promo_id,
                        source, import_batch_id, note, voided_at, void_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, NULL, ?, NULL, NULL)
                    """,
                    (
                        sale_id,
                        date_iso,
                        ts_iso,
                        clean_order_ref,
                        clean_exchange_ref,
                        item["orig_ref"],
                        target_store,
                        prod.sku,
                        item["qty_base"],
                        item["display_unit"],
                        item["unit_price"],
                        item["line_total"],
                        item["disc_rate"],
                        item["disc_raw"],
                        int(is_return),
                        int(is_resalable),
                        int(is_gift),
                        source,
                        combined_note,
                    ),
                )

                ledger_event_id: str | None = None
                if prod.is_inventory_tracked:
                    ledger_event_id = f"LED-{uuid.uuid4().hex[:12].upper()}"
                    conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            event_id, timestamp, store_id, sku, quantity_change,
                            reason, stock_status, expiry_date, operator, ref_id,
                            note, source, import_batch_id, is_synthetic
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                        """,
                        (
                            ledger_event_id,
                            ts_iso,
                            target_store,
                            prod.sku,
                            item["ledger_delta"],
                            item["ledger_reason"],
                            item["ledger_status"],
                            operator,
                            clean_order_ref,
                            combined_note,
                            source,
                        ),
                    )
                    ledger_events_posted += 1

                if is_return:
                    total_refund_amt += Decimal(f"{item['line_total']:.2f}")
                else:
                    total_sales_amt += Decimal(f"{item['line_total']:.2f}")

                result_lines.append(
                    SaleLineDTO(
                        sale_id=sale_id,
                        date=date_iso,
                        timestamp=ts_iso,
                        order_ref=clean_order_ref,
                        exchange_ref=clean_exchange_ref,
                        original_order_ref=item["orig_ref"],
                        store_id=target_store,
                        sku=prod.sku,
                        product_name=prod.name,
                        unit_of_measure=prod.unit_of_measure,
                        pieces_per_set=prod.pieces_per_set,
                        quantity_base=item["qty_base"],
                        quantity_display=format_stock_display(
                            item["qty_base"], prod.unit_of_measure, prod.pieces_per_set
                        ),
                        display_unit=item["display_unit"],
                        entered_unit_price=item["unit_price"],
                        line_total=item["line_total"],
                        discount_rate=item["disc_rate"],
                        discount_raw=item["disc_raw"],
                        is_return=is_return,
                        is_resalable=is_resalable,
                        is_gift=is_gift,
                        is_inventory_tracked=prod.is_inventory_tracked,
                        note=combined_note,
                        voided_at=None,
                        void_reason=None,
                        ledger_event_id=ledger_event_id,
                    )
                )

        net_amt = float((total_sales_amt - total_refund_amt).quantize(Decimal("0.01")))
        return OrderResultDTO(
            order_ref=clean_order_ref,
            order_type=order_type,
            store_id=target_store,
            timestamp=ts_iso,
            date=date_iso,
            exchange_ref=clean_exchange_ref,
            lines=result_lines,
            total_sales_amount=float(total_sales_amt),
            total_refund_amount=float(total_refund_amt),
            net_amount=net_amt,
            ledger_events_posted=ledger_events_posted,
            operator=operator,
            note=clean_note,
            voided_at=None,
            void_reason=None,
        )

    def record_exchange(
        self,
        order_ref: str,
        *,
        return_line: OrderLineInput,
        replacement_line: OrderLineInput,
        exchange_ref: str | None = None,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        allow_negative_stock: bool = False,
        operator: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> OrderResultDTO:
        """Record an exchange as 2 linked lines (return + replacement) sharing ``exchange_ref``."""
        if return_line.line_type != "return":
            raise SalesError(
                "换货单的退回行必须为退货类型（line_type='return'）。",
                code="INVALID_EXCHANGE_LINES",
            )
        if replacement_line.line_type not in ("sale", "gift"):
            raise SalesError(
                "换货单的换出新商品行必须为销售或赠品类型（line_type='sale'/'gift'）。",
                code="INVALID_EXCHANGE_LINES",
            )
        shared_ex_ref = (
            exchange_ref.strip()
            if exchange_ref is not None and exchange_ref.strip()
            else f"EXCH-{uuid.uuid4().hex[:10].upper()}"
        )
        return self.record_order(
            order_ref,
            [return_line, replacement_line],
            store_id=store_id,
            timestamp=timestamp,
            exchange_ref=shared_ex_ref,
            allow_negative_stock=allow_negative_stock,
            operator=operator,
            note=note,
            source=source,
            now_override=now_override,
        )

    def void_order(
        self,
        order_ref: str,
        *,
        void_reason: str,
        operator: str | None = None,
        now_override: dt.datetime | None = None,
    ) -> VoidOrderResultDTO:
        """Void an entire order (all lines, including both lines of an exchange) in ONE transaction.

        Posts reversing ledger entries for every ledger movement linked to ``order_ref``
        AND marks ``sales_orders`` and ``sales`` rows with ``voided_at`` + ``void_reason``.
        Double-voiding is rejected (``ORDER_ALREADY_VOIDED``).
        """
        clean_order_ref = order_ref.strip()
        clean_reason = void_reason.strip()
        if not clean_reason:
            raise SalesError("作废订单必须填写作废原因。", code="VOID_REASON_REQUIRED")

        with self.store.transaction() as conn:
            hdr = conn.execute(
                "SELECT * FROM sales_orders WHERE order_ref = ?", (clean_order_ref,)
            ).fetchone()
            if hdr is None:
                raise OrderNotFoundError(clean_order_ref)
            if hdr["voided_at"] is not None:
                raise OrderAlreadyVoidedError(clean_order_ref)

            store_id = str(hdr["store_id"])
            void_ts, _ = validate_transaction_timestamp(
                conn,
                store_id,
                None,
                tz_name=self.tz_name,
                now_override=now_override,
            )

            orig_ledger_rows = conn.execute(
                """
                SELECT * FROM inventory_ledger
                WHERE ref_id = ?
                ORDER BY rowid ASC
                """,
                (clean_order_ref,),
            ).fetchall()

            reversing_ids: list[str] = []
            for lr in orig_ledger_rows:
                rev_id = f"VOID-{uuid.uuid4().hex[:12].upper()}"
                conn.execute(
                    """
                    INSERT INTO inventory_ledger (
                        event_id, timestamp, store_id, sku, quantity_change,
                        reason, stock_status, expiry_date, operator, ref_id,
                        note, source, import_batch_id, is_synthetic
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                    """,
                    (
                        rev_id,
                        void_ts,
                        str(lr["store_id"]),
                        str(lr["sku"]),
                        -int(lr["quantity_change"]),
                        MovementReason.MANUAL_ADJUSTMENT.value,
                        str(lr["stock_status"]),
                        operator,
                        clean_order_ref,
                        f"VOID: {clean_reason}",
                        RecordSource.MANUAL.value,
                    ),
                )
                reversing_ids.append(rev_id)

            conn.execute(
                """
                UPDATE sales_orders
                SET voided_at = ?, void_reason = ?
                WHERE order_ref = ?
                """,
                (void_ts, clean_reason, clean_order_ref),
            )
            cur = conn.execute(
                """
                UPDATE sales
                SET voided_at = ?, void_reason = ?
                WHERE order_ref = ? AND voided_at IS NULL
                """,
                (void_ts, clean_reason, clean_order_ref),
            )
            voided_count = cur.rowcount

        return VoidOrderResultDTO(
            order_ref=clean_order_ref,
            store_id=store_id,
            voided_at=void_ts,
            void_reason=clean_reason,
            voided_sales_count=voided_count,
            reversing_ledger_events=reversing_ids,
        )

    def list_sales(
        self,
        *,
        store_id: str | None = None,
        sku: str | None = None,
        order_ref: str | None = None,
        start_date: dt.date | str | None = None,
        end_date: dt.date | str | None = None,
        include_voided: bool = False,
        limit: int = 200,
    ) -> list[SaleLineDTO]:
        """Query recorded sales lines (excludes voided orders by default)."""
        target_store = store_id or self.default_store_id
        clauses = ["s.store_id = ?"]
        params: list[Any] = [target_store]

        if not include_voided:
            clauses.append("s.voided_at IS NULL")
        if sku is not None:
            clauses.append("s.sku = ?")
            params.append(sku)
        if order_ref is not None:
            clauses.append("s.order_ref = ?")
            params.append(order_ref)
        if start_date is not None:
            sd = start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)[:10]
            clauses.append("s.date >= ?")
            params.append(sd)
        if end_date is not None:
            ed = end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)[:10]
            clauses.append("s.date <= ?")
            params.append(ed)

        sql = f"""
            SELECT
                s.*,
                p.name AS product_name,
                p.unit_of_measure AS product_uom,
                p.pieces_per_set AS product_pps,
                p.is_inventory_tracked AS product_tracked
            FROM sales s
            JOIN products p ON p.sku = s.sku
            WHERE {' AND '.join(clauses)}
            ORDER BY s.timestamp DESC, s.rowid DESC
            LIMIT ?
        """
        params.append(int(limit))

        with self.store.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        out: list[SaleLineDTO] = []
        for r in rows:
            uom = str(r["product_uom"])
            pps = int(r["product_pps"])
            q_base = int(r["quantity_base"])
            out.append(
                SaleLineDTO(
                    sale_id=str(r["sale_id"]),
                    date=str(r["date"]),
                    timestamp=str(r["timestamp"]),
                    order_ref=str(r["order_ref"]),
                    exchange_ref=r["exchange_ref"],
                    original_order_ref=r["original_order_ref"],
                    store_id=str(r["store_id"]),
                    sku=str(r["sku"]),
                    product_name=str(r["product_name"]),
                    unit_of_measure=uom,
                    pieces_per_set=pps,
                    quantity_base=q_base,
                    quantity_display=format_stock_display(q_base, uom, pps),
                    display_unit=str(r["display_unit"]),
                    entered_unit_price=float(r["entered_unit_price"]),
                    line_total=float(r["line_total"]),
                    discount_rate=(
                        None if r["discount_rate"] is None else float(r["discount_rate"])
                    ),
                    discount_raw=r["discount_raw"],
                    is_return=bool(r["is_return"]),
                    is_resalable=bool(r["is_resalable"]),
                    is_gift=bool(r["is_gift"]),
                    is_inventory_tracked=bool(r["product_tracked"]),
                    note=r["note"],
                    voided_at=r["voided_at"],
                    void_reason=r["void_reason"],
                )
            )
        return out

    def get_order(self, order_ref: str) -> OrderResultDTO:
        """Fetch an order header and all its lines by ``order_ref``."""
        with self.store.read_connection() as conn:
            hdr = conn.execute(
                "SELECT * FROM sales_orders WHERE order_ref = ?", (order_ref.strip(),)
            ).fetchone()
            if hdr is None:
                raise OrderNotFoundError(order_ref)
            ledger_cnt = conn.execute(
                "SELECT COUNT(*) FROM inventory_ledger WHERE ref_id = ? AND note NOT LIKE 'VOID:%'",
                (order_ref.strip(),),
            ).fetchone()[0]

        lines = self.list_sales(
            store_id=str(hdr["store_id"]),
            order_ref=order_ref.strip(),
            include_voided=True,
            limit=500,
        )
        total_sales = sum((Decimal(f"{ln.line_total:.2f}") for ln in lines if not ln.is_return), Decimal("0.00"))
        total_refund = sum((Decimal(f"{ln.line_total:.2f}") for ln in lines if ln.is_return), Decimal("0.00"))
        return OrderResultDTO(
            order_ref=str(hdr["order_ref"]),
            order_type=str(hdr["order_type"]),
            store_id=str(hdr["store_id"]),
            timestamp=str(hdr["timestamp"]),
            date=str(hdr["date"]),
            exchange_ref=hdr["exchange_ref"],
            lines=lines,
            total_sales_amount=float(total_sales),
            total_refund_amount=float(total_refund),
            net_amount=float((total_sales - total_refund).quantize(Decimal("0.01"))),
            ledger_events_posted=int(ledger_cnt),
            operator=hdr["operator"],
            note=hdr["note"],
            voided_at=hdr["voided_at"],
            void_reason=hdr["void_reason"],
        )
