"""Abstract DataSource protocol so M5, CSV/Excel, and future PostgreSQL are interchangeable."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from replenish.domain.dto import UnifiedDataset


@runtime_checkable
class DataSource(Protocol):
    """Unified interface implemented by every data source adapter."""

    def load(self) -> UnifiedDataset:
        """Load and return a schema-validated ``UnifiedDataset``."""
        ...


class InMemoryDataSource:
    """Simple ``DataSource`` wrapper around an existing ``UnifiedDataset``."""

    def __init__(self, dataset: UnifiedDataset) -> None:
        self._dataset = dataset

    def load(self) -> UnifiedDataset:
        return self._dataset
