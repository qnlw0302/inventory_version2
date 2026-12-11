"""Milestone I2 tests: opening stocktake template & import, sellable/damaged queries, movement history."""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path

import openpyxl
import pytest

from replenish.config import AppConfig, load_config
from replenish.domain.enums import MovementReason, RecordSource, StockStatus
from replenish.domain.inventory import compute_ledger_balances_by_status, validate_expiry_date
from replenish.domain.units import now_local_iso
from replenish.services.inventory_service import (
    InventoryService,
    OpeningBalanceNotFirstError,
    OpeningStocktakeExistsError,
    OpeningStocktakeLineInput,
    OpeningStocktakeValidationError,
)
from replenish.services.product_service import (
    BulkSetConfirmationError,
    CatalogFrozenError,
    ProductService,
)
from replenish.storage.sqlite_store import SQLiteStore


def _setup_services(tmp_path: Path) -> tuple[SQLiteStore, ProductService, InventoryService]:
    store = SQLiteStore(tmp_path / "ims.db", backups_dir=tmp_path / "backups")
    store.initialize()
    cfg = load_config()
    psvc = ProductService(store, config=cfg)
    isvc = InventoryService(store, product_service=psvc, config=cfg)
    return store, psvc, isvc


def test_opening_stocktake_service_sets_weight_damaged_expiry_and_queries(tmp_path: Path) -> None:
    """Opening stocktake stores integer base units, expiry_date, sellable & damaged; queries sum ledger."""
    store, psvc, isvc = _setup_services(tmp_path)

    p_zbf = psvc.create_product(
        name="小鲜侣",
        brand="佐不凡",
        category="condiment",
        unit_of_measure="盒",
        pieces_per_set=4,
        pieces_per_set_confirmed=True,
        price=99.0,
        default_piece_price=25.0,
    )
    p_set = psvc.create_product(
        name="保鲜盒4件套",
        brand="Tupperware",
        category="containers",
        unit_of_measure="套",
        pieces_per_set=4,
        pieces_per_set_confirmed=True,
        price=120.0,
    )
    p_wt = psvc.create_product(
        name="红枣核桃糕",
        brand="Homemade",
        category="homemade_food",
        unit_of_measure="斤",
        pieces_per_set=1,
        pieces_per_set_confirmed=True,
        price=80.0,
    )
    p_zero = psvc.create_product(
        name="洗洁精",
        brand="Tupperware",
        category="cleaning",
        unit_of_measure="瓶",
        pieces_per_set=1,
        pieces_per_set_confirmed=True,
        price=60.0,
    )

    res = isvc.post_opening_stocktake(
        [
            OpeningStocktakeLineInput(
                sku=p_zbf.sku,
                whole_sets=2,
                loose_pieces=3,
                damaged_loose_pieces=1,
                expiry_date="2027-06-30",
                note="shelf A",
            ),
            OpeningStocktakeLineInput(
                sku=p_set.sku,
                whole_sets=1,
                loose_pieces=2,
            ),
            OpeningStocktakeLineInput(
                sku=p_wt.sku,
                quantity="1.4",
                damaged_quantity="0.2",
                expiry_date=dt.date(2026, 8, 15),
            ),
            OpeningStocktakeLineInput(
                sku=p_zero.sku,
                quantity=0,
            ),
        ],
        operator="owner",
        note="Initial full physical stocktake",
    )

    assert res.store_id == "MAIN_STORE"
    assert res.count_timestamp.endswith("+08:00")
    assert res.lines_count == 4
    assert res.sellable_events == 3
    assert res.damaged_events == 2
    assert res.ledger_events_posted == 5
    assert res.zero_count_lines == 1

    # Verify stock balances equal exact ledger sums
    with store.read_connection() as conn:
        ledger_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT store_id, sku, stock_status, quantity_change FROM inventory_ledger"
            ).fetchall()
        ]
    ledger_map = compute_ledger_balances_by_status(ledger_rows)

    all_stock = {s.sku: s for s in isvc.get_current_stock()}
    assert len(all_stock) == 4

    s_zbf = all_stock[p_zbf.sku]
    assert s_zbf.sellable_base_qty == 11
    assert s_zbf.sellable_display == "2 盒 + 3 瓶"
    assert s_zbf.damaged_base_qty == 1
    assert s_zbf.damaged_display == "0 盒 + 1 瓶"
    assert s_zbf.total_base_qty == 12
    assert s_zbf.total_display == "3 盒 + 0 瓶"
    assert s_zbf.brand_label == "佐不凡"
    assert s_zbf.sellable_base_qty == ledger_map[("MAIN_STORE", p_zbf.sku, "sellable")]
    assert s_zbf.damaged_base_qty == ledger_map[("MAIN_STORE", p_zbf.sku, "damaged")]

    s_set = all_stock[p_set.sku]
    assert s_set.sellable_base_qty == 6
    assert s_set.sellable_display == "1 套 + 2 件"
    assert s_set.damaged_base_qty == 0

    s_wt = all_stock[p_wt.sku]
    assert s_wt.sellable_base_qty == 1400
    assert s_wt.sellable_display == "1.4 斤"
    assert s_wt.damaged_base_qty == 200
    assert s_wt.damaged_display == "0.2 斤"
    assert s_wt.brand_label == "自制食品"

    s_zero = all_stock[p_zero.sku]
    assert s_zero.sellable_base_qty == 0
    assert s_zero.sellable_display == "0 瓶"
    assert s_zero.is_out_of_stock is True

    # Filterable by brand, category, and include_zero_stock
    assert [s.sku for s in isvc.get_current_stock(brand="佐不凡")] == [p_zbf.sku]
    assert [s.sku for s in isvc.get_current_stock(category="homemade_food")] == [p_wt.sku]
    assert p_zero.sku not in {s.sku for s in isvc.get_current_stock(include_zero_stock=False)}

    # Movement history includes expiry_date, reason, ref_id, note, source
    moves = isvc.get_movement_history()
    assert len(moves) == 5
    zbf_moves = isvc.get_movement_history(sku=p_zbf.sku)
    assert len(zbf_moves) == 2
    by_status = {m.stock_status: m for m in zbf_moves}
    assert by_status["sellable"].expiry_date == "2027-06-30"
    assert by_status["sellable"].reason == MovementReason.OPENING_BALANCE.value
    assert by_status["sellable"].ref_id == res.stocktake_id
    assert by_status["sellable"].note == "shelf A"
    assert by_status["sellable"].source == RecordSource.MANUAL.value
    assert by_status["sellable"].quantity_change_display == "+2 盒 + 3 瓶"
    assert by_status["damaged"].quantity_change_display == "+0 盒 + 1 瓶"

    set_moves = isvc.get_movement_history(sku=p_set.sku)
    assert len(set_moves) == 1
    assert set_moves[0].expiry_date is None

    wt_moves = isvc.get_movement_history(sku=p_wt.sku, stock_status=StockStatus.SELLABLE.value)
    assert len(wt_moves) == 1
    assert wt_moves[0].expiry_date == "2026-08-15"
    assert wt_moves[0].quantity_change_display == "+1.4 斤"


def test_opening_stocktake_blocks_all_unconfirmed_discontinued_untracked_at_once(
    tmp_path: Path,
) -> None:
    """Validation collects ALL blocked SKUs in one clear error and leaves DB untouched."""
    store, psvc, isvc = _setup_services(tmp_path)

    u1 = psvc.create_product(
        name="800ml微波圆碗（2）",
        brand="Tupperware",
        unit_of_measure="套",
        pieces_per_set=2,
        pieces_per_set_confirmed=False,
    )
    u2 = psvc.create_product(
        name="日日鲜迷你冷冻套装（6）",
        brand="Tupperware",
        unit_of_measure="套",
        pieces_per_set=6,
        pieces_per_set_confirmed=False,
    )
    disc = psvc.create_product(
        name="通用锅具礼包",
        brand="Tupperware",
        status="discontinued",
        note="discontinued gift pack",
    )
    svc_item = psvc.create_product(
        name="加工费",
        brand="Service",
        category="service",
        unit_of_measure="项",
        is_inventory_tracked=False,
    )
    ok_prod = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个")

    with pytest.raises(OpeningStocktakeValidationError) as exc_info:
        isvc.post_opening_stocktake(
            [
                OpeningStocktakeLineInput(sku=ok_prod.sku, quantity=5),
                OpeningStocktakeLineInput(sku=u1.sku, whole_sets=1),
                OpeningStocktakeLineInput(sku=u2.sku, whole_sets=2),
                OpeningStocktakeLineInput(sku=disc.sku, quantity=1),
                OpeningStocktakeLineInput(sku=svc_item.sku, quantity=1),
                OpeningStocktakeLineInput(sku="TW-DOES-NOT-EXIST", quantity=1),
            ]
        )

    err = exc_info.value
    assert {u["sku"] for u in err.unconfirmed_skus} == {u1.sku, u2.sku}
    assert any(disc.sku in s for s in err.discontinued_skus)
    assert any(svc_item.sku in s for s in err.untracked_skus)
    assert err.unknown_skus == ["TW-DOES-NOT-EXIST"]
    # Message explicitly names BOTH unconfirmed SKUs so owner can fix them in bulk
    assert u1.sku in str(err) and u2.sku in str(err)

    # Atomicity: zero rows written to stocktakes or inventory_ledger
    with store.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM stocktakes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM inventory_ledger").fetchone()[0] == 0


def test_opening_stocktake_enforces_one_per_store_and_first_ledger_entry(tmp_path: Path) -> None:
    """Only one opening stocktake per store; opening_balance must be a SKU's first ledger entry."""
    store, psvc, isvc = _setup_services(tmp_path)
    p = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个")

    isvc.post_opening_stocktake([OpeningStocktakeLineInput(sku=p.sku, quantity=5)])

    # Second opening stocktake on MAIN_STORE is rejected
    with pytest.raises(OpeningStocktakeExistsError, match="already has an opening stocktake"):
        isvc.post_opening_stocktake([OpeningStocktakeLineInput(sku=p.sku, quantity=5)])

    # On a separate store, if a prior ledger entry already exists for the SKU, opening_balance is rejected
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO inventory_ledger (
                event_id, timestamp, store_id, sku, quantity_change,
                reason, stock_status, source, is_synthetic
            ) VALUES ('EV-PRE-1', ?, 'STORE_2', ?, 3, 'receipt', 'sellable', 'manual', 0)
            """,
            (now_local_iso(), p.sku),
        )

    with pytest.raises(OpeningBalanceNotFirstError, match="first ledger entry"):
        isvc.post_opening_stocktake(
            [OpeningStocktakeLineInput(sku=p.sku, quantity=5)],
            store_id="STORE_2",
        )


def test_opening_stocktake_rejects_decimals_on_count_and_set_skus(tmp_path: Path) -> None:
    """Decimals are rejected on count & set SKUs, accepted on weight SKUs; whole Excel floats (2.0) pass."""
    _, psvc, isvc = _setup_services(tmp_path)
    p_cnt = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个")
    p_set = psvc.create_product(
        name="小鲜侣", brand="佐不凡", unit_of_measure="盒", pieces_per_set=4, pieces_per_set_confirmed=True
    )

    with pytest.raises(OpeningStocktakeValidationError) as exc_info:
        isvc.post_opening_stocktake(
            [
                OpeningStocktakeLineInput(sku=p_cnt.sku, quantity="0.5", expiry_date="not-a-date"),
                OpeningStocktakeLineInput(sku=p_set.sku, whole_sets="1.5", loose_pieces=0),
            ]
        )
    assert len(exc_info.value.row_errors) == 2
    assert validate_expiry_date("2027/06/30") == "2027-06-30"
    assert validate_expiry_date(None) is None

    # Whole floats from Excel (e.g. 2.0, 3.0) are accepted cleanly
    res = isvc.post_opening_stocktake(
        [
            OpeningStocktakeLineInput(sku=p_cnt.sku, quantity=3.0),
            OpeningStocktakeLineInput(sku=p_set.sku, whole_sets=2.0, loose_pieces=1.0),
        ]
    )
    assert res.ledger_events_posted == 2
    assert isvc.get_sku_stock(p_cnt.sku).sellable_base_qty == 3
    assert isvc.get_sku_stock(p_set.sku).sellable_base_qty == 9
    assert isvc.get_sku_stock(p_set.sku).sellable_display == "2 盒 + 1 瓶"


def test_opening_stocktake_excel_template_generation_and_import_roundtrip(tmp_path: Path) -> None:
    """Template pre-fills active confirmed SKUs, lists blocked sets on sheet 2, excludes discontinued/services."""
    _, psvc, isvc = _setup_services(tmp_path)

    p_zbf = psvc.create_product(
        name="小鲜侣",
        brand="佐不凡",
        category="condiment",
        spec="4瓶/盒",
        unit_of_measure="盒",
        pieces_per_set=4,
        pieces_per_set_confirmed=True,
        price=99.0,
    )
    p_wt = psvc.create_product(
        name="红枣核桃糕",
        brand="Homemade",
        category="homemade_food",
        unit_of_measure="斤",
        pieces_per_set=1,
        pieces_per_set_confirmed=True,
        price=80.0,
    )
    p_blank = psvc.create_product(
        name="茶乐随心杯",
        brand="Tupperware",
        category="bottles",
        unit_of_measure="个",
        pieces_per_set=1,
        pieces_per_set_confirmed=True,
        price=69.0,
    )
    p_unconf = psvc.create_product(
        name="800ml微波圆碗（2）",
        brand="Tupperware",
        category="containers",
        unit_of_measure="套",
        pieces_per_set=2,
        pieces_per_set_confirmed=False,
    )
    p_disc = psvc.create_product(
        name="姚淑先本草银耳",
        brand="Tupperware",
        status="discontinued",
        note="excluded by owner",
    )
    p_svc = psvc.create_product(
        name="加工费",
        brand="Service",
        category="service",
        unit_of_measure="项",
        is_inventory_tracked=False,
    )

    tpl_path = tmp_path / "opening_stocktake_template.xlsx"
    summary = isvc.generate_opening_stocktake_template(tpl_path)
    assert tpl_path.exists()
    assert summary.ready_sku_count == 3
    assert summary.blocked_unconfirmed_sku_count == 1
    assert summary.excluded_discontinued_count == 1
    assert summary.excluded_untracked_count == 1

    wb = openpyxl.load_workbook(tpl_path)
    assert wb.sheetnames == ["opening_stocktake", "blocked_unconfirmed_sets", "instructions"]

    ws_open = wb["opening_stocktake"]
    headers = [cell.value for cell in ws_open[1]]
    # I2 Fix 2: Chinese column headers
    assert "商品编号" in headers and "整套数" in headers and "散件数" in headers and "数量" in headers
    col_idx = {h: i + 1 for i, h in enumerate(headers)}
    open_skus = [ws_open.cell(r, col_idx["商品编号"]).value for r in range(2, ws_open.max_row + 1)]
    assert set(open_skus) == {p_zbf.sku, p_wt.sku, p_blank.sku}
    assert p_unconf.sku not in open_skus
    assert p_disc.sku not in open_skus
    assert p_svc.sku not in open_skus

    # Verify non-applicable columns are marked "不填" and greyed out per row
    for r in range(2, ws_open.max_row + 1):
        sku_val = ws_open.cell(r, col_idx["商品编号"]).value
        if sku_val == p_zbf.sku:
            assert ws_open.cell(r, col_idx["数量"]).value == "不填"
            assert ws_open.cell(r, col_idx["损坏数量"]).value == "不填"
            assert ws_open.cell(r, col_idx["整套数"]).value is None
        else:
            assert ws_open.cell(r, col_idx["整套数"]).value == "不填"
            assert ws_open.cell(r, col_idx["散件数"]).value == "不填"
            assert ws_open.cell(r, col_idx["数量"]).value is None

    ws_blocked = wb["blocked_unconfirmed_sets"]
    blocked_headers = [cell.value for cell in ws_blocked[1]]
    assert "确认每套件数" in blocked_headers and "停售" in blocked_headers
    blocked_skus = [ws_blocked.cell(r, 1).value for r in range(2, ws_blocked.max_row + 1)]
    assert blocked_skus == [p_unconf.sku]

    # Simulate store owner filling counts in Chinese template (leaving p_blank empty)
    for r in range(2, ws_open.max_row + 1):
        sku_val = ws_open.cell(r, col_idx["商品编号"]).value
        if sku_val == p_zbf.sku:
            ws_open.cell(r, col_idx["整套数"], 1)
            ws_open.cell(r, col_idx["散件数"], 3)
            ws_open.cell(r, col_idx["保质日期"], "2027-09-01")
            ws_open.cell(r, col_idx["损坏散件数"], 1)
            ws_open.cell(r, col_idx["备注"], "front shelf")
        elif sku_val == p_wt.sku:
            ws_open.cell(r, col_idx["数量"], 2.8)
            ws_open.cell(r, col_idx["保质日期"], "2026-07-01")
    wb.save(tpl_path)

    res = isvc.import_opening_stocktake_from_excel(tpl_path, operator="owner")
    assert res.lines_count == 2  # p_blank skipped cleanly
    assert res.sellable_events == 2
    assert res.damaged_events == 1

    zbf_bal = isvc.get_sku_stock(p_zbf.sku)
    assert zbf_bal.sellable_base_qty == 7 and zbf_bal.sellable_display == "1 盒 + 3 瓶"
    assert zbf_bal.damaged_base_qty == 1 and zbf_bal.damaged_display == "0 盒 + 1 瓶"

    wt_bal = isvc.get_sku_stock(p_wt.sku)
    assert wt_bal.sellable_base_qty == 2800 and wt_bal.sellable_display == "2.8 斤"

    blank_bal = isvc.get_sku_stock(p_blank.sku)
    assert blank_bal.sellable_base_qty == 0

    moves = isvc.get_movement_history(sku=p_zbf.sku)
    assert all(m.source == RecordSource.IMPORT.value for m in moves)
    assert all(m.expiry_date == "2027-09-01" for m in moves)


def test_i2_fix1_set_sku_rejects_plain_quantity_and_english_headers_still_work(
    tmp_path: Path,
) -> None:
    """I2 Fix 1 & 2: Set SKUs reject plain quantity/damaged_quantity (API & Excel); English headers still import."""
    _, psvc, isvc = _setup_services(tmp_path)
    p_set = psvc.create_product(
        name="小鲜侣", brand="佐不凡", unit_of_measure="盒", pieces_per_set=4, pieces_per_set_confirmed=True
    )
    p_cnt = psvc.create_product(name="茶乐随心杯", brand="Tupperware", unit_of_measure="个")

    # Service API rejects plain quantity AND damaged_quantity on set SKU, naming the SKU
    with pytest.raises(OpeningStocktakeValidationError) as exc_info:
        isvc.post_opening_stocktake(
            [OpeningStocktakeLineInput(sku=p_set.sku, quantity=3)]
        )
    assert p_set.sku in str(exc_info.value)
    assert "SET_REQUIRES_SETS_OR_PIECES" in str(exc_info.value)

    with pytest.raises(OpeningStocktakeValidationError) as exc_dmg:
        isvc.post_opening_stocktake(
            [OpeningStocktakeLineInput(sku=p_set.sku, whole_sets=1, damaged_quantity=1)]
        )
    assert p_set.sku in str(exc_dmg.value)

    # English-header Excel still imports cleanly
    en_path = tmp_path / "en_opening.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "opening_stocktake"
    ws.append(["sku", "whole_sets", "loose_pieces", "quantity", "expiry_date"])
    ws.append([p_set.sku, 2, 1, None, "2027-06-30"])
    ws.append([p_cnt.sku, None, None, 5, None])
    wb.save(en_path)

    res = isvc.import_opening_stocktake_from_excel(en_path)
    assert res.ledger_events_posted == 2
    assert isvc.get_sku_stock(p_set.sku).sellable_base_qty == 9
    assert isvc.get_sku_stock(p_cnt.sku).sellable_base_qty == 5


def test_i2_fix3_bulk_confirm_sets_excel_roundtrip_validation_and_locks(tmp_path: Path) -> None:
    """I2 Fix 3: bulk confirm/discontinue from blocked_unconfirmed_sets sheet, atomic errors, respects locks."""
    store, psvc, isvc = _setup_services(tmp_path)
    u1 = psvc.create_product(
        name="800ml微波圆碗（2）", brand="Tupperware", unit_of_measure="套", pieces_per_set=2, pieces_per_set_confirmed=False
    )
    u2 = psvc.create_product(
        name="日日鲜迷你冷冻套装（6）", brand="Tupperware", unit_of_measure="套", pieces_per_set=6, pieces_per_set_confirmed=False
    )
    u_locked = psvc.create_product(
        name="已锁定4件套", brand="Tupperware", unit_of_measure="套", pieces_per_set=4, pieces_per_set_confirmed=False
    )
    # Give u_locked a draft stocktake line so its pieces_per_set is locked
    ts = now_local_iso()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO stocktakes (stocktake_id, store_id, stocktake_type, count_timestamp, status, created_at) VALUES ('ST-L1', 'MAIN_STORE', 'cycle', ?, 'draft', ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO stocktake_lines (line_id, stocktake_id, sku, stock_status, counted_base_qty, system_base_qty, variance_base_qty) VALUES ('STL-L1', 'ST-L1', ?, 'sellable', 4, 0, 4)",
            (u_locked.sku,),
        )

    tpl_path = tmp_path / "tpl.xlsx"
    isvc.generate_opening_stocktake_template(tpl_path)

    # First test invalid workbook (bad integer + locked SKU change) -> collects ALL errors, mutates NOTHING
    wb = openpyxl.load_workbook(tpl_path)
    ws = wb["blocked_unconfirmed_sets"]
    headers = {c.value: i + 1 for i, c in enumerate(ws[1])}
    for r in range(2, ws.max_row + 1):
        sku_v = ws.cell(r, headers["商品编号"]).value
        if sku_v == u1.sku:
            ws.cell(r, headers["确认每套件数"], 2.5)  # invalid decimal
        elif sku_v == u_locked.sku:
            ws.cell(r, headers["确认每套件数"], 8)  # locked by draft stocktake
    wb.save(tpl_path)

    with pytest.raises(BulkSetConfirmationError) as exc_info:
        psvc.bulk_confirm_sets_from_excel(tpl_path)
    assert len(exc_info.value.row_errors) == 2
    assert psvc.get_product(u1.sku).pieces_per_set_confirmed is False

    # Now fill valid confirmations: confirm u1=2, discontinue u2, leave u_locked blank
    wb2 = openpyxl.load_workbook(tpl_path)
    ws2 = wb2["blocked_unconfirmed_sets"]
    for r in range(2, ws2.max_row + 1):
        sku_v = ws2.cell(r, headers["商品编号"]).value
        if sku_v == u1.sku:
            ws2.cell(r, headers["确认每套件数"], 2)
            ws2.cell(r, headers["备注"], "owner confirmed")
        elif sku_v == u2.sku:
            ws2.cell(r, headers["确认每套件数"]).value = None
            ws2.cell(r, headers["停售"]).value = "是"
        elif sku_v == u_locked.sku:
            ws2.cell(r, headers["确认每套件数"]).value = None
    wb2.save(tpl_path)

    bulk_res = psvc.bulk_confirm_sets_from_excel(tpl_path)
    assert bulk_res.confirmed_skus == [u1.sku]
    assert bulk_res.discontinued_skus == [u2.sku]
    assert bulk_res.skipped_blank_rows == 1

    u1_after = psvc.get_product(u1.sku)
    assert u1_after.pieces_per_set == 2 and u1_after.pieces_per_set_confirmed is True
    assert u1_after.note == "owner confirmed"
    u2_after = psvc.get_product(u2.sku)
    assert u2_after.status == "discontinued" and u2_after.is_active is False


def test_i2_fix4_catalog_freeze_blocks_reseeding_populated_or_live_db(tmp_path: Path) -> None:
    """I2 Fix 4: seed_draft_catalog_from_pos() refuses non-empty DB without force=True, and ALWAYS refuses with transactions."""
    pos_path = tmp_path / "pos.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["订单总数：1 个"])
    ws.append(
        [
            "销售时间", "订单编号", "订单类型", "订单状态", "商品名称", "规格",
            "数量", "进价", "单价", "实收", "折扣", "商品备注", "支付类型", "会员名称", "会员电话",
        ]
    )
    ws.append(["2025-01-10 10:00:00", "O1", "门店订单", "-", "洗洁精_480ml", "-", 1, 30, 60, 60, "-", "-", "个人微信", "-", "-"])
    wb.save(pos_path)

    _, psvc, isvc = _setup_services(tmp_path)
    psvc.seed_draft_catalog_from_pos(file_paths=[pos_path], include_all_confirmed=False)

    # Second seed without force=True is rejected
    with pytest.raises(CatalogFrozenError, match="CATALOG_ALREADY_SEEDED"):
        psvc.seed_draft_catalog_from_pos(file_paths=[pos_path], include_all_confirmed=False)

    # Explicit force=True succeeds ONLY on an empty-transaction draft DB
    rep = psvc.seed_draft_catalog_from_pos(
        file_paths=[pos_path], include_all_confirmed=False, force=True
    )
    assert rep.total_skus == 1

    # Once ANY ledger/stocktake transaction exists, even force=True is ALWAYS refused!
    xjj = psvc.resolve_alias("洗洁精_480ml")[0]  # type: ignore[index]
    isvc.post_opening_stocktake([OpeningStocktakeLineInput(sku=xjj.sku, quantity=5)])

    with pytest.raises(CatalogFrozenError, match="CATALOG_FROZEN"):
        psvc.seed_draft_catalog_from_pos(
            file_paths=[pos_path], include_all_confirmed=False, force=True
        )


def test_i2_as_of_query_and_strict_import_independence(tmp_path: Path, repo_root: Path) -> None:
    """As-of stock query filters by timestamp; I2 runs with zero forecast artifacts and clean imports."""
    cfg = AppConfig()
    cfg.paths.forecasts_dir = tmp_path / "no_forecasts"
    store = SQLiteStore(tmp_path / "ims.db", backups_dir=tmp_path / "backups")
    store.initialize()
    psvc = ProductService(store, config=cfg)
    isvc = InventoryService(store, product_service=psvc, config=cfg)

    p = psvc.create_product(name="洗洁精", brand="Tupperware", unit_of_measure="瓶")
    isvc.post_opening_stocktake(
        [OpeningStocktakeLineInput(sku=p.sku, quantity=10)],
        count_timestamp="2026-05-01T09:00:00+08:00",
    )
    # Add a later movement at 15:00
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO inventory_ledger (
                event_id, timestamp, store_id, sku, quantity_change,
                reason, stock_status, source, is_synthetic
            ) VALUES ('EV-AFTER', '2026-05-01T15:00:00+08:00', 'MAIN_STORE', ?, -3, 'sale', 'sellable', 'manual', 0)
            """,
            (p.sku,),
        )

    assert isvc.get_sku_stock(p.sku, as_of="2026-05-01T10:00:00+08:00").sellable_base_qty == 10
    assert isvc.get_sku_stock(p.sku, as_of="2026-05-01T16:00:00+08:00").sellable_base_qty == 7
    assert isvc.get_sku_stock(p.sku).sellable_base_qty == 7

    # Verify inventory_service.py never imports forecasting/evaluation/streamlit/plotly
    inv_svc_path = repo_root / "src" / "replenish" / "services" / "inventory_service.py"
    tree = ast.parse(inv_svc_path.read_text(encoding="utf-8"), filename=str(inv_svc_path))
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
