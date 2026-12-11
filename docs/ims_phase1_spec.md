# Phase 1 Specification — Inventory Management System (IMS)

> **Status:** Part A Design & Specification (awaiting user approval before implementing Milestone I1).
> **Scope Change (2026-12-11):** Phase 1 now prioritizes a working **Inventory Management System (IMS)** backed by SQLite and a thin Streamlit UI, with **manual entry as the primary channel**. Forecasting, ML training, automated statistical replenishment, and mobile barcode scanning are **Deferred to Phase 2** (all existing Step 2 code, tests, docs, and processed data are preserved intact).

---

## 1. Objectives, Scope & Non-Goals

### 1.1 Phase 1 Objectives
1. Maintain an accurate, auditable **product catalog** across all brands carried by the store (Tupperware, 佐不凡, 蜗品, store homemade foods, and non-tracked services) using config-driven brand/category rules.
2. Establish authoritative **opening stock** from a physical stocktake (never derived from 2023–2025 POS sales).
3. Record every inventory movement as an **append-only ledger entry** (`inventory_ledger`) with full traceability (manual sales, gifts, resalable & damaged returns, linked exchanges, PO receipts, stocktake adjustments, damaged write-offs, and manual adjustments).
4. Support **set splitting (`拆套散卖`)** accurately by storing stock internally as an **integer number of pieces** for count/set SKUs (zero floating-point drift: selling 1 piece of a 3-piece set three times leaves exactly `0 套 + 0 件`), while supporting decimal quantities strictly for weight/volume units of measure (`斤`, `kg`, `g`, `ml`, `L`).
5. Record every manual sale atomically into **both `sales` and `inventory_ledger`** in a single SQLite transaction so clean transaction history accumulates automatically for Phase 2 forecasting.
6. Provide a fast, low-friction **Streamlit IMS UI** centered on **Manual Sales Entry** (top priority), plus Dashboard, Products, Stock & Movements, Stocktake, Other Transactions, and Purchase Orders.

### 1.2 Explicit Non-Goals (Do Not Overengineer in Phase 1)
- No user authentication, login, or role-based access control.
- No multi-warehouse / inter-store transfer workflows.
- No approval workflow engines or complex damaged-goods RMA pipelines.
- No mobile barcode scanning or offline sync (Flutter app is Phase 2 Deferred; optional text barcode search in Streamlit uses existing `product_barcodes`).
- No lot-level FIFO allocation or automated expiry alerts (`expiry_date` is stored on inbound movements and displayed in movement history only).
- No automatic merging of duplicate SKU names (kept in a manual review queue).
- No auto-creation of component SKUs for split sets (which specific piece was sold is not tracked).
- No forecasting, ML training, promo uplift, discount bands, or statistical safety-stock calculations in IMS services.

---

## 2. Store-Owner Data Requirements

To initialize the IMS for live store operations, the store owner must supply the following inputs (using updated Excel templates or direct entry in the Streamlit UI):

| Input | Priority | Required Fields | Optional / Later Fields | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **1. Product Master (`products`)** | **Required (I1)** | `sku`, `name`, `brand`, `category`, `unit_of_measure`, `pieces_per_set` (int, default `1`), `is_inventory_tracked`, `status` | `spec`, `cost`, `price`, `pack_size`, `moq`, `lead_time_days`, `barcodes` (`product_barcodes`) | `pieces_per_set` may be pre-suggested from names (`4件套`, `（2）`, `（6）`) with `pieces_per_set_confirmed = False` until owner confirms. Services (`加工费`, `预存`, `盲盒`, `补差`) get `is_inventory_tracked = False`. Homemade foods get normal SKUs with `is_inventory_tracked = True` and weight/count UoM set by owner. |
| **2. Brand & Category Config (`configs/product_classification.yaml`)** | **Required (I1)** | Config rules mapping brands/categories/UoM/tracked flags | Future brands/categories | Confirmed rules: `小鲜侣` & similar condiments → `brand: 佐不凡`, `category: condiment`; `浴巾` → `brand: 蜗品`; `营养品` → `brand: Tupperware`; homemade foods → `is_inventory_tracked: true`; services → `is_inventory_tracked: false`. Stored in YAML config, never hardcoded in Python. |
| **3. Physical Opening Stocktake** | **Required (I2)** | `store_id`, `sku`, `count_date`, counted `whole_sets` + `loose_pieces` (for set SKUs) or `counted_qty` (for single/weight SKUs) | `expiry_date` (`YYYY-MM-DD`, optional), `damaged_qty` (if damaged items exist at opening), `note` | **Authoritative stock starting point.** Never derive current stock from 2023–2025 POS sales. |
| **4. Low-Stock Thresholds (`stock_thresholds`)** | Optional (I5) | `store_id`, `sku`, `low_stock_qty` (in base unit, e.g., pieces or 斤) | Per-SKU; can be added/edited anytime in UI | Replaces deferred statistical ROP for Phase 1 dashboard alerts. |
| **5. Open Purchase Orders (`purchase_orders`)** | Optional (I4) | `po_id`, `store_id`, `sku`, `quantity` (base unit or sets), `order_date`, `expected_arrival_date` | `received_qty`, `status`, `note` | Supports partial receipts (`open` → `partially_received` → `received`). |

---

## 3. Database Schema (SQLite, 1:1 PostgreSQL-Compatible)

- **Engine:** Python standard-library `sqlite3` (zero new dependencies).
- **Connection Settings:** `PRAGMA foreign_keys = ON;`, `PRAGMA journal_mode = WAL;`.
- **Database Path:** Configured via `paths.db_path` in `configs/default.yaml` (default `data/ims.db`), overridable via environment variable **`REPLENISH_DB_PATH`**. Add `*.db`, `*.db-wal`, `*.db-shm`, `*.sqlite*` to `.gitignore` so live store databases are never committed.
- **SQLite → PostgreSQL 1:1 Mapping:**
  - `TEXT` → `TEXT` / `VARCHAR`
  - `INTEGER` (0/1 booleans) → `BOOLEAN`
  - `INTEGER` (piece counts) → `INTEGER` / `BIGINT`
  - `REAL` (prices, weights) → `NUMERIC(14, 4)`
  - `TEXT` ISO-8601 dates (`YYYY-MM-DD`) & timestamps (`YYYY-MM-DDTHH:MM:SSZ`) → `DATE` & `TIMESTAMPTZ`

### 3.1 Base-Unit Representation Rule (Critical Invariant)
- Every `is_inventory_tracked = 1` product has a `unit_of_measure` classified into one of two modes:
  - **Count / Set units** (e.g., `套`, `件`, `个`, `瓶`, `盒`, `袋`, `支`, `把`, `台`, `组`):
    - Stock in `inventory_ledger.quantity_change` is **always stored in integer pieces** (`pieces_per_set = 1` for single items; `pieces_per_set = k > 1` for k-piece sets).
    - **Decimal quantities are strictly rejected** at the service & validation boundary.
    - **Set display formatting:** For `pieces_per_set = k > 1` and balance `P` pieces:
      - If `P >= 0`: `sets, loose = divmod(P, k)` → `f"{sets} 套 + {loose} 件"` (e.g., `k=4`, `1` piece sold from `1` set → `P=3` → `"0 套 + 3 件"`; `k=3`, `1` piece sold 3 times from `1` set → `P=0` → `"0 套 + 0 件"`).
      - If `P < 0`: `sets, loose = divmod(abs(P), k)` → `f"-({sets} 套 + {loose} 件)"` (clear negative warning display).
  - **Weight / Volume units** (`斤`, `kg`, `g`, `ml`, `L`):
    - `pieces_per_set` must be `1`.
    - Positive decimal quantities (e.g., `0.3`, `1.4`, `2.8`) are accepted and stored as `REAL` (rounded cleanly to 4 decimal places).

### 3.2 SQLite DDL (Minimal Extensions to Existing Unified Schema)

```sql
-- 1. Products (extends existing unified `products` table; keeps all Phase 2 columns)
CREATE TABLE IF NOT EXISTS products (
    sku                      TEXT PRIMARY KEY,
    name                     TEXT NOT NULL,
    brand                    TEXT NOT NULL DEFAULT 'Unknown',
    category                 TEXT NOT NULL DEFAULT 'Uncategorized',
    spec                     TEXT,
    unit_of_measure          TEXT NOT NULL DEFAULT '个',
    pieces_per_set           INTEGER NOT NULL DEFAULT 1 CHECK (pieces_per_set >= 1),
    pieces_per_set_confirmed INTEGER NOT NULL DEFAULT 1 CHECK (pieces_per_set_confirmed IN (0, 1)),
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'inactive', 'discontinued')),
    is_inventory_tracked     INTEGER NOT NULL DEFAULT 1 CHECK (is_inventory_tracked IN (0, 1)),
    -- Existing unified columns preserved for Phase 2 compatibility:
    cost                     REAL CHECK (cost IS NULL OR cost >= 0),
    price                    REAL NOT NULL DEFAULT 0 CHECK (price >= 0),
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
    created_at               TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at               TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- 2. Product Barcodes (preserved as-is; optional in Phase 1, used for text lookup & Phase 2 mobile scan)
CREATE TABLE IF NOT EXISTS product_barcodes (
    barcode      TEXT PRIMARY KEY,
    sku          TEXT NOT NULL REFERENCES products(sku),
    is_primary   INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_product_barcodes_sku ON product_barcodes(sku);

-- 3. Import Batches (idempotency & traceability for file imports and optional I6 POS imports)
CREATE TABLE IF NOT EXISTS import_batches (
    batch_id     TEXT PRIMARY KEY,
    source_type  TEXT NOT NULL,          -- 'products' | 'opening_stocktake' | 'pos_export' | 'purchase_orders'
    file_name    TEXT NOT NULL,
    file_hash    TEXT NOT NULL UNIQUE,   -- SHA-256 of file content; prevents double-posting
    cutoff_date  TEXT,                   -- YYYY-MM-DD (opening stocktake cutoff for I6)
    row_count    INTEGER NOT NULL DEFAULT 0,
    posted_count INTEGER NOT NULL DEFAULT 0,
    queued_count INTEGER NOT NULL DEFAULT 0,
    imported_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    note         TEXT
);

-- 4. Inventory Ledger (STRICTLY APPEND-ONLY: no UPDATE or DELETE methods/paths in repository or services)
--    Corrections are always posted as reversing entries referencing the original event_id in ref_id/note.
CREATE TABLE IF NOT EXISTS inventory_ledger (
    event_id        TEXT PRIMARY KEY,
    timestamp       TEXT NOT NULL,       -- ISO-8601 UTC/local timestamp
    store_id        TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku             TEXT NOT NULL REFERENCES products(sku),
    quantity_change REAL NOT NULL CHECK (quantity_change != 0),
    reason          TEXT NOT NULL CHECK (reason IN (
                        'opening_balance', 'receipt', 'sale', 'return',
                        'stocktake_adjustment', 'disassembly', 'assembly',
                        'gift_out', 'damaged_writeoff', 'manual_adjustment'
                    )),
    stock_status    TEXT NOT NULL DEFAULT 'sellable'
                    CHECK (stock_status IN ('sellable', 'damaged')),
    expiry_date     TEXT,                -- YYYY-MM-DD nullable; allowed on inbound movements only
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

-- 5. Sales (written atomically alongside inventory_ledger in ONE SQLite transaction on manual entry;
--    accumulates clean history for Phase 2 forecasting)
CREATE TABLE IF NOT EXISTS sales (
    sale_id          TEXT PRIMARY KEY,
    date             TEXT NOT NULL,      -- YYYY-MM-DD
    timestamp        TEXT NOT NULL,
    order_ref        TEXT NOT NULL,      -- groups multi-line manual orders
    exchange_ref     TEXT,               -- shared reference linking return + replacement lines of an exchange
    store_id         TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku              TEXT NOT NULL REFERENCES products(sku),
    quantity         REAL NOT NULL CHECK (quantity >= 0), -- stored in product base unit (pieces or weight)
    display_unit     TEXT NOT NULL DEFAULT 'base',        -- 'set' | 'piece' | 'base' (original entry mode)
    unit_price       REAL NOT NULL DEFAULT 0 CHECK (unit_price >= 0), -- price per entered/base unit (0 for gifts)
    line_total       REAL NOT NULL DEFAULT 0 CHECK (line_total >= 0), -- total revenue (0 for gifts)
    discount_rate    REAL CHECK (discount_rate IS NULL OR (discount_rate >= 0 AND discount_rate <= 1)),
    discount_raw     TEXT,               -- preserves owner's free-form discount text (e.g. '8.5折', '-20')
    is_return        INTEGER NOT NULL DEFAULT 0 CHECK (is_return IN (0, 1)),
    is_resalable     INTEGER NOT NULL DEFAULT 0 CHECK (is_resalable IN (0, 1)),
    is_gift          INTEGER NOT NULL DEFAULT 0 CHECK (is_gift IN (0, 1)),
    is_unpriced      INTEGER NOT NULL DEFAULT 0 CHECK (is_unpriced IN (0, 1)),
    is_bulk_order    INTEGER NOT NULL DEFAULT 0 CHECK (is_bulk_order IN (0, 1)),
    promo_id         TEXT,
    source           TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'import', 'system')),
    import_batch_id  TEXT REFERENCES import_batches(batch_id),
    note             TEXT
);
CREATE INDEX IF NOT EXISTS idx_sales_store_sku_date ON sales(store_id, sku, date);
CREATE INDEX IF NOT EXISTS idx_sales_order_ref ON sales(order_ref);
CREATE INDEX IF NOT EXISTS idx_sales_exchange_ref ON sales(exchange_ref);

-- 6. Stocktake Sessions & Lines
CREATE TABLE IF NOT EXISTS stocktakes (
    stocktake_id   TEXT PRIMARY KEY,
    store_id       TEXT NOT NULL DEFAULT 'MAIN_STORE',
    stocktake_type TEXT NOT NULL DEFAULT 'cycle' CHECK (stocktake_type IN ('opening', 'cycle')),
    count_date     TEXT NOT NULL,        -- YYYY-MM-DD
    status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted', 'cancelled')),
    operator       TEXT,
    note           TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    posted_at      TEXT
);

CREATE TABLE IF NOT EXISTS stocktake_lines (
    line_id             TEXT PRIMARY KEY,
    stocktake_id        TEXT NOT NULL REFERENCES stocktakes(stocktake_id),
    sku                 TEXT NOT NULL REFERENCES products(sku),
    stock_status        TEXT NOT NULL DEFAULT 'sellable' CHECK (stock_status IN ('sellable', 'damaged')),
    counted_sets        INTEGER,         -- optional helper display for set products (whole sets counted)
    counted_loose       REAL,            -- loose pieces (int) or raw weight/volume (decimal)
    counted_base_qty    REAL NOT NULL CHECK (counted_base_qty >= 0),
    system_base_qty     REAL NOT NULL,   -- snapshot of ledger sum at posting time (0 for opening)
    variance_base_qty   REAL NOT NULL,   -- counted_base_qty - system_base_qty
    expiry_date         TEXT,            -- YYYY-MM-DD nullable (copied to inbound ledger entry if posted)
    ledger_event_id     TEXT REFERENCES inventory_ledger(event_id),
    note                TEXT,
    UNIQUE (stocktake_id, sku, stock_status)
);

-- 7. Purchase Orders (extends unified `purchase_orders` with partial receipts)
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_id                 TEXT PRIMARY KEY,
    store_id              TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku                   TEXT NOT NULL REFERENCES products(sku),
    quantity              REAL NOT NULL CHECK (quantity > 0),       -- ordered qty in base unit
    received_qty          REAL NOT NULL DEFAULT 0 CHECK (received_qty >= 0),
    order_date            TEXT NOT NULL,                            -- YYYY-MM-DD
    expected_arrival_date TEXT NOT NULL,                            -- YYYY-MM-DD
    actual_arrival_date   TEXT,                                     -- set when fully received
    status                TEXT NOT NULL DEFAULT 'open'
                          CHECK (status IN ('open', 'partially_received', 'received', 'cancelled')),
    note                  TEXT,
    is_synthetic          INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_po_store_sku_status ON purchase_orders(store_id, sku, status);

-- 8. Manual Low-Stock Thresholds (owner-configured)
CREATE TABLE IF NOT EXISTS stock_thresholds (
    store_id      TEXT NOT NULL DEFAULT 'MAIN_STORE',
    sku           TEXT NOT NULL REFERENCES products(sku),
    low_stock_qty REAL NOT NULL CHECK (low_stock_qty >= 0), -- in base unit (pieces or weight)
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (store_id, sku)
);

-- 9. SKU Mapping (review queue; NEVER auto-merged unless status = 'confirmed')
CREATE TABLE IF NOT EXISTS sku_mapping (
    raw_code      TEXT NOT NULL,
    sku           TEXT NOT NULL REFERENCES products(sku),
    source_system TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'confirmed', 'rejected')),
    note          TEXT,
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (raw_code, source_system)
);

-- 10. Optional Import Review Queue (used by I6 POS import for unmatched names & non-integer set fractions)
CREATE TABLE IF NOT EXISTS import_review_queue (
    review_id       TEXT PRIMARY KEY,
    import_batch_id TEXT NOT NULL REFERENCES import_batches(batch_id),
    raw_date        TEXT NOT NULL,
    raw_order_id    TEXT,
    raw_item_name   TEXT NOT NULL,
    raw_qty         REAL,
    reason_code     TEXT NOT NULL,       -- 'unmatched_sku' | 'non_integer_set_fraction' | 'unconfirmed_pieces_per_set'
    details         TEXT,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved', 'ignored')),
    resolved_at     TEXT
);
```

**Append-Only Enforcement on `inventory_ledger`:**
- No `UPDATE` or `DELETE` SQL statement is ever issued against `inventory_ledger` anywhere in the codebase.
- Optionally add SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers raising `ABORT('inventory_ledger is append-only')` so even accidental manual SQL calls cannot mutate history!

---

## 4. Migration Plan for the Existing `food` Object (Non-Destructive)

### Why the Conflict Exists
- In Step 2b, non-Tupperware homemade foods (`红枣核桃糕`, `秋梨膏`, `酱黄瓜`, `怪味花生`, `太妃糖`, `牛轧糖`, etc.) and condiments (`小鲜侣`, `菌菇调味汁`, `酱油心生`) were placed into a separate `food` object (`FoodRecord` / `FOOD_SCHEMA` / `food.parquet`) **with no SKU**.
- The store owner has now **confirmed**:
  - `brand`, `category`, and `is_inventory_tracked` are independent product attributes.
  - Non-Tupperware items are **not** excluded from inventory management.
  - Homemade foods **are** inventory-tracked (`is_inventory_tracked = True`) with normal SKUs and owner-configured `unit_of_measure` (e.g., `斤`, `瓶`, `盒`).
  - Only store services (`加工费`, `预存`, `盲盒`, `补差`) have `is_inventory_tracked = False`.

### Non-Destructive Migration Design (Milestone I1)
1. **Preserve existing Step 2b code & data:** Keep `FoodRecord`, `FOOD_SCHEMA`, `pos_food_rules.yaml`, `pos_sales_adapter.py`, and `data/processed/real_sales_2023_2025/food.parquet` untouched on disk (add a deprecation note on `FoodRecord`/`FOOD_SCHEMA` for Phase 1 IMS). Do **not** delete any existing files or historical processed data.
2. **Introduce `configs/product_classification.yaml`:** Config-driven rules mapping:
   - Condiments (`小鲜侣`, `菌菇调味汁`, `酱油心生`, etc.) → `brand: "佐不凡"`, `category: "condiment"`, `is_inventory_tracked: true`, `unit_of_measure: "瓶"` (editable by owner).
   - Towels (`浴巾`, `蜗品浴巾`) → `brand: "蜗品"`, `category: "home_textile"`, `is_inventory_tracked: true`, `unit_of_measure: "条"`.
   - Nutrition products (`蛹虫草朝鲜蓟饮品`, `综合益生菌`, `多维营养蛋白粉`, `胶原蛋白肽`, `叶黄素酯饮品`, `双参双萃饮品`, `即食燕窝`, `代餐粉`, etc.) → `brand: "Tupperware"`, `category: "nutrition"`, `is_inventory_tracked: true`.
   - Homemade foods (`红枣核桃糕`, `秋梨膏`, `怪味花生`, `太妃糖`, `牛轧糖`, `土冰糖`, `小米酥`, `雪花酥`, `酱黄瓜`, `姜枣茶`, `贵妃醋`, etc.) → `brand: "Store Homemade"`, `category: "homemade_food"`, `is_inventory_tracked: true`, `unit_of_measure: "斤"` or `"瓶"` (flagged for owner confirmation in template).
   - Services (`加工费`, `盲盒`, `预存`, `补差`, `差价`) → `brand: "Store Service"`, `category: "service"`, `is_inventory_tracked: false`, `unit_of_measure: "次"`.
3. **One-time seed helper (`seed_products_from_pos_catalog`):** Can generate a draft `products_draft.xlsx` from existing `data/processed/real_sales_2023_2025/products.parquet` + `food.parquet` (applying `product_classification.yaml` + name-based `pieces_per_set` suggestions marked `pieces_per_set_confirmed = False`) for the store owner to review, confirm, and import into SQLite in Milestone I1.

---

## 5. Module Architecture, Independence & Data Flows

### 5.1 Module Layout & Strict Boundaries
- **Zero `streamlit` or `plotly` imports inside `src/replenish/`.**
- **Strict Phase 1 / Phase 2 Decoupling:** IMS modules (`src/replenish/ims/` or `src/replenish/storage/sqlite_store.py` + `src/replenish/services/ims_*.py`) **must NEVER import** `replenish.forecasting`, `replenish.evaluation`, or `replenish.replenishment`, and **must run and pass all tests with zero forecast artifacts present**.
- **Shared Core Reused:**
  - `src/replenish/config.py` (adds `paths.db_path` + `REPLENISH_DB_PATH` + `product_classification` path; updates `pos_import.blank_received_policy = "gift"`).
  - `src/replenish/domain/enums.py` (adds `MovementReason.GIFT_OUT`, `DAMAGED_WRITEOFF`, `MANUAL_ADJUSTMENT`; `POStatus.PARTIALLY_RECEIVED`; `StockStatus`, `ProductStatus`, `MappingStatus`, `RecordSource`).
  - `src/replenish/domain/inventory.py` (extended—not duplicated—with `stock_status`-aware `compute_on_hand_stock()`, integer-piece validation & `format_stock_display(pieces, pieces_per_set)` → `"X 套 + Y 件"`).
  - New IMS storage & services under `src/replenish/`:
    - `storage/sqlite_store.py` — SQLite connection manager, schema initialization, append-only `inventory_ledger` enforcement, atomic transaction helper (`transaction()` context manager).
    - `services/product_service.py` — product CRUD, template import, config-driven brand/category/set-size suggestion, fast search by name or barcode text, `sku_mapping` review queue.
    - `services/inventory_service.py` — current stock query (`sellable` & `damaged` separately, formatted as `X 套 + Y 件`), movement history query (showing `expiry_date`, `reason`, `ref_id`, `note`), opening stocktake import, manual receipt / damaged write-off / manual adjustment, reversing entry helper.
    - `services/sales_service.py` — atomic multi-line manual order entry (`sale`, `gift`, `return` resalable/damaged, `exchange` with 2 linked entries sharing `exchange_ref`), unit-mode conversion (`whole set` vs. `single pieces`), pre-save validation (unknown SKU, non-tracked SKU warning/behavior, negative stock warning requiring note).
    - `services/stocktake_service.py` — stocktake session creation, line entry (sets + loose pieces + optional `expiry_date`), variance calculation, atomic posting of `stocktake_adjustment` ledger entries.
    - `services/po_service.py` — PO creation, listing open/partial POs, partial/full receipt (atomically increments `received_qty`, updates `status`, posts `receipt` ledger entry with `ref_id=po_id` and optional `expiry_date`).
    - `services/dashboard_service.py` — stock summary by brand/category, out-of-stock list, low-stock list vs. `stock_thresholds`, recent movements.
    - *(Optional I6)* `services/pos_import_service.py` — post-cutoff idempotent POS import (`import_batches`), scoped `-1` shortage rule, set-fraction-to-pieces rounding with non-integer review queue.

### 5.2 Core Data Flows

```mermaid
flowchart LR
    UI["Streamlit IMS Pages (app/)"] --> SVC["IMS Services (src/replenish/services/)"]
    SVC --> INV["domain/inventory.py (piece math, UoM rules, ledger sum)"]
    SVC --> DB[("SQLite IMS DB\nREPLENISH_DB_PATH")]
    DB -. "Accumulated clean sales + products\n(Phase 2 Deferred)" .-> P2["Phase 2: Forecasting & Replenishment\n(Parquet outputs)"]
```

1. **Manual Sale (`sale`):**
   - Input: `store_id`, `date`, `order_ref`, lines `[(sku, entry_mode='set'|'piece'|'base', qty, unit_price, discount_raw/rate, note)]`.
   - Validation: SKU exists; if count/set unit, base qty must be positive integer; if `is_inventory_tracked = 1` and `sellable_on_hand - base_qty < 0`, return negative-stock warning requiring explicit confirmation + `note`.
   - Atomic SQLite transaction: inserts row into `sales` AND (if `is_inventory_tracked = 1`) appends `inventory_ledger` row (`quantity_change = -base_qty`, `reason = 'sale'`, `stock_status = 'sellable'`, `ref_id = order_ref`, `source = 'manual'`). If `is_inventory_tracked = 0` (service), inserts `sales` row only (no ledger movement). Rollback both on any error.
2. **Free Gift (`gift`):**
   - Atomic transaction: inserts `sales` row (`is_gift = 1`, `unit_price = 0`, `line_total = 0`) AND appends `inventory_ledger` (`quantity_change = -base_qty`, `reason = 'gift_out'`, `stock_status = 'sellable'`, `ref_id = order_ref`). Reduces stock with 0 revenue.
3. **Return (`return`):**
   - **Resalable return (`is_resalable = 1`):** Atomic transaction inserts `sales` (`is_return = 1`, `is_resalable = 1`) AND appends `inventory_ledger` (`quantity_change = +base_qty`, `reason = 'return'`, `stock_status = 'sellable'`).
   - **Damaged / non-resalable return (`is_resalable = 0`):** Atomic transaction inserts `sales` (`is_return = 1`, `is_resalable = 0`) AND appends `inventory_ledger` (`quantity_change = +base_qty`, `reason = 'return'`, `stock_status = 'damaged'`). **Never increases `sellable` stock.**
4. **Exchange (`exchange`):**
   - Generates a shared `exchange_ref` (e.g., `EXC-YYYYMMDD-xxxx`).
   - Single atomic transaction posts **two linked records**:
     1. Inbound return of original SKU (`sales` with `is_return = 1, exchange_ref` + `inventory_ledger` `+base_qty_orig`, `reason = 'return'`, `stock_status = 'sellable'` or `'damaged'`, `ref_id = exchange_ref`).
     2. Outbound replacement SKU (`sales` with `is_return = 0, exchange_ref` + `inventory_ledger` `-base_qty_repl`, `reason = 'sale'`, `stock_status = 'sellable'`, `ref_id = exchange_ref`).
5. **Inbound Receipt / Opening Stocktake / Cycle Stocktake / Write-Off / Manual Adjustment:**
   - Inbound (`opening_balance`, `receipt`, positive `stocktake_adjustment`, positive `manual_adjustment`): accepts optional `expiry_date` (`YYYY-MM-DD`).
   - Outbound (`sale`, `gift_out`, `damaged_writeoff`, negative adjustment): `expiry_date` is rejected/null.
   - `damaged_writeoff`: deducts from `stock_status = 'damaged'` (or optionally transfers `sellable -q` + `damaged +q` if marking an on-shelf item damaged via paired adjustment).
   - **PO Partial Receipt:** Validates `receipt_qty <= (po.quantity - po.received_qty)`; in one SQLite transaction increments `purchase_orders.received_qty`, sets `status = 'partially_received'` or `'received'` (+ `actual_arrival_date` when complete), and appends `inventory_ledger` (`+receipt_qty`, `reason = 'receipt'`, `stock_status = 'sellable'`, `expiry_date`, `ref_id = po_id`).
6. **Optional I6 Post-Cutoff POS Import:**
   - Computes SHA-256 of uploaded Excel; if `file_hash` already exists in `import_batches`, aborts cleanly as a no-op (zero double-posting).
   - Drops rows strictly on or before `cutoff_date` (opening stocktake date).
   - **Scoped `-1` rule:** If `数量 == -1` AND `订单状态 != '退货'` (specifically covering order `1007137`, `晶彩MAX水杯`), records `quantity = 0` (no ledger deduction), preserving original raw value (`-1`) and traceable note `"scoped_minus_one_shortage_zeroed"` in the audit/sales note. All rows with `订单状态 == '退货'` stay real returns.
   - **Set-fraction conversion:** For products with `pieces_per_set > 1` and fractional POS `qty`:
     - Computes `exact_pieces = qty * pieces_per_set`, `rounded = round(exact_pieces)`.
     - If `abs(exact_pieces - rounded) <= 0.05` (e.g. `0.33 * 3 = 0.99 → 1`, `0.5 * 2 = 1.0 → 1`, `0.25 * 4 = 1.0 → 1`) and `rounded >= 1`: posts `rounded` integer pieces.
     - Otherwise (e.g., `思丽康微波午餐3件套` sold as `0.5` → `1.5` pieces) OR if `pieces_per_set_confirmed == 0` OR SKU is unmatched (and no `status='confirmed'` `sku_mapping` exists): routes line into `import_review_queue` instead of posting!

---

## 6. Manual Entry UX & Streamlit Prototype Pages (Milestone I5)

Thin Streamlit multipage app (`app/`) calling **only** `replenish.services.*` (zero SQL or business logic in `app/`):

1. **`Sales Entry` (Primary Page — Top Priority / Landing Focus):**
   - Fast search box matching product `name`, `sku`, or `product_barcodes.barcode` (text lookup).
   - Multi-line order builder (add/remove multiple lines under one `order_ref`).
   - Transaction type selector per order or line: **`Sale`** | **`Gift (Free)`** | **`Return (Resalable / Damaged)`** | **`Exchange (Return + Replacement)`**.
   - For set products (`pieces_per_set > 1`), displays toggle **`Whole Set (套)`** vs **`Single Pieces (件)`** and live piece preview (e.g., `1 套 = 4 件`).
   - Optional unit price (pre-filled from `products.price`, editable; auto-locked to `0` for `Gift`) and optional free-form discount input (stored verbatim as `discount_raw` + parsed `discount_rate` if valid).
   - Pre-save validation:
     - Blocks unknown SKU or decimal entry on count-based SKUs.
     - Clearly indicates non-tracked services (`is_inventory_tracked = False` → saved to `sales`, no stock change).
     - If a line would drive sellable stock below `0`: shows a prominent **negative-stock warning** and requires an explicit confirmation checkbox + non-empty `note` before saving.
   - Immediately refreshes and displays updated on-hand stock (`X 套 + Y 件` or weight UoM) right after save.
2. **`Dashboard`:**
   - KPI summary cards: Total Tracked SKUs, **Out of Stock** (`sellable <= 0`), **Low Stock** (`0 < sellable <= low_stock_qty` vs. manual `stock_thresholds`), **Damaged Units On Hand**, Today's Transactions.
   - Stock breakdown table & simple chart by **brand** and **category** showing sets + loose pieces (`X 套 + Y 件`).
   - Recent stock movements feed (with `expiry_date`, `reason`, `ref_id`, `note`).
3. **`Products`:**
   - Filterable/searchable catalog by `brand`, `category`, `status`, `is_inventory_tracked`.
   - Create / edit products (`brand`, `category`, `spec`, `unit_of_measure`, `pieces_per_set`, confirm suggested `pieces_per_set`, `is_inventory_tracked`, `status`, `price`, `cost`, optional barcodes, manual `low_stock_qty` threshold).
   - Import products from Excel template (`products.xlsx`).
   - Unresolved duplicate SKU review queue (`sku_mapping` with `pending` / `confirmed` / `rejected` actions — never auto-merged).
4. **`Stock & Movements`:**
   - Current stock table showing `sellable` (formatted `X 套 + Y 件`) and `damaged` stock separately per SKU, exportable to Excel.
   - Filterable append-only movement history (`timestamp`, `sku`, `reason`, `stock_status`, `quantity_change`, `expiry_date`, `ref_id`, `source`, `note`) + one-click **Post Reversing Entry** (never edit/delete!).
5. **`Stocktake`:**
   - Start opening or cycle stocktake session (`count_date`).
   - Enter counted **whole sets + loose pieces** (for set SKUs) or decimal qty (for weight SKUs), plus optional `expiry_date` on inbound counts.
   - Preview system qty vs. counted qty variance before posting atomic `stocktake_adjustment` (or `opening_balance`) entries.
6. **`Other Transactions`:**
   - Manual inbound **Receipt** (with optional `expiry_date`), **Damaged Write-Off**, and **Manual Adjustment** (inbound allows optional `expiry_date`; requires `note`).
7. **`Purchase Orders`:**
   - Create PO, view `open` / `partially_received` / `received` / `cancelled` POs, and record **partial or full receipts** (with optional `expiry_date`, auto-posting `receipt` ledger entry with `ref_id = po_id`).

---

## 7. Milestones, Deliverables & Acceptance Criteria (Part B)

Implement strictly in order **I1 → I5** (build **I6 only if requested after I5**), one milestone at a time, with `pytest` + `ruff` passing and `HANDOVER.md` updated after each milestone.

| Milestone | Deliverables | Key Tests & Acceptance Criteria |
| :--- | :--- | :--- |
| **I1: Product Master & SQLite Schema** | `storage/sqlite_store.py` (DDL + append-only triggers + `REPLENISH_DB_PATH`), `.gitignore` update (`*.db`), `configs/product_classification.yaml`, `config.py` + `default.yaml` updates (`db_path`, `blank_received_policy="gift"` non-provisional), updated `enums.py` / `schemas.py` / `templates.py`, `services/product_service.py`, legacy `food` draft migration helper. | - SQLite DB initializes cleanly at `REPLENISH_DB_PATH`.<br>- Brand/category rules loaded strictly from config (`佐不凡/condiment`, `蜗品`, `Tupperware`, homemade foods `is_inventory_tracked=True`, services `is_inventory_tracked=False`).<br>- Set names (`4件套`, `（2）`, `（6）`) pre-fill `pieces_per_set` with `pieces_per_set_confirmed=False`.<br>- `sku_mapping` defaults to `pending` and never auto-merges.<br>- `inventory_ledger` rejects `UPDATE`/`DELETE`. |
| **I2: Opening Stocktake & Stock Queries** | Extend `domain/inventory.py` (`stock_status`-aware `compute_on_hand_stock`, integer-piece vs. weight UoM validator, `format_stock_display`), `services/inventory_service.py` (opening stocktake import w/ sets + loose pieces + optional `expiry_date`, current stock query, movement history query). | - Opening stocktake posts `opening_balance` entries with optional `expiry_date` (nullable).<br>- Stock = sum of ledger after every movement.<br>- `sellable` and `damaged` stock tracked separately.<br>- Decimals rejected for count/set SKUs and accepted for weight/volume SKUs.<br>- `expiry_date` stored and visible in movement history (and allowed to be empty). |
| **I3: Transaction Services** | `services/sales_service.py` (multi-line manual order: `sale`, `gift`, `return` resalable/damaged, `exchange` 2 linked entries; whole set vs. pieces; negative-stock warning/note), receipt / damaged write-off / manual adjustment / reversing entry in `inventory_service.py`. | - Selling 1 piece of a 3-piece set three times from 1 set leaves **exact `0 套 + 0 件`** (0 pieces, zero float drift).<br>- A 4-piece set with 1 piece sold displays **`"0 套 + 3 件"`**.<br>- Manual sale writes `sales` AND `inventory_ledger` atomically (both succeed or both roll back).<br>- Gift reduces stock (`gift_out`) with `0` revenue.<br>- Exchange creates 2 linked entries sharing `exchange_ref`.<br>- Damaged return (`is_resalable=False`) posts to `damaged` and **never increases `sellable` stock**.<br>- Non-tracked service records sale without touching ledger.<br>- No update/delete path exists on `inventory_ledger`. |
| **I4: Stocktake Sessions & Purchase Orders** | `services/stocktake_service.py` (draft → count whole sets + loose pieces + optional `expiry_date` → post variance `stocktake_adjustment`) and `services/po_service.py` (PO CRUD, partial & full receipts posting `receipt` ledger entries with `ref_id=po_id` and optional `expiry_date`). | - Stocktake computes exact base-unit variance against ledger sum and posts `stocktake_adjustment` atomically.<br>- Partial PO receipt transitions `open` → `partially_received` → `received`, blocks over-receipt, and posts matching `receipt` ledger entries with `ref_id=po_id`.<br>- Stock = sum of ledger after every stocktake and PO receipt. |
| **I5: Streamlit IMS UI & Dashboard** | `services/dashboard_service.py`, `app/Home.py` (Dashboard or Sales Entry default), `app/pages/` covering Sales Entry (primary), Dashboard, Products, Stock & Movements, Stocktake, Other Transactions, Purchase Orders. | - All 7 pages load and execute end-to-end against SQLite with **zero forecast artifacts present**.<br>- Zero `streamlit` imports inside `src/replenish/`; IMS services do not import `forecasting` or `evaluation`.<br>- Full `pytest` + `ruff` pass. |
| **I6 *(Optional — build only if requested after I5)*** | `services/pos_import_service.py` + scoped `-1` shortage fix in `pos_sales_adapter.py`: idempotent import after opening-stocktake cutoff, `import_batches` hash guard, `import_review_queue` for unmatched names & non-integer set fractions (`0.5 * 3 = 1.5`). | - Re-importing the exact same POS file changes nothing (idempotent).<br>- Order `1007137` (`数量=-1, 订单状态='-'`) maps to `quantity=0` with traceable note & preserved raw `-1`, while all 52 `数量=-1, 订单状态='退货'` rows remain real returns.<br>- `思丽康微波午餐3件套` (`0.5 * 3 = 1.5`) routes to `import_review_queue` instead of posting. |

### Minimum Acceptance Criteria Checklist (All Verified via Automated Tests in Part B)
- [ ] Current stock equals the exact sum of `inventory_ledger` after every transaction type (`opening_balance`, `sale`, `gift_out`, `return`, `exchange`, `receipt`, `stocktake_adjustment`, `damaged_writeoff`, `manual_adjustment`).
- [ ] Selling 1 piece of a 3-piece set three times leaves **exact `0 套 + 0 件`** (no rounding leftovers).
- [ ] A 4-piece set with 1 piece sold displays **`"0 套 + 3 件"`**.
- [ ] Decimal quantities are **rejected** for count-based/set products and **accepted** for weight/volume units (`斤`, `kg`, `ml`, etc.).
- [ ] A manual sale writes both the `sales` record and the `inventory_ledger` entry in **one atomic transaction** (all-or-nothing rollback on failure).
- [ ] A gift reduces sellable stock (`gift_out`) with `0` revenue.
- [ ] An exchange creates **2 linked entries** sharing `exchange_ref`.
- [ ] A damaged return (`is_resalable=False`) posts to `damaged` status and **never increases `sellable` stock**.
- [ ] `expiry_date` is stored and visible on inbound movements (`opening_balance`, `receipt`, inbound `stocktake_adjustment`, inbound `manual_adjustment`) and may be empty.
- [ ] `inventory_ledger` has **no update or delete path** (enforced in repository + SQLite triggers; corrections use reversing entries).
- [ ] Re-importing the same POS file changes nothing *(Milestone I6)*.
- [ ] The entire IMS and its test suite run and pass with **no forecast artifacts present** and without importing `replenish.forecasting` or `replenish.evaluation`.

---

## 8. Conflicts in Existing Code & Open Questions Before Part B

### 8.1 Verified Conflicts in Existing Code (To Be Resolved in Part B, Not Touched in Part A)
1. **Legacy `food` object (no SKU)** (`domain/dto.py`, `domain/schemas.py`, `data/pos_sales_adapter.py`, `configs/pos_food_rules.yaml`, `services/import_service.py`) conflicts with the confirmed rule that homemade foods & condiments are normal inventory-tracked SKUs. *Resolution (I1):* preserve legacy code/data intact, introduce `configs/product_classification.yaml`, and migrate homemade foods/condiments to tracked `products` SKUs while marking services `is_inventory_tracked=False`.
2. **`pos_import.blank_received_policy = "unpriced"` (PROVISIONAL)** (`configs/default.yaml`, `src/replenish/config.py`, `tests/test_smoke_setup.py`) conflicts with the confirmed rule that blank/`"-"` `实收` = free gift. *Resolution (I1):* change default to `"gift"` and remove the PROVISIONAL label.
3. **Broad `qty_raw < 0` return rule** (`src/replenish/data/pos_sales_adapter.py` line 294) currently converts order `1007137` (`数量=-1, 订单状态='-'`) into a return instead of the confirmed scoped `-1` shortage = `0` rule. *Resolution (I1/I6):* apply scoped rule (`数量 == -1` AND `订单状态 != '退货'` → `quantity = 0` with traceable note + raw value preserved; `订单状态 == '退货'` stays return).
4. **`domain/inventory.py` lacks `stock_status` split & piece-integer validation:** `compute_on_hand_stock()` sums all ledger rows regardless of `sellable` vs. `damaged`, and `build_sale_ledger_events()` skips non-resalable returns instead of posting to `damaged` and labels gifts as `reason='sale'` instead of `gift_out`. *Resolution (I2–I3).*
5. **Existing Pandera schemas & enums** (`domain/enums.py`, `domain/schemas.py`, `data/file_adapter.py`, `data/templates.py`) lack the new IMS columns (`products`: `brand`, `spec`, `unit_of_measure`, `pieces_per_set`, `pieces_per_set_confirmed`, `status`, `is_inventory_tracked`; `inventory_ledger`: `stock_status`, `expiry_date`, `note`, `source`, `import_batch_id` + 3 new reasons; `purchase_orders`: `received_qty` + `partially_received`; `sku_mapping`: `status`; `sales`: `order_ref`, `exchange_ref`). *Resolution (I1–I4).*
6. **`import_service.py` auto-applies `sku_mapping`** without checking `status == 'confirmed'`. *Resolution (I1):* only apply confirmed mappings.
7. **`.gitignore` & `config.py` lack SQLite DB path (`REPLENISH_DB_PATH` & `*.db` ignore rule).** *Resolution (I1).*

### 8.2 Small Open Questions to Confirm Before Starting I1
1. **Default store ID:** Use `"MAIN_STORE"` (already used by `pos_food_rules.yaml`) as the default `store_id` for this single store?
2. **SKU format for newly created products / migrated homemade foods:** Should the store owner supply custom short SKUs (e.g., `TW-...`, `ZBF-...`, `HM-...`), or allow auto-generated readable SKUs (or product name as temporary SKU) when importing from the existing POS catalog?
3. **Marking an on-shelf sellable item as damaged (in-store breakage):** In `Other Transactions`, should "Mark Sellable Item Damaged" post a paired adjustment (`sellable -qty` + `damaged +qty` sharing one `ref_id`), and "Damaged Write-Off" deduct from `damaged` (`damaged -qty`, `reason='damaged_writeoff'`)?
4. **Negative-stock guard behavior in manual Sales Entry:** Confirm **warn + allow save only when the user checks "Confirm negative stock" and enters a non-empty `note`** (matching the prompt's "warn, allow with a note").
5. **Default landing page of Streamlit (`app/Home.py`):** Should `app/Home.py` open directly on **Sales Entry** (since manual sales entry is the primary daily task) with **Dashboard** as page 1, or keep **Dashboard** as `Home.py` and **Sales Entry** as the very first sidebar page?
