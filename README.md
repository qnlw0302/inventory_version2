# Tupperware Inventory Management, Forecasting & Replenishment System

A modular retail **Inventory Management System (IMS)** (Phase 1) with an extensible foundation for **Sales Forecasting, Replenishment Optimization & Mobile Barcode Scanning** (Phase 2, Deferred).

> **Key Project Docs:**
> - **Phase 1 IMS Specification:** [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md) — data requirements, SQLite schema (1:1 Postgres-compatible), `food` migration plan, manual entry UX, and acceptance criteria for Milestones **I1–I6**.
> - **Project Handover & Decision Register:** [HANDOVER.md](HANDOVER.md) — full `Confirmed` / `Assumption` / `Unresolved` / `Deferred` decision register, verified status, codebase conflicts, and deferred Phase 2 design.

---

## Revised Roadmap (2026-12-11 Scope Change)

### Phase 1 (Active Priority) — Inventory Management System (IMS)
- **Foundation Completed (Checkpointed at `a04901e` & `f4ec6c6`):** Python 3.12 `.venv` via `uv`, 26 pinned dependencies (`pyproject.toml`), cross-platform config (`src/replenish/config.py`), Pandera schemas, ledger/inventory domain logic, M5/File/POS adapters, templates, and Phase 1 IMS design spec ([docs/ims_phase1_spec.md](docs/ims_phase1_spec.md)).
- **Milestone I1 (Completed & Verified — awaiting review before I2):** Product master + SQLite schema (`src/replenish/storage/sqlite_store.py`, integer base units, mandatory append-only triggers, `sqlite3` backup API to `data/backups/`, `REPLENISH_DB_PATH`) + `src/replenish/domain/units.py` (`Asia/Shanghai` local time, exact milli-units, `X 套 + Y 件` / `X 盒 + Y 瓶`) + config-driven `configs/product_classification.yaml` (`Tupperware`, `佐不凡`, `蜗品`, homemade foods tracked, services non-tracked, 16 confirmed merges, 3 `佐不凡` box/bottle sets) + `src/replenish/services/product_service.py` (stable prefixed SKUs, Amendment B lock & explicit re-base, `sku_mapping` w/ `alias_unit` & `status`, Excel import, POS draft catalog seeder) + 44 passing tests.
- **Upcoming IMS Milestones (one milestone at a time):**
  - **I2:** Physical opening stocktake import (sets + loose pieces, optional `expiry_date`) + current stock (`sellable` / `damaged`, displayed as `X 套 + Y 件`) & movement history.
  - **I3:** Atomic transaction services: manual multi-line sales (whole set or single pieces), free gifts (`gift_out`), resalable vs. damaged returns, linked 2-entry exchanges, void order, receipts, Mark Damaged, damaged write-offs, and manual adjustments.
  - **I4:** Stocktake sessions (variance AS OF count timestamp → `stocktake_adjustment`) & Purchase Orders with partial receipts.
  - **I5:** Thin Streamlit IMS UI (7 pages with `app/Home.py` = **Sales Entry** and **Dashboard** first in sidebar).
  - **I6 *(Optional — only on request after I5)*:** Post-cutoff idempotent POS export import (`import_batches`, scoped `-1` shortage rule, set-fraction review queue).

### Phase 2 (Deferred — Existing Code & Processed Data Preserved)
- Demand forecasting (`statsforecast`, `mlforecast`/LightGBM), rolling-origin backtesting, Google Colab training notebook, Parquet forecast outputs, automated statistical replenishment, FastAPI + PostgreSQL migration, and Flutter mobile barcode scanning app.
- All existing Step 1–2 code, tests, fixtures (`data/samples/`), and processed data (`data/processed/real_sales_2023_2025/`) remain intact for Phase 2.

---

## Architecture Overview

- **Core Package (`src/replenish/`):** Standalone business logic with **zero `streamlit` or `plotly` imports**, callable from CLI, Streamlit (Phase 1), and FastAPI (Phase 2+).
  - **IMS Storage (Phase 1):** Built-in Python `sqlite3` (1:1 PostgreSQL-compatible, append-only `inventory_ledger`, path via `REPLENISH_DB_PATH`, git-ignored).
  - **Forecast Storage (Phase 2 Deferred):** Parquet files for forecast results, backtest metrics, run metadata, and serialized `MLForecast` artifacts.
  - **Strict Independence:** IMS services never import `replenish.forecasting` or `replenish.evaluation` and operate with zero forecast artifacts present.

---

## Environment Setup (Windows + `uv` + Python 3.12)

> Dependency versions are strictly pinned in `pyproject.toml`. No new dependencies are required for Phase 1 IMS (uses Python's built-in `sqlite3`).

```powershell
# 1. Install uv (if not installed) and create a Python 3.12 virtual environment
python -m pip install --upgrade uv
python -m uv venv .venv --python 3.12

# 2. Install the package with UI and dev dependencies
python -m uv pip install --python .\.venv\Scripts\python.exe -e ".[ui,dev]"
```

### Verify Installation

```powershell
# Check CLI version
.\.venv\Scripts\replenish.exe --version

# Run unit tests
.\.venv\Scripts\pytest.exe -v

# Run linter
.\.venv\Scripts\ruff.exe check src tests scripts
```
