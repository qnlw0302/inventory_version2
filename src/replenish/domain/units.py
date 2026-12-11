"""Exact integer base-unit conversions, set-piece formatting, and Asia/Shanghai local time.

Implements Amendments E, F, G, and Section 3.3:
- ALL ledger/sales/PO/stocktake/threshold quantities are stored as INTEGER base units:
  * Count / set products: integer pieces (decimals rejected).
  * Weight / volume products (``斤``, ``kg``, ``g``, ``ml``, ``L``, ``升``): integer
    milli-units (``1 斤 = 1000``), converted strictly at the service/UI boundary via
    ``decimal.Decimal`` so ``1.4 - 0.3 - 1.1 == 0`` with zero floating-point drift.
- Set products display as ``"X 套 + Y 件"`` (or ``"X 盒 + Y 瓶"`` for box-vs-bottle
  products such as ``佐不凡`` condiments).
- All timestamps use ``Asia/Shanghai`` (``+08:00``) local time; business dates are
  derived strictly from local time, never UTC.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "Asia/Shanghai"
MILLI_UNIT_SCALE = 1000
WEIGHT_VOLUME_UNITS: frozenset[str] = frozenset({"斤", "kg", "g", "ml", "L", "升"})
SET_PIECE_UNIT_LABELS: dict[str, str] = {
    "套": "件",
    "盒": "瓶",
}


def is_weight_volume_unit(unit_of_measure: str) -> bool:
    """Return True if ``unit_of_measure`` permits decimal quantities (stored in milli-units)."""
    return unit_of_measure.strip() in WEIGHT_VOLUME_UNITS


def piece_unit_for(unit_of_measure: str) -> str:
    """Return the single-piece display unit corresponding to a set/box unit."""
    return SET_PIECE_UNIT_LABELS.get(unit_of_measure.strip(), "件")


def to_base_int(
    qty: int | float | Decimal | str,
    unit_of_measure: str,
    *,
    pieces_per_set: int = 1,
    entry_unit: str = "base",
) -> int:
    """Convert a user-entered quantity into exact INTEGER base units.

    Parameters
    ----------
    qty:
        User-facing quantity (may be negative for adjustments; callers enforce sign rules).
    unit_of_measure:
        Product's ``unit_of_measure`` (e.g. ``"套"``, ``"盒"``, ``"个"``, ``"斤"``).
    pieces_per_set:
        Pieces contained in 1 whole set/box (must be ``1`` for weight/volume units).
    entry_unit:
        ``"set"`` (multiply integer sets by ``pieces_per_set``), ``"piece"`` (raw pieces),
        or ``"base"`` (pieces for count products; weight/volume units for weight products).

    Raises
    ------
    ValueError
        If a count/set product receives a non-integer quantity, if a weight/volume
        product has ``pieces_per_set != 1`` or more than 3 decimal places, or if
        ``entry_unit`` is invalid.
    """
    if pieces_per_set < 1:
        raise ValueError(f"pieces_per_set must be >= 1, got {pieces_per_set}")
    if entry_unit not in ("set", "piece", "base"):
        raise ValueError(f"Invalid entry_unit={entry_unit!r}; expected 'set', 'piece', or 'base'.")

    try:
        dec = qty if isinstance(qty, Decimal) else Decimal(str(qty))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric quantity: {qty!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Quantity must be finite, got {qty!r}")

    if is_weight_volume_unit(unit_of_measure):
        if pieces_per_set != 1:
            raise ValueError(
                f"Weight/volume unit '{unit_of_measure}' cannot have pieces_per_set={pieces_per_set} != 1."
            )
        scaled = dec * Decimal(MILLI_UNIT_SCALE)
        if scaled != scaled.to_integral_value():
            raise ValueError(
                f"Weight/volume quantity {qty!r} '{unit_of_measure}' exceeds 3 decimal places "
                "(milli-unit precision)."
            )
        return int(scaled)

    # Count / set product: strictly integer quantities only (NO decimals allowed)
    if dec != dec.to_integral_value():
        raise ValueError(
            f"Decimal quantity {qty!r} is not allowed for count-based product "
            f"(unit_of_measure='{unit_of_measure}')."
        )
    whole = int(dec)
    if entry_unit == "set":
        return whole * pieces_per_set
    return whole


def sets_and_pieces_to_base_int(
    whole_sets: int,
    loose_pieces: int,
    unit_of_measure: str,
    pieces_per_set: int,
) -> int:
    """Convert counted ``whole_sets`` + ``loose_pieces`` into exact integer pieces."""
    if is_weight_volume_unit(unit_of_measure):
        raise ValueError(
            f"sets_and_pieces_to_base_int is only for count/set products, not '{unit_of_measure}'."
        )
    if pieces_per_set < 1:
        raise ValueError(f"pieces_per_set must be >= 1, got {pieces_per_set}")
    if whole_sets < 0 or loose_pieces < 0:
        raise ValueError("whole_sets and loose_pieces must be non-negative.")
    return int(whole_sets) * int(pieces_per_set) + int(loose_pieces)


def from_base_int(base_qty: int, unit_of_measure: str) -> int | Decimal:
    """Convert INTEGER base units back to exact user-facing quantity (int or Decimal)."""
    if not isinstance(base_qty, int) or isinstance(base_qty, bool):
        raise TypeError(f"base_qty must be an int, got {type(base_qty).__name__}")
    if is_weight_volume_unit(unit_of_measure):
        return (Decimal(base_qty) / Decimal(MILLI_UNIT_SCALE)).normalize()
    return base_qty


def format_stock_display(
    base_qty: int,
    unit_of_measure: str,
    pieces_per_set: int = 1,
    *,
    piece_unit: str | None = None,
) -> str:
    """Format an integer base-unit balance for UI display.

    Examples
    --------
    - ``format_stock_display(3, '套', 4)`` -> ``"0 套 + 3 件"``
    - ``format_stock_display(0, '套', 3)`` -> ``"0 套 + 0 件"``
    - ``format_stock_display(3, '盒', 4)`` -> ``"0 盒 + 3 瓶"``
    - ``format_stock_display(1400, '斤', 1)`` -> ``"1.4 斤"``
    - ``format_stock_display(0, '斤', 1)`` -> ``"0 斤"``
    - ``format_stock_display(5, '瓶', 1)`` -> ``"5 瓶"``
    """
    uom = unit_of_measure.strip()
    if is_weight_volume_unit(uom):
        val = Decimal(base_qty) / Decimal(MILLI_UNIT_SCALE)
        # Render cleanly without scientific notation or trailing zeros
        text = format(val.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        if text == "-0":
            text = "0"
        return f"{text} {uom}"

    if pieces_per_set > 1:
        p_label = piece_unit or piece_unit_for(uom)
        if base_qty < 0:
            sets, loose = divmod(abs(base_qty), pieces_per_set)
            return f"-({sets} {uom} + {loose} {p_label})"
        sets, loose = divmod(base_qty, pieces_per_set)
        return f"{sets} {uom} + {loose} {p_label}"

    return f"{base_qty} {uom}"


def default_single_piece_price(
    set_price: float,
    pieces_per_set: int,
    explicit_piece_price: float | None = None,
) -> float:
    """Compute default editable single-piece price (Amendment F / Section 3.3)."""
    if explicit_piece_price is not None:
        return round(float(explicit_piece_price), 2)
    if pieces_per_set <= 1:
        return round(float(set_price), 2)
    return round(float(set_price) / float(pieces_per_set), 2)


def now_local(tz_name: str = DEFAULT_TIMEZONE) -> dt.datetime:
    """Return current timezone-aware local datetime (default ``Asia/Shanghai``, ``+08:00``)."""
    return dt.datetime.now(ZoneInfo(tz_name)).replace(microsecond=0)


def now_local_iso(tz_name: str = DEFAULT_TIMEZONE) -> str:
    """Return current local timestamp as ISO-8601 string with explicit ``+08:00`` offset."""
    return now_local(tz_name).isoformat()


def local_date(
    ts: dt.datetime | dt.date | str | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> dt.date:
    """Extract business date strictly in local timezone (Amendment G — never UTC)."""
    tz = ZoneInfo(tz_name)
    if ts is None:
        return dt.datetime.now(tz).date()
    if isinstance(ts, dt.datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=tz).date()
        return ts.astimezone(tz).date()
    if isinstance(ts, dt.date):
        return ts
    parsed = dt.datetime.fromisoformat(str(ts))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz).date()
    return parsed.astimezone(tz).date()


def local_date_iso(
    ts: dt.datetime | dt.date | str | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> str:
    """Return local business date as ``YYYY-MM-DD``."""
    return local_date(ts, tz_name=tz_name).isoformat()
