"""Adapter for real Chinese POS sales exports (e.g. ``销售订单列表_YYYY.xlsx``).

Reads raw POS Excel files non-destructively (using only already-pinned ``pandas``
and ``openpyxl``), strips customer PII (``会员名称``, ``会员电话``) immediately on
read, never persists raw free-text ``商品备注`` (storing only standardized matched
gift marker tags), parses recorded ``折扣`` (e.g. ``"5.8折" -> 0.42``), applies
the confirmed ``blank_received_policy`` (default ``"gift"``), applies the scoped
``-1`` shortage rule (``数量 == -1`` AND ``订单状态 != '退货'`` -> quantity 0 with
traceable note), preserves legacy ``food``/``service`` routing for Phase 2
compatibility, and builds a Pandera-validated ``UnifiedDataset``.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml
from pydantic import BaseModel, Field

from replenish.config import AppConfig
from replenish.data.file_adapter import FileImportError
from replenish.domain.dto import UnifiedDataset
from replenish.domain.enums import BundleType
from replenish.domain.schemas import (
    FOOD_SCHEMA,
    PRODUCTS_SCHEMA,
    SALES_SCHEMA,
    assert_no_synthetic_data,
    empty_food_table,
    empty_table,
    validate_unified_dataset,
)
from replenish.domain.transformations import build_chinese_calendar

_PII_COLUMNS = ("会员名称", "会员电话")
_REQUIRED_POS_COLUMNS = ("销售时间", "订单编号", "商品名称", "数量", "单价", "实收")


class PosFoodRules(BaseModel):
    """Configurable rules for separating ``food``/``service`` items and detecting gift markers."""

    default_store_id: str = "MAIN_STORE"
    service_exact_names: list[str] = Field(default_factory=list)
    service_keywords: list[str] = Field(default_factory=list)
    food_exact_names: list[str] = Field(default_factory=list)
    food_keywords: list[str] = Field(default_factory=list)
    tupperware_exclude_keywords: list[str] = Field(default_factory=list)
    gift_name_markers: list[str] = Field(
        default_factory=lambda: ["（赠）", "(赠)", "（赠品）", "(赠品)", "赠品", "（送0）", "(送0)"]
    )
    gift_remark_markers: list[str] = Field(default_factory=lambda: ["赠", "送"])

    def classify_item(self, item_name: str) -> str | None:
        """Return ``'service'``, ``'food'``, or ``None`` (regular Tupperware product)."""
        name = item_name.strip()
        if name in self.service_exact_names:
            return "service"
        if any(kw in name for kw in self.service_keywords):
            return "service"
        if name in self.food_exact_names:
            return "food"
        if any(ex in name for ex in self.tupperware_exclude_keywords):
            return None
        if any(kw in name for kw in self.food_keywords):
            return "food"
        return None


def _default_rules_path() -> Path:
    return Path(__file__).resolve().parents[3] / "configs" / "pos_food_rules.yaml"


def load_pos_food_rules(rules_path: Path | str | None = None) -> PosFoodRules:
    """Load POS food/service classification rules from YAML (or built-in default path)."""
    path = Path(rules_path) if rules_path is not None else _default_rules_path()
    if not path.exists():
        if rules_path is not None:
            raise FileImportError(f"POS food rules YAML not found: {path}")
        return PosFoodRules()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return PosFoodRules.model_validate(raw)


def _clean_dash(val: Any) -> str | None:
    """Convert ``'-'``, empty strings, and NaNs to ``None``."""
    if val is None or pd.isna(val):
        return None
    text = str(val).strip()
    if text in ("", "-", "--"):
        return None
    return text


def parse_chinese_discount(val: Any) -> float | None:
    """Parse Chinese POS discount text into a discount rate in ``[0.0, 1.0]``.

    Examples:
    - ``"-"`` / blank / NaN -> ``None``
    - ``"5.8折"`` -> ``0.42`` (42% off; customer pays 58%)
    - ``"7折"`` -> ``0.30``
    - ``"10折"`` -> ``0.0``
    - ``"0折"`` -> ``1.0``

    Raises ``FileImportError`` if a non-blank value cannot be parsed or is outside ``[0, 10]折``.
    """
    cleaned = _clean_dash(val)
    if cleaned is None:
        return None

    if cleaned.endswith("折"):
        num_str = cleaned[:-1].strip()
        try:
            zhe = float(num_str)
        except ValueError as exc:
            raise FileImportError(f"Unparseable POS discount value: {val!r}") from exc
        if not (0.0 <= zhe <= 10.0):
            raise FileImportError(f"POS discount out of [0, 10]折 range: {val!r}")
        return round(1.0 - (zhe / 10.0), 4)

    raise FileImportError(f"Unsupported POS discount format (expected '<n>折'): {val!r}")


def _read_single_pos_excel(path: Path) -> pd.DataFrame:
    """Read a POS Excel workbook, auto-skipping a Row-1 summary banner and stripping PII."""
    try:
        preview = pd.read_excel(path, header=None, nrows=3)
    except Exception as exc:
        raise FileImportError(f"Failed to read POS Excel file '{path}': {exc}") from exc

    if preview.empty:
        raise FileImportError(f"POS Excel file is empty: {path}")

    header_row = 0
    row0_vals = {str(v).strip() for v in preview.iloc[0].dropna().tolist()}
    if "销售时间" not in row0_vals and len(preview) > 1:
        row1_vals = {str(v).strip() for v in preview.iloc[1].dropna().tolist()}
        if "销售时间" in row1_vals or "商品名称" in row1_vals:
            header_row = 1

    try:
        df = pd.read_excel(path, header=header_row)
    except Exception as exc:
        raise FileImportError(f"Failed to read POS Excel file '{path}': {exc}") from exc

    df.columns = [str(c).strip() for c in df.columns]

    # Immediately drop customer PII columns so they never persist in memory or outputs
    pii_present = [c for c in _PII_COLUMNS if c in df.columns]
    if pii_present:
        df = df.drop(columns=pii_present)

    missing = [c for c in _REQUIRED_POS_COLUMNS if c not in df.columns]
    if missing:
        raise FileImportError(
            f"POS file '{path.name}' is missing required column(s): {missing}. "
            f"Found columns: {list(df.columns)}"
        )
    return df


class PosSalesDataSource:
    """Reads real Chinese POS sales Excel files into ``UnifiedDataset`` + dedicated ``food`` table.

    Confirmed POS rules:
    1. **Paid lines (`实收 > 0`) are NEVER gifts**, regardless of item name or remark.
    2. **Blank or 0 `实收` lines:**
       - Prepaid/non-tracked ``service`` items (e.g. ``预存99送迷你密封圆罐``) stay
         services and are NOT classified as gifts because of ``"送"`` in their name.
       - For products/foods, ``is_gift=True`` when explicitly marked (gift name or
         remark marker) OR under the confirmed default ``blank_received_policy="gift"``.
       - When ``blank_received_policy="unpriced"`` is explicitly requested for
         sensitivity analysis, unmarked blank-``实收`` lines get ``is_unpriced=True,
         is_gift=False``.
    3. **Scoped ``-1`` rule:** ``数量 == -1`` AND ``订单状态 != '退货'`` (an old
       stocktake shortage, e.g. order ``1007137``) is treated as quantity ``0`` with
       a traceable record in ``extra_features["pos_scoped_shortage_notes"]`` and
       original values preserved. Rows with ``订单状态 == '退货'`` stay real returns.
    4. **Recorded `折扣` column** (e.g. ``"5.8折" -> 0.42``) is parsed into
       ``sales.discount_rate`` without classifying it as a promotion or member tier.
    5. **Free-text `商品备注` is NEVER persisted**; only the standardized matched gift
       marker tag (e.g. ``"gift_remark_marker:赠"``) is stored in ``gift_annotation``.
    6. Blank-``实收`` line counts by ``支付类型`` are summarized into
       ``extra_features["pos_blank_received_by_payment"]`` for flag-only reporting.
    """

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        file_paths: Iterable[Path | str] | None = None,
        config: AppConfig | None = None,
        rules_path: Path | str | None = None,
        rules: PosFoodRules | None = None,
        store_id: str | None = None,
        blank_received_policy: Literal["unpriced", "gift"] | None = None,
        default_return_resalable: bool = True,
        auto_build_chinese_calendar: bool = True,
        source_name: str | None = None,
    ) -> None:
        if (data_dir is None) == (file_paths is None):
            raise ValueError("Provide exactly one of 'data_dir' or 'file_paths'.")
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.file_paths = [Path(p) for p in file_paths] if file_paths is not None else None
        self.config = config or AppConfig()
        self.rules = rules if rules is not None else load_pos_food_rules(rules_path)
        self.store_id = store_id or self.rules.default_store_id
        self.blank_received_policy: Literal["unpriced", "gift"] = (
            blank_received_policy
            if blank_received_policy is not None
            else self.config.pos_import.blank_received_policy
        )
        self.default_return_resalable = default_return_resalable
        self.auto_build_chinese_calendar = auto_build_chinese_calendar
        self.source_name = source_name or (
            f"pos:{self.data_dir.name}" if self.data_dir is not None else "pos:files"
        )

    def _resolve_files(self) -> list[Path]:
        if self.file_paths is not None:
            for p in self.file_paths:
                if not p.exists():
                    raise FileImportError(f"POS sales file not found: {p}")
            return sorted(self.file_paths)

        assert self.data_dir is not None
        if not self.data_dir.exists():
            raise FileImportError(f"POS sales directory not found: {self.data_dir}")
        found = sorted(
            p for p in self.data_dir.glob("*.xlsx") if not p.name.startswith("~$")
        )
        if not found:
            raise FileImportError(f"No .xlsx POS sales files found in {self.data_dir}")
        return found

    def load(self) -> UnifiedDataset:
        """Read, sanitize, split ``food`` vs Tupperware products/sales, and validate."""
        files = self._resolve_files()
        raw_frames = [_read_single_pos_excel(p) for p in files]
        raw = pd.concat(raw_frames, ignore_index=True)

        if raw.empty:
            empty_ds = UnifiedDataset(
                products=empty_table("products"),
                product_barcodes=empty_table("product_barcodes"),
                sku_mapping=empty_table("sku_mapping"),
                bundle_components=empty_table("bundle_components"),
                sales=empty_table("sales"),
                inventory_ledger=empty_table("inventory_ledger"),
                purchase_orders=empty_table("purchase_orders"),
                calendar=empty_table("calendar"),
                promotions=empty_table("promotions"),
                promotion_scopes=empty_table("promotion_scopes"),
                source_name=self.source_name,
                is_synthetic=False,
                food=empty_food_table(),
            )
            return validate_unified_dataset(empty_ds)

        try:
            sale_ts = pd.to_datetime(raw["销售时间"], errors="raise")
        except Exception as exc:
            raise FileImportError(f"POS export contains unparseable '销售时间' values: {exc}") from exc

        parsed_discounts = (
            raw["折扣"].map(parse_chinese_discount)
            if "折扣" in raw.columns
            else pd.Series([None] * len(raw), dtype="float64")
        )

        work = pd.DataFrame(
            {
                "pos_date": sale_ts.dt.normalize(),
                "pos_order_id": raw["订单编号"].astype(str).str.strip(),
                "pos_item_name": raw["商品名称"].astype(str).str.strip(),
                "pos_spec": raw["规格"].map(_clean_dash) if "规格" in raw.columns else None,
                "pos_status": raw["订单状态"].map(_clean_dash) if "订单状态" in raw.columns else None,
                "pos_remark": raw["商品备注"].map(_clean_dash) if "商品备注" in raw.columns else None,
                "pos_payment": raw["支付类型"].map(_clean_dash) if "支付类型" in raw.columns else None,
                "pos_qty": pd.to_numeric(raw["数量"], errors="coerce"),
                "pos_cost": (
                    pd.to_numeric(raw["进价"].map(_clean_dash), errors="coerce")
                    if "进价" in raw.columns
                    else float("nan")
                ),
                "pos_list_price": pd.to_numeric(raw["单价"].map(_clean_dash), errors="coerce"),
                "pos_received": pd.to_numeric(raw["实收"].map(_clean_dash), errors="coerce"),
                "pos_discount_rate": parsed_discounts,
            }
        )
        if work["pos_qty"].isna().any():
            raise FileImportError("POS export contains non-numeric values in '数量'.")

        sales_rows: list[dict[str, Any]] = []
        food_rows: list[dict[str, Any]] = []
        blank_received_records: list[dict[str, Any]] = []
        scoped_shortage_records: list[dict[str, Any]] = []
        prod_cost_obs: dict[str, list[float]] = {}
        prod_price_obs: dict[str, list[float]] = {}

        for row in work.itertuples(index=False):
            qty_raw = float(row.pos_qty)
            status_val = None if pd.isna(row.pos_status) else str(row.pos_status)
            item_name = str(row.pos_item_name)
            order_id = str(row.pos_order_id)

            # Scoped "-1" rule (Confirmed): 数量 == -1 NOT marked as 退货 is an old
            # stocktake shortage -> apply quantity 0 with traceable original record.
            if qty_raw == -1.0 and status_val != "退货":
                scoped_shortage_records.append(
                    {
                        "date": row.pos_date,
                        "order_id": order_id,
                        "item_name": item_name,
                        "raw_qty": qty_raw,
                        "applied_qty": 0.0,
                        "raw_received": (
                            None if pd.isna(row.pos_received) else float(row.pos_received)
                        ),
                        "order_status": status_val,
                        "note": "scoped_minus_one_shortage_zeroed",
                    }
                )
                continue

            is_return = bool(qty_raw < 0 or status_val == "退货")
            qty_abs = abs(qty_raw)
            if qty_abs == 0.0:
                continue

            spec = None if pd.isna(row.pos_spec) else str(row.pos_spec)
            remark = None if pd.isna(row.pos_remark) else str(row.pos_remark)
            payment_type = "<blank>" if pd.isna(row.pos_payment) else str(row.pos_payment)
            received = None if pd.isna(row.pos_received) else abs(float(row.pos_received))
            list_price = (
                None if pd.isna(row.pos_list_price) else max(0.0, float(row.pos_list_price))
            )
            cost_val = None if pd.isna(row.pos_cost) else max(0.0, float(row.pos_cost))
            discount_rate = (
                None if pd.isna(row.pos_discount_rate) else float(row.pos_discount_rate)
            )

            food_cat = self.rules.classify_item(item_name)

            # Match standardized markers only — raw free-text `remark` is NEVER persisted.
            # Confirmed Section 3.1: "送" in a prepaid service name describes the deposit
            # offer; service lines stay non-tracked services, never gifts.
            matched_markers: list[str] = []
            if food_cat != "service":
                for marker in self.rules.gift_name_markers:
                    if marker in item_name:
                        matched_markers.append(f"gift_name_marker:{marker}")
                        break
                if remark is not None:
                    for marker in self.rules.gift_remark_markers:
                        if marker in remark:
                            matched_markers.append(f"gift_remark_marker:{marker}")
                            break

            # Rule 2: A line with 实收 > 0 is NEVER a gift, regardless of name or remark.
            is_paid = received is not None and received > 0.0
            if is_paid:
                is_gift = False
                is_unpriced = False
                gift_annotation = None
                unit_price = round(received / qty_abs, 4)
            elif food_cat == "service":
                is_gift = False
                is_unpriced = True
                gift_annotation = None
                unit_price = 0.0
            else:
                # Rule 1: 实收 is blank or 0
                if matched_markers:
                    is_gift = True
                    is_unpriced = False
                    gift_annotation = "; ".join(matched_markers)
                    unit_price = 0.0
                elif self.blank_received_policy == "unpriced":
                    is_gift = False
                    is_unpriced = True
                    gift_annotation = None
                    unit_price = 0.0
                else:
                    is_gift = True
                    is_unpriced = False
                    gift_annotation = "blank_received_policy:gift"
                    unit_price = 0.0

            # Record blank/zero-received non-return lines by 支付类型 for Data Quality Report
            if not is_paid and not is_return:
                blank_received_records.append(
                    {
                        "payment_type": payment_type,
                        "is_unpriced": is_unpriced,
                        "is_explicit_gift": bool(matched_markers),
                        "is_food": food_cat is not None,
                        "quantity": qty_abs,
                    }
                )

            if food_cat is not None:
                food_rows.append(
                    {
                        "date": row.pos_date,
                        "order_id": order_id,
                        "store_id": self.store_id,
                        "item_name": item_name,
                        "spec": spec,
                        "item_category": food_cat,
                        "quantity": qty_abs,
                        "unit_price": unit_price,
                        "received_amount": received,
                        "is_return": is_return,
                        "is_gift": is_gift,
                        "is_unpriced": is_unpriced,
                        "gift_annotation": gift_annotation,
                    }
                )
            else:
                sales_rows.append(
                    {
                        "date": row.pos_date,
                        "sku": item_name,
                        "store_id": self.store_id,
                        "quantity": qty_abs,
                        "price": unit_price,
                        "discount_rate": discount_rate,
                        "is_return": is_return,
                        "is_resalable": bool(is_return and self.default_return_resalable),
                        "is_gift": is_gift,
                        "is_unpriced": is_unpriced,
                        "is_bulk_order": False,
                        "promo_id": None,
                    }
                )
                if cost_val is not None and cost_val > 0.0:
                    prod_cost_obs.setdefault(item_name, []).append(cost_val)
                if list_price is not None and list_price > 0.0:
                    prod_price_obs.setdefault(item_name, []).append(list_price)
                elif unit_price > 0.0:
                    prod_price_obs.setdefault(item_name, []).append(unit_price)

        if sales_rows:
            sales_raw_df = pd.DataFrame(sales_rows)
            sales_raw_df["_line_rev"] = sales_raw_df["quantity"] * sales_raw_df["price"]
            has_disc = sales_raw_df["discount_rate"].notna()
            disc_float = pd.to_numeric(sales_raw_df["discount_rate"], errors="coerce")
            sales_raw_df["_disc_qty"] = (
                sales_raw_df["quantity"].astype("float64").where(has_disc, 0.0)
            )
            sales_raw_df["_disc_weighted"] = (
                disc_float.fillna(0.0) * sales_raw_df["_disc_qty"]
            ).astype("float64")

            group_cols = [
                "date",
                "sku",
                "store_id",
                "is_return",
                "is_resalable",
                "is_gift",
                "is_unpriced",
                "is_bulk_order",
                "promo_id",
            ]
            agg_sales = sales_raw_df.groupby(group_cols, as_index=False, dropna=False).agg(
                quantity=("quantity", "sum"),
                _line_rev=("_line_rev", "sum"),
                _disc_qty=("_disc_qty", "sum"),
                _disc_weighted=("_disc_weighted", "sum"),
            )
            agg_sales["price"] = (
                (agg_sales["_line_rev"].astype("float64") / agg_sales["quantity"].astype("float64"))
                .where(agg_sales["quantity"] > 0, 0.0)
                .round(4)
            )
            disc_denom = agg_sales["_disc_qty"].astype("float64").replace(0.0, float("nan"))
            agg_sales["discount_rate"] = (
                (agg_sales["_disc_weighted"].astype("float64") / disc_denom).round(4)
            )
            agg_sales = agg_sales.drop(columns=["_line_rev", "_disc_qty", "_disc_weighted"])[
                [
                    "date",
                    "sku",
                    "store_id",
                    "quantity",
                    "price",
                    "discount_rate",
                    "is_return",
                    "is_resalable",
                    "is_gift",
                    "is_unpriced",
                    "is_bulk_order",
                    "promo_id",
                ]
            ]
            sales_df = SALES_SCHEMA.validate(
                agg_sales.sort_values(["store_id", "sku", "date"]).reset_index(drop=True)
            )
        else:
            sales_df = empty_table("sales")

        food_df = (
            FOOD_SCHEMA.validate(
                pd.DataFrame(food_rows)
                .sort_values(["store_id", "date", "order_id", "item_name"])
                .reset_index(drop=True)
            )
            if food_rows
            else empty_food_table()
        )

        # Build base `products` master for regular Tupperware SKUs only (never includes `food`)
        tupperware_skus = sorted(sales_df["sku"].unique().tolist()) if not sales_df.empty else []
        prod_rows: list[dict[str, Any]] = []
        for sku in tupperware_skus:
            costs = prod_cost_obs.get(sku, [])
            prices = prod_price_obs.get(sku, [])
            prod_rows.append(
                {
                    "sku": sku,
                    "name": sku,
                    "category": "Uncategorized",
                    "cost": round(float(pd.Series(costs).median()), 2) if costs else None,
                    "price": round(float(pd.Series(prices).median()), 2) if prices else 0.0,
                    "lead_time_days": None,
                    "pack_size": 1,
                    "moq": 1,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": True,
                    "is_sellable": True,
                    "bundle_type": BundleType.NONE.value,
                    "is_synthetic": False,
                }
            )
        products_df = (
            PRODUCTS_SCHEMA.validate(pd.DataFrame(prod_rows))
            if prod_rows
            else empty_table("products")
        )

        all_dates: list[pd.Timestamp] = []
        if not sales_df.empty:
            all_dates.extend([sales_df["date"].min(), sales_df["date"].max()])
        if not food_df.empty:
            all_dates.extend([food_df["date"].min(), food_df["date"].max()])

        if self.auto_build_chinese_calendar and all_dates:
            calendar_df = build_chinese_calendar(min(all_dates), max(all_dates))
        else:
            calendar_df = empty_table("calendar")

        extra_features: dict[str, pd.DataFrame] = {}
        if blank_received_records:
            br_df = pd.DataFrame(blank_received_records)
            br_summary = (
                br_df.groupby("payment_type", as_index=False)
                .agg(
                    total_lines=("quantity", "count"),
                    unpriced_lines=("is_unpriced", "sum"),
                    explicit_gift_lines=("is_explicit_gift", "sum"),
                    sales_lines=("is_food", lambda s: int((~s).sum())),
                    food_lines=("is_food", "sum"),
                    total_qty=("quantity", "sum"),
                )
                .sort_values("total_lines", ascending=False)
                .reset_index(drop=True)
            )
            br_summary["unpriced_lines"] = br_summary["unpriced_lines"].astype("int64")
            br_summary["explicit_gift_lines"] = br_summary["explicit_gift_lines"].astype("int64")
            br_summary["food_lines"] = br_summary["food_lines"].astype("int64")
            extra_features["pos_blank_received_by_payment"] = br_summary
        if scoped_shortage_records:
            extra_features["pos_scoped_shortage_notes"] = pd.DataFrame(scoped_shortage_records)

        dataset = UnifiedDataset(
            products=products_df,
            product_barcodes=empty_table("product_barcodes"),
            sku_mapping=empty_table("sku_mapping"),
            bundle_components=empty_table("bundle_components"),
            sales=sales_df,
            inventory_ledger=empty_table("inventory_ledger"),
            purchase_orders=empty_table("purchase_orders"),
            calendar=calendar_df,
            promotions=empty_table("promotions"),
            promotion_scopes=empty_table("promotion_scopes"),
            source_name=self.source_name,
            is_synthetic=False,
            food=food_df,
            extra_features=extra_features,
        )
        dataset = validate_unified_dataset(dataset)
        assert_no_synthetic_data(dataset)
        return dataset
