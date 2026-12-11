"""Store-owner Excel import template generator and built-in M5 sample fixture builder."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
import pandas as pd
from openpyxl.styles import Font, PatternFill

from replenish.domain.enums import (
    AliasUnit,
    BundleType,
    MappingStatus,
    MovementReason,
    POStatus,
    ProductStatus,
    PromoScopeType,
    PromoSource,
    PromoType,
)
from replenish.domain.transformations import build_chinese_calendar

# (column_name, required, type_hint, description_en_zh, example_value)
TEMPLATE_FIELD_DOCS: dict[str, list[tuple[str, str, str, str, str]]] = {
    "products": [
        ("sku", "Optional (auto-generated if blank)", "string (unique)", "Stable SKU code with brand prefix (TW-0001, ZBF-0001, WP-0001, HM-0001, SV-0001) / 标准货号", "TW-0001"),
        ("name", "Required", "string", "Product display name / 商品名称", "茶乐随心杯"),
        ("brand", "Optional", "string", "Brand code (Tupperware | 佐不凡 | 蜗品 | Homemade | Service) / 品牌", "Tupperware"),
        ("category", "Required", "string", "Product category code / 品类", "bottles"),
        ("spec", "Optional", "string", "Capacity, size, or packaging spec (never UoM) / 规格", "500ml"),
        ("unit_of_measure", "Optional", "string", "Base unit (个/瓶/盒/套/管/条/斤/kg/ml) / 计量单位", "个"),
        ("pieces_per_set", "Optional", "integer >= 1", "Number of sellable pieces in 1 set/box (e.g. 4 for 小鲜侣) / 每套件数", "1"),
        ("pieces_per_set_confirmed", "Optional", "boolean", "Must be true before first stock movement / 每套件数已确认", "true"),
        ("status", "Optional", "enum", "active | inactive | discontinued (authoritative) / 商品状态", "active"),
        ("is_inventory_tracked", "Optional", "boolean", "true for products & homemade foods; false for services / 是否管理库存", "true"),
        ("cost", "Optional", "number >= 0", "Unit purchase cost / 进货价", "28.0"),
        ("price", "Required", "number >= 0", "Standard retail price (per set/box for set SKUs) / 标准零售价", "59.0"),
        ("default_piece_price", "Optional", "number >= 0", "Default single-piece price when pieces_per_set > 1 / 单件默认价", ""),
        ("lead_time_days", "Optional", "integer >= 1", "Supplier lead time in days / 采购交期天数 (defaults to 7)", "7"),
        ("pack_size", "Optional", "integer >= 1", "Units per master carton / 箱规 (default 1)", "12"),
        ("moq", "Optional", "integer >= 1", "Minimum order quantity / 起订量 (default 1)", "12"),
        ("successor_of", "Optional", "string", "Replaced old SKU for cold-start borrowing / 替代旧货号", ""),
        ("is_active", "Optional", "boolean", "Derived from status == active / 是否在售", "true"),
        ("is_purchasable", "Optional", "boolean", "Can be ordered from supplier / 是否可向供应商采购", "true"),
        ("is_sellable", "Optional", "boolean", "Can be sold directly to customers / 是否可单独销售", "true"),
        ("bundle_type", "Optional", "enum", "none | factory_set | virtual_bundle / 套装类型", "none"),
    ],
    "product_barcodes": [
        ("barcode", "Required", "string (unique)", "Scannable barcode (1-to-many per SKU) / 商品条码", "6901234567891"),
        ("sku", "Required", "string", "Target unified SKU / 对应标准货号", "TW-0001"),
        ("is_primary", "Optional", "boolean", "Primary barcode flag / 是否主条码", "true"),
    ],
    "sku_mapping": [
        ("raw_code", "Required", "string", "Historical or external raw SKU code / POS item name / 原始旧编码或POS品名", "小鲜侣单瓶"),
        ("sku", "Required", "string", "Unified canonical SKU / 标准货号", "ZBF-0001"),
        ("source_system", "Optional", "string", "Origin POS/ERP system name / 来源系统", "pos"),
        ("alias_unit", "Optional", "enum", "set | piece | base (default base) / 别名对应单位", "piece"),
        ("status", "Optional", "enum", "pending | confirmed | rejected (default pending; never auto-merged) / 审核状态", "confirmed"),
    ],
    "bundle_components": [
        ("bundle_sku", "Required", "string", "Parent factory_set or virtual_bundle SKU / 套装货号", "TW-SET-MM3"),
        ("component_sku", "Required", "string", "Child component SKU / 单品货号", "TW-MM-500"),
        ("quantity", "Required", "integer > 0", "Units of component per 1 bundle / 每套含单品数量", "2"),
        ("is_primary_source", "Optional", "boolean", "Exactly one true per multi-set non-purchasable component / 主拆套来源", "true"),
    ],
    "sales": [
        ("date", "Required", "YYYY-MM-DD", "Sale date / 销售日期", "2025-01-15"),
        ("sku", "Required", "string", "Actually scanned SKU / 实际扫码销售货号", "TW-ECO-500"),
        ("store_id", "Required", "string", "Store or channel identifier / 门店或渠道编码", "SH_01"),
        ("quantity", "Required", "number >= 0", "Units sold or returned (non-negative) / 数量", "3"),
        ("price", "Required", "number >= 0", "Actual unit selling price / 实际成交单价", "59.0"),
        ("discount_rate", "Optional", "0..1", "Recorded discount rate (e.g. 5.8折 -> 0.42) / 折扣率", ""),
        ("is_return", "Optional", "boolean", "True for customer returns (do NOT net against sales) / 是否退货", "false"),
        ("is_resalable", "Optional", "boolean", "True if returned item goes back to sellable stock / 退货可二次销售", "false"),
        ("is_gift", "Optional", "boolean", "True for free gifts (still decrements stock) / 是否赠品", "false"),
        ("is_unpriced", "Optional", "boolean", "True for blank-received lines without explicit gift marker / 是否未标价", "false"),
        ("is_bulk_order", "Optional", "boolean", "True for confirmed one-off group/bulk orders / 是否确认团购大单", "false"),
        ("promo_id", "Optional", "string", "Linked promotion ID if known / 关联促销编号", ""),
    ],
    "inventory_ledger": [
        ("event_id", "Required", "string (unique)", "Unique movement ID / 库存流水号", "EV-20250101-001"),
        ("timestamp", "Required", "YYYY-MM-DD HH:MM:SS", "Movement timestamp / 变动时间", "2025-01-01 09:00:00"),
        ("sku", "Required", "string", "SKU affected / 货号", "TW-ECO-500"),
        ("store_id", "Required", "string", "Store identifier / 门店编码", "SH_01"),
        ("quantity_change", "Required", "number", "Signed quantity delta (+in / -out) / 变动数量", "40"),
        ("reason", "Required", "enum", "opening_balance | receipt | sale | return | stocktake_adjustment | disassembly | assembly", "opening_balance"),
        ("operator", "Optional", "string", "Staff or system operator / 操作人", "store_manager"),
        ("ref_id", "Optional", "string", "PO, sale, or disassembly pair reference ID / 关联单号", "OPEN-2025"),
    ],
    "purchase_orders": [
        ("po_id", "Required", "string", "Purchase order ID / 采购单号", "PO-2025-001"),
        ("sku", "Required", "string", "Ordered purchasable SKU / 采购货号", "TW-ECO-500"),
        ("store_id", "Required", "string", "Destination store / 收货门店", "SH_01"),
        ("quantity", "Required", "number > 0", "Ordered quantity / 采购数量", "24"),
        ("order_date", "Required", "YYYY-MM-DD", "Order placement date / 下单日期", "2025-01-05"),
        ("expected_arrival_date", "Required", "YYYY-MM-DD", "Expected delivery date / 预计到货日期", "2025-01-12"),
        ("actual_arrival_date", "Optional", "YYYY-MM-DD", "Actual delivery date (used to derive lead time) / 实际到货日期", "2025-01-13"),
        ("status", "Required", "enum", "open | in_transit | received | cancelled / 状态", "received"),
    ],
    "calendar": [
        ("date", "Required", "YYYY-MM-DD", "Calendar date / 日期 (auto-generated via chinesecalendar if omitted)", "2025-01-29"),
        ("holiday_name", "Optional", "string", "Statutory holiday name / 节假日名称", "Spring Festival"),
        ("is_holiday", "Optional", "boolean", "True on statutory holidays / 是否法定节假日", "true"),
        ("is_makeup_workday", "Optional", "boolean", "True on weekend make-up workdays / 是否调休工作日", "false"),
        ("event_name", "Optional", "string", "Retail/e-commerce event (e.g. 618, Double 11) / 零售活动名称", ""),
    ],
    "promotions": [
        ("promo_id", "Required", "string (unique)", "Promotion identifier / 促销编号", "PROMO-CNY-2025"),
        ("name", "Required", "string", "Promotion display name / 促销名称", "Spring Festival Bottle Promo"),
        ("start_date", "Required", "YYYY-MM-DD", "Promotion start date / 开始日期", "2025-01-20"),
        ("end_date", "Required", "YYYY-MM-DD", "Promotion end date / 结束日期", "2025-01-31"),
        ("promo_type", "Required", "enum", "percentage_discount | fixed_price | spend_x_save_y | buy_with_gift", "percentage_discount"),
        ("discount_rate", "Optional", "0..1", "Discount fraction for percentage_discount (e.g. 0.2 = 20% off) / 折扣率", "0.20"),
        ("special_price", "Optional", "number >= 0", "Promo price for fixed_price / 特价", ""),
        ("threshold_amount", "Optional", "number > 0", "Spend threshold for spend_x_save_y (reference only on buy_with_gift) / 满额门槛", ""),
        ("save_amount", "Optional", "number >= 0", "Savings amount for spend_x_save_y / 满减金额", ""),
        ("gift_sku", "Optional", "string", "Free gift SKU for buy_with_gift / 赠品货号", ""),
        ("gift_qty", "Optional", "number > 0", "Gift units given per 1 promoted SKU sold / 赠品数量", ""),
        ("source", "Optional", "enum", "merchant | inferred (never synthetic in real data) / 来源", "merchant"),
        ("is_confirmed", "Optional", "boolean", "True if confirmed by merchant / 是否已确认", "true"),
    ],
    "promotion_scopes": [
        ("promo_id", "Required", "string", "Foreign key to promotions.promo_id / 促销编号", "PROMO-CNY-2025"),
        ("scope_type", "Required", "enum", "store | category | sku / 适用范围类型", "category"),
        ("scope_value", "Required", "string", "Store ID (or ALL), category name, or SKU / 适用范围值", "Bottles"),
    ],
}


def _example_rows_by_table() -> dict[str, pd.DataFrame]:
    """Consistent, schema-valid example Tupperware rows across all 10 tables."""
    cal_example = build_chinese_calendar(dt.date(2025, 1, 25), dt.date(2025, 2, 2))
    return {
        "products": pd.DataFrame(
            [
                {
                    "sku": "TW-ECO-500",
                    "name": "Eco Bottle 500ml",
                    "brand": "Tupperware",
                    "category": "Bottles",
                    "spec": "500ml",
                    "unit_of_measure": "个",
                    "pieces_per_set": 1,
                    "pieces_per_set_confirmed": True,
                    "status": ProductStatus.ACTIVE.value,
                    "is_inventory_tracked": True,
                    "cost": 28.0,
                    "price": 59.0,
                    "default_piece_price": None,
                    "lead_time_days": 7,
                    "pack_size": 12,
                    "moq": 12,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": True,
                    "is_sellable": True,
                    "bundle_type": BundleType.NONE.value,
                },
                {
                    "sku": "TW-SET-MM3",
                    "name": "Modular Mates 3-Piece Factory Set",
                    "brand": "Tupperware",
                    "category": "Containers",
                    "spec": "3件套",
                    "unit_of_measure": "套",
                    "pieces_per_set": 3,
                    "pieces_per_set_confirmed": True,
                    "status": ProductStatus.ACTIVE.value,
                    "is_inventory_tracked": True,
                    "cost": 95.0,
                    "price": 199.0,
                    "default_piece_price": 68.0,
                    "lead_time_days": 10,
                    "pack_size": 4,
                    "moq": 4,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": True,
                    "is_sellable": True,
                    "bundle_type": BundleType.FACTORY_SET.value,
                },
                {
                    "sku": "TW-MM-500",
                    "name": "Modular Mate 500ml (Component)",
                    "brand": "Tupperware",
                    "category": "Containers",
                    "spec": "500ml",
                    "unit_of_measure": "个",
                    "pieces_per_set": 1,
                    "pieces_per_set_confirmed": True,
                    "status": ProductStatus.ACTIVE.value,
                    "is_inventory_tracked": True,
                    "cost": 30.0,
                    "price": 68.0,
                    "default_piece_price": None,
                    "lead_time_days": 10,
                    "pack_size": 6,
                    "moq": 6,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": False,
                    "is_sellable": True,
                    "bundle_type": BundleType.NONE.value,
                },
                {
                    "sku": "TW-GIFT-BRUSH",
                    "name": "Bottle Cleaning Brush (Gift)",
                    "brand": "Tupperware",
                    "category": "Accessories",
                    "spec": None,
                    "unit_of_measure": "个",
                    "pieces_per_set": 1,
                    "pieces_per_set_confirmed": True,
                    "status": ProductStatus.ACTIVE.value,
                    "is_inventory_tracked": True,
                    "cost": 6.0,
                    "price": 19.0,
                    "default_piece_price": None,
                    "lead_time_days": 7,
                    "pack_size": 20,
                    "moq": 20,
                    "successor_of": None,
                    "is_active": True,
                    "is_purchasable": True,
                    "is_sellable": True,
                    "bundle_type": BundleType.NONE.value,
                },
            ]
        ),
        "product_barcodes": pd.DataFrame(
            [
                {"barcode": "6901234567891", "sku": "TW-ECO-500", "is_primary": True},
                {"barcode": "6901234567892", "sku": "TW-ECO-500", "is_primary": False},
                {"barcode": "6901234567893", "sku": "TW-SET-MM3", "is_primary": True},
            ]
        ),
        "sku_mapping": pd.DataFrame(
            [
                {
                    "raw_code": "OLD-BOTTLE-500",
                    "sku": "TW-ECO-500",
                    "source_system": "legacy_pos",
                    "alias_unit": AliasUnit.BASE.value,
                    "status": MappingStatus.CONFIRMED.value,
                },
            ]
        ),
        "bundle_components": pd.DataFrame(
            [
                {
                    "bundle_sku": "TW-SET-MM3",
                    "component_sku": "TW-MM-500",
                    "quantity": 3,
                    "is_primary_source": True,
                }
            ]
        ),
        "sales": pd.DataFrame(
            [
                {
                    "date": "2025-01-25",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity": 4,
                    "price": 59.0,
                    "discount_rate": None,
                    "is_return": False,
                    "is_resalable": False,
                    "is_gift": False,
                    "is_unpriced": False,
                    "is_bulk_order": False,
                    "promo_id": None,
                },
                {
                    "date": "2025-01-26",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity": 6,
                    "price": 47.2,
                    "discount_rate": 0.20,
                    "is_return": False,
                    "is_resalable": False,
                    "is_gift": False,
                    "is_unpriced": False,
                    "is_bulk_order": False,
                    "promo_id": "PROMO-CNY-2025",
                },
                {
                    "date": "2025-01-27",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity": 1,
                    "price": 47.2,
                    "discount_rate": None,
                    "is_return": True,
                    "is_resalable": True,
                    "is_gift": False,
                    "is_unpriced": False,
                    "is_bulk_order": False,
                    "promo_id": None,
                },
            ]
        ),
        "inventory_ledger": pd.DataFrame(
            [
                {
                    "event_id": "EV-20250125-001",
                    "timestamp": "2025-01-25 08:00:00",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity_change": 48,
                    "reason": MovementReason.OPENING_BALANCE.value,
                    "operator": "store_manager",
                    "ref_id": "STOCKTAKE-202501",
                },
                {
                    "event_id": "EV-20250125-002",
                    "timestamp": "2025-01-25 18:00:00",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity_change": -4,
                    "reason": MovementReason.SALE.value,
                    "operator": "pos_sync",
                    "ref_id": "SALE-001",
                },
            ]
        ),
        "purchase_orders": pd.DataFrame(
            [
                {
                    "po_id": "PO-2025-001",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity": 24,
                    "order_date": "2025-01-10",
                    "expected_arrival_date": "2025-01-17",
                    "actual_arrival_date": "2025-01-18",
                    "status": POStatus.RECEIVED.value,
                },
                {
                    "po_id": "PO-2025-002",
                    "sku": "TW-ECO-500",
                    "store_id": "SH_01",
                    "quantity": 24,
                    "order_date": "2025-01-26",
                    "expected_arrival_date": "2025-02-02",
                    "actual_arrival_date": None,
                    "status": POStatus.IN_TRANSIT.value,
                },
            ]
        ),
        "calendar": cal_example.assign(date=cal_example["date"].dt.strftime("%Y-%m-%d")),
        "promotions": pd.DataFrame(
            [
                {
                    "promo_id": "PROMO-CNY-2025",
                    "name": "Spring Festival 20% Off Bottles",
                    "start_date": "2025-01-26",
                    "end_date": "2025-02-02",
                    "promo_type": PromoType.PERCENTAGE_DISCOUNT.value,
                    "discount_rate": 0.20,
                    "special_price": None,
                    "threshold_amount": None,
                    "save_amount": None,
                    "gift_sku": None,
                    "gift_qty": None,
                    "source": PromoSource.MERCHANT.value,
                    "is_confirmed": True,
                },
                {
                    "promo_id": "PROMO-GIFT-2025",
                    "name": "Buy Eco Bottle Get Brush",
                    "start_date": "2025-02-03",
                    "end_date": "2025-02-10",
                    "promo_type": PromoType.BUY_WITH_GIFT.value,
                    "discount_rate": None,
                    "special_price": None,
                    "threshold_amount": None,
                    "save_amount": None,
                    "gift_sku": "TW-GIFT-BRUSH",
                    "gift_qty": 1,
                    "source": PromoSource.MERCHANT.value,
                    "is_confirmed": True,
                },
            ]
        ),
        "promotion_scopes": pd.DataFrame(
            [
                {
                    "promo_id": "PROMO-CNY-2025",
                    "scope_type": PromoScopeType.STORE.value,
                    "scope_value": "ALL",
                },
                {
                    "promo_id": "PROMO-CNY-2025",
                    "scope_type": PromoScopeType.CATEGORY.value,
                    "scope_value": "Bottles",
                },
                {
                    "promo_id": "PROMO-GIFT-2025",
                    "scope_type": PromoScopeType.STORE.value,
                    "scope_value": "SH_01",
                },
                {
                    "promo_id": "PROMO-GIFT-2025",
                    "scope_type": PromoScopeType.SKU.value,
                    "scope_value": "TW-ECO-500",
                },
            ]
        ),
    }


def _style_sheet(ws: Any) -> None:
    """Apply lightweight header styling and column auto-widths for store-owner readability."""
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
    for col_cells in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col_cells), default=10)
        ws.column_dimensions[col_cells[0].column_letter].width = min(max(max_len + 3, 12), 45)


def generate_store_owner_templates(output_dir: Path | str) -> list[Path]:
    """Generate one formatted ``.xlsx`` import template per unified table in ``output_dir``.

    Each workbook has two sheets:
    - ``data``: canonical column headers + schema-valid Tupperware example rows.
    - ``field_descriptions``: required/optional flags, types, bilingual descriptions, examples.
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    examples = _example_rows_by_table()
    written: list[Path] = []

    for table_name, field_docs in TEMPLATE_FIELD_DOCS.items():
        wb = openpyxl.Workbook()
        # Sheet 1: data
        ws_data = wb.active
        ws_data.title = "data"
        example_df = examples[table_name]
        ws_data.append(list(example_df.columns))
        for row in example_df.itertuples(index=False):
            ws_data.append([None if pd.isna(v) else v for v in row])
        _style_sheet(ws_data)

        # Sheet 2: field_descriptions
        ws_docs = wb.create_sheet(title="field_descriptions")
        ws_docs.append(["column_name", "required", "type", "description", "example"])
        for doc_row in field_docs:
            ws_docs.append(list(doc_row))
        _style_sheet(ws_docs)

        file_path = out_path / f"{table_name}.xlsx"
        wb.save(file_path)
        written.append(file_path)

    return written


def generate_m5_sample_files(
    output_dir: Path | str,
    *,
    n_days: int = 180,
    random_seed: int = 42,
) -> list[Path]:
    """Generate a compact, realistic M5-format CSV sample under ``output_dir``.

    Includes 2 stores (``CA_1``, ``TX_1``) x 12 ``HOUSEHOLD`` items (24 series total)
    spanning smooth, erratic, intermittent, lumpy, and cold-start demand profiles,
    with M5-style calendar events, SNAP flags, and realistic >=10% weekly price drops.
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(random_seed)

    start_date = dt.date(2015, 1, 1)
    dates = [start_date + dt.timedelta(days=i) for i in range(n_days)]
    day_cols = [f"d_{i + 1}" for i in range(n_days)]

    # 1. calendar.csv (exact Kaggle M5 columns)
    event_lookup: dict[int, tuple[str, str]] = {
        0: ("NewYear", "National"),
        31: ("SuperBowl", "Sporting"),
        44: ("ValentinesDay", "Cultural"),
        94: ("Easter", "Cultural"),
        144: ("MemorialDay", "National"),
        168: ("FathersDay", "Cultural"),
    }
    cal_rows: list[dict[str, Any]] = []
    for i, d in enumerate(dates):
        wm_yr_wk = 11448 + (i // 7)
        ev_name, ev_type = event_lookup.get(i, (None, None))
        cal_rows.append(
            {
                "date": d.isoformat(),
                "wm_yr_wk": wm_yr_wk,
                "weekday": d.strftime("%A"),
                "wday": ((d.weekday() + 2) % 7) + 1,
                "month": d.month,
                "year": d.year,
                "d": f"d_{i + 1}",
                "event_name_1": ev_name,
                "event_type_1": ev_type,
                "event_name_2": None,
                "event_type_2": None,
                "snap_CA": int(d.day in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)),
                "snap_TX": int(d.day in (1, 3, 5, 7, 9, 11, 13, 15)),
                "snap_WI": int(d.day in (2, 5, 8, 11, 14)),
            }
        )
    cal_df = pd.DataFrame(cal_rows)
    cal_path = out_path / "calendar.csv"
    cal_df.to_csv(cal_path, index=False)

    # 2. Item definitions spanning all SBC demand classes across HOUSEHOLD_1 & HOUSEHOLD_2
    item_specs = [
        # (item_id, dept_id, base_price, profile)
        ("HOUSEHOLD_1_001", "HOUSEHOLD_1", 12.98, "smooth"),
        ("HOUSEHOLD_1_002", "HOUSEHOLD_1", 8.48, "smooth"),
        ("HOUSEHOLD_1_003", "HOUSEHOLD_1", 15.98, "smooth"),
        ("HOUSEHOLD_1_004", "HOUSEHOLD_1", 9.98, "erratic"),
        ("HOUSEHOLD_1_005", "HOUSEHOLD_1", 19.98, "erratic"),
        ("HOUSEHOLD_1_006", "HOUSEHOLD_1", 6.48, "intermittent"),
        ("HOUSEHOLD_2_001", "HOUSEHOLD_2", 24.98, "intermittent"),
        ("HOUSEHOLD_2_002", "HOUSEHOLD_2", 14.48, "intermittent"),
        ("HOUSEHOLD_2_003", "HOUSEHOLD_2", 29.98, "lumpy"),
        ("HOUSEHOLD_2_004", "HOUSEHOLD_2", 34.98, "lumpy"),
        ("HOUSEHOLD_2_005", "HOUSEHOLD_2", 11.98, "lumpy"),
        ("HOUSEHOLD_2_006", "HOUSEHOLD_2", 17.98, "cold_start"),
    ]
    stores = [("CA_1", "CA"), ("TX_1", "TX")]
    unique_weeks = sorted(cal_df["wm_yr_wk"].unique().tolist())

    sales_rows: list[dict[str, Any]] = []
    price_rows: list[dict[str, Any]] = []

    for store_id, state_id in stores:
        store_scale = 1.0 if store_id == "CA_1" else 0.85
        for item_idx, (item_id, dept_id, base_price, profile) in enumerate(item_specs):
            # Weekly prices with deterministic 2-week promo drops (>= 15% off) for half the items
            promo_weeks: set[int] = set()
            if item_idx % 2 == 0 and len(unique_weeks) >= 16:
                promo_weeks = {unique_weeks[9], unique_weeks[10], unique_weeks[18], unique_weeks[19]}

            launch_week_idx = len(unique_weeks) - 3 if profile == "cold_start" else 0
            week_price_map: dict[int, float] = {}
            for w_idx, wk in enumerate(unique_weeks):
                if w_idx < launch_week_idx:
                    continue
                p = round(base_price * (0.82 if wk in promo_weeks else 1.0), 2)
                week_price_map[wk] = p
                price_rows.append(
                    {
                        "store_id": store_id,
                        "item_id": item_id,
                        "wm_yr_wk": wk,
                        "sell_price": p,
                    }
                )

            # Daily sales generation by demand profile
            daily_vals = np.zeros(n_days, dtype=int)
            for i, d in enumerate(dates):
                wk = int(cal_df.loc[i, "wm_yr_wk"])
                if wk not in week_price_map:
                    continue
                wknd_boost = 1.25 if d.weekday() >= 5 else 1.0
                promo_boost = 1.45 if wk in promo_weeks else 1.0
                mult = store_scale * wknd_boost * promo_boost

                if profile == "smooth":
                    daily_vals[i] = max(1, int(rng.poisson(5.0 * mult)))
                elif profile == "erratic":
                    # Frequent sales with high variance
                    if rng.random() < 0.85:
                        daily_vals[i] = max(1, int(rng.gamma(shape=0.7, scale=6.0 * mult)))
                elif profile == "intermittent":
                    # Many zeros, small consistent size when non-zero
                    if rng.random() < (0.28 * promo_boost):
                        daily_vals[i] = int(rng.choice([1, 2], p=[0.75, 0.25]))
                elif profile == "lumpy":
                    # Sparse zeros AND highly variable order sizes
                    if rng.random() < (0.18 * promo_boost):
                        daily_vals[i] = int(rng.choice([1, 2, 5, 10], p=[0.4, 0.25, 0.2, 0.15]))
                else:  # cold_start (only last ~3 weeks active, <= 4 nonzero days)
                    if rng.random() < 0.18:
                        daily_vals[i] = int(rng.choice([1, 2]))

            row_dict: dict[str, Any] = {
                "id": f"{item_id}_{store_id}_evaluation",
                "item_id": item_id,
                "dept_id": dept_id,
                "cat_id": "HOUSEHOLD",
                "store_id": store_id,
                "state_id": state_id,
            }
            for col_name, val in zip(day_cols, daily_vals.tolist(), strict=True):
                row_dict[col_name] = val
            sales_rows.append(row_dict)

    sales_df = pd.DataFrame(sales_rows)
    prices_df = pd.DataFrame(price_rows)

    sales_path = out_path / "sales_train_evaluation.csv"
    prices_path = out_path / "sell_prices.csv"
    sales_df.to_csv(sales_path, index=False)
    prices_df.to_csv(prices_path, index=False)
    return [sales_path, cal_path, prices_path]
