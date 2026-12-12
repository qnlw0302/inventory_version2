"""IMS Milestone I2: Opening Stocktake Import, Current Stock Queries & Movement History.

Design invariants:
- Pure business service; NEVER imports ``streamlit``, ``plotly``,
  ``replenish.forecasting``, or ``replenish.evaluation``.
- All quantities are stored strictly as INTEGER base units in SQLite
  (pieces for count/set products; milli-units for weight/volume products).
- Opening stocktake enforces:
  * At most ONE active/posted opening stocktake per store.
  * ``opening_balance`` MUST be a SKU's first ledger entry.
  * ``pieces_per_set_confirmed == 1`` required — collects and reports ALL
    blocked SKUs at once so the owner can fix them in bulk.
  * Non-tracked services and discontinued/inactive products are rejected.
  * Decimals are rejected for count/set SKUs and accepted for weight/volume units.
  * Optional ``expiry_date`` (``YYYY-MM-DD``) and optional ``damaged`` quantities.
- Current stock is ALWAYS derived by summing ``inventory_ledger`` per
  ``(store_id, sku, stock_status)`` and formatted via ``format_stock_display()``.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import openpyxl
import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel

from replenish.config import AppConfig, load_config
from replenish.data.file_adapter import FileImportError
from replenish.domain.enums import MovementReason, ProductStatus, RecordSource, StockStatus
from replenish.domain.inventory import validate_expiry_date
from replenish.domain.units import (
    DEFAULT_TIMEZONE,
    format_stock_display,
    is_weight_volume_unit,
    local_date_iso,
    now_local,
    now_local_iso,
    sets_and_pieces_to_base_int,
    to_base_int,
)
from replenish.services.product_service import (
    InactiveProductError,
    ProductDTO,
    ProductNotFoundError,
    ProductService,
    UnconfirmedSetSizeError,
    UntrackedProductError,
)
from replenish.storage.sqlite_store import SQLiteStore

_OPENING_SHEET_NAME = "opening_stocktake"
_BLOCKED_SHEET_NAME = "blocked_unconfirmed_sets"
_INSTRUCTIONS_SHEET_NAME = "instructions"

_NOT_APPLICABLE_MARKER = "不填"

_OPENING_TEMPLATE_COLUMNS = [
    "商品编号",
    "商品名称",
    "品牌",
    "类别",
    "规格",
    "单位",
    "每套件数",
    "整套数",
    "散件数",
    "数量",
    "保质日期",
    "损坏整套数",
    "损坏散件数",
    "损坏数量",
    "备注",
]

_OPENING_HEADER_ALIASES: dict[str, str] = {
    "商品编号": "sku",
    "商品名称": "name",
    "品牌": "brand_label",
    "类别": "category_label",
    "规格": "spec",
    "单位": "unit_of_measure",
    "每套件数": "pieces_per_set",
    "整套数": "whole_sets",
    "散件数": "loose_pieces",
    "数量": "quantity",
    "保质日期": "expiry_date",
    "损坏整套数": "damaged_whole_sets",
    "损坏散件数": "damaged_loose_pieces",
    "损坏数量": "damaged_quantity",
    "备注": "note",
    "sku": "sku",
    "name": "name",
    "whole_sets": "whole_sets",
    "loose_pieces": "loose_pieces",
    "quantity": "quantity",
    "expiry_date": "expiry_date",
    "damaged_whole_sets": "damaged_whole_sets",
    "damaged_loose_pieces": "damaged_loose_pieces",
    "damaged_quantity": "damaged_quantity",
    "note": "note",
}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class InventoryError(ValueError):
    """Base error for IMS inventory & transaction operations with error code + Chinese message."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "INVENTORY_ERROR",
        zh_message: str | None = None,
    ) -> None:
        self.code = code
        self.zh_message = zh_message or message
        formatted = (
            message if message.startswith(f"[{code}]") else f"[{code}] {self.zh_message}"
        )
        super().__init__(formatted)


class NegativeStockError(InventoryError):
    """Raised when an outbound movement would drive sellable stock negative without confirmation."""

    def __init__(
        self,
        zh_message: str,
        *,
        shortages: list[dict[str, Any]],
    ) -> None:
        self.shortages = shortages
        super().__init__(
            zh_message,
            code="NEGATIVE_STOCK_REQUIRES_CONFIRM",
            zh_message=zh_message,
        )


class InsufficientDamagedStockError(InventoryError):
    """Raised when damaged_writeoff or outbound damaged adjustment exceeds damaged stock."""

    def __init__(self, zh_message: str) -> None:
        super().__init__(
            zh_message,
            code="INSUFFICIENT_DAMAGED_STOCK",
            zh_message=zh_message,
        )


class InvalidTimestampError(InventoryError):
    """Raised when a transaction timestamp is in the future or before the opening stocktake."""


class NonReversibleLedgerError(InventoryError):
    """Raised when standalone ledger reversal is attempted on a sales, opening, or reversed event."""


class OpeningStocktakeExistsError(InventoryError):
    """Raised when attempting a second opening stocktake for the same store."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="OPENING_STOCKTAKE_EXISTS", zh_message=message)


class OpeningStocktakeValidationError(InventoryError):
    """Aggregated validation error listing ALL blocked/invalid SKUs in one pass."""

    def __init__(
        self,
        message: str,
        *,
        unconfirmed_skus: list[dict[str, Any]] | None = None,
        untracked_skus: list[str] | None = None,
        discontinued_skus: list[str] | None = None,
        unknown_skus: list[str] | None = None,
        already_has_ledger_skus: list[str] | None = None,
        row_errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.unconfirmed_skus: list[dict[str, Any]] = unconfirmed_skus or []
        self.untracked_skus: list[str] = untracked_skus or []
        self.discontinued_skus: list[str] = discontinued_skus or []
        self.unknown_skus: list[str] = unknown_skus or []
        self.already_has_ledger_skus: list[str] = already_has_ledger_skus or []
        self.row_errors: list[str] = row_errors or []


class OpeningBalanceNotFirstError(OpeningStocktakeValidationError):
    """Raised when opening_balance is attempted for a SKU that already has ledger entries."""


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class OpeningStocktakeLineInput(BaseModel):
    """Single SKU count line for an opening stocktake (service API or Excel import)."""

    sku: str
    whole_sets: int | float | str | Decimal | None = None
    loose_pieces: int | float | str | Decimal | None = None
    quantity: int | float | str | Decimal | None = None
    damaged_whole_sets: int | float | str | Decimal | None = None
    damaged_loose_pieces: int | float | str | Decimal | None = None
    damaged_quantity: int | float | str | Decimal | None = None
    expiry_date: dt.date | dt.datetime | str | None = None
    note: str | None = None


class OpeningStocktakeResult(BaseModel):
    stocktake_id: str
    store_id: str
    count_timestamp: str
    posted_at: str
    lines_count: int
    ledger_events_posted: int
    sellable_events: int
    damaged_events: int
    zero_count_lines: int


class StockBalanceDTO(BaseModel):
    store_id: str
    sku: str
    name: str
    brand: str
    brand_label: str
    category: str
    category_label: str
    spec: str | None = None
    unit_of_measure: str
    pieces_per_set: int
    pieces_per_set_confirmed: bool
    status: str
    sellable_base_qty: int
    sellable_display: str
    damaged_base_qty: int
    damaged_display: str
    total_base_qty: int
    total_display: str
    low_stock_threshold_base: int | None = None
    is_out_of_stock: bool
    is_low_stock: bool


class MovementDTO(BaseModel):
    event_id: str
    timestamp: str
    store_id: str
    sku: str
    product_name: str
    brand: str
    brand_label: str
    category: str
    category_label: str
    unit_of_measure: str
    pieces_per_set: int
    quantity_change_base: int
    quantity_change_display: str
    reason: str
    stock_status: str
    expiry_date: str | None = None
    operator: str | None = None
    ref_id: str | None = None
    note: str | None = None
    source: str
    import_batch_id: str | None = None


class OpeningTemplateSummary(BaseModel):
    output_path: str
    ready_sku_count: int
    blocked_unconfirmed_sku_count: int
    excluded_discontinued_count: int
    excluded_untracked_count: int


# ---------------------------------------------------------------------------
# Internal parsing helpers
# ---------------------------------------------------------------------------


def _is_blank(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and pd.isna(val):
        return True
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned or cleaned == _NOT_APPLICABLE_MARKER:
            return True
    return False


def _parse_nonneg_int(val: Any, *, field_name: str, sku: str, uom: str) -> int:
    """Strictly parse a non-negative integer (accepts Excel whole floats like 3.0; rejects 0.5)."""
    if isinstance(val, bool):
        raise ValueError(f"SKU {sku}: {field_name} cannot be boolean ({val!r}).")
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val).strip())
    except InvalidOperation as exc:
        raise ValueError(f"SKU {sku}: invalid numeric {field_name}={val!r}.") from exc
    if not dec.is_finite():
        raise ValueError(f"SKU {sku}: {field_name} must be finite, got {val!r}.")
    if dec < 0:
        raise ValueError(f"SKU {sku}: {field_name} cannot be negative ({val!r}).")
    if dec != dec.to_integral_value():
        raise ValueError(
            f"SKU {sku}: decimal quantity {val!r} in {field_name} is not allowed for "
            f"count/set product (unit_of_measure='{uom}')."
        )
    return int(dec)


def _parse_line_base_qty(
    prod: ProductDTO,
    *,
    whole_sets: Any,
    loose_pieces: Any,
    quantity: Any,
    label: str,
) -> tuple[int, int | None, float | None]:
    """Convert one status count (sellable or damaged) to exact INTEGER base units.

    Returns ``(base_qty_int, recorded_sets, recorded_loose)``.
    """
    has_sets = not _is_blank(whole_sets)
    has_loose = not _is_blank(loose_pieces)
    has_qty = not _is_blank(quantity)

    if not has_sets and not has_loose and not has_qty:
        return 0, None, None

    uom = prod.unit_of_measure
    pps = prod.pieces_per_set

    if is_weight_volume_unit(uom):
        if has_sets or has_loose:
            raise ValueError(
                f"SKU {prod.sku} ({prod.name}): weight/volume unit '{uom}' uses '{label}quantity' "
                "(not whole_sets/loose_pieces)."
            )
        base_int = to_base_int(quantity, uom, pieces_per_set=1, entry_unit="base")
        if base_int < 0:
            raise ValueError(f"SKU {prod.sku}: {label}quantity cannot be negative ({quantity!r}).")
        return base_int, None, float(Decimal(str(quantity).strip()))

    if pps > 1:
        # I2 Fix 1: Set SKUs strictly reject plain quantity / damaged_quantity so "3" sets
        # can never be silently misread as 3 loose pieces.
        if has_qty:
            qty_label_zh = "损坏数量" if label else "数量"
            sets_label_zh = "损坏整套数/损坏散件数" if label else "整套数/散件数"
            raise ValueError(
                f"[SET_REQUIRES_SETS_OR_PIECES] 套装商品 {prod.sku} ({prod.name}, 每套{pps}件) "
                f"不能填写“{qty_label_zh}”({label}quantity)，请使用“{sets_label_zh}”"
                f"({label}whole_sets / {label}loose_pieces)。"
            )
        sets_int = (
            _parse_nonneg_int(whole_sets, field_name=f"{label}whole_sets", sku=prod.sku, uom=uom)
            if has_sets
            else 0
        )
        loose_int = (
            _parse_nonneg_int(
                loose_pieces, field_name=f"{label}loose_pieces", sku=prod.sku, uom=uom
            )
            if has_loose
            else 0
        )
        base_int = sets_and_pieces_to_base_int(sets_int, loose_int, uom, pps)
        return base_int, sets_int, float(loose_int)

    # Count product with pieces_per_set == 1
    if has_sets or has_loose:
        qty_label_zh = "损坏数量" if label else "数量"
        raise ValueError(
            f"[COUNT_USES_QUANTITY] 非套装商品 {prod.sku} ({prod.name}) 请填写“{qty_label_zh}”"
            f"({label}quantity)，不要填写整套数/散件数。"
        )
    qty_int = _parse_nonneg_int(quantity, field_name=f"{label}quantity", sku=prod.sku, uom=uom)
    return qty_int, None, float(qty_int)


def _format_signed_delta(
    delta_base: int,
    unit_of_measure: str,
    pieces_per_set: int,
) -> str:
    """Format a signed ledger delta cleanly (e.g. '+2 套 + 1 件', '-0 盒 + 1 瓶', '+1.4 斤')."""
    if delta_base >= 0:
        return f"+{format_stock_display(delta_base, unit_of_measure, pieces_per_set)}"
    return f"-{format_stock_display(abs(delta_base), unit_of_measure, pieces_per_set)}"


def _normalize_timestamp_iso(
    ts: dt.datetime | str | None,
    tz_name: str,
) -> str:
    if ts is None:
        return now_local_iso(tz_name)
    local_tz = now_local(tz_name).tzinfo
    if isinstance(ts, dt.datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=local_tz, microsecond=0).isoformat()
        return ts.astimezone(local_tz).replace(microsecond=0).isoformat()
    parsed = dt.datetime.fromisoformat(str(ts).strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=local_tz, microsecond=0).isoformat()
    return parsed.astimezone(local_tz).replace(microsecond=0).isoformat()


def validate_transaction_timestamp(
    conn: sqlite3.Connection,
    store_id: str,
    timestamp: dt.datetime | str | None,
    *,
    tz_name: str = DEFAULT_TIMEZONE,
    now_override: dt.datetime | None = None,
) -> tuple[str, str]:
    """Validate and normalize a transaction timestamp in local ``Asia/Shanghai`` time.

    Rules (I3):
    - Defaults to current local time (``Asia/Shanghai``, ``+08:00``).
    - Back-dating is permitted, but NEVER in the future (> now + 5s skew) and NEVER
      earlier than the store's posted opening stocktake ``count_timestamp``.
    Returns ``(timestamp_iso, local_date_yyyy_mm_dd)``.
    """
    local_tz = now_local(tz_name).tzinfo
    if now_override is not None:
        now_dt = (
            now_override.replace(tzinfo=local_tz, microsecond=0)
            if now_override.tzinfo is None
            else now_override.astimezone(local_tz).replace(microsecond=0)
        )
    else:
        now_dt = now_local(tz_name)

    if timestamp is None:
        ts_dt = now_dt
    else:
        try:
            iso = _normalize_timestamp_iso(timestamp, tz_name)
            ts_dt = dt.datetime.fromisoformat(iso)
        except ValueError as exc:
            raise InvalidTimestampError(
                f"时间格式无效：{timestamp!r}，请使用 ISO 格式（如 2026-05-01 14:30:00）。",
                code="INVALID_TIMESTAMP",
            ) from exc

    if ts_dt > now_dt + dt.timedelta(seconds=5):
        raise InvalidTimestampError(
            f"单据时间（{ts_dt.strftime('%Y-%m-%d %H:%M:%S')}）不能晚于当前时间。",
            code="FUTURE_TIMESTAMP",
        )

    opening_row = conn.execute(
        """
        SELECT count_timestamp FROM stocktakes
        WHERE store_id = ? AND stocktake_type = 'opening' AND status = 'posted'
        LIMIT 1
        """,
        (store_id,),
    ).fetchone()
    if opening_row is not None:
        opening_dt = dt.datetime.fromisoformat(str(opening_row["count_timestamp"]))
        if opening_dt.tzinfo is None:
            opening_dt = opening_dt.replace(tzinfo=local_tz)
        if ts_dt < opening_dt:
            raise InvalidTimestampError(
                f"单据时间（{ts_dt.strftime('%Y-%m-%d %H:%M:%S')}）不能早于期初盘点时间"
                f"（{opening_dt.strftime('%Y-%m-%d %H:%M:%S')}）。",
                code="BEFORE_OPENING_STOCKTAKE",
            )

    return ts_dt.isoformat(), local_date_iso(ts_dt, tz_name=tz_name)


def parse_positive_stock_qty(
    prod: ProductDTO,
    *,
    quantity: int | float | str | Decimal | None = None,
    whole_sets: int | float | str | Decimal | None = None,
    loose_pieces: int | float | str | Decimal | None = None,
    entry_unit: Literal["set", "piece", "base"] | None = None,
) -> int:
    """Parse a strictly positive quantity into exact INTEGER base units for stock operations.

    Supports either:
    - ``whole_sets`` / ``loose_pieces`` for set SKUs (``pieces_per_set > 1``), OR
    - ``quantity`` + explicit ``entry_unit`` (``'set'`` or ``'piece'`` for set SKUs;
      ``'base'`` or omitted for count/weight SKUs).
    Rejects plain ``quantity`` without ``entry_unit`` on set SKUs (consistent with I2 Fix 1).
    """
    uom = prod.unit_of_measure
    pps = prod.pieces_per_set

    if pps > 1:
        has_sets = not _is_blank(whole_sets)
        has_loose = not _is_blank(loose_pieces)
        has_qty = not _is_blank(quantity)
        if (has_sets or has_loose) and has_qty:
            raise InventoryError(
                f"套装商品 {prod.sku}（{prod.name}）请勿同时填写整套/散件和数量。",
                code="AMBIGUOUS_QUANTITY",
            )
        if has_sets or has_loose:
            sets_int = (
                _parse_nonneg_int(whole_sets, field_name="whole_sets", sku=prod.sku, uom=uom)
                if has_sets
                else 0
            )
            loose_int = (
                _parse_nonneg_int(loose_pieces, field_name="loose_pieces", sku=prod.sku, uom=uom)
                if has_loose
                else 0
            )
            base_qty = sets_and_pieces_to_base_int(sets_int, loose_int, uom, pps)
        elif has_qty:
            if entry_unit not in ("set", "piece"):
                raise InventoryError(
                    f"套装商品 {prod.sku}（{prod.name}，每套{pps}件）必须指定整套/散件单位（set/piece）或填写整套数和散件数。",
                    code="SET_REQUIRES_SETS_OR_PIECES",
                )
            try:
                base_qty = to_base_int(quantity, uom, pieces_per_set=pps, entry_unit=entry_unit)
            except ValueError as exc:
                raise InventoryError(
                    f"套装商品 {prod.sku}（{prod.name}）数量必须为正整数：{exc}",
                    code="DECIMAL_NOT_ALLOWED",
                ) from exc
        else:
            raise InventoryError(
                f"请输入商品 {prod.sku}（{prod.name}）的数量。",
                code="QUANTITY_REQUIRED",
            )
    else:
        if not _is_blank(whole_sets) or not _is_blank(loose_pieces):
            raise InventoryError(
                f"非套装商品 {prod.sku}（{prod.name}）请直接填写数量，不要填写整套数/散件数。",
                code="COUNT_USES_QUANTITY",
            )
        if _is_blank(quantity):
            raise InventoryError(
                f"请输入商品 {prod.sku}（{prod.name}）的数量。",
                code="QUANTITY_REQUIRED",
            )
        try:
            base_qty = to_base_int(quantity, uom, pieces_per_set=1, entry_unit="base")
        except ValueError as exc:
            raise InventoryError(
                f"商品 {prod.sku}（{prod.name}）数量格式错误：{exc}",
                code="DECIMAL_NOT_ALLOWED",
            ) from exc

    if base_qty <= 0:
        raise InventoryError(
            f"商品 {prod.sku}（{prod.name}）的数量必须大于 0。",
            code="QUANTITY_MUST_BE_POSITIVE",
        )
    return base_qty


# ---------------------------------------------------------------------------
# InventoryService
# ---------------------------------------------------------------------------


class InventoryService:
    """Opening stocktake import, ledger-derived stock queries, and movement history."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        product_service: ProductService | None = None,
        config: AppConfig | None = None,
    ) -> None:
        self.store = store
        self.config = config if config is not None else load_config()
        self.product_service = (
            product_service
            if product_service is not None
            else ProductService(store, config=self.config)
        )
        self.tz_name = self.config.ims.timezone or DEFAULT_TIMEZONE
        self.default_store_id = self.config.ims.default_store_id

    # --- Opening Stocktake Excel Template ---

    def generate_opening_stocktake_template(
        self,
        output_path: Path | str,
    ) -> OpeningTemplateSummary:
        """Build the store-owner opening stocktake Excel workbook from active catalog SKUs.

        - Sheet 1 (``opening_stocktake``): all ``status='active'``,
          ``is_inventory_tracked=1``, ``pieces_per_set_confirmed=1`` SKUs prefilled
          with count, optional damaged, and optional ``expiry_date`` input columns.
        - Sheet 2 (``blocked_unconfirmed_sets``): all ``status='active'``,
          ``is_inventory_tracked=1``, ``pieces_per_set_confirmed=0`` SKUs that must
          be confirmed on the Products page before entering opening stock.
        - Sheet 3 (``instructions``): bilingual fill-in guide.
        Discontinued SKUs (gift packs, merged duplicates, owner-excluded items) and
        non-tracked services are excluded automatically.
        """
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        all_products = self.product_service.list_products()
        ready: list[ProductDTO] = []
        blocked: list[ProductDTO] = []
        excluded_discontinued = 0
        excluded_untracked = 0

        for p in all_products:
            if not p.is_inventory_tracked:
                excluded_untracked += 1
                continue
            if p.status != ProductStatus.ACTIVE.value:
                excluded_discontinued += 1
                continue
            if p.pieces_per_set_confirmed:
                ready.append(p)
            else:
                blocked.append(p)

        ready.sort(key=lambda p: (p.brand, p.category, p.sku))
        blocked.sort(key=lambda p: (p.brand, p.category, p.sku))

        wb = openpyxl.Workbook()
        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        input_fill = PatternFill(start_color="2E75B6", end_color="2E75B6", fill_type="solid")
        warn_fill = PatternFill(start_color="C55A11", end_color="C55A11", fill_type="solid")
        na_fill = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        na_font = Font(color="808080", italic=True)

        input_cols = {
            "整套数",
            "散件数",
            "数量",
            "保质日期",
            "损坏整套数",
            "损坏散件数",
            "损坏数量",
            "备注",
            "确认每套件数",
            "停售",
        }

        def _style_headers(ws: Any, headers: list[str], *, use_warn: bool = False) -> None:
            ws.append(headers)
            for idx, cell in enumerate(ws[1]):
                col_name = headers[idx]
                if use_warn and col_name not in input_cols:
                    cell.fill = warn_fill
                elif col_name in input_cols:
                    cell.fill = input_fill
                else:
                    cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(vertical="center")
            ws.freeze_panes = "A2"

        def _auto_fit(ws: Any) -> None:
            for col_cells in ws.columns:
                max_len = max((len(str(c.value or "")) for c in col_cells), default=10)
                ws.column_dimensions[col_cells[0].column_letter].width = min(
                    max(max_len * 2 if any(ord(ch) > 127 for ch in str(col_cells[0].value or "")) else max_len + 4, 12),
                    48,
                )

        # Sheet 1: Ready active tracked confirmed SKUs (Chinese headers + greyed-out 不填 cells)
        ws_open = wb.active
        ws_open.title = _OPENING_SHEET_NAME
        _style_headers(ws_open, _OPENING_TEMPLATE_COLUMNS)
        col_pos = {name: i + 1 for i, name in enumerate(_OPENING_TEMPLATE_COLUMNS)}
        for row_idx, p in enumerate(ready, start=2):
            is_set = p.pieces_per_set > 1
            ws_open.append(
                [
                    p.sku,
                    p.name,
                    self.product_service.brand_label(p.brand),
                    self.product_service.category_label(p.category),
                    p.spec,
                    p.unit_of_measure,
                    p.pieces_per_set,
                    None if is_set else _NOT_APPLICABLE_MARKER,  # 整套数
                    None if is_set else _NOT_APPLICABLE_MARKER,  # 散件数
                    _NOT_APPLICABLE_MARKER if is_set else None,  # 数量
                    None,  # 保质日期
                    None if is_set else _NOT_APPLICABLE_MARKER,  # 损坏整套数
                    None if is_set else _NOT_APPLICABLE_MARKER,  # 损坏散件数
                    _NOT_APPLICABLE_MARKER if is_set else None,  # 损坏数量
                    None,  # 备注
                ]
            )
            na_cols = ("数量", "损坏数量") if is_set else ("整套数", "散件数", "损坏整套数", "损坏散件数")
            for na_col in na_cols:
                cell = ws_open.cell(row=row_idx, column=col_pos[na_col])
                cell.fill = na_fill
                cell.font = na_font
                cell.alignment = Alignment(horizontal="center")
        _auto_fit(ws_open)

        # Sheet 2: Active SKUs still blocked by unconfirmed pieces_per_set (bulk-confirmable round-trip)
        ws_blocked = wb.create_sheet(_BLOCKED_SHEET_NAME)
        blocked_headers = [
            "商品编号",
            "商品名称",
            "品牌",
            "类别",
            "规格",
            "单位",
            "系统建议件数",
            "确认每套件数",
            "停售",
            "备注",
        ]
        _style_headers(ws_blocked, blocked_headers, use_warn=True)
        for p in blocked:
            ws_blocked.append(
                [
                    p.sku,
                    p.name,
                    self.product_service.brand_label(p.brand),
                    self.product_service.category_label(p.category),
                    p.spec,
                    p.unit_of_measure,
                    p.pieces_per_set,
                    None,  # 确认每套件数 (integer)
                    None,  # 停售 (填 是 / yes / 留空)
                    None,  # 备注
                ]
            )
        _auto_fit(ws_blocked)

        # Sheet 3: Instructions
        ws_help = wb.create_sheet(_INSTRUCTIONS_SHEET_NAME)
        _style_headers(ws_help, ["填写项目", "填写说明"])
        instructions_rows = [
            (
                "套装商品（每套件数 > 1）",
                "仅填写「整套数」和「散件数」（整数，不可填小数），灰色标“不填”的「数量」列请勿填写。如小鲜侣 1 盒 3 瓶填：整套数=1，散件数=3。",
            ),
            (
                "按件计商品（每套件数 = 1，非称重）",
                "仅填写「数量」（整数，不可填小数），灰色标“不填”的整套/散件列请勿填写。",
            ),
            (
                "称重/体积商品（斤、kg、g、ml、L、升）",
                "仅填写「数量」（允许小数，最多 3 位小数，如红枣核桃糕 2.8）。",
            ),
            (
                "损坏库存（可选）",
                "如有不可售损坏品，套装填「损坏整套数 / 损坏散件数」，普通/称重商品填「损坏数量」。",
            ),
            (
                "保质日期（可选）",
                "格式 YYYY-MM-DD（如 2027-06-30），可留空。",
            ),
            (
                "未盘点 / 无库存行",
                "若某商品当前无库存可留空（导入时跳过）或填 0。",
            ),
            (
                "批量确认待确认套装（blocked_unconfirmed_sets 表）",
                "在第二张表填写「确认每套件数」（整数）或「停售」（填“是”），导入后重新生成期初盘点模板即可录入这些套装的期初库存。",
            ),
            (
                "已自动排除",
                f"已自动排除停售/组合礼包商品 {excluded_discontinued} 个、非管库存服务项 {excluded_untracked} 个；待确认件数套装 {len(blocked)} 个列在「{_BLOCKED_SHEET_NAME}」工作表。",
            ),
        ]
        for row in instructions_rows:
            ws_help.append(list(row))
        _auto_fit(ws_help)

        wb.save(out_path)
        return OpeningTemplateSummary(
            output_path=str(out_path),
            ready_sku_count=len(ready),
            blocked_unconfirmed_sku_count=len(blocked),
            excluded_discontinued_count=excluded_discontinued,
            excluded_untracked_count=excluded_untracked,
        )

    # --- Opening Stocktake Posting (Service API + Excel Import) ---

    def post_opening_stocktake(
        self,
        lines: Sequence[OpeningStocktakeLineInput],
        *,
        store_id: str | None = None,
        count_timestamp: dt.datetime | str | None = None,
        operator: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
    ) -> OpeningStocktakeResult:
        """Atomically validate and post the store's ONE opening stocktake.

        Validates ALL lines before failing so every unconfirmed, non-tracked,
        discontinued, unknown, or already-initialized SKU is reported together in
        a single clear error.
        """
        if not lines:
            raise OpeningStocktakeValidationError(
                "Opening stocktake requires at least one product line.",
                row_errors=["No stocktake lines supplied."],
            )
        if source not in {e.value for e in RecordSource}:
            raise InventoryError(f"Invalid record source: {source!r}")

        target_store = store_id or self.default_store_id
        count_ts = _normalize_timestamp_iso(count_timestamp, self.tz_name)
        posted_ts = now_local_iso(self.tz_name)
        stocktake_id = f"OPEN-{uuid.uuid4().hex[:10].upper()}"

        with self.store.transaction() as conn:
            # Rule 1: Only ONE non-cancelled opening stocktake per store
            existing_open = conn.execute(
                """
                SELECT stocktake_id FROM stocktakes
                WHERE store_id = ? AND stocktake_type = 'opening' AND status != 'cancelled'
                LIMIT 1
                """,
                (target_store,),
            ).fetchone()
            if existing_open is not None:
                raise OpeningStocktakeExistsError(
                    f"Store {target_store!r} already has an opening stocktake "
                    f"({existing_open['stocktake_id']}). Only one opening stocktake per store is allowed."
                )

            # Bulk-validate every line and collect ALL issues together
            unconfirmed_skus: list[dict[str, Any]] = []
            untracked_skus: list[str] = []
            discontinued_skus: list[str] = []
            unknown_skus: list[str] = []
            already_has_ledger_skus: list[str] = []
            row_errors: list[str] = []
            seen_skus: set[str] = set()
            prepared_lines: list[dict[str, Any]] = []

            for idx, line in enumerate(lines, start=1):
                sku = line.sku.strip()
                if not sku:
                    row_errors.append(f"Row {idx}: SKU cannot be empty.")
                    continue
                if sku in seen_skus:
                    row_errors.append(f"Row {idx}: duplicate SKU {sku!r} in opening stocktake.")
                    continue
                seen_skus.add(sku)

                try:
                    prod = self.product_service._get_product_conn(conn, sku)
                except ProductNotFoundError:
                    unknown_skus.append(sku)
                    continue

                blocked_product = False
                if not prod.is_inventory_tracked:
                    untracked_skus.append(f"{prod.sku} ({prod.name})")
                    blocked_product = True
                if prod.status != ProductStatus.ACTIVE.value:
                    discontinued_skus.append(f"{prod.sku} ({prod.name}, status={prod.status})")
                    blocked_product = True
                if not prod.pieces_per_set_confirmed:
                    unconfirmed_skus.append(
                        {
                            "sku": prod.sku,
                            "name": prod.name,
                            "pieces_per_set": prod.pieces_per_set,
                        }
                    )
                    blocked_product = True

                # Rule 2: opening_balance must be a SKU's FIRST ledger entry
                prior_ledger = conn.execute(
                    "SELECT 1 FROM inventory_ledger WHERE store_id = ? AND sku = ? LIMIT 1",
                    (target_store, prod.sku),
                ).fetchone()
                if prior_ledger is not None:
                    already_has_ledger_skus.append(f"{prod.sku} ({prod.name})")
                    blocked_product = True

                if blocked_product:
                    continue

                try:
                    sellable_base, sell_sets, sell_loose = _parse_line_base_qty(
                        prod,
                        whole_sets=line.whole_sets,
                        loose_pieces=line.loose_pieces,
                        quantity=line.quantity,
                        label="",
                    )
                    damaged_base, dmg_sets, dmg_loose = _parse_line_base_qty(
                        prod,
                        whole_sets=line.damaged_whole_sets,
                        loose_pieces=line.damaged_loose_pieces,
                        quantity=line.damaged_quantity,
                        label="damaged_",
                    )
                    expiry_str = validate_expiry_date(line.expiry_date)
                except ValueError as exc:
                    row_errors.append(f"Row {idx}: {exc}")
                    continue

                clean_note = (
                    None
                    if line.note is None or not str(line.note).strip()
                    else str(line.note).strip()
                )
                prepared_lines.append(
                    {
                        "prod": prod,
                        "sellable_base": sellable_base,
                        "sell_sets": sell_sets,
                        "sell_loose": sell_loose,
                        "damaged_base": damaged_base,
                        "dmg_sets": dmg_sets,
                        "dmg_loose": dmg_loose,
                        "expiry_date": expiry_str,
                        "note": clean_note,
                    }
                )

            has_any_error = bool(
                unconfirmed_skus
                or untracked_skus
                or discontinued_skus
                or unknown_skus
                or already_has_ledger_skus
                or row_errors
            )
            if has_any_error:
                parts: list[str] = ["Opening stocktake validation failed:"]
                if unconfirmed_skus:
                    listing = ", ".join(
                        f"{u['sku']} ({u['name']}, suggested={u['pieces_per_set']})"
                        for u in unconfirmed_skus
                    )
                    parts.append(
                        f"- Unconfirmed pieces_per_set ({len(unconfirmed_skus)} SKU(s) — confirm before stocktake): {listing}"
                    )
                if discontinued_skus:
                    parts.append(
                        f"- Discontinued/inactive products rejected ({len(discontinued_skus)}): {', '.join(discontinued_skus)}"
                    )
                if untracked_skus:
                    parts.append(
                        f"- Non-tracked products/services rejected ({len(untracked_skus)}): {', '.join(untracked_skus)}"
                    )
                if unknown_skus:
                    parts.append(
                        f"- Unknown SKUs ({len(unknown_skus)}): {', '.join(unknown_skus)}"
                    )
                if already_has_ledger_skus:
                    parts.append(
                        f"- opening_balance must be the SKU's first ledger entry ({len(already_has_ledger_skus)} already have movements): {', '.join(already_has_ledger_skus)}"
                    )
                if row_errors:
                    parts.append("- Row errors:\n  " + "\n  ".join(row_errors))

                msg = "\n".join(parts)
                err_cls = (
                    OpeningBalanceNotFirstError
                    if (
                        already_has_ledger_skus
                        and not unconfirmed_skus
                        and not untracked_skus
                        and not discontinued_skus
                        and not unknown_skus
                        and not row_errors
                    )
                    else OpeningStocktakeValidationError
                )
                raise err_cls(
                    msg,
                    unconfirmed_skus=unconfirmed_skus,
                    untracked_skus=untracked_skus,
                    discontinued_skus=discontinued_skus,
                    unknown_skus=unknown_skus,
                    already_has_ledger_skus=already_has_ledger_skus,
                    row_errors=row_errors,
                )

            # Insert stocktakes header + lines + opening_balance ledger events atomically
            conn.execute(
                """
                INSERT INTO stocktakes (
                    stocktake_id, store_id, stocktake_type, count_timestamp,
                    status, operator, note, created_at, posted_at
                ) VALUES (?, ?, 'opening', ?, 'posted', ?, ?, ?, ?)
                """,
                (
                    stocktake_id,
                    target_store,
                    count_ts,
                    operator,
                    note,
                    posted_ts,
                    posted_ts,
                ),
            )

            sellable_events = 0
            damaged_events = 0
            zero_count_lines = 0

            for item in prepared_lines:
                prod: ProductDTO = item["prod"]
                sell_base: int = item["sellable_base"]
                dmg_base: int = item["damaged_base"]
                expiry_str: str | None = item["expiry_date"]
                line_note: str | None = item["note"]

                # Sellable opening line (always recorded in stocktake_lines; posts ledger if > 0)
                sell_event_id: str | None = None
                if sell_base > 0:
                    sell_event_id = f"OPEN-{uuid.uuid4().hex[:12].upper()}"
                    conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            event_id, timestamp, store_id, sku, quantity_change,
                            reason, stock_status, expiry_date, operator, ref_id,
                            note, source, import_batch_id, is_synthetic
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                        """,
                        (
                            sell_event_id,
                            count_ts,
                            target_store,
                            prod.sku,
                            sell_base,
                            MovementReason.OPENING_BALANCE.value,
                            StockStatus.SELLABLE.value,
                            expiry_str,
                            operator,
                            stocktake_id,
                            line_note or note,
                            source,
                        ),
                    )
                    sellable_events += 1
                else:
                    zero_count_lines += 1

                conn.execute(
                    """
                    INSERT INTO stocktake_lines (
                        line_id, stocktake_id, sku, stock_status,
                        counted_sets, counted_loose, counted_base_qty,
                        system_base_qty, variance_base_qty, expiry_date,
                        ledger_event_id, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        f"STL-{uuid.uuid4().hex[:12].upper()}",
                        stocktake_id,
                        prod.sku,
                        StockStatus.SELLABLE.value,
                        item["sell_sets"],
                        item["sell_loose"],
                        sell_base,
                        sell_base,
                        expiry_str,
                        sell_event_id,
                        line_note,
                    ),
                )

                # Optional damaged opening line (recorded & posted when damaged_base > 0)
                if dmg_base > 0:
                    dmg_event_id = f"OPEN-{uuid.uuid4().hex[:12].upper()}"
                    conn.execute(
                        """
                        INSERT INTO inventory_ledger (
                            event_id, timestamp, store_id, sku, quantity_change,
                            reason, stock_status, expiry_date, operator, ref_id,
                            note, source, import_batch_id, is_synthetic
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                        """,
                        (
                            dmg_event_id,
                            count_ts,
                            target_store,
                            prod.sku,
                            dmg_base,
                            MovementReason.OPENING_BALANCE.value,
                            StockStatus.DAMAGED.value,
                            expiry_str,
                            operator,
                            stocktake_id,
                            line_note or note,
                            source,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO stocktake_lines (
                            line_id, stocktake_id, sku, stock_status,
                            counted_sets, counted_loose, counted_base_qty,
                            system_base_qty, variance_base_qty, expiry_date,
                            ledger_event_id, note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                        """,
                        (
                            f"STL-{uuid.uuid4().hex[:12].upper()}",
                            stocktake_id,
                            prod.sku,
                            StockStatus.DAMAGED.value,
                            item["dmg_sets"],
                            item["dmg_loose"],
                            dmg_base,
                            dmg_base,
                            expiry_str,
                            dmg_event_id,
                            line_note,
                        ),
                    )
                    damaged_events += 1

        return OpeningStocktakeResult(
            stocktake_id=stocktake_id,
            store_id=target_store,
            count_timestamp=count_ts,
            posted_at=posted_ts,
            lines_count=len(prepared_lines),
            ledger_events_posted=sellable_events + damaged_events,
            sellable_events=sellable_events,
            damaged_events=damaged_events,
            zero_count_lines=zero_count_lines,
        )

    def import_opening_stocktake_from_excel(
        self,
        file_path: Path | str,
        *,
        store_id: str | None = None,
        count_timestamp: dt.datetime | str | None = None,
        operator: str | None = None,
        note: str | None = None,
        sheet_name: str | int | None = None,
        skip_blank_rows: bool = True,
    ) -> OpeningStocktakeResult:
        """Read a filled opening-stocktake Excel/CSV template and post it atomically."""
        path = Path(file_path)
        if not path.exists():
            raise FileImportError(f"Opening stocktake file not found: {path}")

        suffix = path.suffix.lower()
        if suffix == ".csv":
            raw_df = pd.read_csv(path, dtype={"sku": str})
        elif suffix in (".xlsx", ".xls"):
            with pd.ExcelFile(path) as xl:
                chosen_sheet = (
                    sheet_name
                    if sheet_name is not None
                    else (
                        _OPENING_SHEET_NAME
                        if _OPENING_SHEET_NAME in xl.sheet_names
                        else xl.sheet_names[0]
                    )
                )
            raw_df = pd.read_excel(path, sheet_name=chosen_sheet)
        else:
            raise FileImportError(f"Unsupported opening stocktake file format: {suffix}")

        raw_df.columns = [str(c).strip() for c in raw_df.columns]
        # Accept BOTH Chinese template headers and English headers (I2 Fix 2)
        rename_map = {
            c: _OPENING_HEADER_ALIASES[c]
            for c in raw_df.columns
            if c in _OPENING_HEADER_ALIASES
        }
        raw_df = raw_df.rename(columns=rename_map)

        if "sku" not in raw_df.columns:
            raise FileImportError(
                f"Opening stocktake file '{path.name}' is missing required column '商品编号' / 'sku'."
            )

        count_cols = (
            "whole_sets",
            "loose_pieces",
            "quantity",
            "damaged_whole_sets",
            "damaged_loose_pieces",
            "damaged_quantity",
        )
        lines: list[OpeningStocktakeLineInput] = []

        for _, row in raw_df.iterrows():
            raw_sku = row.get("sku")
            if _is_blank(raw_sku):
                continue

            if skip_blank_rows and all(_is_blank(row.get(c)) for c in count_cols):
                continue

            lines.append(
                OpeningStocktakeLineInput(
                    sku=str(raw_sku).strip(),
                    whole_sets=None if _is_blank(row.get("whole_sets")) else row.get("whole_sets"),
                    loose_pieces=None if _is_blank(row.get("loose_pieces")) else row.get("loose_pieces"),
                    quantity=None if _is_blank(row.get("quantity")) else row.get("quantity"),
                    damaged_whole_sets=(
                        None
                        if _is_blank(row.get("damaged_whole_sets"))
                        else row.get("damaged_whole_sets")
                    ),
                    damaged_loose_pieces=(
                        None
                        if _is_blank(row.get("damaged_loose_pieces"))
                        else row.get("damaged_loose_pieces")
                    ),
                    damaged_quantity=(
                        None
                        if _is_blank(row.get("damaged_quantity"))
                        else row.get("damaged_quantity")
                    ),
                    expiry_date=(
                        None if _is_blank(row.get("expiry_date")) else row.get("expiry_date")
                    ),
                    note=None if _is_blank(row.get("note")) else str(row.get("note")).strip(),
                )
            )

        return self.post_opening_stocktake(
            lines,
            store_id=store_id,
            count_timestamp=count_timestamp,
            operator=operator,
            note=note or f"Imported from {path.name}",
            source=RecordSource.IMPORT.value,
        )

    # --- Current Stock Queries (Always Sum of Ledger) ---

    def get_current_stock(
        self,
        *,
        store_id: str | None = None,
        sku: str | None = None,
        brand: str | None = None,
        category: str | None = None,
        include_zero_stock: bool = True,
        include_inactive: bool = False,
        include_untracked: bool = False,
        as_of: dt.datetime | str | None = None,
    ) -> list[StockBalanceDTO]:
        """Return ledger-derived sellable & damaged stock with formatted display strings."""
        target_store = store_id or self.default_store_id
        as_of_iso = _normalize_timestamp_iso(as_of, self.tz_name) if as_of is not None else None

        prod_clauses: list[str] = []
        prod_params: list[Any] = []
        if sku is not None:
            prod_clauses.append("p.sku = ?")
            prod_params.append(sku)
        if brand is not None:
            prod_clauses.append("p.brand = ?")
            prod_params.append(self.product_service.classification.normalize_brand_code(brand))
        if category is not None:
            prod_clauses.append("p.category = ?")
            prod_params.append(category)
        if not include_inactive:
            prod_clauses.append("p.status = 'active'")
        if not include_untracked:
            prod_clauses.append("p.is_inventory_tracked = 1")

        where_sql = f"WHERE {' AND '.join(prod_clauses)}" if prod_clauses else ""

        ledger_where = "store_id = ?"
        ledger_params: list[Any] = [target_store]
        if as_of_iso is not None:
            ledger_where += " AND timestamp <= ?"
            ledger_params.append(as_of_iso)

        sql = f"""
            SELECT
                p.*,
                COALESCE(l.sellable_qty, 0) AS sellable_qty,
                COALESCE(l.damaged_qty, 0) AS damaged_qty,
                t.low_stock_qty_base AS low_stock_qty_base
            FROM products p
            LEFT JOIN (
                SELECT
                    sku,
                    SUM(CASE WHEN stock_status = 'sellable' THEN quantity_change ELSE 0 END) AS sellable_qty,
                    SUM(CASE WHEN stock_status = 'damaged' THEN quantity_change ELSE 0 END) AS damaged_qty
                FROM inventory_ledger
                WHERE {ledger_where}
                GROUP BY sku
            ) l ON l.sku = p.sku
            LEFT JOIN stock_thresholds t
                ON t.store_id = ? AND t.sku = p.sku
            {where_sql}
            ORDER BY p.brand, p.category, p.sku
        """
        params = [*ledger_params, target_store, *prod_params]

        with self.store.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        results: list[StockBalanceDTO] = []
        for r in rows:
            sell_qty = int(r["sellable_qty"])
            dmg_qty = int(r["damaged_qty"])
            total_qty = sell_qty + dmg_qty
            if not include_zero_stock and sell_qty == 0 and dmg_qty == 0:
                continue

            uom = str(r["unit_of_measure"])
            pps = int(r["pieces_per_set"])
            thresh = None if r["low_stock_qty_base"] is None else int(r["low_stock_qty_base"])
            brand_code = str(r["brand"])
            cat_code = str(r["category"])

            results.append(
                StockBalanceDTO(
                    store_id=target_store,
                    sku=str(r["sku"]),
                    name=str(r["name"]),
                    brand=brand_code,
                    brand_label=self.product_service.brand_label(brand_code),
                    category=cat_code,
                    category_label=self.product_service.category_label(cat_code),
                    spec=r["spec"],
                    unit_of_measure=uom,
                    pieces_per_set=pps,
                    pieces_per_set_confirmed=bool(r["pieces_per_set_confirmed"]),
                    status=str(r["status"]),
                    sellable_base_qty=sell_qty,
                    sellable_display=format_stock_display(sell_qty, uom, pps),
                    damaged_base_qty=dmg_qty,
                    damaged_display=format_stock_display(dmg_qty, uom, pps),
                    total_base_qty=total_qty,
                    total_display=format_stock_display(total_qty, uom, pps),
                    low_stock_threshold_base=thresh,
                    is_out_of_stock=(sell_qty <= 0),
                    is_low_stock=(thresh is not None and 0 < sell_qty <= thresh),
                )
            )
        return results

    def get_sku_stock(
        self,
        sku: str,
        *,
        store_id: str | None = None,
        as_of: dt.datetime | str | None = None,
    ) -> StockBalanceDTO:
        """Return current sellable & damaged stock for a single SKU."""
        rows = self.get_current_stock(
            store_id=store_id,
            sku=sku,
            include_zero_stock=True,
            include_inactive=True,
            include_untracked=True,
            as_of=as_of,
        )
        if not rows:
            raise ProductNotFoundError(f"Product SKU not found: {sku!r}")
        return rows[0]

    # --- Movement History Query ---

    def get_movement_history(
        self,
        *,
        store_id: str | None = None,
        sku: str | None = None,
        brand: str | None = None,
        category: str | None = None,
        reason: str | None = None,
        stock_status: str | None = None,
        start_date: dt.date | str | None = None,
        end_date: dt.date | str | None = None,
        ref_id: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MovementDTO]:
        """Return append-only ledger movements (newest first) with expiry_date, ref_id, note, source."""
        target_store = store_id or self.default_store_id
        clauses = ["l.store_id = ?"]
        params: list[Any] = [target_store]

        if sku is not None:
            clauses.append("l.sku = ?")
            params.append(sku)
        if brand is not None:
            clauses.append("p.brand = ?")
            params.append(self.product_service.classification.normalize_brand_code(brand))
        if category is not None:
            clauses.append("p.category = ?")
            params.append(category)
        if reason is not None:
            clauses.append("l.reason = ?")
            params.append(reason)
        if stock_status is not None:
            clauses.append("l.stock_status = ?")
            params.append(stock_status)
        if start_date is not None:
            sd = start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)[:10]
            clauses.append("substr(l.timestamp, 1, 10) >= ?")
            params.append(sd)
        if end_date is not None:
            ed = end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)[:10]
            clauses.append("substr(l.timestamp, 1, 10) <= ?")
            params.append(ed)
        if ref_id is not None:
            clauses.append("l.ref_id = ?")
            params.append(ref_id)

        sql = f"""
            SELECT
                l.*,
                p.name AS product_name,
                p.brand AS product_brand,
                p.category AS product_category,
                p.unit_of_measure AS product_uom,
                p.pieces_per_set AS product_pps
            FROM inventory_ledger l
            JOIN products p ON p.sku = l.sku
            WHERE {' AND '.join(clauses)}
            ORDER BY l.timestamp DESC, l.rowid DESC
            LIMIT ? OFFSET ?
        """
        params.extend([int(limit), int(offset)])

        with self.store.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        out: list[MovementDTO] = []
        for r in rows:
            uom = str(r["product_uom"])
            pps = int(r["product_pps"])
            delta = int(r["quantity_change"])
            brand_code = str(r["product_brand"])
            cat_code = str(r["product_category"])
            out.append(
                MovementDTO(
                    event_id=str(r["event_id"]),
                    timestamp=str(r["timestamp"]),
                    store_id=str(r["store_id"]),
                    sku=str(r["sku"]),
                    product_name=str(r["product_name"]),
                    brand=brand_code,
                    brand_label=self.product_service.brand_label(brand_code),
                    category=cat_code,
                    category_label=self.product_service.category_label(cat_code),
                    unit_of_measure=uom,
                    pieces_per_set=pps,
                    quantity_change_base=delta,
                    quantity_change_display=_format_signed_delta(delta, uom, pps),
                    reason=str(r["reason"]),
                    stock_status=str(r["stock_status"]),
                    expiry_date=r["expiry_date"],
                    operator=r["operator"],
                    ref_id=r["ref_id"],
                    note=r["note"],
                    source=str(r["source"]),
                    import_batch_id=r["import_batch_id"],
                )
            )
        return out

    # --- Internal ledger read/insert helpers for I3 stock operations ---

    def _get_status_balance_conn(
        self,
        conn: sqlite3.Connection,
        *,
        store_id: str,
        sku: str,
        stock_status: str,
    ) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(quantity_change), 0) AS qty
            FROM inventory_ledger
            WHERE store_id = ? AND sku = ? AND stock_status = ?
            """,
            (store_id, sku, stock_status),
        ).fetchone()
        return int(row["qty"]) if row is not None else 0

    def _assert_product_for_stock_op(
        self,
        conn: sqlite3.Connection,
        sku: str,
        *,
        allow_inactive: bool = False,
    ) -> ProductDTO:
        try:
            return self.product_service.assert_ready_for_stock_movement(
                sku, allow_inactive=allow_inactive, conn=conn
            )
        except ProductNotFoundError as exc:
            raise InventoryError(
                f"商品编号 {sku!r} 不存在。", code="SKU_NOT_FOUND"
            ) from exc
        except UntrackedProductError as exc:
            raise InventoryError(
                f"商品 {sku!r} 为非管库存服务项，不能进行库存变动。", code="UNTRACKED_PRODUCT"
            ) from exc
        except InactiveProductError as exc:
            raise InventoryError(
                f"商品 {sku!r} 已停售/未启用，如需操作请先在商品管理页重新启用。",
                code="DISCONTINUED_PRODUCT",
            ) from exc
        except UnconfirmedSetSizeError as exc:
            raise InventoryError(
                f"套装商品 {sku!r} 尚未确认每套件数，请先在商品管理页确认后再进行库存操作。",
                code="UNCONFIRMED_SET_SIZE",
            ) from exc

    def _fetch_movement_conn(self, conn: sqlite3.Connection, event_id: str) -> MovementDTO:
        r = conn.execute(
            """
            SELECT
                l.*,
                p.name AS product_name,
                p.brand AS product_brand,
                p.category AS product_category,
                p.unit_of_measure AS product_uom,
                p.pieces_per_set AS product_pps
            FROM inventory_ledger l
            JOIN products p ON p.sku = l.sku
            WHERE l.event_id = ?
            """,
            (event_id,),
        ).fetchone()
        assert r is not None
        uom = str(r["product_uom"])
        pps = int(r["product_pps"])
        delta = int(r["quantity_change"])
        brand_code = str(r["product_brand"])
        cat_code = str(r["product_category"])
        return MovementDTO(
            event_id=str(r["event_id"]),
            timestamp=str(r["timestamp"]),
            store_id=str(r["store_id"]),
            sku=str(r["sku"]),
            product_name=str(r["product_name"]),
            brand=brand_code,
            brand_label=self.product_service.brand_label(brand_code),
            category=cat_code,
            category_label=self.product_service.category_label(cat_code),
            unit_of_measure=uom,
            pieces_per_set=pps,
            quantity_change_base=delta,
            quantity_change_display=_format_signed_delta(delta, uom, pps),
            reason=str(r["reason"]),
            stock_status=str(r["stock_status"]),
            expiry_date=r["expiry_date"],
            operator=r["operator"],
            ref_id=r["ref_id"],
            note=r["note"],
            source=str(r["source"]),
            import_batch_id=r["import_batch_id"],
        )

    # --- Milestone I3: Other Stock Operations ---

    def record_receipt(
        self,
        sku: str,
        *,
        quantity: int | float | str | Decimal | None = None,
        whole_sets: int | float | str | Decimal | None = None,
        loose_pieces: int | float | str | Decimal | None = None,
        entry_unit: Literal["set", "piece", "base"] | None = None,
        expiry_date: dt.date | dt.datetime | str | None = None,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        operator: str | None = None,
        ref_id: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> MovementDTO:
        """Record a manual inbound receipt into ``sellable`` stock (with optional ``expiry_date``)."""
        target_store = store_id or self.default_store_id
        try:
            exp_str = validate_expiry_date(expiry_date)
        except ValueError as exc:
            raise InventoryError(
                f"保质日期格式无效：{expiry_date!r}，请使用 YYYY-MM-DD 格式。",
                code="INVALID_EXPIRY_DATE",
            ) from exc

        with self.store.transaction() as conn:
            prod = self._assert_product_for_stock_op(conn, sku)
            qty_base = parse_positive_stock_qty(
                prod,
                quantity=quantity,
                whole_sets=whole_sets,
                loose_pieces=loose_pieces,
                entry_unit=entry_unit,
            )
            ts_iso, _ = validate_transaction_timestamp(
                conn, target_store, timestamp, tz_name=self.tz_name, now_override=now_override
            )
            event_id = f"RCPT-{uuid.uuid4().hex[:12].upper()}"
            clean_note = None if note is None or not note.strip() else note.strip()
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    event_id, timestamp, store_id, sku, quantity_change,
                    reason, stock_status, expiry_date, operator, ref_id,
                    note, source, import_batch_id, is_synthetic
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    event_id,
                    ts_iso,
                    target_store,
                    prod.sku,
                    qty_base,
                    MovementReason.RECEIPT.value,
                    StockStatus.SELLABLE.value,
                    exp_str,
                    operator,
                    ref_id,
                    clean_note,
                    source,
                ),
            )
            return self._fetch_movement_conn(conn, event_id)

    def mark_damaged(
        self,
        sku: str,
        *,
        quantity: int | float | str | Decimal | None = None,
        whole_sets: int | float | str | Decimal | None = None,
        loose_pieces: int | float | str | Decimal | None = None,
        entry_unit: Literal["set", "piece", "base"] | None = None,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        allow_negative_stock: bool = False,
        operator: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> tuple[MovementDTO, MovementDTO]:
        """Mark in-store breakage: paired ``sellable -q`` and ``damaged +q`` sharing one ``ref_id``."""
        target_store = store_id or self.default_store_id
        clean_note = None if note is None or not note.strip() else note.strip()

        with self.store.transaction() as conn:
            prod = self._assert_product_for_stock_op(conn, sku)
            qty_base = parse_positive_stock_qty(
                prod,
                quantity=quantity,
                whole_sets=whole_sets,
                loose_pieces=loose_pieces,
                entry_unit=entry_unit,
            )
            ts_iso, _ = validate_transaction_timestamp(
                conn, target_store, timestamp, tz_name=self.tz_name, now_override=now_override
            )

            current_sellable = self._get_status_balance_conn(
                conn, store_id=target_store, sku=prod.sku, stock_status=StockStatus.SELLABLE.value
            )
            projected = current_sellable - qty_base
            if projected < 0 and not (allow_negative_stock and clean_note):
                cur_disp = format_stock_display(current_sellable, prod.unit_of_measure, prod.pieces_per_set)
                proj_disp = format_stock_display(projected, prod.unit_of_measure, prod.pieces_per_set)
                raise NegativeStockError(
                    f"商品 {prod.sku}（{prod.name}）当前可售库存为 {cur_disp}，转损坏后将为 {proj_disp}（负库存）。"
                    "如确认继续，请勾选允许负库存并填写原因备注。",
                    shortages=[
                        {
                            "sku": prod.sku,
                            "name": prod.name,
                            "current_sellable_base": current_sellable,
                            "projected_sellable_base": projected,
                        }
                    ],
                )

            shared_ref = f"DMG-{uuid.uuid4().hex[:10].upper()}"
            ev_out = f"{shared_ref}-OUT"
            ev_in = f"{shared_ref}-IN"
            desc = f"转损坏：{clean_note}" if clean_note else "店内破损转损坏库存"

            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    event_id, timestamp, store_id, sku, quantity_change,
                    reason, stock_status, expiry_date, operator, ref_id,
                    note, source, import_batch_id, is_synthetic
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    ev_out,
                    ts_iso,
                    target_store,
                    prod.sku,
                    -qty_base,
                    MovementReason.MANUAL_ADJUSTMENT.value,
                    StockStatus.SELLABLE.value,
                    operator,
                    shared_ref,
                    desc,
                    source,
                ),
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
                    ev_in,
                    ts_iso,
                    target_store,
                    prod.sku,
                    qty_base,
                    MovementReason.MANUAL_ADJUSTMENT.value,
                    StockStatus.DAMAGED.value,
                    operator,
                    shared_ref,
                    desc,
                    source,
                ),
            )
            return (
                self._fetch_movement_conn(conn, ev_out),
                self._fetch_movement_conn(conn, ev_in),
            )

    def record_damaged_writeoff(
        self,
        sku: str,
        *,
        quantity: int | float | str | Decimal | None = None,
        whole_sets: int | float | str | Decimal | None = None,
        loose_pieces: int | float | str | Decimal | None = None,
        entry_unit: Literal["set", "piece", "base"] | None = None,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        operator: str | None = None,
        ref_id: str | None = None,
        note: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> MovementDTO:
        """Write off stock from ``damaged`` status ONLY; cannot exceed current damaged stock."""
        target_store = store_id or self.default_store_id
        clean_note = None if note is None or not note.strip() else note.strip()

        with self.store.transaction() as conn:
            prod = self._assert_product_for_stock_op(conn, sku, allow_inactive=True)
            qty_base = parse_positive_stock_qty(
                prod,
                quantity=quantity,
                whole_sets=whole_sets,
                loose_pieces=loose_pieces,
                entry_unit=entry_unit,
            )
            ts_iso, _ = validate_transaction_timestamp(
                conn, target_store, timestamp, tz_name=self.tz_name, now_override=now_override
            )

            current_damaged = self._get_status_balance_conn(
                conn, store_id=target_store, sku=prod.sku, stock_status=StockStatus.DAMAGED.value
            )
            if qty_base > current_damaged:
                cur_disp = format_stock_display(current_damaged, prod.unit_of_measure, prod.pieces_per_set)
                req_disp = format_stock_display(qty_base, prod.unit_of_measure, prod.pieces_per_set)
                raise InsufficientDamagedStockError(
                    f"商品 {prod.sku}（{prod.name}）报损数量（{req_disp}）不能超过当前损坏库存（{cur_disp}）。"
                )

            event_id = f"WO-{uuid.uuid4().hex[:12].upper()}"
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    event_id, timestamp, store_id, sku, quantity_change,
                    reason, stock_status, expiry_date, operator, ref_id,
                    note, source, import_batch_id, is_synthetic
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    event_id,
                    ts_iso,
                    target_store,
                    prod.sku,
                    -qty_base,
                    MovementReason.DAMAGED_WRITEOFF.value,
                    StockStatus.DAMAGED.value,
                    operator,
                    ref_id,
                    clean_note,
                    source,
                ),
            )
            return self._fetch_movement_conn(conn, event_id)

    def record_manual_adjustment(
        self,
        sku: str,
        *,
        direction: Literal["in", "out"],
        note: str,
        quantity: int | float | str | Decimal | None = None,
        whole_sets: int | float | str | Decimal | None = None,
        loose_pieces: int | float | str | Decimal | None = None,
        entry_unit: Literal["set", "piece", "base"] | None = None,
        stock_status: str = StockStatus.SELLABLE.value,
        expiry_date: dt.date | dt.datetime | str | None = None,
        allow_negative_stock: bool = False,
        store_id: str | None = None,
        timestamp: dt.datetime | str | None = None,
        operator: str | None = None,
        ref_id: str | None = None,
        source: str = RecordSource.MANUAL.value,
        now_override: dt.datetime | None = None,
    ) -> MovementDTO:
        """Record a manual inventory adjustment (+/-). Note is required; expiry_date inbound only."""
        clean_note = note.strip()
        if not clean_note:
            raise InventoryError("手动库存调整必须填写原因备注。", code="NOTE_REQUIRED")
        if direction not in ("in", "out"):
            raise InventoryError(
                f"调整方向必须为 'in' 或 'out'，当前为 {direction!r}。", code="INVALID_DIRECTION"
            )
        if stock_status not in {e.value for e in StockStatus}:
            raise InventoryError(
                f"库存状态必须为 'sellable' 或 'damaged'，当前为 {stock_status!r}。",
                code="INVALID_STOCK_STATUS",
            )
        try:
            exp_str = validate_expiry_date(expiry_date)
        except ValueError as exc:
            raise InventoryError(
                f"保质日期格式无效：{expiry_date!r}，请使用 YYYY-MM-DD 格式。",
                code="INVALID_EXPIRY_DATE",
            ) from exc

        if direction == "out" and exp_str is not None:
            raise InventoryError(
                "保质日期仅允许在入库变动（direction='in'）中填写，出库调整不可填保质日期。",
                code="EXPIRY_INBOUND_ONLY",
            )

        target_store = store_id or self.default_store_id
        with self.store.transaction() as conn:
            prod = self._assert_product_for_stock_op(conn, sku)
            qty_base = parse_positive_stock_qty(
                prod,
                quantity=quantity,
                whole_sets=whole_sets,
                loose_pieces=loose_pieces,
                entry_unit=entry_unit,
            )
            ts_iso, _ = validate_transaction_timestamp(
                conn, target_store, timestamp, tz_name=self.tz_name, now_override=now_override
            )

            delta = qty_base if direction == "in" else -qty_base
            if direction == "out":
                current_bal = self._get_status_balance_conn(
                    conn, store_id=target_store, sku=prod.sku, stock_status=stock_status
                )
                projected = current_bal - qty_base
                if stock_status == StockStatus.DAMAGED.value and projected < 0:
                    cur_disp = format_stock_display(current_bal, prod.unit_of_measure, prod.pieces_per_set)
                    req_disp = format_stock_display(qty_base, prod.unit_of_measure, prod.pieces_per_set)
                    raise InsufficientDamagedStockError(
                        f"商品 {prod.sku}（{prod.name}）扣减损坏库存数量（{req_disp}）不能超过当前损坏库存（{cur_disp}）。"
                    )
                if stock_status == StockStatus.SELLABLE.value and projected < 0 and not allow_negative_stock:
                    cur_disp = format_stock_display(current_bal, prod.unit_of_measure, prod.pieces_per_set)
                    proj_disp = format_stock_display(projected, prod.unit_of_measure, prod.pieces_per_set)
                    raise NegativeStockError(
                        f"商品 {prod.sku}（{prod.name}）当前可售库存为 {cur_disp}，调整后将为 {proj_disp}（负库存）。"
                        "如确认继续，请显式确认允许负库存。",
                        shortages=[
                            {
                                "sku": prod.sku,
                                "name": prod.name,
                                "current_sellable_base": current_bal,
                                "projected_sellable_base": projected,
                            }
                        ],
                    )

            event_id = f"ADJ-{uuid.uuid4().hex[:12].upper()}"
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    event_id, timestamp, store_id, sku, quantity_change,
                    reason, stock_status, expiry_date, operator, ref_id,
                    note, source, import_batch_id, is_synthetic
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    event_id,
                    ts_iso,
                    target_store,
                    prod.sku,
                    delta,
                    MovementReason.MANUAL_ADJUSTMENT.value,
                    stock_status,
                    exp_str,
                    operator,
                    ref_id,
                    clean_note,
                    source,
                ),
            )
            return self._fetch_movement_conn(conn, event_id)

    def reverse_ledger_event(
        self,
        event_id: str,
        *,
        reason_note: str,
        operator: str | None = None,
        now_override: dt.datetime | None = None,
    ) -> MovementDTO:
        """Post a standalone reversing entry for a NON-SALES ledger movement ONLY.

        Sales / gift / return / exchange movements MUST be reversed via
        ``SalesService.void_order()`` to keep ``sales`` and ``inventory_ledger`` consistent.
        """
        clean_note = reason_note.strip()
        if not clean_note:
            raise InventoryError("冲销流水必须填写原因备注。", code="NOTE_REQUIRED")

        with self.store.transaction() as conn:
            orig = conn.execute(
                "SELECT * FROM inventory_ledger WHERE event_id = ?", (event_id,)
            ).fetchone()
            if orig is None:
                raise InventoryError(
                    f"未找到库存流水 {event_id!r}。", code="LEDGER_EVENT_NOT_FOUND"
                )

            orig_reason = str(orig["reason"])
            orig_ref = orig["ref_id"]

            # Block standalone reversal of ANY sales-related movement
            is_sales_reason = orig_reason in (
                MovementReason.SALE.value,
                MovementReason.GIFT_OUT.value,
                MovementReason.RETURN.value,
            )
            is_linked_to_order = False
            if orig_ref:
                order_hit = conn.execute(
                    "SELECT 1 FROM sales_orders WHERE order_ref = ? LIMIT 1", (orig_ref,)
                ).fetchone()
                sales_hit = conn.execute(
                    "SELECT 1 FROM sales WHERE order_ref = ? LIMIT 1", (orig_ref,)
                ).fetchone()
                is_linked_to_order = (order_hit is not None) or (sales_hit is not None)

            if is_sales_reason or is_linked_to_order:
                raise NonReversibleLedgerError(
                    "销售、赠品、退货或换货产生的库存流水禁止单独冲销，请使用「整单作废」功能。",
                    code="SALES_REVERSAL_USE_VOID",
                )

            if orig_reason == MovementReason.OPENING_BALANCE.value:
                raise NonReversibleLedgerError(
                    "期初库存流水不可单独冲销，请通过盘点调整更正差异。",
                    code="OPENING_BALANCE_NOT_REVERSIBLE",
                )

            rev_ref = f"REV:{event_id}"
            already = conn.execute(
                "SELECT 1 FROM inventory_ledger WHERE ref_id = ? LIMIT 1", (rev_ref,)
            ).fetchone()
            if already is not None:
                raise NonReversibleLedgerError(
                    f"库存流水 {event_id!r} 已经冲销过，不能重复冲销。",
                    code="ALREADY_REVERSED",
                )

            ts_iso, _ = validate_transaction_timestamp(
                conn,
                str(orig["store_id"]),
                None,
                tz_name=self.tz_name,
                now_override=now_override,
            )
            rev_event_id = f"REV-{uuid.uuid4().hex[:12].upper()}"
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    event_id, timestamp, store_id, sku, quantity_change,
                    reason, stock_status, expiry_date, operator, ref_id,
                    note, source, import_batch_id, is_synthetic
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, 0)
                """,
                (
                    rev_event_id,
                    ts_iso,
                    str(orig["store_id"]),
                    str(orig["sku"]),
                    -int(orig["quantity_change"]),
                    MovementReason.MANUAL_ADJUSTMENT.value,
                    str(orig["stock_status"]),
                    operator,
                    rev_ref,
                    f"REVERSAL of {event_id}: {clean_note}",
                    RecordSource.MANUAL.value,
                ),
            )
            return self._fetch_movement_conn(conn, rev_event_id)
