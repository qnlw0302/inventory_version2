r"""Reproducible script to import real POS exports and build the HTML Data Quality Report.

Lives in ``scripts/`` (outside ``src/replenish/``) so the core package never imports
``plotly`` (which is an optional ``[ui]`` dependency).

Usage:
    .\.venv\Scripts\python.exe scripts\build_pos_quality_report.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from replenish.config import load_config
from replenish.services.import_service import import_pos_sales


def build_report(input_dir: Path, output_dir: Path, blank_received_policy: str | None = None) -> Path:
    """Run ``import_pos_sales`` and write an interactive Plotly ``quality_report.html``."""
    cfg = load_config()
    policy = blank_received_policy or cfg.pos_import.blank_received_policy
    res = import_pos_sales(
        data_dir=input_dir,
        config=cfg,
        blank_received_policy=policy,  # type: ignore[arg-type]
        save_dir=output_dir,
    )
    ds = res.dataset
    qr = res.quality_report

    # Mutually exclusive sales row breakdown
    s = ds.sales
    ret_only = int((s["is_return"] & ~s["is_gift"] & ~s["is_unpriced"]).sum())
    ret_gift = int((s["is_return"] & s["is_gift"]).sum())
    ret_unpriced = int((s["is_return"] & ~s["is_gift"] & s["is_unpriced"]).sum())
    sold_paid = int((~s["is_return"] & ~s["is_gift"] & ~s["is_unpriced"]).sum())
    sold_unpriced = int((~s["is_return"] & ~s["is_gift"] & s["is_unpriced"]).sum())
    sold_gift = int((~s["is_return"] & s["is_gift"]).sum())

    s_sold = s.loc[~s["is_return"]]
    s_tot_qty = float(s_sold["quantity"].sum())
    s_gift_qty = float(s_sold.loc[s_sold["is_gift"], "quantity"].sum())
    s_unpriced_qty = float(s_sold.loc[s_sold["is_unpriced"], "quantity"].sum())

    assert ds.food is not None
    f_sold = ds.food.loc[~ds.food["is_return"]]
    all_tot_qty = s_tot_qty + float(f_sold["quantity"].sum())
    all_gift_qty = s_gift_qty + float(f_sold.loc[f_sold["is_gift"], "quantity"].sum())

    print("=== REAL POS IMPORT & QUALITY REPORT ===")
    print(f"Policy (PROVISIONAL): blank_received_policy={policy!r}")
    print(
        f"products={len(ds.products)}, sales_daily_rows={len(s)}, "
        f"food_rows={len(ds.food)}, calendar_days={len(ds.calendar)}"
    )
    print(
        "Sales mutually-exclusive breakdown: "
        f"sold_paid={sold_paid}, sold_unpriced={sold_unpriced}, sold_gift={sold_gift}, "
        f"ret_paid={ret_only}, ret_unpriced={ret_unpriced}, ret_gift={ret_gift} "
        f"(sum={sold_paid + sold_unpriced + sold_gift + ret_only + ret_unpriced + ret_gift})"
    )
    print(
        f"Sales-only non-return qty: total={s_tot_qty:.2f}, "
        f"gift={s_gift_qty:.2f} ({s_gift_qty / s_tot_qty * 100:.2f}%), "
        f"unpriced={s_unpriced_qty:.2f} ({s_unpriced_qty / s_tot_qty * 100:.2f}%)"
    )
    print(
        f"Sales+Food non-return qty: total={all_tot_qty:.2f}, "
        f"gift={all_gift_qty:.2f} ({all_gift_qty / all_tot_qty * 100:.2f}%)"
    )
    print(f"Recorded discount rows in sales: {int(s['discount_rate'].notna().sum())}")
    print(
        f"Food breakdown: total={len(ds.food)}, unique_items={ds.food['item_name'].nunique()}, "
        f"food={int((ds.food['item_category'] == 'food').sum())}, "
        f"service={int((ds.food['item_category'] == 'service').sum())}, "
        f"food_gifts={int(ds.food['is_gift'].sum())}, "
        f"food_unpriced={int(ds.food['is_unpriced'].sum())}"
    )
    print(f"DataQualityReport has_errors={qr.has_errors}")
    for iss in qr.issues:
        print(f"  [{iss.severity.value.upper()}] {iss.code} ({iss.table}): count={iss.count}")
    if qr.blank_received_by_payment:
        print("Blank/zero-received lines by 支付类型 (top 10):")
        for rec in qr.blank_received_by_payment[:10]:
            print(" ", rec)

    # Charts
    s_paid = s.loc[~s["is_return"] & ~s["is_gift"] & ~s["is_unpriced"]].copy()
    s_paid["rev"] = s_paid["quantity"] * s_paid["price"]
    s_paid["ym"] = s_paid["date"].dt.to_period("M").astype(str)

    f_nonret = ds.food.loc[~ds.food["is_return"]].copy()
    f_nonret["rev"] = f_nonret["received_amount"].fillna(0.0)
    f_nonret["ym"] = f_nonret["date"].dt.to_period("M").astype(str)

    m_tup = s_paid.groupby("ym")["rev"].sum()
    m_food = f_nonret.loc[f_nonret["item_category"] == "food"].groupby("ym")["rev"].sum()
    m_srv = f_nonret.loc[f_nonret["item_category"] == "service"].groupby("ym")["rev"].sum()
    months = sorted(set(m_tup.index) | set(m_food.index) | set(m_srv.index))

    daily_rev = s_paid.groupby("date", as_index=False)["rev"].sum()
    dcal = ds.calendar.merge(daily_rev, on="date", how="left").fillna({"rev": 0.0})
    cal_types = {
        "Regular Day": float(
            dcal.loc[
                ~dcal["is_holiday"] & ~dcal["is_makeup_workday"] & dcal["event_name"].isna(),
                "rev",
            ].mean()
        ),
        "Statutory Holiday": float(dcal.loc[dcal["is_holiday"], "rev"].mean()),
        "Makeup Workday": float(dcal.loc[dcal["is_makeup_workday"], "rev"].mean()),
        "618 / Double 11 / 12": float(dcal.loc[dcal["event_name"].notna(), "rev"].mean()),
    }

    s_train_nonret = s.loc[~s["is_return"] & ~s["is_gift"]]
    sku_days = s_train_nonret.groupby("sku")["date"].nunique()
    buckets = (
        pd.cut(
            sku_days,
            bins=[0, 1, 4, 9, 19, 1000],
            labels=["1 day", "2-4 days", "5-9 days", "10-19 days", "20+ days"],
        )
        .value_counts()
        .sort_index()
    )

    br_df = pd.DataFrame(qr.blank_received_by_payment[:10]) if qr.blank_received_by_payment else pd.DataFrame()

    fig = make_subplots(
        rows=2,
        cols=2,
        subplot_titles=(
            "Monthly Paid Revenue (2023-2025): Tupperware vs Food vs Service",
            "Avg Daily Paid Tupperware Revenue by Chinese Calendar Day Type",
            "Tupperware SKU Active Training Sale-Day Distribution (3 Years)",
            "Blank/Zero-Received POS Lines by 支付类型 (Top 10, Flag-Only)",
        ),
    )
    fig.add_trace(
        go.Bar(name="Tupperware", x=months, y=[float(m_tup.get(m, 0.0)) for m in months]),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(name="Food (no SKU)", x=months, y=[float(m_food.get(m, 0.0)) for m in months]),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(name="Service (no SKU)", x=months, y=[float(m_srv.get(m, 0.0)) for m in months]),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(
            name="Avg Daily Rev",
            x=list(cal_types.keys()),
            y=list(cal_types.values()),
            showlegend=False,
        ),
        row=1,
        col=2,
    )
    fig.add_trace(
        go.Bar(
            name="SKU Count",
            x=buckets.index.astype(str).tolist(),
            y=buckets.values.tolist(),
            showlegend=False,
        ),
        row=2,
        col=1,
    )
    if not br_df.empty:
        fig.add_trace(
            go.Bar(
                name="Unpriced (Provisional)",
                x=br_df["payment_type"].tolist(),
                y=br_df["unpriced_lines"].tolist(),
            ),
            row=2,
            col=2,
        )
        fig.add_trace(
            go.Bar(
                name="Explicit Gift",
                x=br_df["payment_type"].tolist(),
                y=br_df["explicit_gift_lines"].tolist(),
            ),
            row=2,
            col=2,
        )

    fig.update_layout(
        barmode="stack",
        height=860,
        title_text=(
            f"Tupperware 2023-2025 POS Data Quality & Calendar Report "
            f"(PII Stripped; blank_received_policy={policy} [PROVISIONAL])"
        ),
    )
    html_path = output_dir / "quality_report.html"
    fig.write_html(html_path)
    print(f"Wrote HTML report: {html_path}")
    return html_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build POS Data Quality & Calendar HTML report.")
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path("data/raw/real_sales"),
        help="Directory containing POS .xlsx exports.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/processed/real_sales_2023_2025"),
        help="Output directory for prepared Parquet tables and quality_report.html.",
    )
    parser.add_argument(
        "--blank-received-policy",
        choices=["unpriced", "gift"],
        default=None,
        help="Override pos_import.blank_received_policy (default from config: unpriced [PROVISIONAL]).",
    )
    args = parser.parse_args()
    build_report(args.input_dir, args.output_dir, args.blank_received_policy)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
