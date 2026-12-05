# Project Handover Document — Tupperware Sales Forecasting & Replenishment Recommendation System

> **Purpose:** Complete, self-contained handover for a new assistant or engineer with **no prior conversation history** to continue development immediately from **Step 3**.
>
> **Status Legend used throughout this document:**
> - **[VERIFIED]** — Confirmed directly from files on disk or executed commands in this workspace (`e:\Project\demo`).
> - **[APPROVED SPEC — NOT YET IMPLEMENTED]** — Explicitly agreed with the user during planning, to be implemented in Steps 3–7.
> - **[ASSUMPTION / OPEN QUESTION]** — Not yet explicitly confirmed by the user; **must be asked before implementing** rather than chosen silently.

---

## 1. Project Background and Final Objectives

### 1.1 Business Context **[APPROVED SPEC]**
This project builds a **Sales Forecasting and Replenishment Recommendation System** for **Tupperware stores and dealers** selling household and kitchen products (food storage containers, bottles, cookware).

Key domain characteristics:
- **Large SKU catalog** with many slow-moving / intermittent-demand items (frequent zero-sales days).
- **Strong promotional and seasonal effects**, including Chinese e-commerce/holiday peaks (618, Double 11 / Singles' Day, Spring Festival / Chinese New Year, statutory holidays and make-up working days) as well as merchant-defined store promotions (percentage discounts, fixed prices, spend-X-save-Y, buy-with-gift).
- **Factory sets vs. components vs. virtual bundles:** Stores sell factory sets as a whole, break factory sets open (disassembly) to sell components individually, assemble sets from individual items, or sell virtual bundles.
- **Data transition plan:** Real store sales/inventory data will be provided later. Until then, development uses the **Kaggle M5 Forecasting dataset** (`HOUSEHOLD` category, closest to Tupperware) plus isolated synthetic operational tables. A unified internal data schema with pluggable adapters ensures switching from M5 to real CSV/Excel—and later to PostgreSQL—requires **zero changes** to forecasting, evaluation, replenishment, or UI code.

### 1.2 Core Questions the System Must Answer **[APPROVED SPEC]**
1. **Demand Forecasting:** Forecast daily sales per `(store_id, sku)` over the next **28 days** (summary views may display weekly totals), accounting for intermittent demand, promotions, price, calendar/holidays, and cold-start items.
2. **Replenishment Recommendation:** Combine live on-hand inventory (derived strictly from `inventory_ledger`), open in-transit `purchase_orders`, and forecasted sales to compute:
   - Expected stockout date (day-by-day simulation with PO arrivals)
   - Safety stock ($SS$) and reorder point ($\text{ROP}$)
   - Recommended order date and recommended order quantity (respecting `pack_size` and `moq`, converted to `is_purchasable = True` SKUs)
   - Urgency classification across 6 groups + promo stock-up alerts

### 1.3 Long-Term Phased Roadmap **[APPROVED SPEC]**
- **Phase 1 (Current Scope — Steps 1–7):** Standalone core Python package (`src/replenish/`), Pandera-validated unified schema, M5 + CSV/Excel adapters, Nixtla `statsforecast` + `mlforecast` (LightGBM), Parquet forecast storage, CLI, Google Colab training notebook, and a thin 6-page Streamlit prototype UI.
- **Phase 2+ (Future):** FastAPI + PostgreSQL backend, Flutter frontend (compiled to web + iOS/Android) supporting barcode scanning for stocktaking including offline scanning with later sync.
- **Explicitly Deferred Future Features:**
  - "Suggest breaking a factory set" when a component can be both directly purchased and obtained via disassembly (Phase 1 defaults to direct purchase).
  - Inter-store transfer suggestions (Phase 1 computes replenishment strictly per store without pooling inventory across stores).

---

## 2. Current Technology Stack and System Architecture

### 2.1 Host Environment & Virtual Environment **[VERIFIED]**
- **Host OS:** Windows (PowerShell 5.1 shell; note `&&` is unsupported—use `;`).
- **System Python:** `Python 3.14.2` (`conda` and standalone `pip`/`uv` are not on system `PATH`; `uv 0.13.13` was installed via `python -m pip install --upgrade uv` into Python 3.14).
- **Project Virtual Environment:** `.venv` at `e:\Project\demo\.venv`, created via `python -m uv venv .venv --python 3.12`, running **`Python 3.12.16`**.
- **Repository Hosting Plan:** User intends to push to a **private GitHub repository** (note: `.git` is **not initialized yet** — see Section 7).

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

### 2.3 System Architecture & Execution Split **[APPROVED SPEC]**
- **Strict UI/Core Separation:** All domain logic, data ingestion, cleaning, forecasting, evaluation, storage, and replenishment live in `src/replenish/` with **zero Streamlit imports**. The Streamlit app (`app/`) only calls `replenish.services.*` and `replenish.storage.*`, so FastAPI can call the exact same service layer in Phase 2.
- **Local vs. Google Colab Split:**
  - **Google Colab (`notebooks/train_colab.ipynb`):** Used *only* for heavy model training, rolling-origin backtesting, and batch forecasting (`HOUSEHOLD` across all 10 M5 stores). Clones the private GitHub repo, runs `pip install -e .`, mounts Google Drive, configures paths via `REPLENISH_*` env vars, calls only core package/CLI functions (zero business logic in the notebook), and writes outputs to Google Drive:
    - Forecast Parquet files
    - Backtest metrics Parquet
    - Run metadata JSON (`run_id`, timestamp, data date range, chosen model per SKU, parameters, backtest metrics)
    - Serialized **full `MLForecast` object** (including feature pipeline, not just the LightGBM booster) for local promo what-if simulation
  - **Local Machine (Windows):** Runs data-prep development, real-data imports, **on-demand replenishment calculation** (never computed in Colab because it depends on the latest inventory), Streamlit UI (reads stored forecast Parquet/metadata from local or Drive-synced directory), and tests.
- **Pluggable Storage & Data Boundaries:**
  - `data/base.py`: Abstract `DataSource` protocol (future `PostgresDataSource` swaps in here).
  - `storage/base.py`: Abstract `ForecastStore` protocol (Phase 1 `parquet_store.py` maps 1-to-1 to future PostgreSQL `forecast_runs` and `forecasts` tables).
  - `services/`: Split into 3 focused facades: `import_service.py`, `forecast_service.py`, `replenishment_service.py`.
- **Cross-Platform Paths:** All paths use `pathlib.Path` resolved via `src/replenish/config.py` and environment variables (`REPLENISH_CONFIG_PATH`, `REPLENISH_DATA_DIR`, `REPLENISH_RAW_M5_DIR`, `REPLENISH_PROCESSED_DIR`, `REPLENISH_FORECASTS_DIR`, `REPLENISH_SAMPLES_DIR`). No hardcoded Windows or Linux paths.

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
     - `quality.py`: full `DataQualityReport` with flag-only suspected bulk orders, suspected promotions, suspected unrecorded disassembly/assembly, primary-source conflicts, discontinued WARNING (stock ≤ 0 + no open POs + no sales in 90d), unmatched SKUs, duplicates, and insufficient history.
     - `cleaning.py`: zero-filled daily demand panel, stockout-zero flagging (`is_stockout`), LightGBM exclusion mask (`lightgbm_train_mask`), and causal 28-day non-stockout median imputation (`impute_stockout_days`) for `statsforecast`.
     - `templates.py` + generated committed fixtures: `data/samples/m5_sample/` (3 M5-format CSVs, 24 stratified `HOUSEHOLD` series) and `data/samples/templates/` (10 store-owner `.xlsx` workbooks with `data` + bilingual `field_descriptions` sheets).
   - **Service Layer:** `src/replenish/services/import_service.py` (`import_from_source`, `import_m5`, `import_real_files`, `save_prepared_dataset`, `load_prepared_dataset`).
   - **Tests:** 26 tests passing across 5 test files (`test_smoke_setup.py`, `test_schemas_and_inventory.py`, `test_bundles_and_promotions.py`, `test_transformations_and_cleaning.py`, `test_adapters_and_import.py`).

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
│   └── column_mappings/
│       ├── default_en.yaml                    # Identity English column mapping for all 10 unified tables
│       └── example_zh.yaml                    # Example Chinese POS/ERP column mapping ("货号" -> sku, etc.)
├── data/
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
│       │   ├── dto.py                         # Pydantic DTOs + UnifiedDataset container
│       │   ├── schemas.py                     # All 10 Pandera DataFrameSchemas + assert_no_synthetic_data guard
│       │   ├── inventory.py                   # Ledger stock, daily stock reconstruction, disassembly/assembly, virtual bundles, PO lead times
│       │   ├── bundles.py                     # Primary-source check, fewest-units fallback, sellable->purchasable fractional conversion
│       │   ├── promotions.py                  # Effective discount, scope matching, daily promo features, buy-with-gift demand, price-drop inference
│       │   └── transformations.py             # sku_mapping, training flag filters, Chinese calendar generator (chinesecalendar)
│       ├── data/
│       │   ├── base.py                        # Abstract DataSource protocol + InMemoryDataSource
│       │   ├── synthetic_ops.py               # Isolated M5 synthetic ops generator (is_synthetic=True, lead time 5-14d)
│       │   ├── m5_adapter.py                  # M5 loader -> unified schema, SBC stratified sampling, extra_features["m5_snap"], price-drop promos
│       │   ├── file_adapter.py                # Real CSV/Excel loader w/ YAML/JSON column mapping + strict synthetic rejection
│       │   ├── quality.py                     # Post-import DataQualityReport (flag-only suspected bulk/promo/disassembly/discontinued)
│       │   ├── cleaning.py                    # Zero-filled daily panel, is_stockout, LightGBM mask, causal 28d median imputation
│       │   └── templates.py                   # Generators for store-owner Excel templates and built-in M5 CSV sample
│       ├── services/
│       │   └── import_service.py              # import_from_source, import_m5, import_real_files, Parquet/JSON save & reload
│       ├── storage/__init__.py                # Step 3
│       ├── forecasting/__init__.py            # Step 3
│       ├── evaluation/__init__.py             # Step 4
│       └── replenishment/__init__.py          # Step 5
└── tests/
    ├── conftest.py                            # Shared fixtures (app_config, sample_real_dataset, m5_sample_dir, templates_dir)
    ├── test_smoke_setup.py                    # Step 1 + Part A smoke tests (3 tests)
    ├── test_schemas_and_inventory.py          # Pandera schemas, synthetic guard, ledger, disassembly/assembly, PO lead times (7 tests)
    ├── test_bundles_and_promotions.py         # Primary sources, fractional bundle conversion, promo scopes/overlap/gift/inference (6 tests)
    ├── test_transformations_and_cleaning.py   # sku_mapping, training filters, Chinese calendar, stockout mask & causal imputation (4 tests)
    └── test_adapters_and_import.py            # M5 sample, templates, YAML/JSON mappings, malformed/synthetic errors, quality report (6 tests)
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

## 5. Technical Decisions and Their Reasoning

All decisions below were **explicitly approved by the user** during design review.

### 5.1 Unified 10-Table Internal Data Schema **[APPROVED SPEC]**
Validated with **Pandera** (DataFrame schemas). **Pydantic** is used only for config and DTOs.

1. **`products`**: `sku`, `name`, `category`, `cost`, `price`, `lead_time_days`, `pack_size`, `moq`, `successor_of`, `is_active`, `is_purchasable`, `is_sellable`, `bundle_type` (`none` | `factory_set` | `virtual_bundle`), `is_synthetic`.
   - *Reasoning:* `bundle_type` belongs on the product itself; `is_purchasable` and `is_sellable` cleanly separate forecasting scope (sellable) from purchasing scope (purchasable); `successor_of` enables cold-start history borrowing.
2. **`product_barcodes`**: `barcode`, `sku`, `is_primary`, `is_synthetic`.
   - *Reasoning:* 1-to-many SKU-to-barcode mapping for future Flutter barcode scanning.
3. **`sku_mapping`**: `raw_code`, `sku`, `source_system`.
   - *Reasoning:* Normalizes inconsistent historical or cross-system SKU codes on import.
4. **`bundle_components`**: `bundle_sku`, `component_sku`, `quantity`, `is_primary_source`.
   - *Reasoning:* Stores only composition and primary-source designation. Every non-purchasable component appearing in multiple factory sets must have **exactly one** `is_primary_source = True`; missing or duplicate primary sources are flagged in the Data Quality Report (fallback: factory set with the fewest total units).
5. **`sales`**: `date`, `sku` *(scanned SKU)*, `store_id`, `quantity`, `price`, `is_return`, `is_resalable`, `is_gift`, `is_bulk_order`, `promo_id`.
   - *Reasoning:* Returns are recorded separately (never netted against sales); gifts and bulk orders are flagged so training can exclude them by default (configurable) while still decrementing stock in `inventory_ledger`; only resalable returns (`is_resalable = True`) add back to sellable stock.
6. **`inventory_ledger`**: `event_id`, `timestamp`, `sku`, `store_id`, `quantity_change`, `reason` (`opening_balance` | `receipt` | `sale` | `return` | `stocktake_adjustment` | `disassembly` | `assembly`), `operator`, `ref_id`, `is_synthetic`.
   - *Reasoning:* Current and historical stock are *always* derived by summing the ledger (starting from one full stocktake `opening_balance`), supporting auditability, stockout-day reconstruction, and future offline Flutter stocktake sync. `disassembly` records `set -1, components +qty`; `assembly` records `components -qty, set +1`. Virtual bundles sold without an assembly record automatically decrement component stock at sale time.
7. **`purchase_orders`**: `po_id`, `sku`, `store_id`, `quantity`, `order_date`, `expected_arrival_date`, `actual_arrival_date`, `status`, `is_synthetic`.
   - *Reasoning:* Feeds both in-transit stock arrivals and empirical lead-time derivation.
8. **`calendar`**: `date`, `holiday_name`, `is_holiday`, `is_makeup_workday`, `event_name`.
   - *Reasoning:* Contains **generic calendar fields only** (populated for real data with `chinesecalendar` to cover statutory holidays, moving lunar holidays like Spring Festival, and make-up working days). M5-specific `snap_ca`, `snap_tx`, `snap_wi` are stored as separate extra features outside the unified schema.
9. **`promotions`**: `promo_id`, `name`, `start_date`, `end_date`, `promo_type` (`percentage_discount` | `fixed_price` | `spend_x_save_y` | `buy_with_gift`), `discount_rate`, `special_price`, `threshold_amount`, `save_amount`, `gift_sku`, `gift_qty`, `source` (`merchant` | `inferred` | `synthetic`), `is_confirmed`.
10. **`promotion_scopes`**: `promo_id`, `scope_type` (`store` | `category` | `sku`), `scope_value`.
    - *Reasoning:* Normalized child table (one row per store/category/SKU value) for clean PostgreSQL migration.

### 5.2 Confirmed Domain & Modeling Rules **[APPROVED SPEC]**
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

### 7.1 Verified Bugs **[VERIFIED]**
- **None** in Steps 1–2 code (`pytest` 26/26 passed, 0 warnings; `ruff` 0 issues).

### 7.2 Known Environmental & Setup Gaps **[VERIFIED]**
1. **Git repository not yet initialized:** `e:\Project\demo` has no `.git` folder (`git status` fails). Initialize git and configure the private GitHub remote before testing `notebooks/train_colab.ipynb` in Step 4.
2. **Kaggle M5 raw CSVs not downloaded yet:** `data/raw/m5/` does not exist yet. Built-in `data/samples/m5_sample/` is in place and verified; full M5 loader (`M5DataSource`) is wired up and ready once the user drops `sales_train_evaluation.csv`, `calendar.csv`, and `sell_prices.csv` into `data/raw/m5/`.
3. **Colab Python/wheel compatibility not yet verified:** `pyproject.toml` pins all 26 exact versions under `requires-python = ">=3.12,<3.13"` (including `cloudpickle==3.1.3`, `fsspec==2026.9.0`, `numba==0.68.1`, `llvmlite==0.50.0`, `statsmodels==0.15.0` added in Part A). Must verify `pip install -e .` and Python minor version on actual Google Colab runtime in Step 4.
4. **`pydantic-settings==2.16.4` pinned but unused:** `src/replenish/config.py` uses `pydantic.BaseModel` + `yaml` + `os.environ` directly. Keep pinned (do not modify pins without approval).
5. **Config keys for Step 3:** Discount-rate band boundaries for statistical-model category promo uplift will be added to `configs/default.yaml` & `config.py` in Step 3 once confirmed. *(Bulk-order detection, synthetic lead-time range `[5, 14]`, `max_discount`-only overlap, and 90-day discontinued warning were resolved in Part A.)*
6. **`chinesecalendar` year coverage:** `chinesecalendar==1.12.1` supports **2004–2027**. `build_chinese_calendar()` fails loudly with a clear `ValueError` for unsupported years rather than silently treating them as non-holidays; the pin will need an annual user-approved bump when future State Council schedules publish.

### 7.3 Unresolved Business Assumptions & Open Questions **[ASSUMPTION / OPEN QUESTION]**
*(All Step 2 open questions — `promotion_scopes` matching, stockout-zero LightGBM mask + causal 28-day median imputation, discontinued `is_active == False` + 90d WARNING, fractional daily set demand conversion, and `buy_with_gift` per-unit consumption — were **confirmed and implemented in Step 2**.)*

Confirm the remaining items before implementing Steps 3, 5, and 6:

- **Before Step 3 (Forecasting):**
  1. **Discount-rate bands for statistical-model promo uplift:** Confirm band boundaries (e.g., `(0, 10%]`, `(10%, 20%]`, `(20%, 30%]`, `>30%`) and fallback when a category has no historical promos in a band (e.g., all-category average or `1.0x` with an uncertainty warning).
  2. **Routing rule for regular SKUs with upcoming promos:** Confirm "upcoming promotion" means any confirmed promo overlapping the 28-day forecast horizon, and how backtesting evaluates ETS vs. LightGBM on cutoff windows with vs. without promos.
- **Before Step 5 (Replenishment):**
  3. **Promo stock-up alert trigger rule:** Trigger `"promo_stock_up"` when a confirmed future promo starts within `lead_time + buffer_days + review_period` and projected inventory before `promo.start_date` cannot cover promo-period forecasted demand + safety stock?
- **Before Step 6 (Streamlit UI):**
  4. **Persisting manual confirmations from Data Import UI:** Store merchant confirmations for suspected bulk orders and suspected promotions as local Parquet/JSON override files under `data/processed/` (later migrating to Postgres columns)?

---

## 8. Upcoming Development Tasks (Steps 3–7)

Follow the approved step order strictly; after each step, show how to run it and report concise validation results. *(Step 1 + Part A and Step 2 are complete.)*

### Step 3 — Demand Classification, Forecasting Models & Parquet Store
- Implement `forecasting/classifier.py` (SBC ADI / $\text{CV}^2$), `baselines.py` (`SeasonalNaive`, `MovingAverage`), `statistical.py` (`AutoETS`, `CrostonSBA`, `TSB` + category discount-band promo uplift), `ml.py` (`mlforecast` + `LightGBM` with lags, rolling stats, weekday/month, holidays/Chinese calendar, promo features, price, conformal intervals, what-if inference), `cold_start.py` (`successor_of`, else category average/share), `engine.py` (routing including regular+upcoming-promo→LightGBM, per-SKU chosen model tracking).
- Implement `storage/base.py` and `storage/parquet_store.py` (forecast Parquet, backtest Parquet, run metadata JSON, and full serialized `MLForecast` pipeline via `joblib`).
- **Tests:** `tests/test_forecasting.py` (all model families, promo features, statistical promo uplift, what-if simulator, Parquet store + `MLForecast` round-trip).

### Step 4 — Rolling-Origin Backtesting, CLI & Colab Notebook *(Colab-Ready Milestone)*
- Implement `evaluation/metrics.py` (zero-safe WAPE, MAE, cumulative lead-time error residuals) and `evaluation/backtest.py` (strict no-leakage rolling-origin CV, comparison table by category & demand class).
- Implement `services/forecast_service.py` (backtest, batch forecast, store persistence, what-if & category uplift reference).
- Wire `cli.py` subcommands: `prepare-data`, `backtest`, `forecast`.
- Create `notebooks/train_colab.ipynb` (thin runner: `git clone` → `pip install -e .` → Google Drive env vars → `replenish` CLI calls; zero business logic).
- **Tests:** `tests/test_classifier_and_backtest.py` including an explicit **strict no-leakage backtest test**.

### Step 5 — Replenishment Engine, `replenish` CLI & End-to-End Test
- Implement `replenishment/calculator.py` (residual & quantile SS, ROP, sellable→purchasable demand conversion, `buy_with_gift` demand propagation, day-by-day stockout simulation with PO arrivals, promo stock-up backward scheduling, `pack_size`/`moq` order qty rounding).
- Implement `replenishment/urgency.py` (6-group precedence, `(on_hand + in_transit) <= ROP`, OOS open-PO arrival note, per-store summed all-stores view, `.xlsx` export).
- Implement `services/replenishment_service.py` and add `replenish` subcommand to `cli.py`.
- **Tests:** `tests/test_replenishment.py` (comprehensive coverage of all replenishment formulas & edge cases) and `tests/test_end_to_end.py` (full sample-data pipeline `prepare-data` → `backtest` → `forecast` → `replenish`).

### Step 6 — 6-Page Streamlit Prototype UI
- Build `app/Home.py` (Overview: 3 separate alert KPIs, overstock, dead stock, promo stock-up, next-week forecast), `app/state.py`, `app/charts.py`, and pages:
  - `1_Replenishment_List.py` (6 groups, store/all-stores toggle, OOS PO arrival note, Excel export)
  - `2_SKU_Detail.py` (sales history + forecast intervals + projected inventory curve w/ PO arrivals + stockout & order date markers)
  - `3_Model_Evaluation.py` (backtest WAPE/MAE comparison by model, category & demand class)
  - `4_Data_Import.py` (CSV/Excel upload, mapping config selector, Excel template downloads, Data Quality Report + manual confirmation controls for suspected bulk orders & suspected promos)
  - `5_Promotions.py` (promo CRUD + what-if discount simulator showing forecast sales, prediction intervals, required stock, category reference, and sparse-history uncertainty warnings)

### Step 7 — Full README & Final Verification
- Complete `README.md` covering `uv` + Python 3.12 setup, Kaggle M5 download & placement, CLI commands, Colab workflow, Streamlit UI, and switching to real data.
- Run full `pytest`, `ruff`, CLI smoke checks, and Streamlit verification.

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
| `.\.venv\Scripts\pytest.exe -v` | **Passed** (`26 passed in 4.00s`, 0 warnings) | All 5 test files covering Step 1 + Part A + all Step 2 modules |
| `.\.venv\Scripts\ruff.exe check src tests` | **Passed** (`All checks passed!`) | Zero lint errors |
| Installed vs. pinned versions (all 26 pins) | **Passed** | Includes Part A pins: `cloudpickle==3.1.3`, `fsspec==2026.9.0`, `numba==0.68.1`, `llvmlite==0.50.0`, `statsmodels==0.15.0` |
| `import_m5` on `data/samples/m5_sample` | **Passed** | 1,999 panel rows, 6 detected stockout days, 14 inferred price-drop promos |
| `import_real_files` on `data/samples/templates` | **Passed** | All 10 store-owner Excel templates validated with `has_errors=False` |
| Zero `streamlit` imports in `src/replenish/` | **Passed** | Verified via `Select-String` (docstring references only) |

### Not Verified / Pending
- Steps 3–7 code & tests (not yet implemented).
- Git initialization & private GitHub push (not yet performed).
- Google Colab Linux `pip install -e .` parity with pinned `pyproject.toml` versions (pending Step 4).
- Kaggle M5 raw CSV ingestion on full dataset (pending user download into `data/raw/m5/`).
