"""ForgeAI Evaluation Dashboard — visual scorecard comparisons and failure analysis."""

from __future__ import annotations

from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

from ui.components import load_runs, metric_card, pct, section_header, status_badge


# Plotly theme tokens
PLOT_BG = "rgba(0,0,0,0)"
GRID_COLOR = "rgba(255,255,255,0.06)"
FONT_COLOR = "#d1d5db"
BASELINE_COLOR = "#6366f1"
FINAL_COLOR = "#10b981"
FAIL_COLORS = ["#ef4444", "#f59e0b", "#6366f1", "#8b5cf6", "#ec4899", "#6b7280"]


def _plotly_layout(**overrides) -> dict:
    base = dict(
        paper_bgcolor=PLOT_BG,
        plot_bgcolor=PLOT_BG,
        font=dict(family="Inter, sans-serif", color=FONT_COLOR, size=12),
        margin=dict(l=40, r=20, t=40, b=40),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        xaxis=dict(gridcolor=GRID_COLOR, zerolinecolor=GRID_COLOR),
        yaxis=dict(gridcolor=GRID_COLOR, zerolinecolor=GRID_COLOR),
    )
    base.update(overrides)
    return base


def render(runs_root):
    runs = load_runs(runs_root)
    if not runs:
        st.info("No completed runs found.")
        return

    # ── Run selector ───────────────────────────────────────────────────
    selected_id = st.selectbox(
        "Select Run for Evaluation",
        [r[0] for r in runs],
    )
    _, run_dir, rep = next(r for r in runs if r[0] == selected_id)

    if not rep.final_scorecard:
        st.info("This run has no evaluation scorecard.")
        return

    fsc = rep.final_scorecard
    bsc = rep.baseline_scorecard

    # ── Top metrics ────────────────────────────────────────────────────
    c1, c2, c3, c4, c5 = st.columns(5)
    with c1:
        metric_card("Overall", pct(fsc.overall_accuracy),
                    color="#10b981" if fsc.overall_accuracy >= 0.8 else "#f59e0b")
    with c2:
        metric_card("Groundedness", pct(fsc.groundedness_rate), color="#6366f1")
    with c3:
        metric_card("Correctness", pct(fsc.correctness_rate), color="#8b5cf6")
    with c4:
        metric_card("Citation Acc.", pct(fsc.citation_accuracy), color="#6366f1")
    with c5:
        metric_card("Refusal Acc.", pct(fsc.refusal_accuracy), color="#8b5cf6")

    st.markdown("---")

    # ── Baseline vs Final comparison chart ─────────────────────────────
    if bsc:
        section_header("Baseline vs Final Performance")
        metrics = ["Overall", "Groundedness", "Correctness", "Citations", "Refusal"]
        base_vals = [
            bsc.overall_accuracy, bsc.groundedness_rate, bsc.correctness_rate,
            bsc.citation_accuracy, bsc.refusal_accuracy,
        ]
        fin_vals = [
            fsc.overall_accuracy, fsc.groundedness_rate, fsc.correctness_rate,
            fsc.citation_accuracy, fsc.refusal_accuracy,
        ]

        fig = go.Figure(data=[
            go.Bar(
                name="Baseline", x=metrics, y=[v * 100 for v in base_vals],
                marker_color=BASELINE_COLOR, marker_line_width=0,
                text=[f"{v:.1%}" for v in base_vals], textposition="outside",
            ),
            go.Bar(
                name="Final", x=metrics, y=[v * 100 for v in fin_vals],
                marker_color=FINAL_COLOR, marker_line_width=0,
                text=[f"{v:.1%}" for v in fin_vals], textposition="outside",
            ),
        ])
        fig.update_layout(
            **_plotly_layout(
                barmode="group",
                yaxis_title="Score (%)",
                yaxis_range=[0, 115],
                height=380,
            )
        )
        st.plotly_chart(fig, width="stretch")

    # ── Failure Distribution ───────────────────────────────────────────
    if rep.remaining_failures:
        section_header("Failure Distribution")
        col_pie, col_bar = st.columns(2)

        # Pie chart
        fail_cats: dict[str, int] = {}
        for rf in rep.remaining_failures:
            cat = rf.get("failure_category", "unknown")
            fail_cats[cat] = fail_cats.get(cat, 0) + 1

        with col_pie:
            fig_pie = go.Figure(data=[go.Pie(
                labels=list(fail_cats.keys()),
                values=list(fail_cats.values()),
                marker=dict(colors=FAIL_COLORS[:len(fail_cats)]),
                hole=0.45,
                textinfo="label+percent",
                textfont=dict(size=11),
            )])
            fig_pie.update_layout(
                **_plotly_layout(
                    title="Failure Categories",
                    height=340,
                    showlegend=False,
                )
            )
            st.plotly_chart(fig_pie, width="stretch")

        # Bar: pass/fail per check dimension
        with col_bar:
            checks = ["groundedness", "correctness", "citation", "refusal", "scope"]
            pass_counts = []
            fail_counts = []
            for ck in checks:
                p = sum(1 for rf in rep.remaining_failures if rf.get(f"{ck}_pass"))
                f = sum(1 for rf in rep.remaining_failures if not rf.get(f"{ck}_pass"))
                pass_counts.append(p)
                fail_counts.append(f)

            fig_bar = go.Figure(data=[
                go.Bar(name="Pass", x=checks, y=pass_counts, marker_color="#10b981"),
                go.Bar(name="Fail", x=checks, y=fail_counts, marker_color="#ef4444"),
            ])
            fig_bar.update_layout(
                **_plotly_layout(
                    title="Check Dimension Breakdown (Failures)",
                    barmode="stack",
                    height=340,
                )
            )
            st.plotly_chart(fig_bar, width="stretch")

    # ── Improvement across iterations ──────────────────────────────────
    if rep.iteration_log and rep.iteration_log.iterations:
        section_header("Improvement Across Iterations")
        il = rep.iteration_log
        iter_nums = [0]
        scores = [il.baseline_score]
        holdouts = [il.baseline_holdout_score] if il.baseline_holdout_score is not None else []

        for it in il.iterations:
            iter_nums.append(it.iteration)
            scores.append(it.score_after if it.kept else it.score_before)
            if it.holdout_after is not None:
                holdouts.append(it.holdout_after if it.kept else (it.holdout_before or 0))

        fig_line = go.Figure()
        fig_line.add_trace(go.Scatter(
            x=[f"Iter {i}" if i > 0 else "Baseline" for i in iter_nums],
            y=[s * 100 for s in scores],
            mode="lines+markers",
            name="Train Score",
            line=dict(color=BASELINE_COLOR, width=2.5),
            marker=dict(size=8),
        ))
        if holdouts and len(holdouts) == len(iter_nums):
            fig_line.add_trace(go.Scatter(
                x=[f"Iter {i}" if i > 0 else "Baseline" for i in iter_nums],
                y=[s * 100 for s in holdouts],
                mode="lines+markers",
                name="Holdout Score",
                line=dict(color=FINAL_COLOR, width=2.5, dash="dot"),
                marker=dict(size=8),
            ))
        fig_line.update_layout(
            **_plotly_layout(
                yaxis_title="Accuracy (%)",
                yaxis_range=[0, 105],
                height=340,
            )
        )
        st.plotly_chart(fig_line, width="stretch")

    # ── Category-level scores ──────────────────────────────────────────
    if fsc.per_category:
        section_header("Per-Category Scores")
        for cat_name, cat_sc in fsc.per_category.items():
            cols = st.columns([2, 1, 1, 1])
            with cols[0]:
                st.markdown(f"**{cat_name.replace('_', ' ').title()}**")
            with cols[1]:
                st.markdown(f"Cases: {cat_sc.evaluated}/{cat_sc.total}")
            with cols[2]:
                st.markdown(f"Passed: {cat_sc.passed}")
            with cols[3]:
                st.markdown(f"Accuracy: **{pct(cat_sc.accuracy)}**")

    # ── Verdict breakdown ──────────────────────────────────────────────
    section_header("Verdict Method Breakdown")
    mc1, mc2, mc3 = st.columns(3)
    with mc1:
        metric_card("Deterministic Only", str(fsc.deterministic_only_cases), color="#6366f1")
    with mc2:
        metric_card("LLM-Assisted", str(fsc.llm_assisted_cases), color="#8b5cf6")
    with mc3:
        metric_card("Eval Errors", str(fsc.eval_error_count),
                    color="#10b981" if fsc.eval_error_count == 0 else "#ef4444")

    if fsc.variance_note:
        st.caption(fsc.variance_note)

    # ── Individual failing cases ───────────────────────────────────────
    if rep.remaining_failures:
        section_header("Individual Failing Cases", f"{len(rep.remaining_failures)} case(s)")
        for rf in rep.remaining_failures:
            holdout_badge = " [holdout]" if rf.get("is_holdout") else ""
            with st.expander(
                f"FAIL: {rf['case_id']} [{rf['failure_category']}]{holdout_badge}",
                expanded=False,
            ):
                st.markdown(f"**Question:** {rf['question']}")
                st.markdown(f"**Failure Category:** `{rf['failure_category']}`")
                st.markdown(f"**Eval Category:** `{rf['category']}`")
                st.markdown(f"**Reason:** {rf['reason']}")
                checks = []
                for ck in ["groundedness_pass", "correctness_pass", "citation_pass", "refusal_pass", "scope_pass"]:
                    tag = "PASS" if rf.get(ck) else "FAIL"
                    checks.append(f"[{tag}] {ck.replace('_pass','').replace('_',' ').title()}")
                st.markdown(" · ".join(checks))
