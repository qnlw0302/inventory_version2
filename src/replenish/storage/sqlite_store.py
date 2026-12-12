"""SQLite persistence layer for the Phase 1 Inventory Management System (IMS).

Design invariants:
- Uses Python's standard-library ``sqlite3`` (zero new dependencies).
- Schema maps 1:1 to a future PostgreSQL database.
- Every quantity column across ``inventory_ledger``, ``sales``,
  ``stocktake_lines``, ``purchase_orders``, and ``stock_thresholds`` is stored
  strictly as ``INTEGER`` base units (pieces or milli-units for weight/volume).
- ``inventory_ledger`` is strictly append-only, enforced at the database level
  by mandatory ``BEFORE UPDATE`` and ``BEFORE DELETE`` triggers.
- Backups use ``sqlite3.Connection.backup()`` (safe online copy under WAL),
  timestamped in local ``Asia/Shanghai`` time, retaining the last ``N`` files.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from replenish.domain.units import DEFAULT_TIMEZONE, now_local

SCHEMA_DDL: str = """
-- 1. Products (status is authoritative; is_active is derived as status == 'active')
CREATE TABLE IF NOT EXISTS products (
    sku                      TEXT PRIMARY KEY,
    name                     TEXT NOT NULL,
    brand                    TEXT NOT NULL DEFAULT 'Tupperware',
    category                 TEXT NOT NULL DEFAULT 'uncategorized',
    spec                     TEXT,
    unit_of_measure          TEXT NOT NULL DEFAULT '个',
    pieces_per_set           INTEGER NOT NULL DEFAULT 1 CHECK (pieces_per_set >= 1),
    pieces_per_set_confirmed INTEGER NOT NULL DEFAULT 1 CHECK (pieces_per_set_confirmed IN (0, 1)),
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'inactive', 'discontinued')),
    is_inventory_tracked     INTEGER NOT NULL DEFAULT 1 CHECK (is_inventory_tracked IN (0, 1)),
    cost                     REAL CHECK (cost IS NULL OR cost >= 0),
    price                    REAL NOT NULL DEFAULT 0 CHECK (price >= 0),
    default_piece_price      REAL CHECK (default_piece_price IS NULL OR default_piece_price >= 0),
    lead_time_days           REAL CHECK (lead_time_days IS NULL OR lead_time_days >= 1),
    pack_size                INTEGER NOT NULL DEFAULT 1 CHECK (pack_size >= 1),
    moq                      INTEGER NOT NULL DEFAULT 1 CHECK (moq >= 1),
    successor_of             TEXT,
    is_active                INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    is_purchasable           INTEGER NOT NULL DEFAULT 1 CHECK (is_purchasable IN (0, 1)),
    is_sellable              INTEGER NOT NULL DEFAULT 1 CHECK (is_sellable IN (0, 1)),
    bundle_type              TEXT NOT NULL DEFAULT 'none'
                             CHECK (bundle_type IN ('none', 'factory_set', 'virtual_bundle')),
    is_synthetic             INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    note                     TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_brand_category ON products(brand, category);
CREATE INDEX IF NOT EXISTS idx_products_name ON products(name);

-- 2. Product Barcodes (preserved as-is; optional now, used for lookup & Phase 2 scanning)
CREATE TABLE IF NOT EXISTS product_barcodes (
    barcode      TEXT PRIMARY KEY,
    sku          TEXT NOT NULL REFERENCES products(sku) ON UPDATE CASCADE,
    is_primary   INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_product_barcodes_sku ON product_barcodes(sku);

-- 3. Import Batches (idempotency & traceability)
CREATE TABLE IF NOT EXISTS import_batches (
    batch_id     TEXT PRIMARY KEY,
    source_type  TEXT NOT NULL,
    file_name    TEXT NOT NULL,
    file_hash    TEXT NOT NULL UNIQUE,
    cutoff_date  TEXT,
    row_count    INTEGER NOT NULL DEFAULT 0,
    posted_count INTEGER NOT NULL DEFAULT 0,
    queued_count INTEGER NOT NULL DEFAULT 0,
    imported_at  TEXT NOT NULL,
    note         TEXT
);

-- 4. Inventory Ledger (STRICTLY APPEND-ONLY — mandatory triggers block UPDATE & DELETE)
CREATE TABLE IF NOT EXISTS inventory_ledger (
    event_id        TEXT PRIMARY KEY,
    timestamp       TEXT NOT NULL,
    store_id        TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku             TEXT NOT NULL REFERENCES products(sku),
    quantity_change INTEGER NOT NULL CHECK (quantity_change != 0),
    reason          TEXT NOT NULL CHECK (reason IN (
                        'opening_balance', 'receipt', 'sale', 'return',
                        'stocktake_adjustment', 'disassembly', 'assembly',
                        'gift_out', 'damaged_writeoff', 'manual_adjustment'
                    )),
    stock_status    TEXT NOT NULL DEFAULT 'sellable'
                    CHECK (stock_status IN ('sellable', 'damaged')),
    expiry_date     TEXT,
    operator        TEXT,
    ref_id          TEXT,
    note            TEXT,
    source          TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('manual', 'import', 'system')),
    import_batch_id TEXT REFERENCES import_batches(batch_id),
    is_synthetic    INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_ledger_store_sku_status_ts
    ON inventory_ledger(store_id, sku, stock_status, timestamp);
CREATE INDEX IF NOT EXISTS idx_ledger_ref_id ON inventory_ledger(ref_id);

-- Mandatory append-only triggers (Amendment H)
CREATE TRIGGER IF NOT EXISTS trg_inventory_ledger_no_update
BEFORE UPDATE ON inventory_ledger
BEGIN
    SELECT RAISE(ABORT, 'inventory_ledger is append-only; UPDATE is prohibited');
END;

CREATE TRIGGER IF NOT EXISTS trg_inventory_ledger_no_delete
BEFORE DELETE ON inventory_ledger
BEGIN
    SELECT RAISE(ABORT, 'inventory_ledger is append-only; DELETE is prohibited');
END;

-- 5a. Sales Orders Header (client-generated order_ref PRIMARY KEY enforces idempotency)
CREATE TABLE IF NOT EXISTS sales_orders (
    order_ref          TEXT PRIMARY KEY,
    store_id           TEXT NOT NULL DEFAULT 'MAIN_STORE',
    order_type         TEXT NOT NULL CHECK (order_type IN ('sale', 'gift', 'return', 'exchange', 'mixed')),
    timestamp          TEXT NOT NULL,
    date               TEXT NOT NULL,
    exchange_ref       TEXT,
    original_order_ref TEXT REFERENCES sales_orders(order_ref),
    operator           TEXT,
    note               TEXT,
    source             TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'import', 'system')),
    voided_at          TEXT,
    void_reason        TEXT,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sales_orders_store_date ON sales_orders(store_id, date);

-- 5b. Sales Lines (atomic with inventory_ledger on manual entry & void order)
CREATE TABLE IF NOT EXISTS sales (
    sale_id            TEXT PRIMARY KEY,
    date               TEXT NOT NULL,
    timestamp          TEXT NOT NULL,
    order_ref          TEXT NOT NULL,
    exchange_ref       TEXT,
    original_order_ref TEXT,
    store_id           TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                TEXT NOT NULL REFERENCES products(sku),
    quantity_base      INTEGER NOT NULL CHECK (quantity_base >= 0),
    display_unit       TEXT NOT NULL DEFAULT 'base' CHECK (display_unit IN ('set', 'piece', 'base')),
    entered_unit_price REAL NOT NULL DEFAULT 0 CHECK (entered_unit_price >= 0),
    line_total         REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0),
    discount_rate      REAL CHECK (discount_rate IS NULL OR (discount_rate >= 0 AND discount_rate <= 1)),
    discount_raw       TEXT,
    is_return          INTEGER NOT NULL DEFAULT 0 CHECK (is_return IN (0, 1)),
    is_resalable       INTEGER NOT NULL DEFAULT 0 CHECK (is_resalable IN (0, 1)),
    is_gift            INTEGER NOT NULL DEFAULT 0 CHECK (is_gift IN (0, 1)),
    is_unpriced        INTEGER NOT NULL DEFAULT 0 CHECK (is_unpriced IN (0, 1)),
    is_bulk_order      INTEGER NOT NULL DEFAULT 0 CHECK (is_bulk_order IN (0, 1)),
    promo_id           TEXT,
    source             TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'import', 'system')),
    import_batch_id    TEXT REFERENCES import_batches(batch_id),
    note               TEXT,
    voided_at          TEXT,
    void_reason        TEXT
);
CREATE INDEX IF NOT EXISTS idx_sales_store_sku_date ON sales(store_id, sku, date);
CREATE INDEX IF NOT EXISTS idx_sales_order_ref ON sales(order_ref);
CREATE INDEX IF NOT EXISTS idx_sales_exchange_ref ON sales(exchange_ref);
CREATE INDEX IF NOT EXISTS idx_sales_original_order_ref ON sales(original_order_ref);

-- 6. Stocktakes & Lines
CREATE TABLE IF NOT EXISTS stocktakes (
    stocktake_id    TEXT PRIMARY KEY,
    store_id        TEXT NOT NULL DEFAULT 'MAIN_STORE',
    stocktake_type  TEXT NOT NULL DEFAULT 'cycle' CHECK (stocktake_type IN ('opening', 'cycle')),
    count_timestamp TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted', 'cancelled')),
    operator        TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL,
    posted_at       TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_one_opening_stocktake_per_store
    ON stocktakes(store_id)
    WHERE stocktake_type = 'opening' AND status != 'cancelled';

CREATE TABLE IF NOT EXISTS stocktake_lines (
    line_id           TEXT PRIMARY KEY,
    stocktake_id      TEXT NOT NULL REFERENCES stocktakes(stocktake_id),
    sku               TEXT NOT NULL REFERENCES products(sku),
    stock_status      TEXT NOT NULL DEFAULT 'sellable' CHECK (stock_status IN ('sellable', 'damaged')),
    counted_sets      INTEGER,
    counted_loose     REAL,
    counted_base_qty  INTEGER NOT NULL CHECK (counted_base_qty >= 0),
    system_base_qty   INTEGER NOT NULL,
    variance_base_qty INTEGER NOT NULL,
    expiry_date       TEXT,
    ledger_event_id   TEXT REFERENCES inventory_ledger(event_id),
    note              TEXT,
    UNIQUE (stocktake_id, sku, stock_status)
);

-- 7. Purchase Orders
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_id                 TEXT PRIMARY KEY,
    store_id              TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                   TEXT NOT NULL REFERENCES products(sku),
    quantity_base         INTEGER NOT NULL CHECK (quantity_base > 0),
    received_qty_base     INTEGER NOT NULL DEFAULT 0 CHECK (received_qty_base >= 0),
    order_date            TEXT NOT NULL,
    expected_arrival_date TEXT NOT NULL,
    actual_arrival_date   TEXT,
    status                TEXT NOT NULL DEFAULT 'open'
                          CHECK (status IN ('open', 'partially_received', 'received', 'cancelled')),
    note                  TEXT,
    is_synthetic          INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_po_store_sku_status ON purchase_orders(store_id, sku, status);

-- 8. Manual Low-Stock Thresholds
CREATE TABLE IF NOT EXISTS stock_thresholds (
    store_id           TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                TEXT NOT NULL REFERENCES products(sku) ON UPDATE CASCADE,
    low_stock_qty_base INTEGER NOT NULL CHECK (low_stock_qty_base >= 0),
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (store_id, sku)
);

-- 9. SKU Mapping (carries alias_unit & status; never auto-merged unless confirmed)
CREATE TABLE IF NOT EXISTS sku_mapping (
    raw_code      TEXT NOT NULL,
    sku           TEXT NOT NULL REFERENCES products(sku) ON UPDATE CASCADE,
    source_system TEXT NOT NULL DEFAULT '',
    alias_unit    TEXT NOT NULL DEFAULT 'base' CHECK (alias_unit IN ('set', 'piece', 'base')),
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'confirmed', 'rejected')),
    note          TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (raw_code, source_system)
);
CREATE INDEX IF NOT EXISTS idx_sku_mapping_sku ON sku_mapping(sku);

-- 10. Import Review Queue (optional I6)
CREATE TABLE IF NOT EXISTS import_review_queue (
    review_id       TEXT PRIMARY KEY,
    import_batch_id TEXT NOT NULL REFERENCES import_batches(batch_id),
    raw_date        TEXT NOT NULL,
    raw_order_id    TEXT,
    raw_item_name   TEXT NOT NULL,
    raw_qty         REAL,
    reason_code     TEXT NOT NULL,
    details         TEXT,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved', 'ignored')),
    resolved_at     TEXT
);
"""


class SQLiteStore:
    """Thin SQLite connection, schema bootstrap, transaction, and backup manager."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        backups_dir: Path | str | None = None,
        tz_name: str = DEFAULT_TIMEZONE,
        backup_keep_last: int = 30,
    ) -> None:
        self.db_path = Path(db_path)
        self.backups_dir = (
            Path(backups_dir) if backups_dir is not None else (self.db_path.parent / "backups")
        )
        self.tz_name = tz_name
        if backup_keep_last < 1:
            raise ValueError(f"backup_keep_last must be >= 1, got {backup_keep_last}")
        self.backup_keep_last = backup_keep_last

    def connect(self) -> sqlite3.Connection:
        """Open a configured SQLite connection with foreign keys enabled."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,  # explicit BEGIN / COMMIT / ROLLBACK
            timeout=10.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def initialize(self) -> None:
        """Create all tables, indexes, mandatory append-only triggers, and additive column migrations."""
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(SCHEMA_DDL)
            # Safe additive column migrations for DBs created before I3
            prod_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(products)").fetchall()
            }
            if "note" not in prod_cols:
                conn.execute("ALTER TABLE products ADD COLUMN note TEXT;")
            sales_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(sales)").fetchall()
            }
            if "original_order_ref" not in sales_cols:
                conn.execute("ALTER TABLE sales ADD COLUMN original_order_ref TEXT;")
            conn.execute("PRAGMA foreign_keys = ON;")
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run statements inside a single atomic ``BEGIN IMMEDIATE`` transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a read connection and close it on exit."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def list_backups(self) -> list[Path]:
        """Return existing backup DB files sorted newest-first by filename."""
        if not self.backups_dir.exists():
            return []
        return sorted(
            (p for p in self.backups_dir.glob("ims_*.db") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )

    def backup(self, *, force: bool = False, now: datetime | None = None) -> Path | None:
        """Create a consistent online backup via ``sqlite3.Connection.backup()``.

        When ``force=False`` (default, used on app startup), at most one backup
        is created per local calendar day (``tz_name``). When ``force=True``
        (on-demand backup button / CLI), a fresh backup is always created.
        Retains at most ``self.backup_keep_last`` backups (default 30).
        """
        if not self.db_path.exists():
            raise FileNotFoundError(f"Database file does not exist: {self.db_path}")

        self.backups_dir.mkdir(parents=True, exist_ok=True)
        tz = ZoneInfo(self.tz_name)
        ts = now.astimezone(tz) if now is not None else now_local(self.tz_name)
        date_prefix = f"ims_{ts.strftime('%Y%m%d')}_"

        if not force:
            existing_today = [p for p in self.list_backups() if p.name.startswith(date_prefix)]
            if existing_today:
                return None

        base_name = f"ims_{ts.strftime('%Y%m%d_%H%M%S')}"
        target = self.backups_dir / f"{base_name}.db"
        suffix_idx = 1
        while target.exists():
            target = self.backups_dir / f"{base_name}_{suffix_idx:02d}.db"
            suffix_idx += 1

        tmp_path = target.with_name(f".{target.name}.tmp")
        src_conn = self.connect()
        dst_conn = sqlite3.connect(str(tmp_path))
        try:
            src_conn.backup(dst_conn)
        except Exception:
            dst_conn.close()
            if tmp_path.exists():
                tmp_path.unlink()
            raise
        else:
            dst_conn.close()
        finally:
            src_conn.close()

        os.replace(tmp_path, target)

        # Prune older backups beyond backup_keep_last
        all_backups = self.list_backups()
        for stale in all_backups[self.backup_keep_last :]:
            stale.unlink(missing_ok=True)

        return target
