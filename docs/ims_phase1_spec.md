# Phase 1 Specification — Inventory Management System (IMS)

> **Status:** Approved with Amendments (2026-12-11) — Implementation proceeding milestone-by-milestone (**I1 → I5**, optional **I6**).
> **Scope Change (2026-12-11):** Phase 1 prioritizes a working **Inventory Management System (IMS)** backed by SQLite with **manual sales entry** as the primary channel. Forecasting, ML training, automated statistical replenishment, and mobile barcode scanning are **Deferred to Phase 2** (all existing Step 1–2 code, tests, docs, and processed data are preserved intact).

---

## 1. Objectives, Scope & Non-Goals

### 1.1 Phase 1 Objectives
1. Maintain an accurate, auditable **product catalog** across all brands carried by the store (`Tupperware`/特百惠, `佐不凡`, `蜗品`, `Homemade`/自制食品, `Service`/服务) using config-driven brand/category rules (`configs/product_classification.yaml`) and **system-generated stable SKU codes** (`TW-0001`, `ZBF-0001`, `WP-0001`, `HM-0001`, `SV-0001` — NEVER product names as SKUs; POS item names are stored as aliases in `sku_mapping`).
2. Establish authoritative **opening stock** from a single physical stocktake per store (never derived from 2023–2025 POS sales).
3. Record every inventory movement as an **append-only ledger entry** (`inventory_ledger`, enforced by mandatory SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers) with **Asia/Shanghai (`+08:00`)** local timestamps and business dates (never derived from UTC).
4. Eliminate all floating-point drift by storing **ALL quantities as INTEGER base units**:
   - Count/set products (`套`, `盒`, `个`, `瓶`, `管`, etc.): **integer pieces** (`1 盒 = 4 瓶` for `佐不凡` condiments; selling 1 piece of a 3-piece set three times leaves exact `0 套 + 0 件`; selling 1 bottle from 1 box shows `"0 盒 + 3 瓶"`).
   - Weight/volume products (`斤`, `kg`, `g`, `ml`, `L`): **integer milli-units** (`1 斤 = 1000`, so `1.4 - 0.3 - 1.1 = 1400 - 300 - 1100 = 0` exact). Convert only at the service/UI boundary.
5. Keep `sales` and `inventory_ledger` strictly consistent via **atomic SQLite transactions** for manual sales, gifts, returns, linked exchanges, and **void order** (reversing ledger entries + marking `sales.voided_at` + `void_reason` in one transaction).
6. Automatically back up the SQLite DB via Python's `sqlite3` backup API (`data/backups/ims_YYYYMMDD_HHMMSS.db`, git-ignored, keep last 30).
7. Provide a fast, thin **Streamlit IMS UI** opening directly on **Sales Entry** (`app/Home.py`), with **Dashboard** as the first sidebar page and Chinese display labels (`特百惠`, `佐不凡`, `蜗品`, `自制食品`, `服务`).

### 1.2 Explicit Non-Goals (Do Not Overengineer in Phase 1)
- No user authentication, login, or role-based access control.
- No multi-warehouse / inter-store transfers.
- No workflow engines or complex damaged-goods RMA pipelines.
- No mobile barcode scanning or offline sync (Phase 2 Deferred; optional text barcode search uses `product_barcodes`).
- No lot-level FIFO or automated expiry alerts (`expiry_date` is stored on inbound movements and visible in movement history only).
- No auto-merging of unconfirmed duplicate SKU names; no auto-creation of component SKUs for split sets.
- No forecasting, ML training, promo uplift, discount bands, or statistical safety stock in IMS services.

---

## 2. Store-Owner Data Requirements & Product Identity Rules

### 2.1 Store Identity & SKU Code Format (Confirmed)
- **Store:** Internal `store_id = "MAIN_STORE"`, configurable display name (`ims.default_store_display_name`, e.g., `"主门店"`).
- **Stable SKU Format:** System-generated `<BRAND_PREFIX>-<4-digit-seq>`:
  - `TW-0001` (`Tupperware` / 特百惠)
  - `ZBF-0001` (`佐不凡`)
  - `WP-0001` (`蜗品`)
  - `HM-0001` (`Homemade` / 自制食品)
  - `SV-0001` (`Service` / 服务)
- Editable by the owner **before first use** (before any ledger entry exists). **NEVER use the product name as the SKU.** Historical POS item names are stored as aliases in `sku_mapping (source_system='pos')` with `alias_unit` (`'set'` | `'piece'` | `'base'`).

### 2.2 Confirmed Product Identity Rules (Applied in I1 Seeding)
1. **Specs vs. Units of Measure:** Size/content text in a name is a **`spec`**, never the unit of measure (`"10片"` → `spec="10片"`, `unit="管"`; `"480ml"`/`"50ml"` → `spec`, `unit="瓶"`; `"250ml"`/`"500ml"` on cups → `spec`, `unit="个"`). These are count-based (integer pieces).
2. **`"618"` campaign names:** Old campaign variant of the same base product; default `products.price` = regular (highest non-gift) POS price, editable by the owner.
3. **Gift markers in names (`（赠）`, `赠品`, `（赠品）`, `（送0）`):** Alias to the base SKU. Unpaid lines (`实收` blank/`"-"`) post as `gift_out`; paid lines (`实收 > 0`) stay paid sales regardless of name/remark.
4. **`"送"` inside a prepaid SERVICE name** (e.g., `预存99送迷你密封圆罐`): describes the deposit offer; stays a non-tracked `Service` (`is_inventory_tracked=False`), NOT a gift.
5. **Confirmed Merges (16 SKUs with confirmed `sku_mapping` aliases):**
   - `洗洁精` (`spec: 480ml`, `瓶`, default price `60`) ← `洗洁精618`, `洗洁精_480ml`
   - `油污净` (`瓶`, default price `42`) ← `油污净618`, `油污净`
   - `衣喷净` (`瓶`, default price `75`) ← `衣喷净618`, `衣喷净`, `衣喷净_少一瓶` *(note: historical `衣喷净_少一瓶` lines = stocktake shortage recorded as gift; never create "少一瓶" products)*
   - `果蔬净` (`瓶`, default price `49`) ← `果蔬净618`
   - `薰衣草洗衣液` (`瓶`, default price `80`) ← `薰衣草洗衣液`, `薰衣草味洗衣液`
   - `玫瑰洗衣液` (`spec: 480ml`, `瓶`, default price `80`) ← `玫瑰洗衣液`, `玫瑰洗衣液_480ml`, `玫瑰花味洗衣液`
   - `多功能清洁剂` (`spec: 480ml`, `瓶`) ← `多功能清洁剂`, `多功能清洁剂_480ml`, `多功能清洁剂（送0）`
   - `山茶酵素餐具净` (`瓶`) ← `山茶酵素餐具净`, `山茶酵素洗洁精`
   - `维C泡腾片` (`spec: 10片`, `管`) ← `维C泡腾片`, `维C泡腾片_10片`
   - `胶原蛋白肽燕窝风味饮品` (`spec: 50ml`, `盒`) ← `胶原蛋白肽燕窝风味饮品`, `胶原蛋白肽燕窝风味饮品_50ml`
   - `茶乐随心杯` (`spec: 500ml`, `个`) ← `茶乐随心杯`, `茶乐随心杯_500ml`
   - `迷你保温杯` (`spec: 250ml`, `个`) ← `迷你保温杯`, `迷你保温杯_250ml`
   - `复合植物蛋白粉` ← `复合植物蛋白粉`, `复合植物蛋白粉赠品`
   - `磷脂酰丝氨酸粉` ← `磷脂酰丝氨酸粉`, `磷脂酰丝氨酸粉（赠品）`
   - `蛹虫草朝鲜蓟黄精饮` ← `蛹虫草朝鲜蓟黄精饮`, `蛹虫草朝鲜蓟黄精饮赠品`
   - `玫瑰醋` (`spec: 2升纤巧壶`) ← `玫瑰醋`, `玫瑰醋_2升纤巧壶`
6. **Confirmed Box-vs-Bottle Set Products (`佐不凡`, 1 box = 4 bottles, ¥99/box, ¥25/bottle):**
   - `小鲜侣` (`brand: 佐不凡`, `category: condiment`, `unit_of_measure: 盒`, `pieces_per_set: 4`, `pieces_per_set_confirmed: 1`, `default_piece_price: 25.0`) ← `小鲜侣` (`alias_unit='set'`), `小鲜侣单瓶` (`alias_unit='piece'`)
   - `酱油心生` (`brand: 佐不凡`, `category: condiment`, `unit_of_measure: 盒`, `pieces_per_set: 4`, `pieces_per_set_confirmed: 1`, `default_piece_price: 25.0`) ← `酱油心生` (`alias_unit='set'`), `酱油心生单瓶` (`alias_unit='piece'`)
   - `菌菇调味汁` (`brand: 佐不凡`, `category: condiment`, `unit_of_measure: 盒`, `pieces_per_set: 4`, `pieces_per_set_confirmed: 1`, `default_piece_price: 25.0`) ← `菌菇调味汁` (`alias_unit='set'`), `菌菇调味汁（赠）` (`alias_unit='piece'`)
   - Stock held in integer bottles and displayed as **`"X 盒 + Y 瓶"`** (selling 1 bottle from 1 box displays `"0 盒 + 3 瓶"`).
7. **Fractional History Check (Section 3.5):** During seeding, every SKU with fractional POS quantities whose proposed setup is count-based with `pieces_per_set = 1` (e.g., `玫瑰醋`, `苹果醋_2升纤巧壶`, `冷冻饺子盒`) is explicitly flagged **`needs_unit_decision`** for the owner (never guessed).
8. **Historical Records:** Keep original POS names/prices on historical files/records untouched; never rewrite raw exports.

### 2.3 Store-Owner Operational Inputs
| Input | Milestone | Required Fields | Optional Fields |
| :--- | :--- | :--- | :--- |
| **Product Master (`products`)** | I1 | `sku` (auto-generated or owner-edited before first use), `name`, `brand`, `category`, `unit_of_measure`, `pieces_per_set`, `pieces_per_set_confirmed`, `is_inventory_tracked`, `status` | `spec`, `cost`, `price`, `default_piece_price`, `pack_size`, `moq`, `lead_time_days`, `barcodes` |
| **Opening Stocktake** | I2 | `store_id`, `sku`, `count_timestamp` (local `+08:00`), whole sets + loose pieces (or weight) | `expiry_date`, `damaged_qty`, `note` |
| **Low-Stock Thresholds** | I5 | `store_id`, `sku`, `low_stock_qty` (converted to integer base units) | Can be added/edited anytime |
| **Purchase Orders** | I4 | `po_id`, `store_id`, `sku`, `quantity` (sets or pieces → integer base units), `order_date`, `expected_arrival_date` | `received_qty`, `note` |

---

## 3. Database Schema (SQLite, 1:1 PostgreSQL-Compatible)

- **Engine:** Python standard-library `sqlite3` (zero new dependencies). `PRAGMA foreign_keys = ON;`, `PRAGMA journal_mode = WAL;`.
- **Database Path:** `paths.db_path` (default `data/ims.db`), overridable via **`REPLENISH_DB_PATH`** (git-ignored via `*.db`, `*.db-wal`, `*.db-shm`, `*.sqlite*`).
- **Backups (Amendment C):**
  - Directory: `paths.backups_dir` (default `data/backups/`, git-ignored; overridable via `REPLENISH_BACKUPS_DIR`).
  - Filename: `ims_YYYYMMDD_HHMMSS.db` (local `Asia/Shanghai` time), created using **`sqlite3.Connection.backup()`** (consistent online copy even under WAL).
  - Frequency: automatically on app start (at most once per local calendar day) and on demand via `store.backup(force=True)` / UI button; retains the **last 30** backups.
  - **How to Restore from Backup:**
    1. Stop the running Streamlit app (and any CLI process using the DB).
    2. Optionally back up the current `data/ims.db` to a safe temporary copy.
    3. Copy the desired backup file `data/backups/ims_YYYYMMDD_HHMMSS.db` over `data/ims.db` (and delete any stale `data/ims.db-wal` / `data/ims.db-shm` files if present).
    4. Restart the app and verify stock & recent movements.
- **Timezone Invariant (Amendment G):** Every timestamp is stored as ISO-8601 local time with offset **`+08:00`** (`Asia/Shanghai`, e.g., `2026-12-11T14:30:00+08:00`), and every business `date` (`YYYY-MM-DD`) is derived strictly from local time, **never UTC**.
- **Integer Base-Unit Invariant (Amendment E):** Every quantity column across `inventory_ledger`, `sales`, `stocktake_lines`, `purchase_orders`, and `stock_thresholds` is **`INTEGER`** (count/set → integer pieces; weight/volume → integer milli-units where `1 斤 = 1000`, `1 kg = 1000`, `1 L = 1000`). Conversion happens strictly at the service/UI boundary using `decimal.Decimal`.

### 3.1 SQLite DDL & Mandatory Append-Only Triggers

```sql
-- 1. Products (`status` is authoritative; `is_active` is derived as `status == 'active'`)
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

-- 2. Product Barcodes (preserved as-is; optional in Phase 1, used for text lookup & Phase 2 mobile scan)
CREATE TABLE IF NOT EXISTS product_barcodes (
    barcode      TEXT PRIMARY KEY,
    sku          TEXT NOT NULL REFERENCES products(sku),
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
--    quantity_change is ALWAYS INTEGER base units (pieces OR milli-units for weight/volume).
CREATE TABLE IF NOT EXISTS inventory_ledger (
    event_id        TEXT PRIMARY KEY,
    timestamp       TEXT NOT NULL,       -- ISO-8601 local time with +08:00 offset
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
    expiry_date     TEXT,                -- YYYY-MM-DD nullable; inbound movements only
    operator        TEXT,
    ref_id          TEXT,                -- order_ref, exchange_ref, po_id, stocktake_id, or reversed event_id
    note            TEXT,
    source          TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('manual', 'import', 'system')),
    import_batch_id TEXT REFERENCES import_batches(batch_id),
    is_synthetic    INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_ledger_store_sku_status_ts
    ON inventory_ledger(store_id, sku, stock_status, timestamp);
CREATE INDEX IF NOT EXISTS idx_ledger_ref_id ON inventory_ledger(ref_id);

-- MANDATORY append-only triggers (Amendment H):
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

-- 5b. Sales Lines (atomic with inventory_ledger on manual entry & void order)
--     quantity_base is INTEGER base units; line_total is authoritative (0 for gifts).
CREATE TABLE IF NOT EXISTS sales (
    sale_id            TEXT PRIMARY KEY,
    date               TEXT NOT NULL,    -- YYYY-MM-DD derived strictly from local timestamp
    timestamp          TEXT NOT NULL,    -- ISO-8601 local time (+08:00)
    order_ref          TEXT NOT NULL,    -- groups multi-line manual orders
    exchange_ref       TEXT,             -- shared ref linking return + replacement of an exchange
    original_order_ref TEXT,             -- optional original order_ref for returns (enforces return limit)
    store_id           TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                TEXT NOT NULL REFERENCES products(sku),
    quantity_base      INTEGER NOT NULL CHECK (quantity_base >= 0),
    display_unit       TEXT NOT NULL DEFAULT 'base' CHECK (display_unit IN ('set', 'piece', 'base')),
    entered_unit_price REAL NOT NULL DEFAULT 0 CHECK (entered_unit_price >= 0),
    line_total         REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0), -- authoritative; 0 for gifts
    discount_rate      REAL CHECK (discount_rate IS NULL OR (discount_rate >= 0 AND discount_rate <= 1)),
    discount_raw       TEXT,             -- free-form owner discount text preserved verbatim
    is_return          INTEGER NOT NULL DEFAULT 0 CHECK (is_return IN (0, 1)),
    is_resalable       INTEGER NOT NULL DEFAULT 0 CHECK (is_resalable IN (0, 1)),
    is_gift            INTEGER NOT NULL DEFAULT 0 CHECK (is_gift IN (0, 1)),
    is_unpriced        INTEGER NOT NULL DEFAULT 0 CHECK (is_unpriced IN (0, 1)),
    is_bulk_order      INTEGER NOT NULL DEFAULT 0 CHECK (is_bulk_order IN (0, 1)),
    promo_id           TEXT,
    source             TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'import', 'system')),
    import_batch_id    TEXT REFERENCES import_batches(batch_id),
    note               TEXT,
    voided_at          TEXT,             -- ISO-8601 local time when voided (Amendment A)
    void_reason        TEXT              -- required reason when voided; voided rows excluded from reports/training
);
CREATE INDEX IF NOT EXISTS idx_sales_store_sku_date ON sales(store_id, sku, date);
CREATE INDEX IF NOT EXISTS idx_sales_order_ref ON sales(order_ref);
CREATE INDEX IF NOT EXISTS idx_sales_exchange_ref ON sales(exchange_ref);

-- 6. Stocktakes & Lines (only ONE opening stocktake per store; variance computed AS OF count_timestamp)
CREATE TABLE IF NOT EXISTS stocktakes (
    stocktake_id    TEXT PRIMARY KEY,
    store_id        TEXT NOT NULL DEFAULT 'MAIN_STORE',
    stocktake_type  TEXT NOT NULL DEFAULT 'cycle' CHECK (stocktake_type IN ('opening', 'cycle')),
    count_timestamp TEXT NOT NULL,       -- ISO-8601 local time (+08:00); variance is AS OF this timestamp
    status          TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted', 'cancelled')),
    operator        TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL,
    posted_at       TEXT
);
-- Enforce at most ONE posted/active opening stocktake per store:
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
    system_base_qty   INTEGER NOT NULL,  -- ledger sum AS OF stocktakes.count_timestamp
    variance_base_qty INTEGER NOT NULL,  -- counted_base_qty - system_base_qty
    expiry_date       TEXT,              -- YYYY-MM-DD nullable (copied to inbound ledger entry)
    ledger_event_id   TEXT REFERENCES inventory_ledger(event_id),
    note              TEXT,
    UNIQUE (stocktake_id, sku, stock_status)
);

-- 7. Purchase Orders (entered in sets or pieces; stored strictly in INTEGER base units)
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

-- 8. Manual Low-Stock Thresholds (INTEGER base units)
CREATE TABLE IF NOT EXISTS stock_thresholds (
    store_id           TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                TEXT NOT NULL REFERENCES products(sku),
    low_stock_qty_base INTEGER NOT NULL CHECK (low_stock_qty_base >= 0),
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (store_id, sku)
);

-- 9. SKU Mapping (carries alias_unit & status; NEVER auto-merged unless status = 'confirmed')
CREATE TABLE IF NOT EXISTS sku_mapping (
    raw_code      TEXT NOT NULL,
    sku           TEXT NOT NULL REFERENCES products(sku),
    source_system TEXT NOT NULL DEFAULT '',
    alias_unit    TEXT NOT NULL DEFAULT 'base' CHECK (alias_unit IN ('set', 'piece', 'base')),
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'confirmed', 'rejected')),
    note          TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (raw_code, source_system)
);
CREATE INDEX IF NOT EXISTS idx_sku_mapping_sku ON sku_mapping(sku);

-- 10. Import Review Queue (optional I6: unmatched names, non-integer set fractions, unconfirmed sets)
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
```

---

## 4. Non-Destructive Migration of Legacy `food` Object

- Preserve `FoodRecord`, `FOOD_SCHEMA`, `configs/pos_food_rules.yaml`, `pos_sales_adapter.py`, and `data/processed/real_sales_2023_2025/food.parquet` intact on disk (marked legacy for Phase 2 reference).
- Milestone I1 introduces **`configs/product_classification.yaml`** (config-driven brands, SKU prefixes, Chinese labels, categories, UoM rules, all 16 confirmed merges, and all 3 `佐不凡` box-vs-bottle set products).
- `seed_draft_catalog_from_pos()` reads the raw POS exports (PII-stripped), assigns stable system SKUs (`TW-xxxx`, `ZBF-xxxx`, `WP-xxxx`, `HM-xxxx`, `SV-xxxx`), migrates homemade foods & condiments into normal tracked `products` SKUs (`is_inventory_tracked=1`), puts services into `products` with `is_inventory_tracked=0`, registers POS item names as `sku_mapping` aliases (`source_system='pos'`, with `alias_unit`), and emits a review workbook + summary report (including `"needs unit decision"` items and unconfirmed name-suggested `pieces_per_set` SKUs).

---

## 5. Architecture, Core Invariants & Data Flows

### 5.1 Strict Module Boundaries
- Zero `streamlit` or `plotly` imports inside `src/replenish/`.
- IMS modules (`storage/sqlite_store.py`, `domain/units.py`, `services/product_service.py`, `inventory_service.py`, `sales_service.py`, `stocktake_service.py`, `po_service.py`, `dashboard_service.py`) **never import** `replenish.forecasting` or `replenish.evaluation` and pass all tests with zero forecast artifacts present.

### 5.2 Key Transaction & Correctness Rules (Amendments A–I)
1. **Product Locking & Re-Base (Amendment B — updated after I1 review):**
   - Weight/volume units (`斤`, `kg`, `g`, `ml`, `L`, `升`) strictly require `pieces_per_set == 1` — rejected immediately in `create_product()`, `update_product()`, and `rebase_product_units()`.
   - `pieces_per_set_confirmed = 1` is **required** before a SKU's first stock movement (including opening stocktake).
   - Once a SKU has **any** transaction record (`inventory_ledger`, `sales`, `purchase_orders`, or `stocktake_lines` including drafts), `sku`, `pieces_per_set`, and `unit_of_measure` are **locked** against direct editing.
   - Changing them later requires calling explicit **`rebase_product_units(...)`** with explicit target quantities for **both `sellable` and `damaged`** stock (`new_sellable_base_qty`, `new_damaged_base_qty` — no automatic quantity inference) plus a required non-empty `note`. In ONE atomic transaction, it updates the product definition and posts a separate traceable `manual_adjustment` entry in `inventory_ledger` for each `stock_status` whose quantity changed.
2. **Void Order (Amendment A):**
   - `void_order(order_ref, void_reason)` executes in **ONE SQLite transaction**:
     1. Posts a reversing ledger entry (`quantity_change = -original_delta`, `ref_id = order_ref`, `note = f"VOID: {void_reason}"`) for every ledger entry linked to `order_ref`.
     2. Sets `sales.voided_at = now_local()` and `sales.void_reason = void_reason` on all `sales` rows of `order_ref`.
   - Voided `sales` rows are excluded from all reports and future Phase 2 training. Standalone ledger reversals (`reverse_ledger_event`) are permitted **only** for non-sales movements (`receipt`, `manual_adjustment`, `damaged_writeoff`, `stocktake_adjustment`).
3. **Pricing & Exchange Money (Amendment F + Small Fixes):**
   - `sales.line_total` is authoritative (`0.0` for gifts).
   - Store `entered_unit_price` and `display_unit` (`'set'` | `'piece'` | `'base'`). Default single-piece price = `products.default_piece_price` if set (e.g. ¥25 for `佐不凡`), else `round(products.price / pieces_per_set, 2)`, editable.
   - Exchanges: return line records refund amount (`line_total`), replacement line records replacement price (`line_total`); difference (`replacement.line_total - return.line_total`) = net paid by or refunded to the customer.
4. **In-Store Breakage (Confirmed Q3):**
   - "Mark damaged" posts **paired ledger entries** sharing one `ref_id`: `sellable: -qty_base` + `damaged: +qty_base` (`reason='manual_adjustment'`).
   - `damaged_writeoff` deducts strictly from `stock_status = 'damaged'`.
5. **Stocktake Correctness (Amendment D + Go-Live Rule):**
   - Variance = `counted_base_qty - ledger_sum(as_of = stocktakes.count_timestamp)` (NEVER posting time!).
   - A partial stocktake adjusts **only** the counted lines; uncounted SKUs are never zeroed.
   - Only **one** opening stocktake per store (enforced by partial unique index); a SKU's `opening_balance` must be its **first** ledger entry (rejected if any prior ledger entry exists).
   - **Post-opening cycle stocktake rule (C35):** Cycle stocktakes (I4) **MUST accept active, tracked, confirmed SKUs that have no prior ledger entries** (`system_base_qty = 0`), so any SKU confirmed after the opening stocktake receives its starting stock cleanly via a cycle stocktake.

---

## 6. Manual Entry UX & Streamlit Prototype Pages (Milestone I5)

- **Landing Page (`app/Home.py`) = Sales Entry** (Confirmed Q5): fast search by name, SKU, barcode text, or confirmed alias; multi-line order builder; transaction type (`sale` / `gift` / `return` resalable or damaged / `exchange`); whole set vs. single piece toggle (showing e.g. `1 盒 = 4 瓶` or `1 套 = 4 件`); optional price (default piece price auto-computed, editable; `0` for gifts) & free-form discount; pre-save validation (blocks unconfirmed `pieces_per_set`, unknown SKU, decimals on count SKUs; negative stock warns and saves only with explicit checkbox + non-empty `note`); **void order** button; immediate refreshed stock display (`X 套 + Y 件` / `X 盒 + Y 瓶`).
- **Sidebar Pages:**
  1. `1_Dashboard.py` — First sidebar page: KPI cards (Out of Stock, Low Stock vs. manual thresholds, Damaged Stock, Today's Transactions), stock by brand/category (Chinese labels: `特百惠`, `佐不凡`, `蜗品`, `自制食品`, `服务`) displayed as sets + pieces, recent movements, on-demand DB Backup button.
  2. `2_Products.py` — Catalog CRUD, brand/category filters, confirm suggested `pieces_per_set`, explicit **Re-Base Units** action for locked SKUs, Excel import, `sku_mapping` (`pending`/`confirmed`/`rejected`) review queue, manual low-stock thresholds.
  3. `3_Stock_and_Movements.py` — Current `sellable` & `damaged` stock table (Excel export), append-only movement history (with `expiry_date`, `ref_id`, `note`), standalone reversing entry for non-sales movements.
  4. `4_Stocktake.py` — Opening & partial/full cycle stocktake (count timestamp, whole sets + loose pieces, optional `expiry_date`, as-of variance preview, atomic post).
  5. `5_Other_Transactions.py` — Manual inbound receipt (optional `expiry_date`), Mark Sellable Damaged (paired entries), Damaged Write-Off, Manual Adjustment.
  6. `6_Purchase_Orders.py` — Create PO (sets or pieces → integer base units), partial & full receipts (optional `expiry_date`, `ref_id=po_id`).

---

## 7. Milestones, Deliverables & Minimum Acceptance Criteria

| Milestone | Scope | Key Acceptance Tests |
| :--- | :--- | :--- |
| **I1** | Product master + SQLite schema (integer base units, mandatory append-only triggers, `REPLENISH_DB_PATH`, `sqlite3` backup API w/ keep-30) + `configs/product_classification.yaml` + `domain/units.py` (integer milli-units + `Asia/Shanghai` time + `"X 盒 + Y 瓶"` / `"X 套 + Y 件"`) + `services/product_service.py` (stable prefixed SKUs, lock & re-base, `sku_mapping` w/ `alias_unit`, POS draft catalog seeding + 16 merges + 3 `佐不凡` box/bottle sets + fractional `"needs unit decision"` list) + `blank_received_policy="gift"` (non-provisional) & scoped `-1` fix. | - Mandatory `BEFORE UPDATE`/`BEFORE DELETE` triggers on `inventory_ledger` abort both.<br>- `sqlite3` backup produces a readable SQLite copy and prunes beyond 30.<br>- Locking `pieces_per_set`/`unit_of_measure` after first ledger entry + explicit `rebase_product_units` converting adjustment.<br>- `1.4 - 0.3 - 1.1` 斤 (`1400 - 300 - 1100`) leaves exact `0`.<br>- `小鲜侣` 1 bottle from 1 box shows `"0 盒 + 3 瓶"`; `alias_unit='piece'` → 1, `'set'` → 4.<br>- Seeded draft catalog applies all 16 merges, 3 `佐不凡` sets, flags `"needs unit decision"` and unconfirmed `pieces_per_set`. |
| **I2** | Opening stocktake import (`opening_balance` must be SKU's first entry; 1 opening per store; blocks unconfirmed `pieces_per_set`; optional `expiry_date`) + `domain/inventory.py` & `services/inventory_service.py` (sellable vs. damaged stock queries, formatted display, movement history). | - Opening stocktake rejects unconfirmed `pieces_per_set` and second opening per store.<br>- Decimals rejected for count/set SKUs and accepted (integer milli-units) for weight/volume.<br>- `expiry_date` stored & visible on inbound movements (nullable). |
| **I3** | `services/sales_service.py` + transaction ops in `inventory_service.py`: atomic multi-line manual `sale`, `gift` (`gift_out`, 0 revenue), resalable vs. `damaged` `return`, linked 2-entry `exchange` (with refund/replacement amounts), **void order** (atomic reversing ledger + `sales.voided_at`/`void_reason`), negative-stock warning requiring confirmation + note, Mark Damaged paired entries, `damaged_writeoff`, manual receipt/adjustment, standalone non-sales reversal. | - Selling 1 piece of 3-piece set 3× leaves exact `0 套 + 0 件`; 4-piece set w/ 1 sold shows `"0 套 + 3 件"`.<br>- `1.4 - 0.3 - 1.1` 斤 leaves exact `0` (out of stock).<br>- Manual sale atomic (sales + ledger together or neither).<br>- Void order restores both stock and active sales to pre-order state.<br>- Gift reduces stock with `0` revenue; exchange creates 2 linked entries; damaged return never increases sellable stock; Mark Damaged moves sellable → damaged. |
| **I4** | `services/stocktake_service.py` (variance AS OF `count_timestamp`, partial stocktake never zeroes uncounted SKUs, optional `expiry_date`) + `services/po_service.py` (entry in sets/pieces → integer base units, partial/full receipts posting `receipt` ledger w/ `ref_id=po_id`). | - As-of count-timestamp variance ignores movements posted AFTER `count_timestamp`.<br>- Partial stocktake leaves uncounted SKUs untouched.<br>- Partial PO receipts transition `open` → `partially_received` → `received` and update stock accurately. |
| **I5** | `services/dashboard_service.py` + 7 thin Streamlit pages (`app/Home.py` = Sales Entry; `1_Dashboard.py` first sidebar page; Chinese labels; daily auto-backup on app start + on-demand backup). | - Runs end-to-end with zero forecast artifacts present; zero `streamlit`/`plotly` imports in `src/replenish/`; IMS never imports `forecasting`/`evaluation`. |
| **I6** *(Optional — only on request after I5)* | Post-cutoff idempotent POS import (`import_batches` hash guard, scoped `-1` rule on order `1007137`, `alias_unit` lookup, `round(qty × pieces_per_set)` tolerance check routing `0.5 × 3 = 1.5` and unmatched names to `import_review_queue`). | - Re-importing same POS file changes nothing.<br>- `alias_unit='piece'` deducts 1 piece, `'set'` deducts 4 pieces.<br>- Order `1007137` → `0` w/ audit note; 52 `'退货'` rows stay returns. |

### Minimum Acceptance Criteria Checklist (All Automated in Part B)
- [ ] Stock = exact sum of `inventory_ledger` after every transaction type.
- [ ] Selling 1 piece of a 3-piece set three times leaves exact `0 套 + 0 件` (no rounding leftovers).
- [ ] A 4-piece set with 1 piece sold shows `"0 套 + 3 件"`; selling 1 bottle from 1 box of `小鲜侣` shows `"0 盒 + 3 瓶"`.
- [ ] Weight arithmetic `1.4 - 0.3 - 1.1` 斤 leaves exact `0` (integer milli-units) and shows out of stock.
- [ ] Decimals rejected for count/set SKUs and accepted for weight/volume units.
- [ ] Manual sale writes `sales` + `inventory_ledger` atomically (together or not at all).
- [ ] Void order atomically posts reversing ledger entries AND sets `sales.voided_at`/`void_reason`, returning both stock and reports to pre-order state.
- [ ] `pieces_per_set_confirmed = 1` required before first stock movement; `pieces_per_set` and `unit_of_measure` locked after first ledger entry (changeable only via explicit re-base adjustment).
- [ ] Gift reduces stock (`gift_out`) with `0` revenue; exchange creates 2 linked entries; damaged return never increases `sellable` stock; Mark Damaged moves `sellable` → `damaged`.
- [ ] Stocktake variance computed AS OF `count_timestamp`; partial stocktake never zeroes uncounted SKUs; only one opening stocktake per store and `opening_balance` must be SKU's first entry.
- [ ] `expiry_date` stored & shown on inbound movements and may be empty; timestamps use `Asia/Shanghai` (`+08:00`) local time.
- [ ] Mandatory SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers on `inventory_ledger` fail both `UPDATE` and `DELETE`.
- [ ] `sqlite3` backup API creates a readable copy under `data/backups/` and retains last 30.
- [ ] `sku_mapping` `alias_unit='piece'` deducts 1 piece and `'set'` deducts `pieces_per_set` pieces.
- [ ] Re-importing the same file changes nothing *(I6)*.
- [ ] IMS runs and all tests pass with no forecast artifacts present and zero imports of `forecasting` / `evaluation`.
