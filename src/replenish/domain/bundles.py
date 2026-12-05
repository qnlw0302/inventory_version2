"""Bundle / factory-set composition validation and sellable-to-purchasable demand conversion."""

from __future__ import annotations

from typing import Any

import pandas as pd

from replenish.domain.enums import BundleType


def _factory_set_total_units(bundle_components: pd.DataFrame) -> dict[str, int]:
    """Total component units contained in each bundle_sku (used for fallback tie-breaking)."""
    if bundle_components.empty:
        return {}
    totals = bundle_components.groupby("bundle_sku")["quantity"].sum()
    return {str(k): int(v) for k, v in totals.items()}


def validate_primary_sources(
    products: pd.DataFrame,
    bundle_components: pd.DataFrame,
) -> list[dict[str, Any]]:
    """Validate ``is_primary_source`` for non-purchasable components in multiple factory sets.

    Rule: Each non-purchasable component appearing in more than one factory set
    must have **exactly one** ``is_primary_source=True``. Missing or duplicate
    primary sources are returned as structured findings for the Data Quality Report.
    """
    if products.empty or bundle_components.empty:
        return []

    prod_idx = products.set_index("sku")
    non_purchasable = set(prod_idx.index[~prod_idx["is_purchasable"]])
    factory_sets = set(
        prod_idx.index[
            (prod_idx["bundle_type"] == BundleType.FACTORY_SET.value)
            & prod_idx["is_purchasable"]
        ]
    )

    relevant = bundle_components.loc[
        bundle_components["component_sku"].isin(non_purchasable)
        & bundle_components["bundle_sku"].isin(factory_sets)
    ]
    if relevant.empty:
        return []

    issues: list[dict[str, Any]] = []
    for comp_sku, grp in relevant.groupby("component_sku"):
        if len(grp) <= 1:
            continue
        primary_rows = grp.loc[grp["is_primary_source"]]
        primary_count = len(primary_rows)
        if primary_count == 0:
            issues.append(
                {
                    "issue_type": "missing_primary_source",
                    "component_sku": str(comp_sku),
                    "candidate_factory_sets": sorted(grp["bundle_sku"].astype(str).tolist()),
                    "primary_factory_sets": [],
                }
            )
        elif primary_count > 1:
            issues.append(
                {
                    "issue_type": "duplicate_primary_source",
                    "component_sku": str(comp_sku),
                    "candidate_factory_sets": sorted(grp["bundle_sku"].astype(str).tolist()),
                    "primary_factory_sets": sorted(
                        primary_rows["bundle_sku"].astype(str).tolist()
                    ),
                }
            )
    return issues


def resolve_primary_factory_set(
    component_sku: str,
    products: pd.DataFrame,
    bundle_components: pd.DataFrame,
) -> tuple[str, int] | None:
    """Resolve the purchasable factory set for a non-purchasable component.

    Returns ``(factory_set_sku, units_per_set)`` or ``None`` if no purchasable
    factory set contains ``component_sku``.

    Fallback when no ``is_primary_source=True`` is specified: choose the factory
    set with the **fewest total units** across all its components (deterministic
    alphabetical tie-break on ``bundle_sku``).
    """
    if bundle_components.empty or products.empty:
        return None

    factory_sets = set(
        products.loc[
            (products["bundle_type"] == BundleType.FACTORY_SET.value)
            & products["is_purchasable"],
            "sku",
        ].astype(str)
    )
    candidates = bundle_components.loc[
        (bundle_components["component_sku"] == component_sku)
        & bundle_components["bundle_sku"].isin(factory_sets)
    ].copy()
    if candidates.empty:
        return None

    if len(candidates) == 1:
        row = candidates.iloc[0]
        return str(row["bundle_sku"]), int(row["quantity"])

    primaries = candidates.loc[candidates["is_primary_source"]].sort_values("bundle_sku")
    if not primaries.empty:
        row = primaries.iloc[0]
        return str(row["bundle_sku"]), int(row["quantity"])

    # Fallback: factory set with the fewest total units across all its components.
    total_units = _factory_set_total_units(bundle_components)
    candidates["_set_total_units"] = candidates["bundle_sku"].map(
        lambda s: total_units.get(str(s), 10**9)
    )
    chosen = candidates.sort_values(["_set_total_units", "bundle_sku"]).iloc[0]
    return str(chosen["bundle_sku"]), int(chosen["quantity"])


def convert_sellable_to_purchasable_demand(
    demand_df: pd.DataFrame,
    products: pd.DataFrame,
    bundle_components: pd.DataFrame,
    *,
    qty_col: str = "quantity",
) -> pd.DataFrame:
    """Convert sellable-SKU daily demand onto purchasable SKUs along ``bundle_components``.

    Confirmed business rules:
    - Forecast is generated at the SKU customers actually buy (``is_sellable``).
    - Virtual bundles (``bundle_type == 'virtual_bundle'``) explode into component
      demand (``qty * component_qty``).
    - Components that are directly purchasable (``is_purchasable == True``) stay
      direct purchase even if they also appear inside a factory set.
    - Non-purchasable components (``is_purchasable == False``) convert to their
      primary factory set as **fractional daily demand** (``component_qty / units_per_set``);
      ceiling rounding happens only at order-quantity time in Step 5.
    - Output contains only SKUs with ``is_purchasable == True``, summed per
      ``(store_id, sku, date)``.
    """
    required_cols = {"store_id", "sku", "date", qty_col}
    missing = required_cols - set(demand_df.columns)
    if missing:
        raise ValueError(f"demand_df missing required columns: {sorted(missing)}")

    if demand_df.empty:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "date": pd.Series(dtype="datetime64[ns]"),
                qty_col: pd.Series(dtype="float64"),
            }
        )

    prod_lookup = products.set_index("sku")[["is_purchasable", "bundle_type"]].to_dict("index")
    comp_map: dict[str, list[tuple[str, int]]] = {}
    if not bundle_components.empty:
        for row in bundle_components.itertuples(index=False):
            comp_map.setdefault(str(row.bundle_sku), []).append(
                (str(row.component_sku), int(row.quantity))
            )

    # Pre-resolve non-purchasable component -> (factory_set_sku, units_per_set)
    primary_set_cache: dict[str, tuple[str, int] | None] = {}

    def _resolve_targets(sku: str, qty: float, depth: int = 0) -> list[tuple[str, float]]:
        if depth > 5:
            raise ValueError(f"Cycle detected while converting bundle demand for sku='{sku}'")
        info = prod_lookup.get(sku)
        if info is None:
            return []

        bundle_type = str(info["bundle_type"])
        is_purchasable = bool(info["is_purchasable"])

        # Virtual bundles always explode to components (not purchased as a unit).
        if bundle_type == BundleType.VIRTUAL_BUNDLE.value and not is_purchasable:
            results: list[tuple[str, float]] = []
            for comp_sku, mult in comp_map.get(sku, []):
                results.extend(_resolve_targets(comp_sku, qty * mult, depth=depth + 1))
            return results

        # Directly purchasable SKUs (standalone or factory sets) stay direct purchase.
        if is_purchasable:
            return [(sku, qty)]

        # Non-purchasable component -> fractional daily demand on primary factory set.
        if sku not in primary_set_cache:
            primary_set_cache[sku] = resolve_primary_factory_set(sku, products, bundle_components)
        target = primary_set_cache[sku]
        if target is None:
            return []
        factory_set_sku, units_per_set = target
        return [(factory_set_sku, qty / float(units_per_set))]

    converted_rows: list[dict[str, Any]] = []
    for row in demand_df.itertuples(index=False):
        sku = str(row.sku)
        qty = float(getattr(row, qty_col))
        if qty == 0.0:
            continue
        store_id = str(row.store_id)
        date_val = pd.Timestamp(row.date)
        for target_sku, target_qty in _resolve_targets(sku, qty):
            converted_rows.append(
                {
                    "store_id": store_id,
                    "sku": target_sku,
                    "date": date_val,
                    qty_col: float(target_qty),
                }
            )

    if not converted_rows:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "date": pd.Series(dtype="datetime64[ns]"),
                qty_col: pd.Series(dtype="float64"),
            }
        )

    out = pd.DataFrame(converted_rows)
    out = (
        out.groupby(["store_id", "sku", "date"], as_index=False)[qty_col]
        .sum()
        .sort_values(["store_id", "sku", "date"])
        .reset_index(drop=True)
    )
    out[qty_col] = out[qty_col].astype("float64")
    return out
