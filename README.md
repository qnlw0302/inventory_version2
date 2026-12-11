# Tupperware Sales Forecasting & Replenishment System

A modular **Sales Forecasting and Replenishment Recommendation System** designed for Tupperware stores and dealers.

> **Project Handover & Full Architecture Spec:** See [HANDOVER.md](HANDOVER.md) for the complete technical design, 10-table unified schema, confirmed business rules, step-by-step roadmap, and open questions.

---

## Current Status

- **Completed:**
  - **Step 1 (+ Part A fixes):** Python 3.12 `.venv` via `uv`, exact pinned dependencies (`pyproject.toml`), cross-platform configuration (`src/replenish/config.py`, `configs/default.yaml`), English/Chinese column-mapping configs (`configs/column_mappings/`), CLI stub (`replenish.__version__`), and smoke tests.
  - **Step 2 (+ Real POS Adapter, Audit Fixes & `food` Object):** All 10 Pandera schemas (`sales` includes `discount_rate` and `is_unpriced`) + strict `FOOD_SCHEMA` (no `sku`, no free-text `remark`, standardized `gift_annotation`) + synthetic-leakage guard, domain logic (`inventory`, `bundles`, `promotions`, `transformations` with `chinesecalendar`), `M5DataSource` + isolated `synthetic_ops.py` + `FileDataSource` + `PosSalesDataSource` (`configs/pos_food_rules.yaml`, strips customer PII, provisional `blank_received_policy="unpriced"`), `scripts/build_pos_quality_report.py` (Plotly kept out of `src/replenish/`), post-import `DataQualityReport` (flag-only), `cleaning.py`, `import_service.py`, committed fixtures under `data/samples/`, and 33 passing tests.
- **Upcoming:** Steps 3–7 — Forecasting models & Parquet store, rolling-origin backtesting + CLI + Colab notebook, replenishment engine, 6-page Streamlit UI, and final documentation.

---

## Architecture Overview

- **Core Package (`src/replenish/`):** Standalone business logic with **zero Streamlit imports**, callable from CLI, Streamlit (Phase 1), and FastAPI (Phase 2+).
  - DataFrame validation via **Pandera**; configuration & DTOs via **Pydantic**.
  - Cross-platform `pathlib.Path` configuration overridable via `REPLENISH_*` environment variables (runs on local Windows and Linux Google Colab).
- **Local vs. Google Colab Split:**
  - **Google Colab (`notebooks/train_colab.ipynb`, Step 4):** Heavy model training, rolling-origin backtesting, and batch forecasting; outputs forecast Parquet files, run metadata JSON, and serialized `MLForecast` pipelines to Google Drive.
  - **Local Machine:** Data prep, real-data CSV/Excel import, on-demand replenishment calculation from live `inventory_ledger` + open `purchase_orders`, Streamlit UI, and unit tests.

---

## Environment Setup (Windows + `uv` + Python 3.12)

> Dependency versions are strictly pinned in `pyproject.toml` so Google Colab training artifacts match local inference.

```powershell
# 1. Install uv (if not installed) and create a Python 3.12 virtual environment
python -m pip install --upgrade uv
python -m uv venv .venv --python 3.12

# 2. Install the package with UI and dev dependencies
python -m uv pip install --python .\.venv\Scripts\python.exe -e ".[ui,dev]"
```

### Verify Installation (Step 1)

```powershell
# Check CLI version
.\.venv\Scripts\replenish.exe --version

# Run unit tests
.\.venv\Scripts\pytest.exe -v

# Run linter
.\.venv\Scripts\ruff.exe check src tests
```

---

## Documentation Roadmap

Full usage guides for **downloading and placing Kaggle M5 files (`data/raw/m5/`)**, **running the CLI (`prepare-data`, `backtest`, `forecast`, `replenish`)**, **running batch training on Google Colab**, **launching the 6-page Streamlit UI**, and **importing real store CSV/Excel data** will be completed in **Step 7** as each module lands.
