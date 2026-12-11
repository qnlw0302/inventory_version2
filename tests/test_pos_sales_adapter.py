"""Tests for PosSalesDataSource fixes 1–4: blank 实收, paid never-gift, 折扣 parsing, no free-text remarks."""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pandas as pd
import pandera.errors
import pytest

from replenish.config import AppConfig
from replenish.data.file_adapter import FileImportError
from replenish.data.pos_sales_adapter import PosSalesDataSource, parse_chinese_discount
from replenish.domain.dto import FoodRecord
from replenish.domain.schemas import FOOD_SCHEMA
from replenish.services.import_service import import_pos_sales, load_prepared_dataset


def _write_pos_workbook(path: Path, rows: list[list], *, include_banner: bool = True) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "导出数据"
    if include_banner:
        ws.append(["订单总数：4 个", "订单总金额：1000.00 元", "订单总商品数：10 个"])
    ws.append(
        [
            "销售时间",
            "订单编号",
            "订单类型",
            "订单状态",
            "商品名称",
            "规格",
            "数量",
            "进价",
            "单价",
            "实收",
            "折扣",
            "商品备注",
            "支付类型",
            "会员名称",
            "会员电话",
        ]
    )
    for row in rows:
        ws.append(row)
    wb.save(path)


def test_food_schema_rejects_sku_and_remark_columns() -> None:
    """Dedicated `food` object must reject both `sku` and free-text `remark` columns."""
    base = {
        "date": pd.Timestamp("2025-01-26"),
        "order_id": "1001",
        "store_id": "MAIN_STORE",
        "item_name": "红枣核桃糕",
        "spec": None,
        "item_category": "food",
        "quantity": 1.0,
        "unit_price": 80.0,
        "received_amount": 80.0,
        "is_return": False,
        "is_gift": False,
        "is_unpriced": False,
        "gift_annotation": None,
    }
    with pytest.raises((pandera.errors.SchemaError, pandera.errors.SchemaErrors)):
        FOOD_SCHEMA.validate(pd.DataFrame([{**base, "sku": "NO_SKU"}]))

    with pytest.raises((pandera.errors.SchemaError, pandera.errors.SchemaErrors)):
        FOOD_SCHEMA.validate(pd.DataFrame([{**base, "remark": "free text not allowed"}]))


def test_parse_chinese_discount_values_and_errors() -> None:
    """Chinese 折扣 strings convert accurately to discount_rate in [0, 1]."""
    assert parse_chinese_discount("-") is None
    assert parse_chinese_discount("") is None
    assert parse_chinese_discount(None) is None
    assert parse_chinese_discount("5.8折") == pytest.approx(0.42)
    assert parse_chinese_discount("7折") == pytest.approx(0.30)
    assert parse_chinese_discount("10折") == pytest.approx(0.0)
    assert parse_chinese_discount("0折") == pytest.approx(1.0)
    assert parse_chinese_discount("0.8折") == pytest.approx(0.92)

    with pytest.raises(FileImportError):
        parse_chinese_discount("12折")
    with pytest.raises(FileImportError):
        parse_chinese_discount("bad")


def test_fix1_blank_received_policy_unpriced_vs_gift_and_payment_report(
    tmp_path: Path, app_config: AppConfig
) -> None:
    """Fix 1: blank 实收 is is_gift ONLY if explicitly marked; unmarked -> is_unpriced (in training) or gift per policy."""
    rows = [
        # Blank 实收 WITHOUT gift marker, paid via 储值 -> is_unpriced=True under default policy
        [
            "2025-01-26 10:00:00",
            "2001",
            "门店订单",
            "-",
            "珍宝多用保鲜盒2升",
            "-",
            3.0,
            "12.00",
            22.0,
            "-",
            "-",
            "-",
            "储值",
            "测试甲",
            "13800001111",
        ],
        # Blank 实收 WITH explicit gift name marker -> is_gift=True, is_unpriced=False
        [
            "2025-01-26 10:05:00",
            "2002",
            "门店订单",
            "-",
            "多功能清洁剂（送0）",
            "-",
            2.0,
            "0.00",
            "-",
            "-",
            "-",
            "-",
            "个人微信",
            "测试乙",
            "13800002222",
        ],
        # Zero 实收 WITH gift remark marker -> is_gift=True, is_unpriced=False
        [
            "2025-01-26 10:10:00",
            "2003",
            "门店订单",
            "-",
            "红枣核桃糕",
            "-",
            1.0,
            "0.00",
            80.0,
            0.0,
            "-",
            "张三13899998888活动赠",
            "个人微信",
            "测试丙",
            "13800003333",
        ],
    ]
    xlsx_path = tmp_path / "销售订单列表_2025.xlsx"
    _write_pos_workbook(xlsx_path, rows)

    # 1. Confirmed default policy: "gift" (blank / "-" in 实收 = free gift)
    res_gift = import_pos_sales(data_dir=tmp_path, config=app_config)
    box_g = res_gift.dataset.sales.loc[res_gift.dataset.sales["sku"] == "珍宝多用保鲜盒2升"].iloc[0]
    assert bool(box_g["is_gift"]) is True
    assert bool(box_g["is_unpriced"]) is False
    assert "珍宝多用保鲜盒2升" not in set(res_gift.demand_panel["sku"])

    # Explicit gift line is also excluded from training
    gift_cleaner = res_gift.dataset.sales.loc[
        res_gift.dataset.sales["sku"] == "多功能清洁剂（送0）"
    ].iloc[0]
    assert bool(gift_cleaner["is_gift"]) is True
    assert bool(gift_cleaner["is_unpriced"]) is False
    assert "多功能清洁剂（送0）" not in set(res_gift.demand_panel["sku"])

    # 2. Configurable alternate policy: "unpriced" (sensitivity analysis)
    res_unpriced = import_pos_sales(
        data_dir=tmp_path, config=app_config, blank_received_policy="unpriced"
    )
    s = res_unpriced.dataset.sales
    box = s.loc[s["sku"] == "珍宝多用保鲜盒2升"].iloc[0]
    assert bool(box["is_unpriced"]) is True
    assert bool(box["is_gift"]) is False
    # Kept in training demand_panel under "unpriced"!
    panel_box = res_unpriced.demand_panel.loc[res_unpriced.demand_panel["sku"] == "珍宝多用保鲜盒2升"]
    assert panel_box["quantity"].sum() == pytest.approx(3.0)

    # Quality report contains flag-only payment-type breakdown of blank/zero-received lines
    qr = res_unpriced.quality_report
    assert len(qr.blank_received_by_payment) == 2
    by_pay = {r["payment_type"]: r for r in qr.blank_received_by_payment}
    assert by_pay["储值"]["unpriced_lines"] == 1
    assert by_pay["个人微信"]["explicit_gift_lines"] == 2
    assert len(qr.issues_by_code("blank_received_by_payment_type")) == 1


def test_fix2_paid_line_is_never_a_gift(tmp_path: Path, app_config: AppConfig) -> None:
    """Fix 2: 实收 > 0 is NEVER a gift, even if name has 赠/送0 or remark mentions 买三送一."""
    rows = [
        # Tupperware paid line with gift remark ("八周年庆活动买三送一")
        [
            "2025-01-26 11:00:00",
            "3001",
            "门店订单",
            "-",
            "滤芯大礼包",
            "-",
            3.0,
            "1288.00",
            1880.0,
            5640.0,
            "-",
            "八周年庆活动买三送一",
            "个人微信",
            "甲",
            "13800001111",
        ],
        # Paid food item whose name contains （赠） ("菌菇调味汁（赠）", 实收=25)
        [
            "2025-01-26 11:05:00",
            "3002",
            "门店订单",
            "-",
            "菌菇调味汁（赠）",
            "-",
            1.0,
            "0.00",
            25.0,
            25.0,
            "-",
            "活动赠",
            "个人支付宝",
            "乙",
            "13800002222",
        ],
    ]
    _write_pos_workbook(tmp_path / "销售订单列表_2025.xlsx", rows)

    res = import_pos_sales(data_dir=tmp_path, config=app_config)
    s_row = res.dataset.sales.iloc[0]
    assert bool(s_row["is_gift"]) is False
    assert bool(s_row["is_unpriced"]) is False
    assert s_row["price"] == pytest.approx(1880.0)

    assert res.dataset.food is not None
    f_row = res.dataset.food.iloc[0]
    assert bool(f_row["is_gift"]) is False
    assert bool(f_row["is_unpriced"]) is False
    assert pd.isna(f_row["gift_annotation"])


def test_fix3_recorded_discount_parsed_and_excluded_from_price_drop_inference(
    tmp_path: Path, app_config: AppConfig
) -> None:
    """Fix 3: 折扣 stored as sales.discount_rate; not turned into promos; price-drop inference skips recorded-discount days."""
    rows = [
        # Days 1..3: full price 100.0 (no recorded discount) -> sets trailing max baseline = 100.0
        ["2025-01-01 10:00:00", "4001", "门店订单", "-", "珍宝多用保鲜盒2升", "-", 1.0, "50.0", 100.0, 100.0, "-", "-", "个人微信", "-", "-"],
        ["2025-01-02 10:00:00", "4002", "门店订单", "-", "珍宝多用保鲜盒2升", "-", 1.0, "50.0", 100.0, 100.0, "-", "-", "个人微信", "-", "-"],
        ["2025-01-03 10:00:00", "4003", "门店订单", "-", "珍宝多用保鲜盒2升", "-", 1.0, "50.0", 100.0, 100.0, "-", "-", "个人微信", "-", "-"],
        # Day 4: explicit 5.8折 (实收=58.0 -> discount_rate=0.42) -> must NOT trigger inferred price-drop promo!
        ["2025-01-04 10:00:00", "4004", "门店订单", "-", "珍宝多用保鲜盒2升", "-", 1.0, "50.0", 100.0, 58.0, "5.8折", "-", "个人微信", "-", "-"],
        # Day 10: unrecorded price drop to 80.0 (折扣='-') -> MUST still be flagged as suspected promo!
        ["2025-01-10 10:00:00", "4005", "门店订单", "-", "珍宝多用保鲜盒2升", "-", 1.0, "50.0", 100.0, 80.0, "-", "-", "个人微信", "-", "-"],
    ]
    _write_pos_workbook(tmp_path / "销售订单列表_2025.xlsx", rows)

    res = import_pos_sales(data_dir=tmp_path, config=app_config)
    s = res.dataset.sales.set_index("date")
    assert pd.isna(s.loc[pd.Timestamp("2025-01-01"), "discount_rate"])
    assert s.loc[pd.Timestamp("2025-01-04"), "discount_rate"] == pytest.approx(0.42)
    assert pd.isna(s.loc[pd.Timestamp("2025-01-10"), "discount_rate"])

    # Do NOT classify recorded discounts as promotions yet
    assert res.dataset.promotions.empty

    # Price-drop inference skips 2025-01-04 (recorded discount), flags ONLY 2025-01-10
    susp = res.quality_report.suspected_promotions
    assert len(susp) == 1
    assert susp[0]["start_date"] == "2025-01-10"
    assert susp[0]["end_date"] == "2025-01-10"
    assert len(res.quality_report.issues_by_code("recorded_discounts_present")) == 1


def test_fix4_free_text_remark_never_persisted_and_round_trip(
    tmp_path: Path, app_config: AppConfig
) -> None:
    """Fix 4: raw 商品备注 text (and PII) is never persisted; only matched gift marker is stored."""
    secret_remark = "客户李四13912345678特别活动赠"
    rows = [
        [
            "2025-01-26 10:00:00",
            "5001",
            "门店订单",
            "-",
            "红枣核桃糕",
            "-",
            1.0,
            "0.00",
            80.0,
            "-",
            "-",
            secret_remark,
            "个人微信",
            "王五",
            "13811112222",
        ],
        [
            "2025-01-29 11:00:00",
            "5002",
            "门店订单",
            "退货",
            "茶韵随心杯-奶茶棕",
            "-",
            -1.0,
            "70.00",
            141.0,
            -141.0,
            "-",
            secret_remark,
            "个人微信",
            "王五",
            "13811112222",
        ],
    ]
    _write_pos_workbook(tmp_path / "销售订单列表_2025.xlsx", rows)

    out_dir = tmp_path / "prepared"
    res = import_pos_sales(data_dir=tmp_path, config=app_config, save_dir=out_dir)
    ds = res.dataset
    assert ds.food is not None
    assert "remark" not in ds.food.columns
    assert "sku" not in ds.food.columns

    # Only matched marker tag stored in gift_annotation — NEVER the raw remark text
    gift_food = ds.food.iloc[0]
    assert bool(gift_food["is_gift"]) is True
    assert gift_food["gift_annotation"] == "gift_remark_marker:赠"
    assert "李四" not in str(gift_food["gift_annotation"])
    assert "13912345678" not in str(gift_food["gift_annotation"])

    # FoodRecord DTO aligns cleanly with no remark field
    dto = FoodRecord(
        date=gift_food["date"].date(),
        order_id=str(gift_food["order_id"]),
        store_id=str(gift_food["store_id"]),
        item_name=str(gift_food["item_name"]),
        spec=None if pd.isna(gift_food["spec"]) else str(gift_food["spec"]),
        item_category=str(gift_food["item_category"]),
        quantity=float(gift_food["quantity"]),
        unit_price=float(gift_food["unit_price"]),
        received_amount=None
        if pd.isna(gift_food["received_amount"])
        else float(gift_food["received_amount"]),
        is_return=bool(gift_food["is_return"]),
        is_gift=bool(gift_food["is_gift"]),
        is_unpriced=bool(gift_food["is_unpriced"]),
        gift_annotation=str(gift_food["gift_annotation"]),
    )
    assert dto.gift_annotation == "gift_remark_marker:赠"

    # Verify secret remark & PII never leaked into saved JSON or Parquet
    qr_text = (out_dir / "quality_report.json").read_text(encoding="utf-8")
    for forbidden in ("李四", "13912345678", "王五", "13811112222", secret_remark):
        assert forbidden not in qr_text

    loaded_ds, loaded_panel, loaded_qr = load_prepared_dataset(out_dir)
    assert loaded_ds.food is not None
    assert len(loaded_ds.food) == 1
    assert len(loaded_panel) == len(res.demand_panel)
    assert loaded_qr.source_name == res.quality_report.source_name


def test_pos_sales_adapter_malformed_file_raises_clear_error(tmp_path: Path) -> None:
    """Missing required POS columns raises FileImportError."""
    bad_path = tmp_path / "bad_pos.xlsx"
    pd.DataFrame([{"foo": 1, "bar": 2}]).to_excel(bad_path, index=False)
    with pytest.raises(FileImportError, match="missing required column"):
        PosSalesDataSource(file_paths=[bad_path]).load()


def test_scoped_minus_one_rule_and_prepaid_service_song_rule(
    tmp_path: Path, app_config: AppConfig
) -> None:
    """Scoped -1 rule zeros ONLY 数量==-1 & 订单状态!='退货'; real returns stay returns; 预存...送 stays service."""
    rows = [
        # Scoped -1 shortage (like order 1007137): 数量=-1, 订单状态='-' -> zeroed with note
        [
            "2025-01-20 10:00:00",
            "1007137",
            "门店订单",
            "-",
            "晶彩MAX水杯",
            "-",
            -1.0,
            "60.00",
            129.0,
            -129.0,
            "-",
            "-",
            "个人微信",
            "-",
            "-",
        ],
        # Real return with 数量=-1 AND 订单状态='退货' -> stays real return
        [
            "2025-01-21 10:00:00",
            "1007138",
            "门店订单",
            "退货",
            "茶乐随心杯",
            "-",
            -1.0,
            "30.00",
            69.0,
            -69.0,
            "-",
            "-",
            "个人微信",
            "-",
            "-",
        ],
        # Other negative quantity (-2) without '退货' is NOT globally zeroed
        [
            "2025-01-22 10:00:00",
            "1007139",
            "门店订单",
            "-",
            "洗洁精",
            "-",
            -2.0,
            "30.00",
            60.0,
            -120.0,
            "-",
            "-",
            "个人微信",
            "-",
            "-",
        ],
        # Prepaid service with "送" in name -> stays non-tracked service, NOT a gift
        [
            "2025-01-23 10:00:00",
            "1007140",
            "门店订单",
            "-",
            "预存99送迷你密封圆罐",
            "-",
            1.0,
            "0.00",
            99.0,
            99.0,
            "-",
            "-",
            "个人微信",
            "-",
            "-",
        ],
    ]
    _write_pos_workbook(tmp_path / "销售订单列表_2025.xlsx", rows)

    res = import_pos_sales(data_dir=tmp_path, config=app_config)
    sales = res.dataset.sales

    # Order 1007137 was zeroed (not emitted as return/sale) and logged traceably
    assert "晶彩MAX水杯" not in set(sales["sku"])
    assert "pos_scoped_shortage_notes" in res.dataset.extra_features
    notes = res.dataset.extra_features["pos_scoped_shortage_notes"]
    assert len(notes) == 1
    assert notes.iloc[0]["order_id"] == "1007137"
    assert float(notes.iloc[0]["raw_qty"]) == pytest.approx(-1.0)
    assert float(notes.iloc[0]["applied_qty"]) == pytest.approx(0.0)
    assert notes.iloc[0]["note"] == "scoped_minus_one_shortage_zeroed"

    # Real return (订单状态 == '退货') stays return
    ret_row = sales.loc[sales["sku"] == "茶乐随心杯"].iloc[0]
    assert bool(ret_row["is_return"]) is True
    assert float(ret_row["quantity"]) == pytest.approx(1.0)

    # -2 without '退货' is NOT caught by scoped -1 rule
    neg2_row = sales.loc[sales["sku"] == "洗洁精"].iloc[0]
    assert bool(neg2_row["is_return"]) is True
    assert float(neg2_row["quantity"]) == pytest.approx(2.0)

    # Prepaid service with "送" stays service, not gift
    assert res.dataset.food is not None
    svc = res.dataset.food.loc[res.dataset.food["item_name"] == "预存99送迷你密封圆罐"].iloc[0]
    assert svc["item_category"] == "service"
    assert bool(svc["is_gift"]) is False
