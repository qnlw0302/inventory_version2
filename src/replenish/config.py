"""Application configuration loaded from YAML and environment variables.

All filesystem paths use ``pathlib.Path`` and can be overridden via environment
variables (e.g. ``REPLENISH_DATA_DIR``, ``REPLENISH_FORECASTS_DIR``) so the same
codebase runs seamlessly on local Windows and Linux Google Colab.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


def _default_project_root() -> Path:
    """Resolve repository root relative to this file (src/replenish/config.py)."""
    return Path(__file__).resolve().parents[2]


class PathsConfig(BaseModel):
    """Cross-platform path configuration."""

    data_dir: Path = Field(default=Path("data"))
    raw_m5_dir: Path = Field(default=Path("data/raw/m5"))
    processed_dir: Path = Field(default=Path("data/processed"))
    forecasts_dir: Path = Field(default=Path("data/forecasts"))
    samples_dir: Path = Field(default=Path("data/samples"))
    db_path: Path = Field(default=Path("data/ims.db"))
    backups_dir: Path = Field(default=Path("data/backups"))
    product_classification_path: Path = Field(default=Path("configs/product_classification.yaml"))

    def resolve_against(self, base_dir: Path) -> PathsConfig:
        """Return a copy where any relative paths are anchored to ``base_dir``."""
        resolved: dict[str, Path] = {}
        for field_name in type(self).model_fields:
            p = getattr(self, field_name)
            resolved[field_name] = p if p.is_absolute() else (base_dir / p)
        return PathsConfig(**resolved)


class ForecastingConfig(BaseModel):
    """Demand forecasting, promo, and model-routing parameters."""

    horizon_days: int = Field(default=28, ge=1)
    granularity: Literal["daily"] = "daily"
    exclude_returns: bool = True
    exclude_gifts: bool = True
    exclude_bulk_orders: bool = True
    promo_overlap_strategy: Literal["max_discount"] = "max_discount"
    m5_price_drop_threshold: float = Field(default=0.05, gt=0.0, lt=1.0)
    m5_price_rolling_weeks: int = Field(default=8, ge=2)
    min_history_days: int = Field(default=28, ge=7)
    cold_start_min_nonzero_days: int = Field(default=5, ge=1)
    sbc_adi_threshold: float = Field(default=1.32, gt=0.0)
    sbc_cv2_threshold: float = Field(default=0.49, gt=0.0)
    prediction_interval_levels: list[int] = Field(default_factory=lambda: [80, 95])


class DataQualityConfig(BaseModel):
    """Thresholds for Data Quality Report detection rules (flag-only)."""

    bulk_order_median_multiplier: float = Field(default=5.0, gt=0.0)
    bulk_order_std_multiplier: float = Field(default=4.0, ge=0.0)
    bulk_order_min_qty: int = Field(default=5, ge=1)
    discontinued_warning_no_sales_days: int = Field(default=90, ge=1)


class ImsConfig(BaseModel):
    """Inventory Management System (Phase 1) settings."""

    default_store_id: str = "MAIN_STORE"
    default_store_display_name: str = "主门店"
    timezone: str = "Asia/Shanghai"
    backup_keep_last: int = Field(default=30, ge=1)


class PosImportConfig(BaseModel):
    """Configuration for real POS sales export parsing.

    ``blank_received_policy`` defaults to ``"gift"`` as confirmed by the store
    owner (blank / ``"-"`` in ``实收`` = free gift with 0 revenue, and outbound
    gifts reduce stock). Set to ``"unpriced"`` only for historical sensitivity
    analysis.
    """

    blank_received_policy: Literal["unpriced", "gift"] = "gift"


class ReplenishmentConfig(BaseModel):
    """Inventory safety stock, lead time, and urgency classification settings."""

    default_lead_time_days: int = Field(default=7, ge=1)
    po_lead_time_min_count: int = Field(default=3, ge=1)
    po_lead_time_window: int = Field(default=10, ge=1)
    default_service_level: float = Field(default=0.95, gt=0.5, lt=0.9999)
    category_service_levels: dict[str, float] = Field(default_factory=dict)
    buffer_days: int = Field(default=2, ge=0)
    review_period_days: int = Field(default=7, ge=1)
    overstock_days_threshold: int = Field(default=60, ge=1)
    dead_stock_no_sales_days: int = Field(default=90, ge=1)

    @field_validator("category_service_levels")
    @classmethod
    def _validate_category_service_levels(cls, value: dict[str, float]) -> dict[str, float]:
        for cat, lvl in value.items():
            if not (0.5 < lvl < 0.9999):
                raise ValueError(
                    f"Service level for category '{cat}' must be in (0.5, 0.9999), got {lvl}"
                )
        return value

    def service_level_for(self, category: str | None) -> float:
        """Return category-specific service level if configured, else default."""
        if category and category in self.category_service_levels:
            return self.category_service_levels[category]
        return self.default_service_level


class M5Config(BaseModel):
    """Default filtering, stratified sampling, and synthetic-ops settings for M5."""

    default_category: str = "HOUSEHOLD"
    local_stores: list[str] = Field(default_factory=lambda: ["CA_1", "TX_1"])
    local_sample_size: int = Field(default=60, ge=1)
    synthetic_lead_time_range: tuple[int, int] = Field(default=(5, 14))
    random_seed: int = 42

    @field_validator("synthetic_lead_time_range")
    @classmethod
    def _validate_synthetic_lead_time_range(cls, value: tuple[int, int]) -> tuple[int, int]:
        low, high = value
        if low < 1 or high < low:
            raise ValueError(
                f"synthetic_lead_time_range must satisfy 1 <= min <= max, got {value}"
            )
        return value


class AppConfig(BaseModel):
    """Top-level typed configuration."""

    paths: PathsConfig = Field(default_factory=PathsConfig)
    ims: ImsConfig = Field(default_factory=ImsConfig)
    forecasting: ForecastingConfig = Field(default_factory=ForecastingConfig)
    data_quality: DataQualityConfig = Field(default_factory=DataQualityConfig)
    pos_import: PosImportConfig = Field(default_factory=PosImportConfig)
    replenishment: ReplenishmentConfig = Field(default_factory=ReplenishmentConfig)
    m5: M5Config = Field(default_factory=M5Config)


_ENV_PATH_MAP: dict[str, str] = {
    "REPLENISH_DATA_DIR": "data_dir",
    "REPLENISH_RAW_M5_DIR": "raw_m5_dir",
    "REPLENISH_PROCESSED_DIR": "processed_dir",
    "REPLENISH_FORECASTS_DIR": "forecasts_dir",
    "REPLENISH_SAMPLES_DIR": "samples_dir",
    "REPLENISH_DB_PATH": "db_path",
    "REPLENISH_BACKUPS_DIR": "backups_dir",
    "REPLENISH_PRODUCT_CLASSIFICATION_PATH": "product_classification_path",
}


def load_config(
    config_path: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> AppConfig:
    """Load configuration from YAML, apply environment variable overrides, and resolve paths.

    Resolution order (highest precedence first):
    1. Environment variables (``REPLENISH_DATA_DIR``, ``REPLENISH_RAW_M5_DIR``,
       ``REPLENISH_PROCESSED_DIR``, ``REPLENISH_FORECASTS_DIR``, ``REPLENISH_SAMPLES_DIR``).
       If ``REPLENISH_DATA_DIR`` is set and a child dir env var is not explicitly set,
       child directories default under ``REPLENISH_DATA_DIR``.
    2. YAML config file (``config_path`` argument, ``REPLENISH_CONFIG_PATH`` env var,
       or ``<base_dir>/configs/default.yaml`` if present).
    3. Built-in Pydantic defaults.
    """
    root = Path(base_dir).resolve() if base_dir is not None else _default_project_root()

    raw_data: dict = {}
    chosen_cfg = config_path or os.environ.get("REPLENISH_CONFIG_PATH")
    if chosen_cfg is not None:
        cfg_file = Path(chosen_cfg)
        if not cfg_file.exists():
            raise FileNotFoundError(f"Config file not found: {cfg_file}")
        raw_data = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    else:
        default_yaml = root / "configs" / "default.yaml"
        if default_yaml.exists():
            raw_data = yaml.safe_load(default_yaml.read_text(encoding="utf-8")) or {}

    config = AppConfig.model_validate(raw_data)

    # Apply environment variable overrides for paths
    paths_dict = config.paths.model_dump()
    data_dir_env = os.environ.get("REPLENISH_DATA_DIR")
    if data_dir_env:
        data_root = Path(data_dir_env)
        paths_dict["data_dir"] = data_root
        paths_dict["raw_m5_dir"] = data_root / "raw" / "m5"
        paths_dict["processed_dir"] = data_root / "processed"
        paths_dict["forecasts_dir"] = data_root / "forecasts"
        paths_dict["samples_dir"] = data_root / "samples"
        paths_dict["db_path"] = data_root / "ims.db"
        paths_dict["backups_dir"] = data_root / "backups"

    for env_var, field_name in _ENV_PATH_MAP.items():
        env_val = os.environ.get(env_var)
        if env_val:
            paths_dict[field_name] = Path(env_val)

    config.paths = PathsConfig(**paths_dict).resolve_against(root)
    return config
