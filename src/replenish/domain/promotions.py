"""Promotion domain logic: effective discount, scope expansion, features, gifts, and inference."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import numpy as np
import pandas as pd

from replenish.domain.enums import PromoScopeType, PromoSource, PromoType
from replenish.domain.schemas import (
    PROMOTION_SCOPES_SCHEMA,
    PROMOTIONS_SCHEMA,
    empty_table,
)


def compute_effective_discount_rate(
    promo_row: pd.Series | dict[str, Any],
    sku_price: float,
    gift_retail_price: float | None = None,
) -> float:
    """Convert any supported promotion type into a normalized effective discount rate in ``[0, 1]``.

    Formulas (confirmed business rules):
    - ``percentage_discount``: ``discount_rate``
    - ``fixed_price``: ``(sku_price - special_price) / sku_price``
    - ``spend_x_save_y``: ``save_amount / threshold_amount``
    - ``buy_with_gift``: ``(gift_retail_price * gift_qty) / (sku_price + gift_retail_price * gift_qty)``
      using the gift's retail ``products.price``, **never** its ``cost``.
    """
    promo_type = str(promo_row["promo_type"])

    if promo_type == PromoType.PERCENTAGE_DISCOUNT.value:
        rate = promo_row.get("discount_rate")
        if rate is None or pd.isna(rate):
            raise ValueError("percentage_discount promotion requires discount_rate")
        return float(np.clip(float(rate), 0.0, 1.0))

    if promo_type == PromoType.FIXED_PRICE.value:
        special_price = promo_row.get("special_price")
        if special_price is None or pd.isna(special_price):
            raise ValueError("fixed_price promotion requires special_price")
        if sku_price <= 0:
            return 0.0
        return float(np.clip((sku_price - float(special_price)) / sku_price, 0.0, 1.0))

    if promo_type == PromoType.SPEND_X_SAVE_Y.value:
        threshold = promo_row.get("threshold_amount")
        save_amt = promo_row.get("save_amount")
        if threshold is None or pd.isna(threshold) or float(threshold) <= 0:
            raise ValueError("spend_x_save_y promotion requires positive threshold_amount")
        if save_amt is None or pd.isna(save_amt):
            raise ValueError("spend_x_save_y promotion requires save_amount")
        return float(np.clip(float(save_amt) / float(threshold), 0.0, 1.0))

    if promo_type == PromoType.BUY_WITH_GIFT.value:
        gift_qty = promo_row.get("gift_qty")
        if gift_qty is None or pd.isna(gift_qty) or float(gift_qty) <= 0:
            raise ValueError("buy_with_gift promotion requires positive gift_qty")
        if gift_retail_price is None or pd.isna(gift_retail_price):
            raise ValueError(
                "buy_with_gift promotion requires gift_retail_price (products.price of gift_sku)"
            )
        gift_value = float(gift_retail_price) * float(gift_qty)
        denom = float(sku_price) + gift_value
        if denom <= 0:
            return 0.0
        return float(np.clip(gift_value / denom, 0.0, 1.0))

    raise ValueError(f"Unsupported promo_type: {promo_type}")


def expand_promotion_scopes(
    promotions: pd.DataFrame,
    promotion_scopes: pd.DataFrame,
    products: pd.DataFrame,
    store_ids: Iterable[str],
    *,
    include_unconfirmed: bool = False,
) -> pd.DataFrame:
    """Resolve ``promotion_scopes`` into concrete ``(promo_id, store_id, sku)`` applicability.

    Confirmed business rule:
    A promotion applies to ``(store_id, sku)`` iff:
    1. **STORE matches:** ``promo_id`` has no ``scope_type='store'`` rows OR has a
       store row with ``scope_value='ALL'`` (matches all ``store_ids``), OR
       ``store_id`` is explicitly listed in ``scope_type='store'``.
    2. **AND PRODUCT matches:** ``promo_id`` has no ``scope_type`` in
       ``('category', 'sku')`` (whole store: matches all products), OR the product's
       ``category`` matches a ``category`` scope row, OR the product's ``sku``
       matches a ``sku`` scope row.
    """
    empty_out = pd.DataFrame(
        {
            "promo_id": pd.Series(dtype="str"),
            "store_id": pd.Series(dtype="str"),
            "sku": pd.Series(dtype="str"),
        }
    )
    all_stores = sorted({str(s) for s in store_ids})
    if promotions.empty or products.empty or not all_stores:
        return empty_out

    active_promos = (
        promotions if include_unconfirmed else promotions.loc[promotions["is_confirmed"]]
    )
    if active_promos.empty:
        return empty_out

    all_skus = products["sku"].astype(str).tolist()
    skus_by_cat: dict[str, list[str]] = (
        products.groupby("category")["sku"].apply(lambda s: s.astype(str).tolist()).to_dict()
    )
    valid_skus = set(all_skus)

    scopes_by_promo: dict[str, pd.DataFrame] = {}
    if not promotion_scopes.empty:
        for pid, grp in promotion_scopes.groupby("promo_id"):
            scopes_by_promo[str(pid)] = grp

    rows: list[dict[str, str]] = []
    for promo_id in active_promos["promo_id"].astype(str).tolist():
        grp = scopes_by_promo.get(promo_id)
        if grp is None or grp.empty:
            matched_stores = all_stores
            matched_skus = all_skus
        else:
            store_rows = grp.loc[grp["scope_type"] == PromoScopeType.STORE.value, "scope_value"]
            if store_rows.empty or any(str(v).upper() == "ALL" for v in store_rows):
                matched_stores = all_stores
            else:
                requested_stores = {str(v) for v in store_rows}
                matched_stores = [s for s in all_stores if s in requested_stores]

            cat_rows = grp.loc[grp["scope_type"] == PromoScopeType.CATEGORY.value, "scope_value"]
            sku_rows = grp.loc[grp["scope_type"] == PromoScopeType.SKU.value, "scope_value"]
            if cat_rows.empty and sku_rows.empty:
                matched_skus = all_skus
            else:
                sku_set: set[str] = set()
                for cat in cat_rows.astype(str):
                    sku_set.update(skus_by_cat.get(cat, []))
                for sku_val in sku_rows.astype(str):
                    if sku_val in valid_skus:
                        sku_set.add(sku_val)
                matched_skus = sorted(sku_set)

        for store_id in matched_stores:
            for sku in matched_skus:
                rows.append({"promo_id": promo_id, "store_id": store_id, "sku": sku})

    if not rows:
        return empty_out
    return pd.DataFrame(rows).drop_duplicates().reset_index(drop=True)


def build_daily_promo_features(
    store_skus: pd.DataFrame,
    dates: Iterable[pd.Timestamp | str],
    products: pd.DataFrame,
    promotions: pd.DataFrame,
    promotion_scopes: pd.DataFrame,
    *,
    include_unconfirmed: bool = False,
) -> pd.DataFrame:
    """Generate daily promotion features per ``(store_id, sku, date)``.

    Features produced:
    - ``promo_flag`` (bool)
    - ``promo_id`` (nullable str)
    - ``promo_type`` (str; ``'none'`` when inactive)
    - ``effective_discount_rate`` (float in ``[0, 1]``)
    - ``day_of_promo`` (int; 1-indexed inside promo window, 0 when inactive)
    - ``days_until_promo_start`` (int; days until next upcoming promo start, 0 during
      active promo, ``-1`` when no future promo exists)
    - ``days_since_promo_end`` (int; days since most recent ended promo, 0 during
      active promo, ``-1`` when no prior promo has ended)

    Overlap rule (confirmed): when multiple promotions apply to the same
    ``(store_id, sku, date)``, the promotion with the **highest effective
    discount rate** wins (``max_discount``; deterministic tie-break by ``promo_id``).
    """
    date_index = pd.DatetimeIndex(sorted(pd.to_datetime(list(dates)).normalize().unique()))
    pairs = store_skus[["store_id", "sku"]].drop_duplicates().reset_index(drop=True)

    if pairs.empty or len(date_index) == 0:
        return pd.DataFrame(
            {
                "store_id": pd.Series(dtype="str"),
                "sku": pd.Series(dtype="str"),
                "date": pd.Series(dtype="datetime64[ns]"),
                "promo_flag": pd.Series(dtype="bool"),
                "promo_id": pd.Series(dtype="str"),
                "promo_type": pd.Series(dtype="str"),
                "effective_discount_rate": pd.Series(dtype="float64"),
                "day_of_promo": pd.Series(dtype="int64"),
                "days_until_promo_start": pd.Series(dtype="int64"),
                "days_since_promo_end": pd.Series(dtype="int64"),
            }
        )

    all_stores = pairs["store_id"].astype(str).unique().tolist()
    price_map = products.set_index("sku")["price"].to_dict()

    scoped = expand_promotion_scopes(
        promotions=promotions,
        promotion_scopes=promotion_scopes,
        products=products,
        store_ids=all_stores,
        include_unconfirmed=include_unconfirmed,
    )

    # Filter scoped matches to requested store_skus
    scoped = scoped.merge(pairs, on=["store_id", "sku"], how="inner")

    promo_lookup = promotions.set_index("promo_id").to_dict("index")

    # Map (store_id, sku) -> list of promo intervals (start, end, promo_id, promo_type, eff_disc)
    pair_promos: dict[tuple[str, str], list[tuple[pd.Timestamp, pd.Timestamp, str, str, float]]] = {}
    for row in scoped.itertuples(index=False):
        pid = str(row.promo_id)
        pinfo = promo_lookup[pid]
        sku = str(row.sku)
        sku_price = float(price_map.get(sku, 0.0))
        gift_sku = pinfo.get("gift_sku")
        gift_retail_price = (
            float(price_map[str(gift_sku)])
            if gift_sku is not None and pd.notna(gift_sku) and str(gift_sku) in price_map
            else None
        )
        eff_disc = compute_effective_discount_rate(pinfo, sku_price, gift_retail_price)
        pair_promos.setdefault((str(row.store_id), sku), []).append(
            (
                pd.Timestamp(pinfo["start_date"]).normalize(),
                pd.Timestamp(pinfo["end_date"]).normalize(),
                pid,
                str(pinfo["promo_type"]),
                eff_disc,
            )
        )

    out_rows: list[dict[str, Any]] = []
    for pair in pairs.itertuples(index=False):
        key = (str(pair.store_id), str(pair.sku))
        intervals = pair_promos.get(key, [])

        for d in date_index:
            active = [iv for iv in intervals if iv[0] <= d <= iv[1]]
            if active:
                # Highest effective discount wins; deterministic tie-break by promo_id
                winner = sorted(active, key=lambda iv: (-iv[4], iv[2]))[0]
                out_rows.append(
                    {
                        "store_id": key[0],
                        "sku": key[1],
                        "date": d,
                        "promo_flag": True,
                        "promo_id": winner[2],
                        "promo_type": winner[3],
                        "effective_discount_rate": winner[4],
                        "day_of_promo": int((d - winner[0]).days) + 1,
                        "days_until_promo_start": 0,
                        "days_since_promo_end": 0,
                    }
                )
            else:
                future_starts = [int((iv[0] - d).days) for iv in intervals if iv[0] > d]
                past_ends = [int((d - iv[1]).days) for iv in intervals if iv[1] < d]
                out_rows.append(
                    {
                        "store_id": key[0],
                        "sku": key[1],
                        "date": d,
                        "promo_flag": False,
                        "promo_id": None,
                        "promo_type": "none",
                        "effective_discount_rate": 0.0,
                        "day_of_promo": 0,
                        "days_until_promo_start": min(future_starts) if future_starts else -1,
                        "days_since_promo_end": min(past_ends) if past_ends else -1,
                    }
                )

    result = pd.DataFrame(out_rows)
    result["promo_flag"] = result["promo_flag"].astype("bool")
    result["effective_discount_rate"] = result["effective_discount_rate"].astype("float64")
    result["day_of_promo"] = result["day_of_promo"].astype("int64")
    result["days_until_promo_start"] = result["days_until_promo_start"].astype("int64")
    result["days_since_promo_end"] = result["days_since_promo_end"].astype("int64")
    return result


def compute_buy_with_gift_demand(
    forecast_df: pd.DataFrame,
    products: pd.DataFrame,
    promotions: pd.DataFrame,
    promotion_scopes: pd.DataFrame,
    *,
    qty_col: str = "quantity",
    include_unconfirmed: bool = False,
) -> pd.DataFrame:
    """Estimate gift SKU consumption from forecasted sales of ``buy_with_gift`` promotions.

    Confirmed business rule:
    - Each unit of promoted SKU sold consumes ``gift_qty`` units of ``gift_sku``
      (``gift_consumption = promoted_qty * gift_qty``).
    - Note: ``threshold_amount`` on ``buy_with_gift`` promotions is stored in the
      schema for reference/display, but is **not** used in gift consumption
      calculations because ``sales`` has no basket/transaction ID.
    - When multiple promotions overlap on the same ``(store_id, sku, date)``, the
      winning promotion is resolved via ``max_discount``; gift demand is generated
      only when the winning promotion is ``buy_with_gift``.
    """
    empty_out = pd.DataFrame(
        {
            "store_id": pd.Series(dtype="str"),
            "sku": pd.Series(dtype="str"),
            "date": pd.Series(dtype="datetime64[ns]"),
            qty_col: pd.Series(dtype="float64"),
        }
    )
    if forecast_df.empty or promotions.empty:
        return empty_out

    gift_promos = promotions.loc[promotions["promo_type"] == PromoType.BUY_WITH_GIFT.value]
    if not include_unconfirmed:
        gift_promos = gift_promos.loc[gift_promos["is_confirmed"]]
    if gift_promos.empty:
        return empty_out

    daily_feats = build_daily_promo_features(
        store_skus=forecast_df[["store_id", "sku"]].drop_duplicates(),
        dates=forecast_df["date"].unique(),
        products=products,
        promotions=promotions,
        promotion_scopes=promotion_scopes,
        include_unconfirmed=include_unconfirmed,
    )

    fc = forecast_df.copy()
    fc["date"] = pd.to_datetime(fc["date"]).dt.normalize()
    merged = fc.merge(
        daily_feats[["store_id", "sku", "date", "promo_id", "promo_type"]],
        on=["store_id", "sku", "date"],
        how="left",
    )
    active_gifts = merged.loc[
        (merged["promo_type"] == PromoType.BUY_WITH_GIFT.value) & merged["promo_id"].notna()
    ]
    if active_gifts.empty:
        return empty_out

    gift_meta = promotions[["promo_id", "gift_sku", "gift_qty"]].dropna(
        subset=["gift_sku", "gift_qty"]
    )
    active_gifts = active_gifts.merge(gift_meta, on="promo_id", how="inner")
    if active_gifts.empty:
        return empty_out

    active_gifts["_gift_demand"] = (
        active_gifts[qty_col].astype("float64") * active_gifts["gift_qty"].astype("float64")
    )
    out = (
        active_gifts.groupby(["store_id", "gift_sku", "date"], as_index=False)["_gift_demand"]
        .sum()
        .rename(columns={"gift_sku": "sku", "_gift_demand": qty_col})
        .sort_values(["store_id", "sku", "date"])
        .reset_index(drop=True)
    )
    return out


def infer_promotions_from_price_series(
    price_df: pd.DataFrame,
    *,
    drop_threshold: float = 0.05,
    rolling_weeks: int = 8,
    source: PromoSource = PromoSource.INFERRED,
    is_confirmed: bool = False,
    id_prefix: str = "INF_PROMO",
    name_prefix: str = "Inferred Price Drop",
    exclude_sku_dates: set[tuple[str, str, pd.Timestamp]] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Infer promotion windows from price drops >= ``drop_threshold`` below rolling trailing max.

    Expected input columns: ``store_id``, ``sku``, ``date``, ``price`` (daily or weekly
    representative dates; if ``period_end_date`` is present, it is used as the end of each
    weekly price period, e.g. for M5 ``sell_prices``).

    Returns ``(promotions_df, promotion_scopes_df)`` validated against Pandera schemas.
    """
    if price_df.empty:
        return empty_table("promotions"), empty_table("promotion_scopes")

    df = price_df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    if "period_end_date" in df.columns:
        df["period_end_date"] = pd.to_datetime(df["period_end_date"]).dt.normalize()
    else:
        df["period_end_date"] = df["date"]

    df = df.loc[df["price"] > 0].sort_values(["store_id", "sku", "date"]).reset_index(drop=True)
    if df.empty:
        return empty_table("promotions"), empty_table("promotion_scopes")

    promo_rows: list[dict[str, Any]] = []
    scope_rows: list[dict[str, Any]] = []
    seq = 0

    for (store_id, sku), grp in df.groupby(["store_id", "sku"], sort=True):
        grp = grp.sort_values("date").reset_index(drop=True)
        # Compute trailing rolling max price over the trailing `rolling_weeks` window.
        # If input is weekly (avg step >= 5 days), window is `rolling_weeks` rows;
        # if daily, window is `rolling_weeks * 7` days.
        if len(grp) > 1:
            median_gap = float(grp["date"].diff().dropna().dt.days.median())
        else:
            median_gap = 1.0

        if median_gap >= 5.0:
            trailing_max = grp["price"].rolling(window=rolling_weeks, min_periods=2).max()
        else:
            indexed = grp.set_index("date")["price"]
            trailing_max = indexed.rolling(f"{rolling_weeks * 7}D", min_periods=2).max().values

        grp["baseline_price"] = trailing_max
        grp["drop_pct"] = (grp["baseline_price"] - grp["price"]) / grp["baseline_price"]
        grp["is_drop"] = grp["baseline_price"].notna() & (grp["drop_pct"] >= drop_threshold - 1e-12)
        if exclude_sku_dates:
            st_key = str(store_id)
            sk_key = str(sku)
            excluded_mask = [
                (st_key, sk_key, pd.Timestamp(d).normalize()) in exclude_sku_dates
                for d in grp["date"]
            ]
            grp.loc[excluded_mask, "is_drop"] = False

        dropped = grp.loc[grp["is_drop"]].reset_index(drop=True)
        if dropped.empty:
            continue

        # Merge consecutive discounted periods (adjacent days or adjacent weeks) into promo windows.
        max_contiguous_gap = 7 if median_gap >= 5.0 else 2
        run_start_idx = 0
        for i in range(1, len(dropped) + 1):
            is_break = i == len(dropped)
            if not is_break:
                prev_end = dropped.loc[i - 1, "period_end_date"]
                curr_start = dropped.loc[i, "date"]
                if int((curr_start - prev_end).days) > max_contiguous_gap:
                    is_break = True

            if is_break:
                run = dropped.iloc[run_start_idx:i]
                seq += 1
                pid = f"{id_prefix}_{seq:06d}"
                avg_drop = float(np.clip(run["drop_pct"].mean(), 0.0, 1.0))
                avg_price = float(run["price"].mean())
                promo_rows.append(
                    {
                        "promo_id": pid,
                        "name": f"{name_prefix} ({sku} @ {store_id})",
                        "start_date": run["date"].iloc[0],
                        "end_date": run["period_end_date"].iloc[-1],
                        "promo_type": PromoType.PERCENTAGE_DISCOUNT.value,
                        "discount_rate": round(avg_drop, 4),
                        "special_price": round(avg_price, 4),
                        "threshold_amount": None,
                        "save_amount": None,
                        "gift_sku": None,
                        "gift_qty": None,
                        "source": source.value,
                        "is_confirmed": bool(is_confirmed),
                    }
                )
                scope_rows.append(
                    {
                        "promo_id": pid,
                        "scope_type": PromoScopeType.STORE.value,
                        "scope_value": str(store_id),
                    }
                )
                scope_rows.append(
                    {
                        "promo_id": pid,
                        "scope_type": PromoScopeType.SKU.value,
                        "scope_value": str(sku),
                    }
                )
                run_start_idx = i

    if not promo_rows:
        return empty_table("promotions"), empty_table("promotion_scopes")

    promos_df = PROMOTIONS_SCHEMA.validate(pd.DataFrame(promo_rows))
    scopes_df = PROMOTION_SCOPES_SCHEMA.validate(pd.DataFrame(scope_rows))
    return promos_df, scopes_df
