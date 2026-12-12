# Tupperware Inventory Management, Forecasting & Replenishment System

A modular retail **Inventory Management System (IMS)** (Phase 1) with an extensible foundation for **Sales Forecasting, Replenishment Optimization & Mobile Barcode Scanning** (Phase 2, Deferred).

> **Key Project Docs:**
> - **Phase 1 IMS Specification:** [docs/ims_phase1_spec.md](docs/ims_phase1_spec.md) — data requirements, SQLite schema (1:1 Postgres-compatible), `food` migration plan, manual entry UX, and acceptance criteria for Milestones **I1–I6**.
> - **Project Handover & Decision Register:** [HANDOVER.md](HANDOVER.md) — full `Confirmed` / `Assumption` / `Unresolved` / `Deferred` decision register, verified status, codebase conflicts, and deferred Phase 2 design.

---

## Revised Roadmap (2026-12-11 Scope Change)

### Phase 1 (Active Priority) — Inventory Management System (IMS)
- **Foundation Completed (Checkpointed at `a04901e` & `f4ec6c6`):** Python 3.12 `.venv` via `uv`, 26 pinned dependencies (`pyproject.toml`), cross-platform config (`src/replenish/config.py`), Pandera schemas, ledger/inventory domain logic, M5/File/POS adapters, templates, and Phase 1 IMS design spec ([docs/ims_phase1_spec.md](docs/ims_phase1_spec.md)).
- **Milestone I1 (Completed, Committed & Pushed at `61bf8dc`):** Product master + SQLite schema (`src/replenish/storage/sqlite_store.py`, integer base units, mandatory append-only triggers, `sqlite3` backup API to `data/backups/`, `REPLENISH_DB_PATH`) + `src/replenish/domain/units.py` (`Asia/Shanghai` local time, exact milli-units, `X 套 + Y 件` / `X 盒 + Y 瓶`) + config-driven `configs/product_classification.yaml` (`Tupperware`, `佐不凡`, `蜗品`, homemade foods tracked, services non-tracked, 31 confirmed multi-alias merges, 38 discontinued gift packs/combos, 6 count-as-1 items) + `src/replenish/services/product_service.py` (stable prefixed SKUs, transaction lock & explicit sellable+damaged re-base, `sku_mapping` w/ `alias_unit` & `status`, Excel import, POS draft catalog seeder).
- **Milestone I2 (Completed, Committed & Pushed at `81806f1`):** Opening stocktake import & 3-sheet Chinese Excel template (`src/replenish/services/inventory_service.py`, `src/replenish/domain/inventory.py`, greyed-out `"不填"` cells, bulk set-size confirmation round-trip, catalog freeze) + ledger-derived `sellable`/`damaged` current stock queries (`X 套 + Y 件` / `X 盒 + Y 瓶` / `1.4 斤`) + append-only movement history (`expiry_date`, `reason`, `ref_id`, `note`, `source`).
- **Milestone I3 (Completed & Verified — awaiting review before I4):** Transaction services (`src/replenish/services/sales_service.py` + other stock ops in `src/replenish/services/inventory_service.py`): atomic multi-line manual sales, 0-revenue gifts (`gift_out`), resalable vs. damaged returns (optional original-order return limit), linked 2-entry exchanges, DB-enforced `order_ref` idempotency, bounded back-dating, atomic void order, manual receipts, Mark Damaged paired entries, damaged write-offs, manual adjustments, non-sales standalone reversals, Chinese user-facing errors with codes + 64 passing tests.
- **Upcoming IMS Milestones (one milestone at a time):**
  - **I4:** Stocktake sessions (variance AS OF count timestamp → `stocktake_adjustment`; accepts post-opening SKUs with no prior ledger) & Purchase Orders with partial receipts.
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

---

## 正式上线流程（店主操作指南 / Go-Live Procedure）

> **重要提示（目录冻结规则）：** 正式数据库（`REPLENISH_DB_PATH`，默认 `data/ims.db`）**只能执行一次商品初始化**。一旦数据库中已有商品或任何库存/销售/盘点/采购记录，禁止重新初始化（否则会导致商品编号重排）。

1. **一次性初始化正式库（仅执行一次）：** 设置 `REPLENISH_DB_PATH`（默认 `data/ims.db`），初始化 SQLite 数据库并从历史 POS 导出一键导入初始商品目录（系统自动应用已确认合并与停售规则，生成稳定商品编号 `TW-` / `ZBF-` / `WP-` / `HM-` / `SV-`）。
2. **批量确认套装件数 / 停售旧品：** 从正式库生成期初盘点模板 Excel，打开第二张工作表 **`blocked_unconfirmed_sets`**，仅对**当前在售或有货的套装**填写「**确认每套件数**」（整数），不再售卖的在「**停售**」列填「**是**」，然后批量导入确认。
3. **从正式库重新生成期初盘点模板：** 重新导出期初盘点 Excel（第一张表 **`opening_stocktake`** 已包含全部在售且已确认件数的可管库存商品；灰色标“不填”的单元格无需填写）。
4. **线下实物盘点并填写表格：**
   - 套装商品（每套件数 > 1）：填写「整套数」「散件数」（以及可选的损坏整套数/损坏散件数），**不要填「数量」列**。
   - 普通按件商品：填写「数量」（整数）。
   - 称重/体积商品（如 `斤`）：填写「数量」（允许最多 3 位小数）。
   - 可选填写「保质日期」（`YYYY-MM-DD`）。
5. **导入期初盘点：** 导入填写完成的 Excel（每家门店仅允许录入一次期初盘点）。
6. **开始日常记账：** 进入日常销售、赠品、退换货、入库与报损操作。
7. **后续补充确认的商品：** 如果某些套装在**期初盘点完成之后**才确认件数（或新增商品），不要重复做期初盘点，而是通过**日常盘点（Cycle Stocktake，Milestone I4）**录入其初始实物库存（I4 日常盘点允许对尚无历史库存流水的商品直接盘盈入账）。
