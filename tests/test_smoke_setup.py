"""Step 1 smoke tests: environment, pinned imports, and config loading."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import chinese_calendar
import cloudpickle
import fsspec
import lightgbm
import llvmlite
import mlforecast
import numba
import pandera
import statsforecast
import statsmodels

from replenish import __version__
from replenish.cli import build_parser
from replenish.config import load_config


def test_core_libraries_importable() -> None:
    """Verify key pinned libraries are installed and usable in Python 3.12."""
    assert lightgbm.__version__
    assert mlforecast.__version__
    assert statsforecast.__version__
    assert pandera.__version__
    assert cloudpickle.__version__
    assert fsspec.__version__
    assert numba.__version__
    assert llvmlite.__version__
    assert statsmodels.__version__
    # Verify Chinese holiday + make-up workday support
    assert chinese_calendar.is_holiday(dt.date(2025, 1, 29))  # Spring Festival 2025
    assert chinese_calendar.is_workday(dt.date(2025, 1, 26)) is True  # Sunday make-up workday


def test_cli_version_matches_package(capsys) -> None:
    """Verify CLI --version uses replenish.__version__."""
    parser = build_parser()
    try:
        parser.parse_args(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    captured = capsys.readouterr()
    assert f"tupperware-replenish {__version__}" in captured.out


def test_load_default_config_and_env_override(monkeypatch, tmp_path: Path) -> None:
    """Verify YAML loading, clean defaults, and cross-platform env-var path overrides."""
    for key in list(os.environ):
        if key.startswith("REPLENISH_"):
            monkeypatch.delenv(key, raising=False)

    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config()
    assert cfg.ims.default_store_id == "MAIN_STORE"
    assert cfg.ims.default_store_display_name == "主门店"
    assert cfg.ims.timezone == "Asia/Shanghai"
    assert cfg.ims.backup_keep_last == 30
    assert cfg.forecasting.horizon_days == 28
    assert cfg.forecasting.promo_overlap_strategy == "max_discount"
    assert cfg.data_quality.bulk_order_median_multiplier == 5.0
    assert cfg.data_quality.bulk_order_std_multiplier == 4.0
    assert cfg.data_quality.bulk_order_min_qty == 5
    assert cfg.data_quality.discontinued_warning_no_sales_days == 90
    assert cfg.pos_import.blank_received_policy == "gift"
    assert cfg.replenishment.default_lead_time_days == 7
    assert cfg.replenishment.po_lead_time_min_count == 3
    assert cfg.replenishment.po_lead_time_window == 10
    assert cfg.replenishment.default_service_level == 0.95
    assert cfg.replenishment.dead_stock_no_sales_days == 90
    assert cfg.m5.synthetic_lead_time_range == (5, 14)
    assert cfg.paths.data_dir == repo_root / "data"
    assert cfg.paths.db_path == repo_root / "data" / "ims.db"
    assert cfg.paths.backups_dir == repo_root / "data" / "backups"

    custom_data = tmp_path / "drive_data"
    custom_forecasts = tmp_path / "drive_forecasts"
    custom_db = tmp_path / "custom" / "store.db"
    monkeypatch.setenv("REPLENISH_DATA_DIR", str(custom_data))
    monkeypatch.setenv("REPLENISH_FORECASTS_DIR", str(custom_forecasts))
    monkeypatch.setenv("REPLENISH_DB_PATH", str(custom_db))

    overridden = load_config()
    assert overridden.paths.data_dir == custom_data
    assert overridden.paths.raw_m5_dir == custom_data / "raw" / "m5"
    assert overridden.paths.forecasts_dir == custom_forecasts
    assert overridden.paths.db_path == custom_db
    assert overridden.paths.backups_dir == custom_data / "backups"
