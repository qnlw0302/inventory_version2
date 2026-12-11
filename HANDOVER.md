# Project Handover Document — Tupperware Inventory Management, Forecasting & Replenishment System

> **Purpose:** Complete, self-contained handover for a new assistant or engineer with **no prior conversation history** to continue development immediately from **Phase 1 IMS Milestone I1** (after user approves Part A design).
>
> **Scope Change (2026-12-11):** Phase 1 now prioritizes a working **Inventory Management System (IMS)** backed by SQLite with **manual sales entry** as the primary channel (see [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md)). Forecasting, ML training, automated statistical replenishment, and mobile barcode scanning are **Deferred to Phase 2** (NOT deleted; all existing Step 1–2 code, tests, docs, and processed data are preserved intact).
>
> **Status Legend used throughout this document:**
> - **[VERIFIED]** — Confirmed directly from files on disk or executed commands in this workspace (`e:\Project\demo`).
> - **Decision Register Classifications (Section 5.0):** Every business rule/decision is classified as exactly one of **`Confirmed`** | **`Assumption`** | **`Unresolved`** | **`Deferred`**.

---

## 1. Project Background and Final Objectives

### 1.1 Business Context **[CONFIRMED]**
This project serves **Tupperware stores and dealers** carrying multi-brand household, kitchen, nutrition, condiment, textile, and store-made products (`Tupperware`, `佐不凡`, `蜗品`, store homemade foods, plus non-tracked services).

Key operational realities confirmed by the store owner (2026-12-11):
- **Brand, category, and inventory tracking are independent product attributes.** Non-Tupperware items are **not** excluded from inventory management; homemade foods (`红枣核桃糕`, `秋梨膏`, etc.) are inventory-tracked normal SKUs; only store services (`加工费`, `预存`, `盲盒`, `补差`) have `is_inventory_tracked = False`.
- **Splitting factory sets (`拆套散卖`):** The store opens sets and sells single pieces (recorded in legacy POS as fractions like `0.5`, `0.33`, `0.25`). The IMS stores set stock internally as **integer pieces** (`products.pieces_per_set`) to prevent floating-point drift and displays balances as `"X 套 + Y 件"`.
- **Weight/volume items:** Decimal quantities are allowed strictly for weight/volume units of measure (`斤`, `kg`, `ml`, etc.), never for count-based/set products.
- **Authoritative opening stock:** Current stock is **never** derived from 2023–2025 POS sales; opening stock comes from a physical stocktake.
- **Primary daily channel:** **Manual entry** (fast Streamlit UI) is the primary channel and top priority in Phase 1; mobile barcode scanning is Phase 2 Deferred; post-cutoff POS export import is optional/lowest priority (Milestone I6).

### 1.2 Phased Roadmap Overview **[CONFIRMED — Revised 2026-12-11]**
- **Phase 1 (Active Priority — IMS Milestones I1–I5, optional I6):** Working **Inventory Management System** in Python (`src/replenish/`) + built-in `sqlite3` (1:1 PostgreSQL-compatible schema, `REPLENISH_DB_PATH`) + thin Streamlit multipage UI (`Sales Entry` primary, `Dashboard`, `Products`, `Stock & Movements`, `Stocktake`, `Other Transactions`, `Purchase Orders`). Manual sales atomically write both `sales` and `inventory_ledger` so clean data accumulates for Phase 2. Full spec: [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md).
- **Phase 2 (Deferred — Old Steps 3–7 + Mobile App):**
  - Sales forecasting & automated statistical replenishment (`statsforecast`, `mlforecast` / LightGBM, Google Colab training, Parquet forecast outputs/backtest metrics/run metadata/model artifacts).
  - FastAPI + PostgreSQL backend migration & Flutter frontend (web + iOS/Android) with mobile barcode scanning and offline stocktake sync.
  - Expiry alerts / lot-level FIFO, "suggest breaking a factory set", and inter-store transfer suggestions.
  - *Note:* All existing Step 1–2 code, tests, docs, and `data/processed/real_sales_2023_2025/` data are preserved intact for Phase 2.

---

## 2. Current Technology Stack and System Architecture

### 2.1 Host Environment & Virtual Environment **[VERIFIED]**
- **Host OS:** Windows (PowerShell 5.1 shell; note `&&` is unsupported—use `;`).
- **System Python:** `Python 3.14.2` (`conda` and standalone `pip`/`uv` are not on system `PATH`; `uv 0.13.13` was installed via `python -m pip install --upgrade uv` into Python 3.14).
- **Project Virtual Environment:** `.venv` at `e:\Project\demo\.venv`, created via `python -m uv venv .venv --python 3.12`, running **`Python 3.12.16`**.
- **Repository Hosting:** Git initialized on `main`; remote `origin` configured and pushed through commit `2b92283` (`Step1-2`); local checkpoint commit `a04901e` (`Step 2b: POS adapter fixes`) recorded on 2026-12-11 (no files under `data/raw/` or `data/processed/` ever committed).

### 2.2 Pinned Dependencies **[VERIFIED in `pyproject.toml` & installed in `.venv`]**
`requires-python = ">=3.12,<3.13"`. Exact pins are mandatory so serialized `MLForecast` artifacts trained on Google Colab deserialize cleanly on local Windows.

| Category | Exact Pinned Packages |
| :--- | :--- |
| **Data & Validation** | `pandas==3.1.2`, `numpy==2.5.5`, `scipy==1.18.1`, `pyarrow==26.0.1`, `pandera==0.36.0`, `pydantic==2.14.4`, `pydantic-settings==2.16.4`, `pyyaml==6.0.4`, `openpyxl==3.1.5` |
| **Forecasting & ML** | `statsforecast==2.0.1`, `mlforecast==1.0.2`, `coreforecast==0.0.20`, `utilsforecast==0.2.17`, `lightgbm==4.7.0`, `scikit-learn==1.9.1`, `joblib==1.6.0`, `cloudpickle==3.1.3`, `fsspec==2026.9.0`, `numba==0.68.1`, `llvmlite==0.50.0`, `statsmodels==0.15.0` |
| **Calendar** | `chinesecalendar==1.12.1` (Chinese statutory holidays, moving lunar holidays like Spring Festival, and make-up working days) |
| **UI (`[project.optional-dependencies.ui]`)** | `streamlit==1.68.0`, `plotly==7.2.0` |
| **Dev (`[project.optional-dependencies.dev]`)** | `pytest==9.2.0`, `ruff==0.17.6` |
| **Packaging** | Build backend `hatchling`; package `tupperware-replenish==0.1.0`; console script `replenish = "replenish.cli:main"` |

### 2.3 System Architecture & Storage Split **[CONFIRMED]**
- **Strict UI/Core Separation:** All domain logic, storage, and services live in `src/replenish/` with **zero `streamlit` or `plotly` imports**. The Streamlit app (`app/`) calls `replenish.services.*` only, so FastAPI can call the exact same service layer in Phase 2+.
- **Strict IMS / Forecasting Independence:** Phase 1 IMS services **never import** `replenish.forecasting` or `replenish.evaluation` and operate with zero forecast artifacts present. Shared layer: product master + transaction data (`products`, `sales`, `inventory_ledger`, `purchase_orders`).
- **Storage Split (Confirmed):**
  - **Phase 1 IMS:** **SQLite** via Python's built-in `sqlite3` (no new dependencies), 1:1 PostgreSQL-compatible schema, path from config / `REPLENISH_DB_PATH` (git-ignored).
  - **Phase 2 Forecasting (Deferred):** **Parquet** used strictly for forecast outputs (forecast results, backtest metrics, run metadata JSON, serialized `MLForecast` artifacts) trained on Google Colab and read locally.
- **Cross-Platform Paths:** All paths use `pathlib.Path` resolved via `src/replenish/config.py` and environment variables (`REPLENISH_CONFIG_PATH`, `REPLENISH_DATA_DIR`, `REPLENISH_DB_PATH`, `REPLENISH_RAW_M5_DIR`, `REPLENISH_PROCESSED_DIR`, `REPLENISH_FORECASTS_DIR`, `REPLENISH_SAMPLES_DIR`). No hardcoded Windows or Linux paths.

---

## 3. Completed Features and Functionality

**Step 1 (including Part A fixes) and Step 2 are COMPLETE and VERIFIED.**

### Completed & Verified **[VERIFIED]**
1. **Step 1 & Part A (Environment, Packaging & Config):**
   - Created `.venv` (Python `3.12.16`) via `uv`, installed all pinned core/UI/dev dependencies including serialization & runtime pins (`cloudpickle==3.1.3`, `fsspec==2026.9.0`, `numba==0.68.1`, `llvmlite==0.50.0`, `statsmodels==0.15.0`), and installed editable `tupperware-replenish`.
   - Configured `pyproject.toml` (26 exact pins), `.gitignore`, `configs/default.yaml`, and `configs/column_mappings/{default_en,example_zh}.yaml`.
   - Implemented `src/replenish/config.py`: `PathsConfig`, `ForecastingConfig` (`promo_overlap_strategy = "max_discount"` only), `DataQualityConfig` (bulk-order detection `5.0 / 4.0 / 5`, `discontinued_warning_no_sales_days = 90`), `ReplenishmentConfig`, `M5Config` (`synthetic_lead_time_range = (5, 14)`), and `load_config()`.
   - `src/replenish/cli.py` reads `--version` dynamically from `replenish.__version__`.
2. **Step 2 (Unified Schemas, Domain Logic, Adapters, Synthetic Ops, Quality Report, Cleaning & Templates):**
   - **Domain Layer (`src/replenish/domain/`):**
     - `enums.py`, `dto.py` (Pydantic DTOs + `UnifiedDataset`), `schemas.py` (all 10 strict Pandera schemas + `empty_table`, `validate_unified_dataset`, `assert_no_synthetic_data` / `SyntheticDataLeakageError`).
     - `inventory.py`: ledger-derived on-hand & daily stock reconstruction (`opening_balance` + deltas), `disassembly` / `assembly` event builders, `build_sale_ledger_events` (gifts/bulk decrement stock, only resalable returns add back, virtual bundles decrement components), open in-transit POs, and empirical PO lead-time derivation (median of last 10 completed POs, min 3, fallback product master → default 7d).
     - `bundles.py`: `validate_primary_sources` (missing/duplicate check), `resolve_primary_factory_set` (fallback to factory set with fewest total units), `convert_sellable_to_purchasable_demand` (virtual bundles explode, direct components stay direct, non-purchasable components keep fractional daily set demand `component_qty / units_per_set`).
     - `promotions.py`: `compute_effective_discount_rate` (all 4 types; `buy_with_gift` uses gift retail `products.price`), `expand_promotion_scopes` (store AND product matching), `build_daily_promo_features` (`max_discount` overlap, `day_of_promo`, `days_until_promo_start`, `days_since_promo_end`), `compute_buy_with_gift_demand` (`gift_qty` per promoted unit sold; `threshold_amount` noted unused due to no basket ID), and `infer_promotions_from_price_series`.
     - `transformations.py`: `apply_sku_mapping`, `filter_sales_for_training`, and `build_chinese_calendar` via `chinesecalendar` (generic columns only, supports statutory holidays & weekend make-up workdays, raises clear `ValueError` for unsupported years).
   - **Data Layer (`src/replenish/data/`) & Fixtures (`data/samples/`):**
     - `base.py` (`DataSource` protocol), `synthetic_ops.py` (isolated synthetic ops stamped `is_synthetic=True`, lead times in `[5, 14]`), `m5_adapter.py` (SBC stratified `HOUSEHOLD` sampling, `snap_*` in `extra_features["m5_snap"]`, M5 promos inferred strictly from ≥5% weekly price drops with `source="inferred"`), `file_adapter.py` (CSV/Excel + YAML/JSON column mapping, auto-Chinese calendar, strict rejection of `is_synthetic=True` and `source="synthetic"`, clear `FileImportError` on malformed inputs).
     - `pos_sales_adapter.py` + `configs/pos_food_rules.yaml`: real Chinese POS Excel adapter (`PosSalesDataSource`) for `data/raw/real_sales/销售订单列表_2023..2025.xlsx` (no new external libraries). Auto-skips Row-1 summary banner, immediately strips customer PII (`会员名称`, `会员电话`), never persists raw free-text `商品备注` (stores only matched gift marker tokens), treats paid lines (`实收 > 0`) as never gifts, parses `折扣` into `sales.discount_rate`, flags unmarked blank-`实收` lines per configurable `pos_import.blank_received_policy` (**PROVISIONAL** default `"unpriced"`, kept in training), emits payment-type breakdown (`blank_received_by_payment`) in `DataQualityReport`, builds 2023–2025 Chinese calendar (`chinesecalendar`), and routes non-Tupperware homemade food/service items into the dedicated **`food`** object (`FoodRecord` DTO + strict Pandera `FOOD_SCHEMA`, explicitly **no `sku`** and **no `remark`**).
     - `scripts/build_pos_quality_report.py`: reproducible CLI script outside `src/replenish/` (keeps `plotly` completely out of core) generating `data/processed/real_sales_2023_2025/quality_report.html`.
     - `quality.py`: full `DataQualityReport` with flag-only suspected bulk orders, suspected promotions (only on SKU-days without a recorded `discount_rate`), `recorded_discounts_present`, `blank_received_by_payment_type`, suspected unrecorded disassembly/assembly, primary-source conflicts, discontinued WARNING (stock ≤ 0 + no open POs + no sales in 90d), unmatched SKUs, duplicates, and insufficient history.
     - `cleaning.py`: zero-filled daily demand panel (preserves `is_unpriced=True` quantities in training while masking unpriced 0 price before price ffill), stockout-zero flagging (`is_stockout`), LightGBM exclusion mask (`lightgbm_train_mask`), and causal 28-day non-stockout median imputation (`impute_stockout_days`) for `statsforecast`.
     - `templates.py` + generated committed fixtures: `data/samples/m5_sample/` (3 M5-format CSVs, 24 stratified `HOUSEHOLD` series) and `data/samples/templates/` (10 store-owner `.xlsx` workbooks with `data` + bilingual `field_descriptions` sheets).
   - **Service Layer:** `src/replenish/services/import_service.py` (`import_from_source`, `import_m5`, `import_real_files`, `import_pos_sales`, Parquet/JSON save & reload including `food.parquet`).
   - **Tests:** 33 tests passing across 6 test files (`test_smoke_setup.py`, `test_schemas_and_inventory.py`, `test_bundles_and_promotions.py`, `test_transformations_and_cleaning.py`, `test_adapters_and_import.py`, `test_pos_sales_adapter.py`).

### Not Yet Implemented **[VERIFIED]**
Steps 3–7 have **not started**: no forecasting models (`classifier`, `baselines`, `statistical`, `ml`, `cold_start`, `engine`), no Parquet `ForecastStore`, no rolling-origin backtesting or `forecast_service`, no CLI subcommands (`prepare-data`, `backtest`, `forecast`, `replenish`), no Colab notebook, no replenishment engine (`calculator`, `urgency`, `replenishment_service`), and no Streamlit UI (`app/`).

---

## 4. Current Directory Structure and File Responsibilities

### 4.1 Verified Current Files on Disk **[VERIFIED]**

```text
e:\Project\demo\
├── .gitignore                                 # Ignores .venv/, caches, .env, data/{raw,processed,forecasts}/
├── pyproject.toml                             # Exact pinned deps (26 pins incl. cloudpickle/fsspec/numba/llvmlite/statsmodels), CLI, pytest/ruff
├── README.md                                  # Project overview, Step 1-2 status, setup & verification commands
├── HANDOVER.md                                # This comprehensive handover document
├── configs/
│   ├── default.yaml                           # Default paths, forecasting, data_quality, replenishment, M5 settings
│   ├── pos_food_rules.yaml                    # Configurable rules routing non-Tupperware food/service -> `food` (no SKU) + gift markers
│   └── column_mappings/
│       ├── default_en.yaml                    # Identity English column mapping for all 10 unified tables
│       └── example_zh.yaml                    # Example Chinese POS/ERP column mapping ("货号" -> sku, etc.)
├── data/
│   ├── raw/real_sales/                        # Git-ignored: real 2023–2025 POS Excel exports (contains customer PII; stripped on read)
│   ├── processed/real_sales_2023_2025/        # Git-ignored: prepared Parquet tables, food.parquet, quality_report.json & quality_report.html
│   └── samples/
│       ├── m5_sample/                         # Committed 24-series stratified HOUSEHOLD M5-format CSV sample (3 files)
│       └── templates/                         # Committed store-owner .xlsx templates for all 10 tables (data + field_descriptions)
├── src/
│   └── replenish/
│       ├── __init__.py                        # Exports AppConfig, load_config, __version__ ("0.1.0")
│       ├── config.py                          # Pydantic config models + YAML/env loader + Path resolution
│       ├── cli.py                             # Stub CLI (`--version` from __version__; subcommands wired in Steps 4–5)
│       ├── domain/
│       │   ├── enums.py                       # MovementReason, BundleType, DemandClass, UrgencyLevel, POStatus, Promo*, IssueSeverity
│       │   ├── dto.py                         # Pydantic DTOs (incl. FoodRecord) + UnifiedDataset container (w/ optional food)
│       │   ├── schemas.py                     # All 10 Pandera DataFrameSchemas + FOOD_SCHEMA (no SKU) + assert_no_synthetic_data guard
│       │   ├── inventory.py                   # Ledger stock, daily stock reconstruction, disassembly/assembly, virtual bundles, PO lead times
│       │   ├── bundles.py                     # Primary-source check, fewest-units fallback, sellable->purchasable fractional conversion
│       │   ├── promotions.py                  # Effective discount, scope matching, daily promo features, buy-with-gift demand, price-drop inference
│       │   └── transformations.py             # sku_mapping, training flag filters, Chinese calendar generator (chinesecalendar)
│       ├── data/
│       │   ├── base.py                        # Abstract DataSource protocol + InMemoryDataSource
│       │   ├── synthetic_ops.py               # Isolated M5 synthetic ops generator (is_synthetic=True, lead time 5-14d)
│       │   ├── m5_adapter.py                  # M5 loader -> unified schema, SBC stratified sampling, extra_features["m5_snap"], price-drop promos
│       │   ├── file_adapter.py                # Real CSV/Excel loader w/ YAML/JSON column mapping + strict synthetic rejection
│       │   ├── pos_sales_adapter.py           # Real Chinese POS Excel adapter: strips PII, splits `food` w/ gift_annotation, builds CN calendar
│       │   ├── quality.py                     # Post-import DataQualityReport (flag-only suspected bulk/promo/disassembly/discontinued)
│       │   ├── cleaning.py                    # Zero-filled daily panel, is_stockout, LightGBM mask, causal 28d median imputation
│       │   └── templates.py                   # Generators for store-owner Excel templates and built-in M5 CSV sample
│       ├── services/
│       │   └── import_service.py              # import_from_source, import_m5, import_real_files, import_pos_sales, Parquet/JSON save & reload
│       ├── storage/__init__.py                # Step 3
│       ├── forecasting/__init__.py            # Step 3
│       ├── evaluation/__init__.py             # Step 4
│       └── replenishment/__init__.py          # Step 5
├── docs/
│   └── ims_phase1_spec.md                     # Phase 1 IMS design spec (data reqs, SQLite DDL, food migration, UX, I1–I6 criteria)
├── scripts/
│   └── build_pos_quality_report.py            # Reproducible Plotly HTML report builder (kept outside src/replenish/)
└── tests/
    ├── conftest.py                            # Shared fixtures (app_config, sample_real_dataset, m5_sample_dir, templates_dir)
    ├── test_smoke_setup.py                    # Step 1 + Part A smoke tests (3 tests)
    ├── test_schemas_and_inventory.py          # Pandera schemas, synthetic guard, ledger, disassembly/assembly, PO lead times (7 tests)
    ├── test_bundles_and_promotions.py         # Primary sources, fractional bundle conversion, promo scopes/overlap/gift/inference (6 tests)
    ├── test_transformations_and_cleaning.py   # sku_mapping, training filters, Chinese calendar, stockout mask & causal imputation (4 tests)
    ├── test_adapters_and_import.py            # M5 sample, templates, YAML/JSON mappings, malformed/synthetic errors, quality report (6 tests)
    └── test_pos_sales_adapter.py              # POS fixes 1-4: blank 实收 policy, paid never-gift, 折扣 parsing, no free-text remark, PII (7 tests)
```

*(Note: `.venv/`, `.pytest_cache/` and `.ruff_cache/` exist locally and are git-ignored; `notebooks/` and `app/` do not exist yet.)*

### 4.2 Approved Target Structure for Remaining Steps **[APPROVED SPEC — NOT YET IMPLEMENTED]**

```text
e:\Project\demo\
├── notebooks/
│   └── train_colab.ipynb                      # Step 4: git clone -> pip install -e . -> Drive paths -> CLI calls only
├── data/
│   ├── raw/m5/                                # Git-ignored: Kaggle M5 CSVs (sales_train_evaluation, calendar, sell_prices)
│   ├── processed/                             # Git-ignored: prepared unified tables
│   ├── forecasts/                             # Git-ignored: forecast Parquet, backtest metrics, run metadata JSON, MLForecast artifact
│   └── samples/                               # Committed fixtures
│       ├── m5_sample/                         # Step 2: small built-in M5-format CSV sample (stratified HOUSEHOLD SKUs)
│       └── templates/                         # Step 2: store-owner Excel templates (field descriptions + example rows)
├── src/replenish/
│   ├── cli.py                                 # Step 4 (`prepare-data`, `backtest`, `forecast`) + Step 5 (`replenish`)
│   ├── domain/
│   │   ├── enums.py                           # MovementReason, BundleType, DemandClass, UrgencyLevel, POStatus, PromoType/Scope/Source
│   │   ├── dto.py                             # Pydantic DTOs (ForecastRunMeta, ReplenishmentItem, DataQualityReport, WhatIfResult)
│   │   ├── schemas.py                         # Pandera DataFrame schemas for all 10 unified tables + synthetic guards
│   │   ├── inventory.py                       # Ledger -> daily/current stock, disassembly/assembly, virtual-bundle decrement, PO lead time
│   │   ├── bundles.py                         # Sellable -> purchasable demand conversion & primary-source validation
│   │   ├── promotions.py                      # Effective discount calc, daily promo features, gift consumption, price-drop inference
│   │   └── transformations.py                 # sku_mapping application, return/gift/bulk training filters
│   ├── data/
│   │   ├── base.py                            # Abstract DataSource protocol
│   │   ├── m5_adapter.py                      # M5 loader -> unified tables + M5 price-drop promo inference + stratified sampling + extra SNAP features
│   │   ├── synthetic_ops.py                   # Isolated synthetic ops generator (is_synthetic=True)
│   │   ├── file_adapter.py                    # Real CSV/Excel loader w/ YAML/JSON column mapping (rejects synthetic data)
│   │   ├── quality.py                         # DataQualityReport generator
│   │   └── cleaning.py                        # Zero-fill missing dates, stockout flagging/imputation, discontinued & cold-start/successor_of
│   ├── storage/
│   │   ├── base.py                            # Abstract ForecastStore protocol
│   │   └── parquet_store.py                   # Forecast Parquet + backtest Parquet + run metadata JSON + full MLForecast artifact (joblib)
│   ├── forecasting/
│   │   ├── classifier.py                      # SBC (ADI / CV²) -> regular / intermittent / cold_start
│   │   ├── baselines.py                       # SeasonalNaive (lag-7), MovingAverage
│   │   ├── statistical.py                     # statsforecast: AutoETS, CrostonSBA, TSB + category promo uplift adjustment
│   │   ├── ml.py                              # mlforecast + LightGBM (lags, rolling, calendar, promo, price + conformal intervals + what-if)
│   │   ├── cold_start.py                      # successor_of borrowing, else category average / proportional share
│   │   └── engine.py                          # Unified ForecastEngine routing + per-SKU model tracking
│   ├── evaluation/
│   │   ├── metrics.py                         # Zero-safe WAPE, MAE, cumulative lead-time error residuals
│   │   └── backtest.py                        # Strict no-leakage rolling-origin CV + comparison by category & demand class
│   ├── replenishment/
│   │   ├── calculator.py                      # Residual/quantile SS, ROP, day-by-day stockout sim w/ PO arrivals, pack_size/MOQ, gift demand, promo stock-up
│   │   └── urgency.py                         # 6-group classification, OOS PO arrival note, per-store summed all-stores view, Excel export
│   └── services/
│       ├── import_service.py                  # Load/validate raw files or M5, SKU mapping, quality report, save prepared data
│       ├── forecast_service.py                # Backtest, batch forecast, persist via ForecastStore, promo what-if & category uplift ref
│       └── replenishment_service.py           # Load stored forecast run + live inventory -> compute replenishment on demand
├── app/                                       # Step 6: Thin Streamlit prototype UI (6 pages)
│   ├── Home.py                                # Overview page (3 separate alert KPIs, overstock, dead stock, promo stock-up, next-week forecast)
│   ├── state.py                               # Caching & active run / parameter state
│   ├── charts.py                              # Reusable Plotly chart builders
│   └── pages/
│       ├── 1_Replenishment_List.py            # 6 groups, store / all-stores view, OOS PO arrival note, Excel export
│       ├── 2_SKU_Detail.py                    # History + forecast intervals + projected inventory curve (w/ PO arrivals) + order date marker
│       ├── 3_Model_Evaluation.py              # Backtest WAPE/MAE comparison by model, category & demand class
│       ├── 4_Data_Import.py                   # CSV/Excel upload, mapping selector, templates, DataQualityReport + manual confirmation UI
│       └── 5_Promotions.py                    # Promo CRUD + what-if discount simulator w/ intervals, required stock & uncertainty notes
└── tests/                                     # Unit, leakage, adapter, replenishment & E2E tests (see Section 8)
```

---

## 5. Technical Decisions, Decision Register & Their Reasoning

### 5.0 Decision Register (A1 — Strictly Classified: `Confirmed` | `Assumption` | `Unresolved` | `Deferred`)

Every business rule and technical decision is assigned **exactly one** status below.

#### A. `Confirmed` Decisions (Store Owner & User Confirmed — Implement Exactly)

| ID | Topic | Confirmed Rule |
| :--- | :--- | :--- |
| **C01** | **Phase 1 Priority & Scope** | Prioritize a working **Inventory Management System (IMS)** (Milestones I1–I5; optional I6). Forecasting/ML is Deferred (not deleted). |
| **C02** | **Storage Split** | IMS uses **SQLite** via built-in `sqlite3` (1:1 Postgres-compatible; path via config / `REPLENISH_DB_PATH`, git-ignored). Parquet is reserved for deferred Phase 2 forecast outputs only. |
| **C03** | **Primary Sales Channel** | **Manual entry** is the primary channel and top priority. Mobile barcode scanning is Deferred. Post-cutoff POS export import is optional/lowest priority (Milestone I6). |
| **C04** | **Brands & Categories (Config-Driven)** | `小鲜侣` and similar condiments → `brand: 佐不凡`, `category: condiment`; `浴巾` → `brand: 蜗品`; `营养品` (nutrition products) → `brand: Tupperware`. Brand/category rules live in YAML config (`configs/product_classification.yaml`), not hardcoded in Python. |
| **C05** | **Independent Product Attributes** | `brand`, `category`, and `is_inventory_tracked` are **separate** product attributes. Non-Tupperware items are never excluded from inventory management. |
| **C06** | **Homemade Foods vs. Services** | Homemade foods (`红枣核桃糕`, `秋梨膏`, etc.) **are** inventory-tracked and get normal SKUs (`is_inventory_tracked=True`). Services (`加工费`, `预存`, `盲盒`, `补差`) get `is_inventory_tracked=False`. (Replaces the legacy SKU-less `food` object for IMS without deleting Step 2b code/data.) |
| **C07** | **Expiry Date (`保质日期`)** | Add nullable `expiry_date` on **inbound** stock movements (`opening_balance`, `receipt`, stocktake count lines, manual inbound adjustment), shown as optional input in entry forms and visible in movement history. No lot-level FIFO or expiry alerts yet. |
| **C08** | **Splitting Sets (`拆套散卖`)** | Add `products.pieces_per_set` (integer, default `1`; pre-fill suggestions from names like `4件套`, `（2）`, `（6）` marked unconfirmed until owner confirms). Store set stock **internally as integer pieces** (never float fractions; `0.33 × 3` leaves exact `0` pieces). Display as `"X 套 + Y 件"`. Sales entry offers "whole set" or "single pieces"; stocktake offers whole sets + loose pieces. Specific piece identity is not tracked and split pieces do not get component SKUs. |
| **C09** | **Decimal Quantities Rule** | Decimal quantities are allowed **only** for weight/volume units of measure (`斤`, `kg`, `g`, `ml`, `L`, e.g., `土冰糖 0.3`, `小米酥 1.4`, `红枣核桃糕 2.8`), set per product by the owner. Count-based/set products reject decimals. |
| **C10** | **Sellable vs. Damaged Stock** | Normal (resalable) returns return to `sellable` stock. Non-resalable items use a separate `damaged` stock status (no complex RMA workflow) and never increase `sellable` stock. |
| **C11** | **Exchanges** | An exchange posts **two linked transactions** sharing an `exchange_ref`: return of original SKU + outbound of replacement SKU. |
| **C12** | **Append-Only Ledger & Traceability** | Every stock movement keeps a transaction record in append-only `inventory_ledger` (no update/delete paths; corrections use reversing entries). Manual sales atomically write both `sales` and `inventory_ledger` in one SQLite transaction. |
| **C13** | **Opening Stock Source** | Current stock must **never** be derived from 2023–2025 POS sales. Opening stock comes strictly from a physical stocktake (`opening_balance`). |
| **C14** | **Blank / `"-"` in `实收` = Free Gift** | Blank or `"-"` in POS `实收` is a **free gift**: `0` revenue, outbound gift **must reduce stock** (`gift_out`). Change `pos_import.blank_received_policy` default from `"unpriced"` to `"gift"` and remove the PROVISIONAL label. Keep original values traceable. Paid lines (`实收 > 0`) are never gifts. |
| **C15** | **Scoped `"-1"` Rule** | A `数量 = -1` row **NOT** marked as a return (`订单状态 != '退货'`) was an old 1-unit stocktake shortage and is treated as `quantity = 0` with a traceable note and preserved original value (in raw POS data, specifically order `1007137`: `晶彩MAX水杯`, `数量=-1, 实收=-129, 订单状态='-'`). The 52 rows with `数量 = -1` AND `订单状态 = '退货'` (62 total `< 0` with `'退货'`) stay real returns. Never globally replace negative values. |
| **C16** | **Free-Form Discounts** | Discounts are free-form per sale set by the owner. Store original discount (`discount_raw` + parsed `discount_rate`); never auto-classify a discount % as a promotion; no discount bands, uplift, or member tiers in Phase 1. |
| **C17** | **POS Daily Business Summary Not Authoritative** | Stored-value deposit, stored-value consumption, merchandise sale, and reported POS daily revenue are distinct concepts. Preserve original records; do not alter historical amounts. |
| **C18** | **Duplicate SKU Policy** | Never auto-merge duplicate SKU names; keep in `sku_mapping` review queue (`pending`/`confirmed`/`rejected`). |
| **C19** | **PII & Free-Text Protection** | Drop customer PII (`会员名称`, `会员电话`) on POS read; never persist raw free-text `商品备注`. Never commit `data/raw/`, `data/processed/`, or `*.db`. |
| **C20** | **Engineering & Dependency Guardrails** | Zero `streamlit`/`plotly` imports in `src/replenish/`; IMS never imports `forecasting`/`evaluation`; no new dependencies or pin upgrades without approval; `pytest` + `ruff` must pass. |

#### B. `Assumption` Items (Working Defaults to Confirm Before Part B)

| ID | Topic | Working Assumption |
| :--- | :--- | :--- |
| **A01** | **Default `store_id`** | `"MAIN_STORE"` for this single-store Phase 1 deployment (matches existing `pos_food_rules.yaml`). |
| **A02** | **SKU Format for New / Migrated Products** | Store owner provides canonical SKUs via template, or accepts readable auto-generated / name-based SKUs when seeding draft products from 2023–2025 POS catalog. |
| **A03** | **In-Store Breakage (Sellable → Damaged)** | Marking an on-shelf sellable item as damaged posts a paired ledger adjustment (`sellable -qty` + `damaged +qty` sharing one `ref_id`); `damaged_writeoff` deducts from `damaged`. |
| **A04** | **Negative-Stock Guard in Manual Entry** | Warn whenever an outbound entry would drive `sellable` stock `< 0`, and allow save only when the user explicitly confirms and enters a non-empty `note`. |
| **A05** | **Set-Fraction Rounding Tolerance (Optional I6)** | In optional I6 POS import, `abs(qty * pieces_per_set - round(qty * pieces_per_set)) <= 0.05` posts integer pieces; larger deviations (e.g. `0.5 × 3 = 1.5`) route to `import_review_queue`. |
| **A06** | **Streamlit Landing Page** | Open directly on **Sales Entry** (top-priority daily channel) or **Dashboard** with Sales Entry pinned first—confirm preference before I5. |

#### C. `Unresolved` Items (Do NOT Block Phase 1 IMS)

| ID | Topic | Notes |
| :--- | :--- | :--- |
| **U01** | **Duplicate SKU Name Merges** | Review queue only (`sku_mapping`, never auto-merged). Known candidates from 2023–2025 POS: `洗洁精618` / `洗洁精_480ml`, `薰衣草味洗衣液` / `薰衣草洗衣液`, `油污净618` / `油污净`, `衣喷净618` / `衣喷净_少一瓶`, `玫瑰花味洗衣液` / `玫瑰洗衣液_480ml`, `多功能清洁剂` / `多功能清洁剂（送0）`, `山茶酵素餐具净` / `山茶酵素洗洁精`, `维C泡腾片` / `维C泡腾片_10片`, `胶原蛋白肽燕窝风味饮品` / `_50ml`, `茶乐随心杯` / `茶乐随心杯_500ml`, `迷你保温杯` / `迷你保温杯_250ml`. |
| **U02** | **Component SKUs / Split-Set Bundle Breakdown** | Not built in Phase 1 IMS. Specific piece sold inside a split set is not tracked, and split pieces never auto-create component SKUs. Existing `domain/bundles.py` is preserved unused until resolved in a future phase. |

#### D. `Deferred` Backlog (Phase 2 — Preserved with Existing Notes, Not Deleted)

| ID | Deferred Area | Preserved Notes & Deferred Open Questions |
| :--- | :--- | :--- |
| **D01** | **ML Training & Time-Series Forecasting** | Daily 28-day & annual forecasts via `statsforecast` (`AutoETS`, `CrostonSBA`, `TSB`), `mlforecast` (LightGBM w/ lags, rolling stats, calendar/Chinese holidays, price, conformal intervals), baselines (`SeasonalNaive`, `MovingAverage`), SBC demand classification (ADI `1.32`, $\text{CV}^2$ `0.49`), cold-start (`successor_of` / category share), rolling-origin no-leakage backtesting (WAPE/MAE, never MAPE), Google Colab training notebook, Parquet `ForecastStore` + serialized full `MLForecast` artifact. |
| **D02** | **Promotions, Discount Bands & Uplift** | Discount-rate bands for statistical-model promo uplift (previously proposed `(0,10%]`, `(10%,20%]`, `(20%,30%]`, `>30%`), regular-SKU upcoming-promo routing to LightGBM, promo what-if simulator, `buy_with_gift` consumption propagation, promo stock-up alerts (previously proposed trigger: promo start within `L + buffer + review_period` and projected stock shortfall). Note: owner confirmed discounts are currently free-form per sale—never auto-classify discounts as promos in Phase 1. |
| **D03** | **Automated Statistical Replenishment** | Empirical PO median lead time (last 10 completed POs, min 3), 95% service-level residual/quantile safety stock, ROP, day-by-day stockout simulation with PO arrivals, `max(moq, ceil(qty / pack_size) * pack_size)`, 6 urgency groups (`out_of_stock` / `order_today` / `order_within_7_days` / `dead_stock` / `overstocked` / `healthy`), per-store summed all-stores view, "suggest breaking a factory set", inter-store transfers. *(Phase 1 IMS uses manual `stock_thresholds` instead.)* |
| **D04** | **Training-Oriented POS Cleaning & Historical Revenue Reconciliation** | Whether outbound gifts count as demand in forecasting training, suspected bulk-order / suspected-promo confirmation persistence in Data Import UI (previously proposed JSON/Parquet overrides under `data/processed/`), stored-value deposit vs. consumption vs. merchandise revenue reconciliation and dedup. |
| **D05** | **Mobile Barcode Scanning & Backend Scaling** | FastAPI + PostgreSQL migration, Flutter app (web + iOS/Android) with barcode scanning for stocktaking and offline sync. (`product_barcodes` and Postgres-compatible SQLite schema are kept ready.) |
| **D06** | **Lot-Level FIFO & Expiry Alerts** | Phase 1 stores nullable `expiry_date` on inbound movements and displays it in history; lot-level FIFO depletion and near-expiry alerting are deferred. |

### 5.1 Unified Internal Data Schema (Phase 1 IMS Extensions + Phase 2 Compatibility)
Validated with **Pandera** (DataFrame schemas) and **SQLite DDL** (`docs/ims_phase1_spec.md` Section 3). **Pydantic** is used only for config and DTOs.

*(Note: Core 10 tables from Step 2 remain intact for Phase 2 compatibility; Milestone I1 extends `products`, `inventory_ledger`, `purchase_orders`, `sales`, `sku_mapping`, and adds `stocktakes`, `stocktake_lines`, `stock_thresholds`, `import_batches`, and optional `import_review_queue` in SQLite. See [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md) Section 3 for the exact DDL.)*

1. **`products`**: `sku`, `name`, `category`, `cost`, `price`, `lead_time_days`, `pack_size`, `moq`, `successor_of`, `is_active`, `is_purchasable`, `is_sellable`, `bundle_type` (`none` | `factory_set` | `virtual_bundle`), `is_synthetic`.
   - *Reasoning:* `bundle_type` belongs on the product itself; `is_purchasable` and `is_sellable` cleanly separate forecasting scope (sellable) from purchasing scope (purchasable); `successor_of` enables cold-start history borrowing.
2. **`product_barcodes`**: `barcode`, `sku`, `is_primary`, `is_synthetic`.
   - *Reasoning:* 1-to-many SKU-to-barcode mapping for future Flutter barcode scanning.
3. **`sku_mapping`**: `raw_code`, `sku`, `source_system`.
   - *Reasoning:* Normalizes inconsistent historical or cross-system SKU codes on import.
4. **`bundle_components`**: `bundle_sku`, `component_sku`, `quantity`, `is_primary_source`.
   - *Reasoning:* Stores only composition and primary-source designation. Every non-purchasable component appearing in multiple factory sets must have **exactly one** `is_primary_source = True`; missing or duplicate primary sources are flagged in the Data Quality Report (fallback: factory set with the fewest total units).
5. **`sales`**: `date`, `sku` *(scanned SKU)*, `store_id`, `quantity`, `price`, `discount_rate` *(nullable, e.g. `5.8折` → `0.42`)*, `is_return`, `is_resalable`, `is_gift`, `is_unpriced` *(provisional flag for unmarked blank-`实收` lines)*, `is_bulk_order`, `promo_id`.
   - *Reasoning:* Returns are recorded separately (never netted against sales); gifts and bulk orders are flagged so training can exclude them by default (configurable) while still decrementing stock in `inventory_ledger`; only resalable returns (`is_resalable = True`) add back to sellable stock. `discount_rate` captures explicit POS discounts without prematurely classifying them as promotions vs. member/staff pricing; `is_unpriced` preserves unmarked blank-`实收` quantities in training under the provisional `blank_received_policy = "unpriced"` default.
6. **`inventory_ledger`**: `event_id`, `timestamp`, `sku`, `store_id`, `quantity_change`, `reason` (`opening_balance` | `receipt` | `sale` | `return` | `stocktake_adjustment` | `disassembly` | `assembly`), `operator`, `ref_id`, `is_synthetic`.
   - *Reasoning:* Current and historical stock are *always* derived by summing the ledger (starting from one full stocktake `opening_balance`), supporting auditability, stockout-day reconstruction, and future offline Flutter stocktake sync. `disassembly` records `set -1, components +qty`; `assembly` records `components -qty, set +1`. Virtual bundles sold without an assembly record automatically decrement component stock at sale time.
7. **`purchase_orders`**: `po_id`, `sku`, `store_id`, `quantity`, `order_date`, `expected_arrival_date`, `actual_arrival_date`, `status`, `is_synthetic`.
   - *Reasoning:* Feeds both in-transit stock arrivals and empirical lead-time derivation.
8. **`calendar`**: `date`, `holiday_name`, `is_holiday`, `is_makeup_workday`, `event_name`.
   - *Reasoning:* Contains **generic calendar fields only** (populated for real data with `chinesecalendar` to cover statutory holidays, moving lunar holidays like Spring Festival, and make-up working days). M5-specific `snap_ca`, `snap_tx`, `snap_wi` are stored as separate extra features outside the unified schema.
9. **`promotions`**: `promo_id`, `name`, `start_date`, `end_date`, `promo_type` (`percentage_discount` | `fixed_price` | `spend_x_save_y` | `buy_with_gift`), `discount_rate`, `special_price`, `threshold_amount`, `save_amount`, `gift_sku`, `gift_qty`, `source` (`merchant` | `inferred` | `synthetic`), `is_confirmed`.
10. **`promotion_scopes`**: `promo_id`, `scope_type` (`store` | `category` | `sku`), `scope_value`.
    - *Reasoning:* Normalized child table (one row per store/category/SKU value) for clean PostgreSQL migration.

### 5.2 Phase 2 Deferred Forecasting & Replenishment Reference Specs **[DEFERRED — PRESERVED]**
- **Inventory Logic Placement:** `domain/inventory.py` (not `data/` or `replenishment/`) because both `data/cleaning.py` (reconstructing daily stock to flag stockout-zero sales) and `replenishment/` depend on it—prevents circular dependencies.
- **Synthetic Operational Data Isolation:** Lives in `data/synthetic_ops.py` (separate from `m5_adapter.py`). Generates `inventory_ledger`, `purchase_orders`, `product_barcodes`, randomized `lead_time_days` in `[5, 14]`, `moq`, `pack_size`, `cost`, explicitly flagged `is_synthetic = True`. Real-data import (`file_adapter.py` / `import_service.py`) must reject synthetic-flagged data.
- **M5 Data Strategy:**
  - Raw Kaggle files (`sales_train_evaluation.csv`, `calendar.csv`, `sell_prices.csv`) will be placed in `data/raw/m5/` later; until then, develop with a small built-in M5-format sample in `data/samples/m5_sample/`.
  - Local default: `HOUSEHOLD` category, 1–2 stores (`CA_1`, `TX_1`), **stratified sampling by demand class** (not top sellers only). Colab runs `HOUSEHOLD` across all 10 stores.
  - M5 promotions are inferred from weekly `sell_price` drops **≥ 5% below** the SKU's 8-week trailing max price and written into `promotions` + `promotion_scopes` (flagged inferred/synthetic) so M5 and real data share the exact same promo pipeline. Calendar events (`event_name_1`/`event_name_2`) and `snap_*` remain calendar/extra features and are **not** counted as promos.
- **Data Cleaning & Data Quality Report:**
  - Fill missing `(store_id, sku, date)` sales dates with `0`; if derived stock on that date was `<= 0`, flag as `is_stockout = True` rather than true zero demand.
  - Quality report checks: missing values, duplicates, negative quantities, unmatched SKU codes, suspected stockout days, suspected bulk-order outliers (`quantity > max(5 * nonzero_median, mean + 4 * std)` and `quantity >= 5`), suspected promotions inferred from sales price drops when historical promos were not back-filled, stocktake discrepancies suggesting unrecorded disassembly/assembly, missing/duplicate `is_primary_source` for multi-set non-purchasable components, and items with insufficient history.
  - **Manual confirmation rule:** Auto-detected suspected bulk orders and suspected promotions are **only flagged** in the Data Quality Report—never auto-excluded/applied without manual confirmation.
- **Promotions Feature Engineering & Statistical-Model Handling:**
  - Effective discount rate:
    - `percentage_discount`: `discount_rate`
    - `fixed_price`: `(list_price - special_price) / list_price`
    - `spend_x_save_y`: `save_amount / threshold_amount`
    - `buy_with_gift`: `(gift_retail_price * gift_qty) / (sku_price + gift_retail_price * gift_qty)` — **must use gift retail price, NOT cost**.
  - Overlapping promos on the same `(store_id, sku, date)`: pick highest effective discount by default (`promo_overlap_strategy = "max_discount"`, configurable).
  - Model promo features: `promo_flag`, `effective_discount_rate`, `promo_type`, `day_of_promo`, `days_until_promo_start`, `days_since_promo_end`.
  - Statistical-model SKU promo handling:
    - Regular-demand SKUs with upcoming promotions are routed to **LightGBM** instead of ETS.
    - SKUs using statistical models (e.g., intermittent Croston/TSB) get a **category-level average promo uplift factor** (bucketed by discount-rate band) applied to their baseline forecast.
    - What-if simulator runs local inference against the saved **full `MLForecast` object** for ML SKUs, applies the category-level uplift for statistical SKUs, and displays an **uncertainty warning** when a SKU uses statistical uplift or has few/identical historical promos (showing category-level average promo effect as reference).
- **Forecasting, Cold-Start & Evaluation:**
  - Daily forecasts, **28-day horizon**, per `(store_id, sku)`.
  - Demand classification via SBC (ADI threshold `1.32`, $\text{CV}^2$ threshold `0.49`) into `regular` / `intermittent` / `cold_start`.
  - Models: Baselines (`SeasonalNaive` lag-7, `MovingAverage`), Statistical (`AutoETS`, `CrostonSBA`, `TSB`), ML (`mlforecast` + `LightGBM` with lags, rolling stats, weekday/month, holidays, promos, price, conformal prediction intervals).
  - Cold-start: borrow history via `products.successor_of` when available; else average of similar items in same category or proportional share of category sales.
  - Evaluation: strict no-leakage rolling-origin time series cross-validation using **WAPE** and **MAE** (never MAPE), reported overall, by category, and by demand class.
- **Replenishment & Urgency Rules:**
  - **Lead time ($L$):** Median of `(actual_arrival_date - order_date)` across the last **10** completed POs, requiring at least **3** completed POs before overriding `products.lead_time_days`, which falls back to default **7 days**.
  - **Service level:** Default **95%** (configurable in config & UI; per-category overrides supported via `category_service_levels`).
  - **Safety stock ($SS$):**
    - Regular SKUs: standard deviation of **cumulative forecast error over lead time** from backtest residuals; fallback to historical daily demand std ($\sigma \cdot \sqrt{L}$) when residuals are insufficient.
    - Intermittent SKUs: derived from **prediction-interval upper quantiles** at the target service level.
  - **Reorder point:** $\text{ROP} = \bar{d} \cdot L + SS$.
  - **Demand conversion before replenishment:** Forecast at customer-bought (`is_sellable`) SKU level, then convert along `bundle_components` onto `is_purchasable = True` SKUs (virtual bundles → components; non-purchasable components → factory set rounded up by units per set; directly purchasable components → direct purchase). Add `buy_with_gift` estimated gift consumption to gift SKU demand. Only output replenishment recommendations for `is_purchasable = True`.
  - **Stockout simulation:** Day-by-day starting from on-hand stock, adding open in-transit POs on their `expected_arrival_date`, subtracting daily forecasted demand.
  - **Order date:** `expected_stockout_date - lead_time - buffer_days` (default `buffer_days = 2`). For future promotions, also work backward from lead time so stock arrives before `promo.start_date` and emit a `"promo_stock_up"` alert.
  - **Order quantity:** Coverage `N = review_period_days (7) + lead_time_days`. Raw `qty = forecast_next_N_days + SS - on_hand - in_transit`. If `qty > 0`, `order_qty = max(moq, ceil(qty / pack_size) * pack_size)`; else `0`.
  - **6 Urgency Groups (strict precedence order):**
    1. `out_of_stock`: on-hand ≤ 0 (if an open PO exists, display `"ordered, expected arrival <date>"`).
    2. `order_today`: `recommended_order_date <= today` **OR** `(on_hand + in_transit) <= ROP`.
    3. `order_within_7_days`: `recommended_order_date` in next 1–7 days.
    4. `dead_stock`: on-hand > 0 AND 0 sales in last **90** days (configurable).
    5. `overstocked`: projected days of supply > **60** days (configurable).
    6. `healthy`: all remaining active purchasable SKUs.
  - **Overview KPIs:** Display **three separate numbers**: `out_of_stock`, **about to stock out** (`order_today`, excluding `out_of_stock`), and `order_within_7_days`, plus overstocked, dead stock, promo stock-up alerts, and next-week total forecast.
  - **All-Stores View:** Compute replenishment per store and sum quantities/metrics per SKU, displaying the most urgent status per SKU; **never pool inventory across stores**.

---

## 6. Previously Attempted and Rejected Approaches

### 6.1 Environment & Execution Attempts **[VERIFIED]**
1. **Direct `uv` / `conda` / `pip` commands in PowerShell:** Failed because none were on `PATH` (only `python` 3.14.2 and `py` were available). Resolved by installing `uv` via `python -m pip install --upgrade uv` and invoking `python -m uv`.
2. **Running directly on system Python 3.14.2:** Rejected proactively due to `numba`/`statsforecast` wheel risk on Python 3.14; created isolated Python 3.12.16 `.venv` instead.
3. **`uv` hardlinking across C: and E: drives:** Emits a harmless fallback-to-copy warning (`Failed to hardlink files; falling back to full copy`). Can be silenced with `UV_LINK_MODE=copy` if needed.

### 6.2 Design Approaches Revised / Rejected During Planning **[VERIFIED FROM DESIGN REVIEW]**
- **Monolithic `services/pipeline.py`** → Rejected; split into `import_service.py`, `forecast_service.py`, `replenishment_service.py`.
- **Pydantic for DataFrame validation** → Rejected; use `pandera` for DataFrames and `pydantic` only for config & DTOs.
- **`data/inventory.py` in data layer** → Rejected; moved to `domain/inventory.py` as core business logic.
- **Synthetic ops inside `m5_adapter.py`** → Rejected; isolated into `data/synthetic_ops.py` with `is_synthetic=True` guard.
- **Top-sellers-only M5 local sampling** → Rejected; replaced with stratified sampling across demand classes.
- **Pooling in-transit stock on Day 0** → Rejected; POs arrive day-by-day on `expected_arrival_date`.
- **Ignoring in-transit stock in `order_today` ROP trigger** → Rejected; changed to `(on_hand + in_transit) <= ROP` to prevent duplicate orders.
- **Simple MOQ rounding without case packs** → Replaced with `max(moq, ceil(qty / pack_size) * pack_size)`.
- **Auto-excluding suspected bulk orders** → Rejected; flag only in Data Quality Report until manually confirmed.
- **Exploding all bundles pre-forecast** → Rejected; forecast at scanned/sellable SKU level, then convert demand to purchasable SKUs along `bundle_components`.
- **`is_virtual_bundle` on `bundle_components`** → Rejected; moved to `products.bundle_type` (`none` / `factory_set` / `virtual_bundle`).
- **Inline `stores`/`scope_values` columns on `promotions`** → Rejected; normalized into `promotion_scopes (promo_id, scope_type, scope_value)`.
- **M5 `snap_*` inside unified `calendar` table and counting M5 calendar events as promos** → Rejected; `calendar` keeps generic fields only, `snap_*` are separate M5 extra features, M5 promos come strictly from ≥5% price drops.
- **Saving only the LightGBM booster for local what-if** → Rejected; must serialize the full `MLForecast` object including feature pipeline.
- **Ignoring promos on statistical-model SKUs** → Rejected; regular SKUs with upcoming promos use LightGBM; statistical SKUs use category discount-band uplift + UI uncertainty warning.
- **Computing replenishment in Colab** → Rejected; replenishment runs locally / in backend on demand using live inventory.
- **MAPE metric** → Explicitly rejected due to zero-sales days; use zero-safe WAPE and MAE.
- **Deferring CLI & Colab notebook to Step 5** → Moved up to **Step 4** so full M5 backtesting can run on Colab right after Step 4.

---

## 7. Existing Bugs, Gaps, and Unresolved Issues

### 7.1 Verified Bugs & Existing Code Conflicts **[VERIFIED]**
- **Tests & Lint:** `pytest` 33/33 passed (0 warnings), `ruff check src tests scripts` 0 issues on checkpoint commit `a04901e`.
- **Codebase Conflicts with Phase 1 IMS Plan (to be resolved in Part B, Milestones I1–I6; NOT touched in Part A):**
  1. Legacy SKU-less `food` object (`domain/dto.py`, `domain/schemas.py`, `data/pos_sales_adapter.py`, `configs/pos_food_rules.yaml`, `services/import_service.py`) conflicts with **C06** (homemade foods are inventory-tracked normal SKUs). Non-destructive migration plan is in [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md) Section 4.
  2. `pos_import.blank_received_policy = "unpriced"` (PROVISIONAL) in `configs/default.yaml` & `config.py` conflicts with **C14** (confirmed `"gift"`, non-provisional).
  3. Broad `qty_raw < 0` return check in `pos_sales_adapter.py` conflicts with **C15** (scoped `-1` non-return shortage = `0` rule for order `1007137`).
  4. `domain/inventory.py` lacks `stock_status` (`sellable` vs. `damaged`) separation in `compute_on_hand_stock()`, skips non-resalable returns instead of posting to `damaged`, uses `reason='sale'` for gifts instead of `gift_out`, and lacks count-vs-weight validation & `"X 套 + Y 件"` formatting.
  5. Existing Pandera schemas/enums lack new IMS fields (`products.brand/spec/unit_of_measure/pieces_per_set/pieces_per_set_confirmed/status/is_inventory_tracked`; `inventory_ledger.stock_status/expiry_date/note/source/import_batch_id` + 3 new reasons; `purchase_orders.received_qty` + `partially_received`; `sku_mapping.status`; `sales.order_ref/exchange_ref`).
  6. `import_service.py` auto-applies `sku_mapping` without checking `status == 'confirmed'` (conflicts with **C18**).
  7. `config.py` and `.gitignore` do not yet include `REPLENISH_DB_PATH` / `*.db` ignore rules.

### 7.2 Known Environmental & Setup Gaps **[VERIFIED]**
1. **Git:** Initialized on `main`. Checkpoint commit **`a04901e` (`"Step 2b: POS adapter fixes"`)** committed locally on 2026-12-11 (not pushed yet; `2b92283` is on `origin/main`). Zero files under `data/raw/` or `data/processed/` are tracked or committed.
2. **Store-owner IMS inputs needed for live store launch (see `docs/ims_phase1_spec.md` Section 2):** Confirmed product master (`brand`, `category`, `unit_of_measure`, `pieces_per_set` confirmations, `is_inventory_tracked`), physical opening stocktake (`whole_sets` + `loose_pieces`, optional `expiry_date`), optional low-stock thresholds, and open POs.
3. **Preserved Phase 2 assets:** `data/samples/m5_sample/`, `data/samples/templates/`, `data/processed/real_sales_2023_2025/`, and all Step 2 code remain intact for Phase 2.
4. **Colab Python/wheel compatibility (Deferred to Phase 2):** All 26 exact pins in `pyproject.toml` remain untouched.
5. **`chinesecalendar` year coverage:** `chinesecalendar==1.12.1` supports **2004–2027**.

### 7.3 Open Questions Before Part B (Milestone I1) **[ASSUMPTION / OPEN QUESTION]**
*(All forecasting/training-only questions have been moved to Section 5.0 Deferred Backlog **D01–D06**; duplicate SKU merges & component SKUs are in **U01–U02**.)*

Small confirmations needed before starting **Milestone I1** (see also `docs/ims_phase1_spec.md` Section 8.2):
1. **Default `store_id` (`A01`):** Use `"MAIN_STORE"`?
2. **SKU format for new/migrated products (`A02`):** Owner-supplied custom SKUs, or allow auto-generated / name-based SKUs when seeding draft products from 2023–2025 POS catalog?
3. **In-store breakage (`A03`):** Post paired adjustment (`sellable -qty` + `damaged +qty`) when marking shelf stock damaged, and deduct from `damaged` on `damaged_writeoff`?
4. **Negative-stock guard (`A04`):** Warn and allow save only with explicit confirmation checkbox + non-empty `note`?
5. **Streamlit landing page (`A06`):** Open `app/Home.py` directly on **Sales Entry** (top-priority daily task) with **Dashboard** as page 1, or keep **Dashboard** as `Home.py`?

### 7.4 Audit of POS Adapter (2026-12-10) & Superseded Status **[VERIFIED]**
All 6 audit items from 2026-12-10 were fixed and checkpointed in commit **`a04901e`** (`pytest` 33/33, `ruff` 0 issues):
1. Blank `实收` policy & payment-type reporting were implemented with provisional default `"unpriced"` (gift share dropped 22.77% → 0.70% on sales-only; 20.02% → 0.90% combined). **Superseded by Store-Owner Confirmation C14 (2026-12-11):** blank/`"-"` in `实收` is now **confirmed** as free gift (reduces stock, 0 revenue); default changes to `"gift"` (non-provisional) in Milestone I1.
2. `折扣` parsing (`parse_chinese_discount`) → `sales.discount_rate` (718 daily sales rows; suspected promos dropped 389 → 37). **Confirmed C16:** store original discount, never auto-classify as promo.
3. Paid lines (`实收 > 0`) are strictly never gifts (**Confirmed C14**).
4. Raw free-text `商品备注` never persisted (**Confirmed C19**).
5. `scripts/build_pos_quality_report.py` moved Plotly strictly outside `src/replenish/` (**Confirmed C20**).
6. Mutually-exclusive sales counts reconciled cleanly (`2,822` total).

---

## 8. Revised Development Roadmap (A2)

### Phase 1 (Active Priority) — Inventory Management System (IMS)
Implement strictly in order **I1 → I5** (build **I6 only if requested after I5**), one milestone at a time, with full unit/integration tests and `HANDOVER.md` updated after each milestone. Full specification & acceptance criteria: [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md).

- **Milestone I1 — Product Master, SQLite Schema & Config Rules:** `storage/sqlite_store.py` (append-only `inventory_ledger` + `REPLENISH_DB_PATH`), `.gitignore` (`*.db`), `configs/product_classification.yaml` (`佐不凡/condiment`, `蜗品`, `Tupperware`, homemade foods tracked, services non-tracked), `config.py` (`blank_received_policy="gift"` non-provisional, `db_path`), updated enums/schemas/templates, `services/product_service.py` (CRUD, template import, unconfirmed `pieces_per_set` suggestions, `sku_mapping` pending queue, non-destructive legacy `food` draft seed helper).
- **Milestone I2 — Opening Stocktake & Stock Queries:** Extend `domain/inventory.py` (`stock_status`-aware ledger sum, count-vs-weight UoM enforcement, `"X 套 + Y 件"` display formatter), `services/inventory_service.py` (opening stocktake import w/ sets + loose pieces + optional `expiry_date`, current stock query, movement history query).
- **Milestone I3 — Transaction Services:** `services/sales_service.py` (atomic multi-line manual `sale`, `gift` → `gift_out` with 0 revenue, resalable vs. `damaged` `return`, linked 2-entry `exchange`, whole set vs. single pieces, negative-stock warning requiring note), plus manual `receipt`, `damaged_writeoff`, `manual_adjustment`, and reversing entries in `inventory_service.py`.
- **Milestone I4 — Stocktake Sessions & Purchase Orders:** `services/stocktake_service.py` (count sets + loose pieces + optional `expiry_date` → variance `stocktake_adjustment`) and `services/po_service.py` (PO creation + partial/full receipts updating `received_qty`/`status` and posting `receipt` ledger entries with `ref_id=po_id`).
- **Milestone I5 — Thin Streamlit IMS UI & Dashboard:** `services/dashboard_service.py` and 7 thin Streamlit pages (`Sales Entry` primary, `Dashboard` showing stock by brand/category as `X 套 + Y 件`, low stock vs. manual `stock_thresholds`, out of stock & recent movements, `Products`, `Stock & Movements`, `Stocktake`, `Other Transactions`, `Purchase Orders`). Verified end-to-end with zero forecast artifacts present.
- **Milestone I6 *(Optional — only on request after I5)* — Post-Cutoff POS Export Import:** Idempotent import (`import_batches` file hash + cutoff date), scoped `-1` shortage rule (order `1007137` → `0` with traceable note + raw `-1` preserved; `'退货'` rows stay returns), set-fraction conversion `round(qty × pieces_per_set)` routing non-integer cases (`0.5 × 3 = 1.5`) and unmatched names to `import_review_queue`.

---

### Phase 2 (Deferred — Preserved Intact, Not Deleted) — Forecasting, Replenishment & Mobile Scanning
> **Preservation Note:** All existing Step 1–2 code (`m5_adapter.py`, `synthetic_ops.py`, `file_adapter.py`, `pos_sales_adapter.py`, `cleaning.py`, `quality.py`, `domain/bundles.py`, `domain/promotions.py`), tests, `data/samples/`, and `data/processed/real_sales_2023_2025/` remain intact for Phase 2. Phase 1 manual sales accumulate directly in SQLite `sales` + `products` so Phase 2 forecasting can train on clean store history.

- **Deferred Step 3 — Demand Classification, Forecasting Models & Parquet Store:**
  - Implement `forecasting/classifier.py` (SBC ADI / $\text{CV}^2$), `baselines.py` (`SeasonalNaive`, `MovingAverage`), `statistical.py` (`AutoETS`, `CrostonSBA`, `TSB` + category discount-band promo uplift), `ml.py` (`mlforecast` + `LightGBM` with lags, rolling stats, weekday/month, holidays/Chinese calendar, promo features, price, conformal intervals, what-if inference), `cold_start.py` (`successor_of`, else category average/share), `engine.py` (routing including regular+upcoming-promo→LightGBM, per-SKU chosen model tracking).
  - Implement `storage/base.py` and `storage/parquet_store.py` (forecast Parquet, backtest Parquet, run metadata JSON, and full serialized `MLForecast` pipeline via `joblib`).
  - **Tests:** `tests/test_forecasting.py`.
- **Deferred Step 4 — Rolling-Origin Backtesting, CLI & Colab Notebook:**
  - Implement `evaluation/metrics.py` (zero-safe WAPE, MAE, cumulative lead-time error residuals) and `evaluation/backtest.py` (strict no-leakage rolling-origin CV, comparison table by category & demand class).
  - Implement `services/forecast_service.py`, wire `cli.py` (`prepare-data`, `backtest`, `forecast`), and create `notebooks/train_colab.ipynb`.
  - **Tests:** `tests/test_classifier_and_backtest.py` (including strict no-leakage backtest test).
- **Deferred Step 5 — Automated Statistical Replenishment Engine & E2E Test:**
  - Implement `replenishment/calculator.py`, `replenishment/urgency.py` (6 groups, Excel export), `services/replenishment_service.py`, and `replenish` CLI subcommand.
  - **Tests:** `tests/test_replenishment.py` and `tests/test_end_to_end.py`.
- **Deferred Step 6 — Forecasting & Promotions Streamlit Pages + Mobile Barcode App (Flutter + FastAPI + Postgres):**
  - Add Forecasting / Replenishment List / SKU Detail / Model Evaluation / Promotions What-If pages; migrate SQLite → PostgreSQL + FastAPI; build Flutter web/iOS/Android app with offline barcode scanning & stocktake sync; add expiry alerts / lot-level FIFO.
- **Deferred Step 7 — Full Phase 2 Documentation & Final Verification.**

---

## 9. Development Standards, Requirements, and Constraints

1. **Plan & Stepwise Execution:** Implement step by step. For multi-file or architectural changes, confirm plans/assumptions with the user first. After every step, show exact commands to run and brief validation results.
2. **Never Choose Unclear Business Assumptions Silently:** Explicitly list unclear domain/business assumptions and ask the user to confirm.
3. **Strict Verification Reporting:** Always list modified files and verification procedures performed, and strictly distinguish **"Tested and Passed"** vs. **"Not Verified"**.
4. **Architectural Guardrails:**
   - Zero `streamlit` imports inside `src/replenish/`.
   - No hardcoded Windows/Linux paths; use `pathlib.Path` + `config.py` / env vars.
   - Do not upgrade pinned dependency versions or introduce heavyweight libraries without explicit user approval.
   - Never hardcode secrets, tokens, or credentials in code, notebooks, logs, or git history.
5. **Code Style & Quality Gates:**
   - Python 3.12 type annotations (`from __future__ import annotations`).
   - Pass `.\.venv\Scripts\ruff.exe check src tests` (`line-length = 100`, `select = ["E", "F", "I", "UP", "B"]`, `ignore = ["E501"]`).
   - Pass `.\.venv\Scripts\pytest.exe -v`.
   - Follow Principle of Minimal Changes; do not rewrite unrelated code.

---

## 10. Current Code Status and Testing Results

### Verification Commands (Windows PowerShell)
```powershell
# Verify Python version in .venv
.\.venv\Scripts\python.exe --version

# Verify CLI entry point
.\.venv\Scripts\replenish.exe --version

# Run tests
.\.venv\Scripts\pytest.exe -v

# Run linter
.\.venv\Scripts\ruff.exe check src tests
```

### Latest Verified Results **[VERIFIED — Tested and Passed]**
| Check | Result | Notes |
| :--- | :--- | :--- |
| `.\.venv\Scripts\python.exe --version` | **Passed** (`Python 3.12.16`) | Created via `python -m uv venv .venv --python 3.12` |
| `.\.venv\Scripts\replenish.exe --version` | **Passed** (`tupperware-replenish 0.1.0`) | Version sourced from `replenish.__version__` |
| `.\.venv\Scripts\pytest.exe -v` | **Passed** (`33 passed in 4.80s`, 0 warnings) | All 6 test files covering Step 1 + Part A + Step 2 + POS fixes 1–4 |
| `.\.venv\Scripts\ruff.exe check src tests scripts` | **Passed** (`All checks passed!`) | Zero lint errors across `src/`, `tests/`, and `scripts/` |
| Installed vs. pinned versions (all 26 pins) | **Passed** | Includes Part A pins: `cloudpickle==3.1.3`, `fsspec==2026.9.0`, `numba==0.68.1`, `llvmlite==0.50.0`, `statsmodels==0.15.0` |
| `.\.venv\Scripts\python.exe scripts\build_pos_quality_report.py` | **Passed** | 526 products, 2,822 daily sales rows (`sold_paid=1888, sold_unpriced=848, sold_gift=27, ret_paid=38, ret_unpriced=21, ret_gift=0`), 718 recorded-discount rows, 37 unrecorded suspected promos, 945 blank-received lines reported by `支付类型`, 674 `food` rows (16 gifts, 15 unpriced), `has_errors=False`, HTML written to `data/processed/real_sales_2023_2025/quality_report.html` |
| `import_m5` on `data/samples/m5_sample` | **Passed** | 1,999 panel rows, 6 detected stockout days, 14 inferred price-drop promos |
| `import_real_files` on `data/samples/templates` | **Passed** | All 10 store-owner Excel templates validated with `has_errors=False` |
| Zero `plotly` / `streamlit` imports in `src/replenish/` | **Passed** | Verified via `Select-String` (docstring mentions only) |

### Not Verified / Pending
- **Phase 1 IMS Milestones I1–I5** (and optional I6) — Part A design spec complete ([docs/ims_phase1_spec.md](docs/ims_phase1_spec.md)); awaiting user approval before implementing Milestone I1.
- **Phase 2 (Deferred):** Old Steps 3–7 (forecasting, Colab backtesting, automated statistical replenishment, mobile barcode app).
- Pushing local checkpoint commit `a04901e` + Part A doc updates to `origin/main`.
