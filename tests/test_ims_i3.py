"""Milestone I3 tests: sales/gift/return/exchange, void order, idempotency, timestamps & other stock ops."""

from __future__ import annotations

import ast
import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from replenish.config import AppConfig, load_config
from replenish.domain.enums import MovementReason, StockStatus
from replenish.services.inventory_service import (
    InsufficientDamagedStockError,
    InvalidTimestampError,
    InventoryError,
    InventoryService,
    NegativeStockError,
    NonReversibleLedgerError,
    OpeningStocktakeLineInput,
)
from replenish.services.product_service import ProductService
from replenish.services.sales_service import (
    DuplicateOrderRefError,
    OrderAlreadyVoidedError,
    OrderLineInput,
    ReturnLimitExceededError,
    SalesError,
    SalesService,
    parse_freeform_discount_rate,
)
from replenish.storage.sqlite_store import SQLiteStore

_TZ8 = dt.timezone(dt.timedelta(hours=8))


def _setup_i3(
    tmp_path: Path,
) -> tuple[SQLiteStore, ProductService, InventoryService, SalesService]:
    store = SQLiteStore(tmp_path / "ims.db", backups_dir=tmp_path / "backups")
    store.initialize()
    cfg = load_config()
    psvc = ProductService(store, config=cfg)
    isvc = InventoryService(store, product_service=psvc, config=cfg)
    ssvc = SalesService(store, product_service=psvc, inventory_service=isvc, config=cfg)
    return store, psvc, isvc, ssvc


def test_set_pieces_and_weight_exact_sales_no_drift(tmp_path: Path) -> None:
    """3-piece set x3 -> 0; 4-piece set -1 -> '0 套 + 3 件'; 小鲜侣 -1 -> '0 盒 + 3 瓶'; weight 1.4-0.3-1.1 -> 0."""
    _, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_open = dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8)
    t_now = dt.datetime(2026, 5, 2, 15, 0, tzinfo=_TZ8)

    p_set3 = psvc.create_product(
        name="圆碗3件套", brand="Tupperware", unit_of_measure="套", pieces_per_set=3, pieces_per_set_confirmed=True, price=90.0
    )
    p_set4 = psvc.create_product(
        name="保鲜盒4件套", brand="Tupperware", unit_of_measure="套", pieces_per_set=4, pieces_per_set_confirmed=True, price=100.0
    )
    p_zbf = psvc.create_product(
        name="小鲜侣", brand="佐不凡", category="condiment", unit_of_measure="盒",
        pieces_per_set=4, pieces_per_set_confirmed=True, price=99.0, default_piece_price=25.0,
    )
    p_wt = psvc.create_product(
        name="红枣核桃糕", brand="Homemade", category="homemade_food", unit_of_measure="斤", price=80.0
    )
    p_cnt = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个", price=69.0)

    isvc.post_opening_stocktake(
        [
            OpeningStocktakeLineInput(sku=p_set3.sku, whole_sets=1),
            OpeningStocktakeLineInput(sku=p_set4.sku, whole_sets=1),
            OpeningStocktakeLineInput(sku=p_zbf.sku, whole_sets=1),
            OpeningStocktakeLineInput(sku=p_wt.sku, quantity="1.4"),
            OpeningStocktakeLineInput(sku=p_cnt.sku, quantity=5),
        ],
        count_timestamp=t_open,
    )

    # 3-piece set: sell 1 piece three times -> exact 0 sets + 0 pieces
    for idx in range(1, 4):
        ssvc.record_order(
            f"ORD-S3-{idx}",
            [OrderLineInput(sku=p_set3.sku, quantity=1, entry_unit="piece")],
            timestamp=t_now,
            now_override=t_now,
        )
    s3 = isvc.get_sku_stock(p_set3.sku)
    assert s3.sellable_base_qty == 0 and s3.sellable_display == "0 套 + 0 件"

    # 4-piece set: sell 1 piece -> "0 套 + 3 件", default piece price = 100 / 4 = 25.0
    r4 = ssvc.record_order(
        "ORD-S4-1",
        [OrderLineInput(sku=p_set4.sku, quantity=1, entry_unit="piece")],
        timestamp=t_now,
        now_override=t_now,
    )
    assert r4.lines[0].entered_unit_price == pytest.approx(25.0)
    assert r4.lines[0].line_total == pytest.approx(25.0)
    assert isvc.get_sku_stock(p_set4.sku).sellable_display == "0 套 + 3 件"

    # 小鲜侣: sell 1 single bottle -> "0 盒 + 3 瓶", default piece price = 25.0
    rz = ssvc.record_order(
        "ORD-ZBF-1",
        [OrderLineInput(sku=p_zbf.sku, quantity=1, entry_unit="piece")],
        timestamp=t_now,
        now_override=t_now,
    )
    assert rz.lines[0].entered_unit_price == pytest.approx(25.0)
    assert rz.lines[0].line_total == pytest.approx(25.0)
    assert isvc.get_sku_stock(p_zbf.sku).sellable_display == "0 盒 + 3 瓶"

    # Weight: 1.4 - 0.3 - 1.1 == exact 0 斤 (out of stock)
    ssvc.record_order(
        "ORD-WT-1",
        [OrderLineInput(sku=p_wt.sku, quantity="0.3")],
        timestamp=t_now,
        now_override=t_now,
    )
    ssvc.record_order(
        "ORD-WT-2",
        [OrderLineInput(sku=p_wt.sku, quantity="1.1")],
        timestamp=t_now,
        now_override=t_now,
    )
    wt_bal = isvc.get_sku_stock(p_wt.sku)
    assert wt_bal.sellable_base_qty == 0
    assert wt_bal.sellable_display == "0 斤"
    assert wt_bal.is_out_of_stock is True

    # Decimal rejected on count SKU with Chinese message + error code
    with pytest.raises(SalesError) as exc_dec:
        ssvc.record_order(
            "ORD-DEC-BAD",
            [OrderLineInput(sku=p_cnt.sku, quantity="0.5")],
            timestamp=t_now,
            now_override=t_now,
        )
    assert exc_dec.value.code == "DECIMAL_NOT_ALLOWED"
    assert "不允许输入小数" in exc_dec.value.zh_message


def test_multi_line_order_discounts_gift_service_and_product_gates(tmp_path: Path) -> None:
    """Multi-line order handles discounts, authoritative line_total, 0-revenue gift, service, and blocks discontinued/unconfirmed."""
    store, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_now = dt.datetime(2026, 5, 2, 12, 0, tzinfo=_TZ8)

    p_cup = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个", price=100.0)
    p_soap = psvc.create_product(name="洗洁精", brand="Tupperware", unit_of_measure="瓶", price=60.0)
    p_svc = psvc.create_product(
        name="加工费", brand="Service", category="service", unit_of_measure="项", is_inventory_tracked=False, price=20.0
    )
    p_disc = psvc.create_product(name="通用锅具礼包", brand="Tupperware", status="discontinued", price=399.0)
    p_unconf = psvc.create_product(
        name="800ml微波圆碗（2）", brand="Tupperware", unit_of_measure="套", pieces_per_set=2, pieces_per_set_confirmed=False
    )

    isvc.post_opening_stocktake(
        [
            OpeningStocktakeLineInput(sku=p_cup.sku, quantity=10),
            OpeningStocktakeLineInput(sku=p_soap.sku, quantity=10),
        ],
        count_timestamp=dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8),
    )

    assert parse_freeform_discount_rate("8折") == pytest.approx(0.20)
    assert parse_freeform_discount_rate("5.8折") == pytest.approx(0.42)
    assert parse_freeform_discount_rate("20%") == pytest.approx(0.20)
    assert parse_freeform_discount_rate("老客抹零") is None

    # Discontinued & unconfirmed products blocked with Chinese actionable messages
    with pytest.raises(SalesError) as exc_d:
        ssvc.record_order("ORD-D", [OrderLineInput(sku=p_disc.sku, quantity=1)], timestamp=t_now, now_override=t_now)
    assert exc_d.value.code == "DISCONTINUED_PRODUCT"
    assert "重新启用" in exc_d.value.zh_message

    with pytest.raises(SalesError) as exc_u:
        ssvc.record_order(
            "ORD-U",
            [OrderLineInput(sku=p_unconf.sku, quantity=1, entry_unit="set")],
            timestamp=t_now,
            now_override=t_now,
        )
    assert exc_u.value.code == "UNCONFIRMED_SET_SIZE"
    assert "确认" in exc_u.value.zh_message

    # Gift with non-zero line_total rejected
    with pytest.raises(SalesError) as exc_g:
        ssvc.record_order(
            "ORD-G-BAD",
            [OrderLineInput(sku=p_soap.sku, line_type="gift", quantity=1, line_total=10.0)],
            timestamp=t_now,
            now_override=t_now,
        )
    assert exc_g.value.code == "GIFT_MUST_BE_ZERO_REVENUE"

    # Valid multi-line order: discounted sale + custom line_total sale + free gift + non-tracked service
    order = ssvc.record_order(
        "ORD-MIX-01",
        [
            OrderLineInput(sku=p_cup.sku, line_type="sale", quantity=2, discount_raw="8折"),
            OrderLineInput(sku=p_soap.sku, line_type="sale", quantity=1, discount_raw="老客抹零", line_total=55.0),
            OrderLineInput(sku=p_soap.sku, line_type="gift", quantity=1),
            OrderLineInput(sku=p_svc.sku, line_type="sale", quantity=1, line_total=20.0),
        ],
        timestamp=t_now,
        now_override=t_now,
        operator="owner",
    )

    assert order.order_type == "mixed"
    assert len(order.lines) == 4
    assert order.ledger_events_posted == 3  # service writes NO ledger row!
    assert order.lines[0].line_total == pytest.approx(160.0)
    assert order.lines[0].discount_rate == pytest.approx(0.20)
    assert order.lines[0].discount_raw == "8折"
    assert order.lines[1].line_total == pytest.approx(55.0)
    assert order.lines[1].discount_rate is None
    assert order.lines[1].discount_raw == "老客抹零"
    assert order.lines[2].line_total == pytest.approx(0.0)
    assert order.lines[2].is_gift is True
    assert order.lines[3].ledger_event_id is None
    assert order.total_sales_amount == pytest.approx(235.0)

    # Stock updated accurately (gift reduced soap stock by 1 alongside 1 paid sale)
    assert isvc.get_sku_stock(p_cup.sku).sellable_base_qty == 8
    assert isvc.get_sku_stock(p_soap.sku).sellable_base_qty == 8
    # Service has zero ledger rows and promo_id is NEVER auto-populated from discounts
    with store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM inventory_ledger WHERE sku = ?", (p_svc.sku,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sales WHERE promo_id IS NOT NULL").fetchone()[0] == 0
        gift_reasons = [
            r["reason"]
            for r in conn.execute("SELECT reason FROM inventory_ledger WHERE sku = ? AND ref_id = 'ORD-MIX-01'", (p_soap.sku,)).fetchall()
        ]
        assert sorted(gift_reasons) == [MovementReason.GIFT_OUT.value, MovementReason.SALE.value]


def test_returns_resalable_vs_damaged_and_return_limit(tmp_path: Path) -> None:
    """Resalable return -> sellable; damaged return -> damaged only; return qty cannot exceed original order sold."""
    _, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_now = dt.datetime(2026, 5, 2, 14, 0, tzinfo=_TZ8)

    p = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个", price=60.0)
    isvc.post_opening_stocktake(
        [OpeningStocktakeLineInput(sku=p.sku, quantity=10)],
        count_timestamp=dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8),
    )

    # Sell 3 units on ORD-100 -> sellable becomes 7
    ssvc.record_order(
        "ORD-100",
        [OrderLineInput(sku=p.sku, quantity=3)],
        timestamp=t_now,
        now_override=t_now,
    )
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 7

    # Return 2 resalable units referencing ORD-100 -> sellable becomes 9, damaged stays 0
    ssvc.record_order(
        "RET-101",
        [OrderLineInput(sku=p.sku, line_type="return", quantity=2, is_resalable=True, original_order_ref="ORD-100")],
        timestamp=t_now,
        now_override=t_now,
    )
    bal = isvc.get_sku_stock(p.sku)
    assert bal.sellable_base_qty == 9 and bal.damaged_base_qty == 0

    # Attempting to return 2 more against ORD-100 fails (only 1 remaining!)
    with pytest.raises(ReturnLimitExceededError) as exc_lim:
        ssvc.record_order(
            "RET-102-BAD",
            [OrderLineInput(sku=p.sku, line_type="return", quantity=2, is_resalable=False, original_order_ref="ORD-100")],
            timestamp=t_now,
            now_override=t_now,
        )
    assert exc_lim.value.code == "RETURN_EXCEEDS_SOLD"
    assert "超过原订单" in exc_lim.value.zh_message

    # Returning the final 1 unit as DAMAGED -> damaged becomes 1, sellable stays 9 (NEVER increased!)
    ssvc.record_order(
        "RET-102",
        [OrderLineInput(sku=p.sku, line_type="return", quantity=1, is_resalable=False, original_order_ref="ORD-100")],
        timestamp=t_now,
        now_override=t_now,
    )
    bal2 = isvc.get_sku_stock(p.sku)
    assert bal2.sellable_base_qty == 9 and bal2.damaged_base_qty == 1


def test_exchange_two_linked_entries_and_void_order_restores_exact_state(tmp_path: Path) -> None:
    """Exchange posts 2 linked lines & ledger entries; void_order restores stock & active sales and rejects double-void."""
    _, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_now = dt.datetime(2026, 5, 2, 16, 0, tzinfo=_TZ8)

    p_old = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个", price=60.0)
    p_new = psvc.create_product(
        name="小鲜侣", brand="佐不凡", category="condiment", unit_of_measure="盒",
        pieces_per_set=4, pieces_per_set_confirmed=True, price=99.0, default_piece_price=25.0,
    )
    isvc.post_opening_stocktake(
        [
            OpeningStocktakeLineInput(sku=p_old.sku, quantity=5),
            OpeningStocktakeLineInput(sku=p_new.sku, whole_sets=2),
        ],
        count_timestamp=dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8),
    )

    ex = ssvc.record_exchange(
        "ORD-EX-1",
        return_line=OrderLineInput(sku=p_old.sku, line_type="return", quantity=1, is_resalable=True, line_total=60.0),
        replacement_line=OrderLineInput(sku=p_new.sku, line_type="sale", quantity=1, entry_unit="set", line_total=99.0),
        timestamp=t_now,
        now_override=t_now,
        operator="owner",
    )
    assert ex.order_type == "exchange"
    assert ex.exchange_ref is not None
    assert len(ex.lines) == 2
    assert ex.lines[0].exchange_ref == ex.exchange_ref
    assert ex.lines[1].exchange_ref == ex.exchange_ref
    assert ex.total_refund_amount == pytest.approx(60.0)
    assert ex.total_sales_amount == pytest.approx(99.0)
    assert ex.net_amount == pytest.approx(39.0)
    assert ex.ledger_events_posted == 2

    assert isvc.get_sku_stock(p_old.sku).sellable_base_qty == 6
    assert isvc.get_sku_stock(p_new.sku).sellable_base_qty == 4
    assert len(ssvc.list_sales()) == 2

    # Void entire exchange order -> both stock balances AND active sales return to exact pre-order state
    void_res = ssvc.void_order(
        "ORD-EX-1",
        void_reason="顾客取消换货",
        operator="owner",
        now_override=t_now,
    )
    assert void_res.voided_sales_count == 2
    assert len(void_res.reversing_ledger_events) == 2

    assert isvc.get_sku_stock(p_old.sku).sellable_base_qty == 5
    assert isvc.get_sku_stock(p_new.sku).sellable_base_qty == 8
    assert ssvc.list_sales(include_voided=False) == []
    voided_rows = ssvc.list_sales(include_voided=True)
    assert len(voided_rows) == 2 and all(r.void_reason == "顾客取消换货" for r in voided_rows)

    # Double-voiding is rejected
    with pytest.raises(OrderAlreadyVoidedError) as exc_v:
        ssvc.void_order("ORD-EX-1", void_reason="repeat", now_override=t_now)
    assert exc_v.value.code == "ORDER_ALREADY_VOIDED"


def test_idempotency_negative_stock_and_backdating_rules(tmp_path: Path) -> None:
    """Duplicate order_ref rejected; negative stock requires confirmation + note; back-dating bounded."""
    _, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_open = dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8)
    t_now = dt.datetime(2026, 5, 3, 15, 0, tzinfo=_TZ8)

    p = psvc.create_product(name="洗洁精", brand="Tupperware", unit_of_measure="瓶", price=60.0)
    isvc.post_opening_stocktake([OpeningStocktakeLineInput(sku=p.sku, quantity=2)], count_timestamp=t_open)

    # Back-dating to yesterday (after opening stocktake) succeeds
    ord1 = ssvc.record_order(
        "ORD-IDEMP-1",
        [OrderLineInput(sku=p.sku, quantity=1)],
        timestamp=dt.datetime(2026, 5, 2, 18, 30, tzinfo=_TZ8),
        now_override=t_now,
    )
    assert ord1.date == "2026-05-02"
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 1

    # Idempotency: second save with same order_ref is rejected (no duplicate posting)
    with pytest.raises(DuplicateOrderRefError) as exc_dup:
        ssvc.record_order(
            "ORD-IDEMP-1",
            [OrderLineInput(sku=p.sku, quantity=1)],
            timestamp=dt.datetime(2026, 5, 2, 18, 30, tzinfo=_TZ8),
            now_override=t_now,
        )
    assert exc_dup.value.code == "DUPLICATE_ORDER_REF"
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 1

    # Future timestamp rejected
    with pytest.raises(InvalidTimestampError) as exc_fut:
        ssvc.record_order(
            "ORD-FUT",
            [OrderLineInput(sku=p.sku, quantity=1)],
            timestamp=dt.datetime(2026, 5, 4, 10, 0, tzinfo=_TZ8),
            now_override=t_now,
        )
    assert exc_fut.value.code == "FUTURE_TIMESTAMP"

    # Pre-opening timestamp rejected
    with pytest.raises(InvalidTimestampError) as exc_pre:
        ssvc.record_order(
            "ORD-PRE",
            [OrderLineInput(sku=p.sku, quantity=1)],
            timestamp=dt.datetime(2026, 5, 1, 8, 59, tzinfo=_TZ8),
            now_override=t_now,
        )
    assert exc_pre.value.code == "BEFORE_OPENING_STOCKTAKE"

    # Negative stock blocked without confirmation+note
    with pytest.raises(NegativeStockError) as exc_neg:
        ssvc.record_order("ORD-NEG-1", [OrderLineInput(sku=p.sku, quantity=3)], timestamp=t_now, now_override=t_now)
    assert exc_neg.value.code == "NEGATIVE_STOCK_REQUIRES_CONFIRM"
    assert len(exc_neg.value.shortages) == 1

    # allow_negative_stock=True WITHOUT note is STILL blocked
    with pytest.raises(NegativeStockError):
        ssvc.record_order(
            "ORD-NEG-1",
            [OrderLineInput(sku=p.sku, quantity=3)],
            allow_negative_stock=True,
            note="   ",
            timestamp=t_now,
            now_override=t_now,
        )

    # allow_negative_stock=True WITH non-empty note succeeds
    ssvc.record_order(
        "ORD-NEG-1",
        [OrderLineInput(sku=p.sku, quantity=3)],
        allow_negative_stock=True,
        note="新品刚到货尚未录入库单",
        timestamp=t_now,
        now_override=t_now,
    )
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == -2


def test_atomic_rollback_on_mid_transaction_failure(tmp_path: Path) -> None:
    """If ledger insert fails midway, sales_orders and sales are completely rolled back."""
    store, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_now = dt.datetime(2026, 5, 2, 10, 0, tzinfo=_TZ8)
    p = psvc.create_product(name="洗洁精", brand="Tupperware", unit_of_measure="瓶", price=60.0)
    isvc.post_opening_stocktake(
        [OpeningStocktakeLineInput(sku=p.sku, quantity=10)],
        count_timestamp=dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8),
    )

    # Inject a temporary failing trigger on inventory_ledger AFTER sales_orders/sales inserts run
    with store.transaction() as conn:
        conn.execute(
            """
            CREATE TRIGGER trg_fail_test_ledger
            BEFORE INSERT ON inventory_ledger
            WHEN NEW.reason = 'sale'
            BEGIN
                SELECT RAISE(ABORT, 'simulated mid-transaction ledger failure');
            END;
            """
        )

    try:
        with pytest.raises(sqlite3.IntegrityError, match="simulated mid-transaction"):
            ssvc.record_order(
                "ORD-ATOMIC-FAIL",
                [OrderLineInput(sku=p.sku, quantity=2)],
                timestamp=t_now,
                now_override=t_now,
            )
    finally:
        with store.transaction() as conn:
            conn.execute("DROP TRIGGER IF EXISTS trg_fail_test_ledger;")

    # Verify zero partial rows in sales_orders, sales, or inventory_ledger
    with store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sales_orders WHERE order_ref = 'ORD-ATOMIC-FAIL'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sales WHERE order_ref = 'ORD-ATOMIC-FAIL'").fetchone()[0] == 0
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 10


def test_other_stock_ops_receipt_mark_damaged_writeoff_adjustment_and_reversal(tmp_path: Path) -> None:
    """Test manual receipt, Mark Damaged paired entries, damaged_writeoff limit, manual adj & non-sales reversal."""
    _, psvc, isvc, ssvc = _setup_i3(tmp_path)
    t_open = dt.datetime(2026, 5, 1, 9, 0, tzinfo=_TZ8)
    t_now = dt.datetime(2026, 5, 2, 11, 0, tzinfo=_TZ8)

    p = psvc.create_product(
        name="小鲜侣", brand="佐不凡", category="condiment", unit_of_measure="盒",
        pieces_per_set=4, pieces_per_set_confirmed=True, price=99.0, default_piece_price=25.0,
    )
    isvc.post_opening_stocktake([OpeningStocktakeLineInput(sku=p.sku, whole_sets=1)], count_timestamp=t_open)

    # 1. Manual receipt with expiry_date (1 whole box = +4 bottles -> 8 bottles total)
    rcpt = isvc.record_receipt(
        p.sku,
        whole_sets=1,
        expiry_date="2027-08-01",
        operator="owner",
        note="供应商补货",
        timestamp=t_now,
        now_override=t_now,
    )
    assert rcpt.quantity_change_base == 4
    assert rcpt.expiry_date == "2027-08-01"
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 8

    # 2. Mark Damaged (paired sellable -2, damaged +2 sharing one ref_id)
    ev_out, ev_in = isvc.mark_damaged(
        p.sku,
        loose_pieces=2,
        note="搬运摔碎2瓶",
        operator="owner",
        timestamp=t_now,
        now_override=t_now,
    )
    assert ev_out.ref_id == ev_in.ref_id
    assert ev_out.stock_status == StockStatus.SELLABLE.value and ev_out.quantity_change_base == -2
    assert ev_in.stock_status == StockStatus.DAMAGED.value and ev_in.quantity_change_base == 2
    bal = isvc.get_sku_stock(p.sku)
    assert bal.sellable_base_qty == 6 and bal.sellable_display == "1 盒 + 2 瓶"
    assert bal.damaged_base_qty == 2 and bal.damaged_display == "0 盒 + 2 瓶"

    # 3. Damaged write-off cannot exceed current damaged stock (2)
    with pytest.raises(InsufficientDamagedStockError) as exc_wo:
        isvc.record_damaged_writeoff(p.sku, loose_pieces=3, timestamp=t_now, now_override=t_now)
    assert exc_wo.value.code == "INSUFFICIENT_DAMAGED_STOCK"
    assert "超过当前损坏库存" in exc_wo.value.zh_message

    wo = isvc.record_damaged_writeoff(
        p.sku, loose_pieces=1, note="报废清理", timestamp=t_now, now_override=t_now
    )
    assert wo.reason == MovementReason.DAMAGED_WRITEOFF.value
    assert isvc.get_sku_stock(p.sku).damaged_base_qty == 1

    # 4. Manual adjustment: requires note; expiry_date forbidden on outbound, allowed on inbound
    with pytest.raises(InventoryError) as exc_note:
        isvc.record_manual_adjustment(p.sku, direction="in", loose_pieces=1, note="  ", timestamp=t_now, now_override=t_now)
    assert exc_note.value.code == "NOTE_REQUIRED"

    with pytest.raises(InventoryError) as exc_exp:
        isvc.record_manual_adjustment(
            p.sku, direction="out", loose_pieces=1, note="出库", expiry_date="2027-01-01", timestamp=t_now, now_override=t_now
        )
    assert exc_exp.value.code == "EXPIRY_INBOUND_ONLY"

    adj_in = isvc.record_manual_adjustment(
        p.sku, direction="in", loose_pieces=1, note="找到遗漏1瓶", expiry_date="2027-08-01", timestamp=t_now, now_override=t_now
    )
    assert adj_in.expiry_date == "2027-08-01"
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 7

    # 5. Standalone reversal works for non-sales movements, blocks double-reversal, opening_balance & sales
    rev = isvc.reverse_ledger_event(adj_in.event_id, reason_note="重复录入冲销", now_override=t_now)
    assert rev.quantity_change_base == -1
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 6

    with pytest.raises(NonReversibleLedgerError) as exc_dup_rev:
        isvc.reverse_ledger_event(adj_in.event_id, reason_note="again", now_override=t_now)
    assert exc_dup_rev.value.code == "ALREADY_REVERSED"

    # Opening balance cannot be standalone-reversed
    open_ev = isvc.get_movement_history(sku=p.sku, reason=MovementReason.OPENING_BALANCE.value)[0]
    with pytest.raises(NonReversibleLedgerError) as exc_open_rev:
        isvc.reverse_ledger_event(open_ev.event_id, reason_note="no", now_override=t_now)
    assert exc_open_rev.value.code == "OPENING_BALANCE_NOT_REVERSIBLE"

    # Sales ledger entry CANNOT be standalone-reversed (must use void_order)
    ord_sale = ssvc.record_order(
        "ORD-NO-REV",
        [OrderLineInput(sku=p.sku, quantity=1, entry_unit="piece")],
        timestamp=t_now,
        now_override=t_now,
    )
    sale_ledger_id = ord_sale.lines[0].ledger_event_id
    assert sale_ledger_id is not None
    with pytest.raises(NonReversibleLedgerError) as exc_sales_rev:
        isvc.reverse_ledger_event(sale_ledger_id, reason_note="wrong path", now_override=t_now)
    assert exc_sales_rev.value.code == "SALES_REVERSAL_USE_VOID"
    assert "整单作废" in exc_sales_rev.value.zh_message


def test_i3_runs_without_forecast_artifacts_and_strict_import_boundaries(
    tmp_path: Path, repo_root: Path
) -> None:
    """Sales & inventory services operate with zero forecast artifacts and clean AST import boundaries."""
    cfg = AppConfig()
    cfg.paths.forecasts_dir = tmp_path / "nonexistent_forecasts"
    store = SQLiteStore(tmp_path / "ims.db", backups_dir=tmp_path / "backups")
    store.initialize()
    psvc = ProductService(store, config=cfg)
    isvc = InventoryService(store, product_service=psvc, config=cfg)
    ssvc = SalesService(store, product_service=psvc, inventory_service=isvc, config=cfg)

    p = psvc.create_product(name="茶乐随心杯", brand="Tupperware", price=69.0)
    isvc.record_receipt(p.sku, quantity=2)
    ord_res = ssvc.record_order("ORD-ISOLATED-1", [OrderLineInput(sku=p.sku, quantity=1)])
    assert ord_res.total_sales_amount == pytest.approx(69.0)
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 1

    for rel in ("services/sales_service.py", "services/inventory_service.py"):
        fpath = repo_root / "src" / "replenish" / rel
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(
                        ("streamlit", "plotly", "replenish.forecasting", "replenish.evaluation")
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(
                    ("streamlit", "plotly", "replenish.forecasting", "replenish.evaluation")
                )
