"""Milestone I1 tests: SQLite schema, triggers, backups, integer units, product master & POS seeding."""

from __future__ import annotations

import ast
import datetime as dt
import sqlite3
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from replenish.config import AppConfig, load_config
from replenish.domain.enums import AliasUnit, MappingStatus, MovementReason, ProductStatus
from replenish.domain.transformations import apply_sku_mapping
from replenish.domain.units import (
    default_single_piece_price,
    format_stock_display,
    from_base_int,
    local_date,
    now_local,
    now_local_iso,
    sets_and_pieces_to_base_int,
    to_base_int,
)
from replenish.services.product_service import (
    InactiveProductError,
    ProductError,
    ProductLockedError,
    ProductService,
    UnconfirmedSetSizeError,
    UntrackedProductError,
    suggest_pieces_per_set_from_name,
)
from replenish.storage.sqlite_store import SQLiteStore


def _make_store_and_service(tmp_path: Path, *, backup_keep_last: int = 30) -> tuple[SQLiteStore, ProductService]:
    store = SQLiteStore(
        tmp_path / "ims.db",
        backups_dir=tmp_path / "backups",
        backup_keep_last=backup_keep_last,
    )
    store.initialize()
    cfg = load_config()
    svc = ProductService(store, config=cfg)
    return store, svc


def _insert_opening_ledger_row(
    store: SQLiteStore,
    *,
    event_id: str,
    sku: str,
    qty_change: int,
    stock_status: str = "sellable",
    store_id: str = "MAIN_STORE",
) -> None:
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO inventory_ledger (
                event_id, timestamp, store_id, sku, quantity_change,
                reason, stock_status, expiry_date, operator, ref_id,
                note, source, import_batch_id, is_synthetic
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'owner', 'OPEN-1', 'opening', 'manual', NULL, 0)
            """,
            (
                event_id,
                now_local_iso(),
                store_id,
                sku,
                qty_change,
                MovementReason.OPENING_BALANCE.value,
                stock_status,
            ),
        )


# ---------------------------------------------------------------------------
# Amendment H: Mandatory append-only triggers on inventory_ledger
# ---------------------------------------------------------------------------


def test_inventory_ledger_append_only_triggers_block_update_and_delete(tmp_path: Path) -> None:
    """Amendment H: UPDATE and DELETE on inventory_ledger must both fail at SQLite level."""
    store, svc = _make_store_and_service(tmp_path)
    prod = svc.create_product(name="茶乐随心杯", brand="Tupperware", category="bottles", price=69.0)
    _insert_opening_ledger_row(store, event_id="EV-001", sku=prod.sku, qty_change=10)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store.transaction() as conn:
            conn.execute(
                "UPDATE inventory_ledger SET quantity_change = 99 WHERE event_id = 'EV-001'"
            )

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store.transaction() as conn:
            conn.execute("DELETE FROM inventory_ledger WHERE event_id = 'EV-001'")

    # Confirm original row is intact
    with store.read_connection() as conn:
        row = conn.execute(
            "SELECT quantity_change FROM inventory_ledger WHERE event_id = 'EV-001'"
        ).fetchone()
        assert row is not None and int(row["quantity_change"]) == 10


# ---------------------------------------------------------------------------
# Amendment C: Online SQLite backup API, once-per-day gate, and retention
# ---------------------------------------------------------------------------


def test_sqlite_backup_is_readable_daily_idempotent_and_pruned(tmp_path: Path) -> None:
    """Amendment C: backup() creates readable SQLite copy, skips duplicate same-day auto-backup, and prunes."""
    store, svc = _make_store_and_service(tmp_path, backup_keep_last=3)
    prod = svc.create_product(name="洗洁精", brand="Tupperware", category="cleaning", price=60.0)
    _insert_opening_ledger_row(store, event_id="EV-B1", sku=prod.sku, qty_change=12)

    day1_morning = dt.datetime(2026, 5, 1, 9, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    day1_evening = dt.datetime(2026, 5, 1, 18, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))

    b1 = store.backup(force=False, now=day1_morning)
    assert b1 is not None and b1.exists()
    assert b1.name == "ims_20260501_090000.db"

    # Verify backup is a genuinely readable SQLite DB containing the same data
    verify_conn = sqlite3.connect(str(b1))
    try:
        cnt = verify_conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        ledger_sum = verify_conn.execute(
            "SELECT SUM(quantity_change) FROM inventory_ledger WHERE sku = ?", (prod.sku,)
        ).fetchone()[0]
        assert cnt == 1
        assert ledger_sum == 12
    finally:
        verify_conn.close()

    # Second non-forced backup on the SAME local day -> skipped (None)
    assert store.backup(force=False, now=day1_evening) is None

    # On-demand forced backups create fresh copies and prune beyond backup_keep_last=3
    b2 = store.backup(force=True, now=day1_evening)
    b3 = store.backup(force=True, now=dt.datetime(2026, 5, 2, 10, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))))
    b4 = store.backup(force=True, now=dt.datetime(2026, 5, 3, 10, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))))
    assert b2 is not None and b3 is not None and b4 is not None

    backups = store.list_backups()
    assert len(backups) == 3
    assert backups[0] == b4
    assert not b1.exists()


# ---------------------------------------------------------------------------
# Amendment E & G: Exact INTEGER base units, zero float drift & Asia/Shanghai time
# ---------------------------------------------------------------------------


def test_integer_base_units_zero_drift_and_display_formatting() -> None:
    """Amendment E + Section 3.3: exact integer arithmetic for weight and set products."""
    # Weight product (斤): 1.4 - 0.3 - 1.1 == exact 0 (never 2.22e-16)
    q_in = to_base_int("1.4", "斤", entry_unit="base")
    q_out1 = to_base_int("0.3", "斤", entry_unit="base")
    q_out2 = to_base_int("1.1", "斤", entry_unit="base")
    assert q_in == 1400 and q_out1 == 300 and q_out2 == 1100
    remaining_weight = q_in - q_out1 - q_out2
    assert remaining_weight == 0
    assert from_base_int(remaining_weight, "斤") == 0
    assert format_stock_display(remaining_weight, "斤") == "0 斤"
    assert format_stock_display(1400, "斤") == "1.4 斤"

    # Count-based products reject decimals
    with pytest.raises(ValueError, match="not allowed"):
        to_base_int("0.5", "个", pieces_per_set=1, entry_unit="base")
    with pytest.raises(ValueError, match="not allowed"):
        to_base_int("1.5", "套", pieces_per_set=4, entry_unit="piece")

    # 3-piece set: selling 1 piece three times leaves exact 0 sets + 0 pieces
    stock_3 = to_base_int(1, "套", pieces_per_set=3, entry_unit="set")
    assert stock_3 == 3
    for _ in range(3):
        stock_3 -= to_base_int(1, "套", pieces_per_set=3, entry_unit="piece")
    assert stock_3 == 0
    assert format_stock_display(stock_3, "套", 3) == "0 套 + 0 件"

    # 4-piece set: 1 set minus 1 piece shows "0 套 + 3 件"
    stock_4 = sets_and_pieces_to_base_int(1, 0, "套", 4) - 1
    assert stock_4 == 3
    assert format_stock_display(stock_4, "套", 4) == "0 套 + 3 件"

    # Section 3.3 佐不凡 小鲜侣 (1 box = 4 bottles): selling 1 single bottle shows "0 盒 + 3 瓶"
    box_stock = to_base_int(1, "盒", pieces_per_set=4, entry_unit="set")
    box_stock -= to_base_int(1, "盒", pieces_per_set=4, entry_unit="piece")
    assert box_stock == 3
    assert format_stock_display(box_stock, "盒", 4) == "0 盒 + 3 瓶"
    assert default_single_piece_price(99.0, 4, explicit_piece_price=25.0) == 25.0
    assert default_single_piece_price(100.0, 4) == 25.0


def test_local_timezone_business_date_not_utc() -> None:
    """Amendment G: timestamps carry +08:00 and business dates follow Asia/Shanghai, never UTC."""
    ts = now_local()
    assert ts.utcoffset() == dt.timedelta(hours=8)
    assert now_local_iso().endswith("+08:00")

    # 2026-05-01 17:00 UTC is already 2026-05-02 01:00 in Asia/Shanghai (+08:00)
    utc_late = dt.datetime(2026, 5, 1, 17, 0, 0, tzinfo=dt.UTC)
    assert local_date(utc_late) == dt.date(2026, 5, 2)


# ---------------------------------------------------------------------------
# Q2, Amendment B & I: Prefixed SKUs, Locking, Re-base, Aliases & Search
# ---------------------------------------------------------------------------


def test_prefixed_skus_chinese_labels_and_reject_name_as_sku(tmp_path: Path) -> None:
    """Q2: System-generated brand-prefixed SKUs, Chinese display labels, and never product name as SKU."""
    _, svc = _make_store_and_service(tmp_path)

    p_tw = svc.create_product(name="茶乐随心杯", brand="Tupperware", category="bottles", price=69.0)
    p_zbf = svc.create_product(name="小鲜侣", brand="佐不凡", category="condiment", unit_of_measure="盒", pieces_per_set=4, pieces_per_set_confirmed=True, price=99.0, default_piece_price=25.0)
    p_wp = svc.create_product(name="蜗品浴巾", brand="蜗品", category="home_textile", unit_of_measure="条", price=89.0)
    p_hm = svc.create_product(name="红枣核桃糕", brand="Homemade", category="homemade_food", unit_of_measure="斤", price=80.0)
    p_sv = svc.create_product(name="加工费", brand="Service", category="service", unit_of_measure="项", is_inventory_tracked=False, price=10.0)

    assert p_tw.sku == "TW-0001"
    assert p_zbf.sku == "ZBF-0001"
    assert p_wp.sku == "WP-0001"
    assert p_hm.sku == "HM-0001"
    assert p_sv.sku == "SV-0001"

    assert svc.brand_label("Tupperware") == "特百惠"
    assert svc.brand_label("佐不凡") == "佐不凡"
    assert svc.brand_label("蜗品") == "蜗品"
    assert svc.brand_label("Homemade") == "自制食品"
    assert svc.brand_label("Service") == "服务"

    # Reject Chinese product name as SKU
    with pytest.raises(ProductError, match="never use product names"):
        svc.create_product(sku="红枣核桃糕", name="红枣核桃糕", brand="Homemade")

    # Authoritative status derives is_active
    inactive = svc.update_product(p_tw.sku, status=ProductStatus.DISCONTINUED.value)
    assert inactive.status == "discontinued"
    assert inactive.is_active is False

    # Editable SKU before first use cascades to barcodes & aliases
    svc.add_barcode(p_wp.sku, "690000000001", is_primary=True)
    svc.add_alias("蜗品浴巾", p_wp.sku, status=MappingStatus.CONFIRMED.value)
    renamed = svc.update_product(p_wp.sku, new_sku="WP-CUSTOM-01")
    assert renamed.sku == "WP-CUSTOM-01"
    assert svc.list_barcodes("WP-CUSTOM-01")[0]["barcode"] == "690000000001"
    resolved = svc.resolve_alias("蜗品浴巾")
    assert resolved is not None and resolved[0].sku == "WP-CUSTOM-01"


def test_amendment_b_confirm_gate_locking_and_rebase(tmp_path: Path) -> None:
    """Amendment B: require pieces_per_set_confirmed before movement, lock after ledger, allow explicit rebase."""
    store, svc = _make_store_and_service(tmp_path)

    # Unconfirmed set SKU is blocked before confirmation
    unconf = svc.create_product(
        name="800ml微波圆碗（2）",
        brand="Tupperware",
        category="containers",
        unit_of_measure="套",
        pieces_per_set=2,
        pieces_per_set_confirmed=False,
        price=79.0,
    )
    with pytest.raises(UnconfirmedSetSizeError):
        svc.assert_ready_for_stock_movement(unconf.sku)

    svc.confirm_pieces_per_set(unconf.sku, pieces_per_set=2)
    ready = svc.assert_ready_for_stock_movement(unconf.sku)
    assert ready.pieces_per_set_confirmed is True

    # Non-tracked service is always blocked from stock movements
    service_sku = svc.create_product(
        name="加工费",
        brand="Service",
        category="service",
        is_inventory_tracked=False,
    )
    with pytest.raises(UntrackedProductError):
        svc.assert_ready_for_stock_movement(service_sku.sku)

    # Product recorded initially as 10 sellable + 2 damaged pieces (pieces_per_set=1)
    p = svc.create_product(
        name="多彩保鲜小圆碗4件套",
        brand="Tupperware",
        category="containers",
        unit_of_measure="个",
        pieces_per_set=1,
        pieces_per_set_confirmed=True,
        price=120.0,
    )
    _insert_opening_ledger_row(store, event_id="EV-LOCK-1", sku=p.sku, qty_change=10, stock_status="sellable")
    _insert_opening_ledger_row(store, event_id="EV-LOCK-2", sku=p.sku, qty_change=2, stock_status="damaged")

    # Direct edits to pieces_per_set, unit_of_measure, or sku are now LOCKED
    with pytest.raises(ProductLockedError):
        svc.update_product(p.sku, pieces_per_set=4)
    with pytest.raises(ProductLockedError):
        svc.update_product(p.sku, unit_of_measure="套")
    with pytest.raises(ProductLockedError):
        svc.update_product(p.sku, new_sku="TW-9999")

    # Non-locked fields (e.g. price) remain editable
    updated = svc.update_product(p.sku, price=138.0)
    assert updated.price == pytest.approx(138.0)

    # Fix 2: automatic quantity inference is removed — omitting explicit target quantities raises TypeError
    with pytest.raises(TypeError):
        svc.rebase_product_units(p.sku, new_unit_of_measure="套", new_pieces_per_set=4, note="missing qtys")  # type: ignore[call-arg]

    # Empty note rejected on rebase
    with pytest.raises(ProductError, match="non-empty note"):
        svc.rebase_product_units(
            p.sku,
            new_unit_of_measure="套",
            new_pieces_per_set=4,
            new_sellable_base_qty=40,
            new_damaged_base_qty=8,
            note="   ",
        )

    # Fix 1: Explicit rebase converts BOTH sellable (10 -> 40, +30) AND damaged (2 -> 8, +6)
    # as two separate traceable adjustments sharing ref_id in one transaction
    res = svc.rebase_product_units(
        p.sku,
        new_unit_of_measure="套",
        new_pieces_per_set=4,
        new_sellable_base_qty=40,
        new_damaged_base_qty=8,
        note="Owner confirmed 10 sellable sets and 2 damaged sets were entered as pieces",
        operator="owner",
    )
    assert res.old_sellable_base_qty == 10
    assert res.new_sellable_base_qty == 40
    assert res.sellable_adjustment_base_qty == 30
    assert res.sellable_ledger_event_id is not None
    assert res.old_damaged_base_qty == 2
    assert res.new_damaged_base_qty == 8
    assert res.damaged_adjustment_base_qty == 6
    assert res.damaged_ledger_event_id is not None
    assert res.sellable_ledger_event_id != res.damaged_ledger_event_id

    rebased = svc.get_product(p.sku)
    assert rebased.unit_of_measure == "套"
    assert rebased.pieces_per_set == 4
    assert rebased.pieces_per_set_confirmed is True

    with store.read_connection() as conn:
        by_status = {
            str(r["stock_status"]): int(r["qty"])
            for r in conn.execute(
                "SELECT stock_status, SUM(quantity_change) AS qty FROM inventory_ledger WHERE sku = ? GROUP BY stock_status",
                (p.sku,),
            ).fetchall()
        }
        assert by_status == {"sellable": 40, "damaged": 8}
        rebase_rows = conn.execute(
            "SELECT stock_status, quantity_change, ref_id FROM inventory_ledger WHERE ref_id = ?",
            (res.ref_id,),
        ).fetchall()
        assert len(rebase_rows) == 2
    assert format_stock_display(40, unit_of_measure="套", pieces_per_set=4) == "10 套 + 0 件"
    assert format_stock_display(8, unit_of_measure="套", pieces_per_set=4) == "2 套 + 0 件"


def test_i1_fix3_lock_on_any_transaction_sales_po_draft_stocktake(tmp_path: Path) -> None:
    """I1 Fix 3: pieces_per_set & unit_of_measure lock when SKU appears in sales, PO, or draft stocktake_lines."""
    store, svc = _make_store_and_service(tmp_path)
    ts = now_local_iso()

    p_sale = svc.create_product(name="水杯A", brand="Tupperware", unit_of_measure="个", pieces_per_set=1)
    p_po = svc.create_product(name="水杯B", brand="Tupperware", unit_of_measure="个", pieces_per_set=1)
    p_st = svc.create_product(name="水杯C", brand="Tupperware", unit_of_measure="个", pieces_per_set=1)

    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO sales (sale_id, date, timestamp, order_ref, store_id, sku, quantity_base)
            VALUES ('S-1', '2026-05-01', ?, 'ORD-1', 'MAIN_STORE', ?, 1)
            """,
            (ts, p_sale.sku),
        )
        conn.execute(
            """
            INSERT INTO purchase_orders (po_id, store_id, sku, quantity_base, order_date, expected_arrival_date)
            VALUES ('PO-1', 'MAIN_STORE', ?, 10, '2026-05-01', '2026-05-08')
            """,
            (p_po.sku,),
        )
        conn.execute(
            """
            INSERT INTO stocktakes (stocktake_id, store_id, stocktake_type, count_timestamp, status, created_at)
            VALUES ('ST-DRAFT-1', 'MAIN_STORE', 'cycle', ?, 'draft', ?)
            """,
            (ts, ts),
        )
        conn.execute(
            """
            INSERT INTO stocktake_lines (line_id, stocktake_id, sku, stock_status, counted_base_qty, system_base_qty, variance_base_qty)
            VALUES ('STL-1', 'ST-DRAFT-1', ?, 'sellable', 5, 0, 5)
            """,
            (p_st.sku,),
        )

    for locked_prod in (p_sale, p_po, p_st):
        assert svc.has_transactions(locked_prod.sku) is True
        with pytest.raises(ProductLockedError):
            svc.update_product(locked_prod.sku, pieces_per_set=2)
        with pytest.raises(ProductLockedError):
            svc.update_product(locked_prod.sku, unit_of_measure="套")


def test_i1_fix4_reject_weight_volume_unit_with_pieces_per_set_not_one(tmp_path: Path) -> None:
    """I1 Fix 4: create_product(), update_product(), and rebase_product_units() reject weight/volume with pps != 1."""
    _, svc = _make_store_and_service(tmp_path)

    with pytest.raises(ProductError, match="Weight/volume unit"):
        svc.create_product(name="红枣核桃糕", brand="Homemade", unit_of_measure="斤", pieces_per_set=2)

    weight_prod = svc.create_product(name="红枣核桃糕", brand="Homemade", unit_of_measure="斤", pieces_per_set=1)
    with pytest.raises(ProductError, match="Weight/volume unit"):
        svc.update_product(weight_prod.sku, pieces_per_set=3)

    set_prod = svc.create_product(name="保鲜盒4件套", brand="Tupperware", unit_of_measure="套", pieces_per_set=4, pieces_per_set_confirmed=True)
    with pytest.raises(ProductError, match="Weight/volume unit"):
        svc.update_product(set_prod.sku, unit_of_measure="kg")

    with pytest.raises(ProductError, match="Weight/volume unit"):
        svc.rebase_product_units(
            set_prod.sku,
            new_unit_of_measure="斤",
            new_pieces_per_set=2,
            new_sellable_base_qty=0,
            new_damaged_base_qty=0,
            note="invalid weight set",
        )


def test_owner_confirmations_discontinued_merges_count_as_one_and_brands(tmp_path: Path) -> None:
    """Section 2 confirmations: discontinued packs & excluded SKU, 12 _spec merges, 6 count-as-1, ZBF-0004, price=68."""
    _, svc = _make_store_and_service(tmp_path)

    # Discontinued product rejected by assert_ready_for_stock_movement & hidden from search defaults
    disc = svc.create_product(
        name="姚淑先本草银耳",
        brand="Tupperware",
        status="discontinued",
        note="excluded by owner",
    )
    assert disc.is_active is False
    assert disc.note == "excluded by owner"
    assert svc.search_products("姚淑先本草银耳") == []
    assert [p.sku for p in svc.search_products("姚淑先本草银耳", include_inactive=True)] == [disc.sku]
    with pytest.raises(InactiveProductError):
        svc.assert_ready_for_stock_movement(disc.sku)

    # merge_duplicate_sku marks merged SKU discontinued with pointer note and transfers aliases to kept SKU
    p1 = svc.create_product(name="不锈钢清洁剂", brand="Tupperware", category="cleaning", spec="200ml", unit_of_measure="瓶")
    p2 = svc.create_product(name="不锈钢清洁剂_200ml", brand="Tupperware", category="cleaning", spec="200ml", unit_of_measure="瓶")
    svc.add_alias("不锈钢清洁剂_200ml", p2.sku, status="confirmed")
    svc.merge_duplicate_sku(kept_sku=p1.sku, merged_sku=p2.sku)

    merged_after = svc.get_product(p2.sku)
    assert merged_after.status == "discontinued"
    assert merged_after.is_active is False
    assert f"merged into {p1.sku}" in (merged_after.note or "")
    resolved = svc.resolve_alias("不锈钢清洁剂_200ml")
    assert resolved is not None and resolved[0].sku == p1.sku

    # Scoped 6 count-as-1 products helper applies ONLY to the 6 confirmed items
    for name in (
        "玫瑰醋",
        "玫瑰醋_2升纤巧壶",
        "苹果醋_2升纤巧壶",
        "百香果蜜",
        "冷冻饺子盒",
        "凯蒂猫与小查姆随心杯套装",
        "思丽康微波午餐3件套奶黄色，冰沙紫",
    ):
        assert svc.classification.is_fractional_as_one_unit(name) is True
    assert svc.classification.is_fractional_as_one_unit("多彩保鲜小圆碗4件套") is False
    assert svc.classification.is_fractional_as_one_unit("小鲜侣") is False


def test_amendment_i_alias_unit_and_pending_never_auto_applied(tmp_path: Path) -> None:
    """Amendment I + Section 3.3: alias_unit 'piece' deducts 1, 'set' deducts 4; pending aliases never auto-apply."""
    _, svc = _make_store_and_service(tmp_path)
    zbf = svc.create_product(
        name="小鲜侣",
        brand="佐不凡",
        category="condiment",
        unit_of_measure="盒",
        pieces_per_set=4,
        pieces_per_set_confirmed=True,
        price=99.0,
        default_piece_price=25.0,
    )
    svc.add_alias("小鲜侣", zbf.sku, source_system="pos", alias_unit="set", status="confirmed")
    svc.add_alias("小鲜侣单瓶", zbf.sku, source_system="pos", alias_unit="piece", status="confirmed")
    svc.add_alias("小鲜侣待定", zbf.sku, source_system="pos", alias_unit="set", status="pending")

    prod_set, qty_set = svc.alias_quantity_to_base_int("小鲜侣", 1)
    assert prod_set.sku == zbf.sku and qty_set == 4

    prod_piece, qty_piece = svc.alias_quantity_to_base_int("小鲜侣单瓶", 1)
    assert prod_piece.sku == zbf.sku and qty_piece == 1

    # Pending alias is NEVER resolved or matched by search
    assert svc.resolve_alias("小鲜侣待定") is None
    assert svc.search_products("小鲜侣待定") == []
    assert [p.sku for p in svc.search_products("小鲜侣单瓶")] == [zbf.sku]

    # DataFrame apply_sku_mapping also ignores pending/rejected rows
    map_df = pd.DataFrame(
        [
            {"raw_code": "A_OLD", "sku": "TW-0001", "source_system": "pos", "alias_unit": "base", "status": "confirmed"},
            {"raw_code": "B_PEND", "sku": "TW-0002", "source_system": "pos", "alias_unit": "base", "status": "pending"},
            {"raw_code": "C_REJ", "sku": "TW-0003", "source_system": "pos", "alias_unit": "base", "status": "rejected"},
        ]
    )
    mapped, applied = apply_sku_mapping(
        pd.DataFrame([{"sku": "A_OLD"}, {"sku": "B_PEND"}, {"sku": "C_REJ"}]),
        map_df,
        source_system="pos",
    )
    assert applied == {"A_OLD": "TW-0001"}
    assert mapped["sku"].tolist() == ["TW-0001", "B_PEND", "C_REJ"]


# ---------------------------------------------------------------------------
# Excel import & POS draft catalog seeding (Section 3.1 - 3.5)
# ---------------------------------------------------------------------------


def test_import_products_from_excel_templates_and_auto_suggestions(
    tmp_path: Path, templates_dir: Path
) -> None:
    """Import committed products.xlsx template plus rows with blank SKU and name-suggested sets."""
    _, svc = _make_store_and_service(tmp_path)
    imported = svc.import_products_from_excel(templates_dir / "products.xlsx")
    assert len(imported) == 4
    assert {p.sku for p in imported} == {"TW-ECO-500", "TW-SET-MM3", "TW-MM-500", "TW-GIFT-BRUSH"}

    # Blank SKU + name-suggested set size
    custom_xlsx = tmp_path / "extra_products.xlsx"
    pd.DataFrame(
        [
            {"sku": None, "name": "红枣核桃糕", "price": 80.0},
            {"sku": None, "name": "日日鲜迷你冷冻套装（6）", "price": 199.0},
            {"sku": None, "name": "加工费", "price": 10.0},
        ]
    ).to_excel(custom_xlsx, index=False)

    more = svc.import_products_from_excel(custom_xlsx)
    by_name = {p.name: p for p in more}
    assert by_name["红枣核桃糕"].sku.startswith("HM-")
    assert by_name["红枣核桃糕"].unit_of_measure == "斤"
    assert by_name["红枣核桃糕"].is_inventory_tracked is True

    assert by_name["日日鲜迷你冷冻套装（6）"].sku.startswith("TW-")
    assert by_name["日日鲜迷你冷冻套装（6）"].pieces_per_set == 6
    assert by_name["日日鲜迷你冷冻套装（6）"].pieces_per_set_confirmed is False

    assert by_name["加工费"].sku.startswith("SV-")
    assert by_name["加工费"].is_inventory_tracked is False


def test_seed_draft_catalog_from_pos_rules_and_unit_decisions(tmp_path: Path) -> None:
    """Verify Section 3.1-3.5 seeding: merges, 佐不凡 sets, homemade tracked, services untracked, fractional flags."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["订单总数：12 个"])
    ws.append(
        [
            "销售时间", "订单编号", "订单类型", "订单状态", "商品名称", "规格",
            "数量", "进价", "单价", "实收", "折扣", "商品备注", "支付类型", "会员名称", "会员电话",
        ]
    )
    sample_rows = [
        ["2025-01-10 10:00:00", "O1", "门店订单", "-", "洗洁精618", "-", 1, 30, 49, 49, "-", "-", "个人微信", "甲", "13800001111"],
        ["2025-01-11 10:00:00", "O2", "门店订单", "-", "洗洁精_480ml", "-", 1, 30, 60, 60, "-", "-", "个人微信", "甲", "13800001111"],
        ["2025-01-12 10:00:00", "O3", "门店订单", "-", "衣喷净_少一瓶", "-", 1, 0, 75, "-", "-", "-", "个人微信", "-", "-"],
        ["2025-01-13 10:00:00", "O4", "门店订单", "-", "小鲜侣", "-", 1, 60, 99, 99, "-", "-", "个人微信", "-", "-"],
        ["2025-01-14 10:00:00", "O5", "门店订单", "-", "小鲜侣单瓶", "-", 1, 15, 25, 25, "-", "-", "个人微信", "-", "-"],
        ["2025-01-15 10:00:00", "O6", "门店订单", "-", "菌菇调味汁（赠）", "-", 1, 0, 25, "-", "-", "-", "个人微信", "-", "-"],
        ["2025-01-16 10:00:00", "O7", "门店订单", "-", "红枣核桃糕", "-", 2.8, 0, 80, 224, "-", "-", "个人微信", "-", "-"],
        ["2025-01-17 10:00:00", "O8", "门店订单", "-", "玫瑰醋_2升纤巧壶", "-", 0.25, 0, 120, 30, "-", "-", "个人微信", "-", "-"],
        ["2025-01-18 10:00:00", "O9", "门店订单", "-", "冷冻饺子盒", "-", 0.25, 0, 80, 20, "-", "-", "个人微信", "-", "-"],
        ["2025-01-19 10:00:00", "O10", "门店订单", "-", "800ml微波圆碗（2）", "-", 0.5, 0, 79, 39.5, "-", "-", "个人微信", "-", "-"],
        ["2025-01-20 10:00:00", "O11", "门店订单", "-", "思丽康微波午餐3件套奶黄色，冰沙紫", "-", 0.5, 0, 199, 99.5, "-", "-", "个人微信", "-", "-"],
        ["2025-01-21 10:00:00", "O12", "门店订单", "-", "预存99送迷你密封圆罐", "-", 1, 0, 99, 99, "-", "-", "个人微信", "-", "-"],
        ["2025-01-22 10:00:00", "O13", "门店订单", "-", "测试杯", "-", 1, 0, 50, 50, "-", "-", "个人微信", "-", "-"],
        ["2025-01-23 10:00:00", "O14", "门店订单", "-", "测试杯618", "-", 1, 0, 40, 40, "-", "-", "个人微信", "-", "-"],
        ["2025-01-24 10:00:00", "1007137", "门店订单", "-", "晶彩MAX水杯", "-", -1, 0, 129, -129, "-", "-", "个人微信", "-", "-"],
        ["2025-01-25 10:00:00", "O15", "门店订单", "-", "未知散卖碗", "-", 0.25, 0, 40, 10, "-", "-", "个人微信", "-", "-"],
        ["2025-01-26 10:00:00", "O16", "门店订单", "-", "金汤酱料", "-", 2, 0, 7, 14, "-", "-", "个人微信", "-", "-"],
        ["2025-01-27 10:00:00", "O17", "门店订单", "-", "姚淑先本草银耳", "-", 1, 0, 198, 198, "-", "-", "个人微信", "-", "-"],
        ["2025-01-28 10:00:00", "O18", "门店订单", "-", "通用锅具礼包", "-", 1, 0, 399, 399, "-", "-", "个人微信", "-", "-"],
        ["2025-01-29 10:00:00", "O19", "门店订单", "-", "多功能清洁剂", "-", 1, 0, 34, 34, "-", "-", "个人微信", "-", "-"],
    ]
    for r in sample_rows:
        ws.append(r)
    pos_path = tmp_path / "销售订单列表_2025.xlsx"
    wb.save(pos_path)

    _, svc = _make_store_and_service(tmp_path)
    out_xlsx = tmp_path / "draft_catalog.xlsx"
    report = svc.seed_draft_catalog_from_pos(
        file_paths=[pos_path],
        include_all_confirmed=False,
        output_excel_path=out_xlsx,
    )

    assert out_xlsx.exists()
    assert len(report.scoped_shortage_rows) == 1
    assert report.scoped_shortage_rows[0]["order_id"] == "1007137"

    # 洗洁精618 & 洗洁精_480ml merged to ONE SKU with price 60.0 and spec 480ml
    res_xjj1 = svc.resolve_alias("洗洁精618")
    res_xjj2 = svc.resolve_alias("洗洁精_480ml")
    assert res_xjj1 is not None and res_xjj2 is not None
    assert res_xjj1[0].sku == res_xjj2[0].sku
    assert res_xjj1[0].price == pytest.approx(60.0)
    assert res_xjj1[0].spec == "480ml"

    # 衣喷净_少一瓶 aliased to 衣喷净 with shortage note
    ypj_alias = [a for a in svc.list_aliases(source_system="pos") if a.raw_code == "衣喷净_少一瓶"][0]
    assert ypj_alias.note == "stocktake shortage recorded as gift"

    # 小鲜侣 & 菌菇调味汁 box vs single bottle
    xxl, xxl_unit = svc.resolve_alias("小鲜侣")  # type: ignore[misc]
    xxl_single, xxl_s_unit = svc.resolve_alias("小鲜侣单瓶")  # type: ignore[misc]
    assert xxl.sku == xxl_single.sku
    assert xxl.pieces_per_set == 4 and xxl.pieces_per_set_confirmed is True
    assert xxl_unit == AliasUnit.SET and xxl_s_unit == AliasUnit.PIECE
    assert svc.alias_quantity_to_base_int("小鲜侣", 1)[1] == 4
    assert svc.alias_quantity_to_base_int("小鲜侣单瓶", 1)[1] == 1

    # 红枣核桃糕 tracked by weight (斤) -> NOT in needs_unit_decision
    hz_prod, _ = svc.resolve_alias("红枣核桃糕")  # type: ignore[misc]
    assert hz_prod.brand == "Homemade" and hz_prod.unit_of_measure == "斤" and hz_prod.is_inventory_tracked

    # 预存99送迷你密封圆罐 -> non-tracked service
    svc_prod, _ = svc.resolve_alias("预存99送迷你密封圆罐")  # type: ignore[misc]
    assert svc_prod.brand == "Service" and svc_prod.is_inventory_tracked is False

    # Confirmed Section 2.3 count-as-1 items are NO LONGER in needs_unit_decision;
    # an unconfirmed fractional count-based item (未知散卖碗) IS still flagged!
    need_names = {u.name for u in report.needs_unit_decision}
    assert "未知散卖碗" in need_names
    for confirmed_one in ("玫瑰醋", "冷冻饺子盒", "思丽康微波午餐3件套奶黄色，冰沙紫", "红枣核桃糕"):
        assert confirmed_one not in need_names
    sil_prod, _ = svc.resolve_alias("思丽康微波午餐3件套奶黄色，冰沙紫")  # type: ignore[misc]
    assert sil_prod.pieces_per_set == 1 and sil_prod.pieces_per_set_confirmed is True

    # Section 2.4 confirmations
    jt_prod, _ = svc.resolve_alias("金汤酱料")  # type: ignore[misc]
    assert jt_prod.brand == "佐不凡" and jt_prod.category == "condiment" and jt_prod.sku.startswith("ZBF-")
    ysx_prod, _ = svc.resolve_alias("姚淑先本草银耳")  # type: ignore[misc]
    assert ysx_prod.status == "discontinued" and ysx_prod.note == "excluded by owner"
    pack_prod, _ = svc.resolve_alias("通用锅具礼包")  # type: ignore[misc]
    assert pack_prod.status == "discontinued"
    assert any(d["name"] == "通用锅具礼包" for d in report.discontinued_pack_skus)
    dgn_prod, _ = svc.resolve_alias("多功能清洁剂")  # type: ignore[misc]
    assert dgn_prod.price == pytest.approx(68.0)

    # Name-suggested unconfirmed sets include 800ml微波圆碗（2）
    unconf_names = {u.name: u.suggested_pieces_per_set for u in report.unconfirmed_set_products}
    assert unconf_names["800ml微波圆碗（2）"] == 2
    assert suggest_pieces_per_set_from_name("私人定制巨惠套装43件套") == 43

    # Suspected duplicate (测试杯 vs 测试杯618) placed in PENDING queue, never auto-merged
    c1, _ = svc.resolve_alias("测试杯")  # type: ignore[misc]
    c2, _ = svc.resolve_alias("测试杯618")  # type: ignore[misc]
    assert c1.sku != c2.sku
    assert any(p.raw_code == "测试杯618" and p.candidate_sku == c1.sku for p in report.pending_alias_candidates)


# ---------------------------------------------------------------------------
# Module independence & architectural constraints
# ---------------------------------------------------------------------------


def test_ims_runs_with_no_forecast_artifacts_and_strict_import_boundaries(
    tmp_path: Path, repo_root: Path
) -> None:
    """IMS works with zero forecast artifacts; no streamlit/plotly in src/replenish; no forecasting in IMS."""
    cfg = AppConfig()
    cfg.paths.forecasts_dir = tmp_path / "nonexistent_forecasts"
    cfg.paths.db_path = tmp_path / "ims.db"
    cfg.paths.backups_dir = tmp_path / "backups"
    assert not cfg.paths.forecasts_dir.exists()

    store = SQLiteStore(cfg.paths.db_path, backups_dir=cfg.paths.backups_dir)
    store.initialize()
    svc = ProductService(store, config=cfg)
    p = svc.create_product(name="茶乐随心杯", brand="Tupperware", price=69.0)
    assert svc.get_product(p.sku).name == "茶乐随心杯"

    # AST import boundary checks
    src_root = repo_root / "src" / "replenish"
    ims_files = [
        src_root / "storage" / "sqlite_store.py",
        src_root / "domain" / "units.py",
        src_root / "services" / "product_service.py",
    ]
    for py_file in src_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert root_mod not in {"streamlit", "plotly"}, f"Forbidden import {alias.name} in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".")[0]
                assert root_mod not in {"streamlit", "plotly"}, f"Forbidden import {node.module} in {py_file}"

    for ims_file in ims_files:
        tree = ast.parse(ims_file.read_text(encoding="utf-8"), filename=str(ims_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("replenish.forecasting", "replenish.evaluation"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("replenish.forecasting", "replenish.evaluation"))
