"""ForgeAI Dashboard — overview metrics and recent factory runs."""

from __future__ import annotations

import streamlit as st

from ui.components import load_runs, metric_card, pct, section_header, status_badge


def render(runs_root):
    runs = load_runs(runs_root)

    # ── Hero metrics ───────────────────────────────────────────────────
    total_runs = len(runs)
    agents_generated = sum(1 for _, _, r in runs if r.agent_definition is not None)
    passed = sum(1 for _, _, r in runs if r.status.value == "generated_and_passed")
    pass_rate = passed / total_runs if total_runs else 0
    avg_quality = 0.0
    scored = [(r.final_scorecard.overall_accuracy) for _, _, r in runs if r.final_scorecard]
    if scored:
        avg_quality = sum(scored) / len(scored)

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        metric_card("Total Runs", str(total_runs), color="#6366f1")
    with c2:
        metric_card("Agents Built", str(agents_generated), color="#8b5cf6")
    with c3:
        metric_card("Pass Rate", pct(pass_rate), color="#10b981" if pass_rate >= 0.5 else "#f59e0b")
    with c4:
        metric_card("Avg Quality", pct(avg_quality), color="#10b981" if avg_quality >= 0.8 else "#f59e0b")

    st.markdown("---")

    # ── Recent runs table ──────────────────────────────────────────────
    section_header("Recent Factory Runs")
    if not runs:
        st.info("No completed runs found. Create a new agent to get started.")
        return

    for rid, run_dir, rep in runs:
        fsc = rep.final_scorecard
        bsc = rep.baseline_scorecard

        with st.container():
            cols = st.columns([3, 1.5, 1, 1, 1, 1])
            with cols[0]:
                st.markdown(
                    f"<div style='font-weight:600;font-size:0.95rem'>{rid}</div>"
                    f"<div style='font-size:0.75rem;color:#9ca3af'>{rep.brief[:80]}{'…' if len(rep.brief)>80 else ''}</div>",
                    unsafe_allow_html=True,
                )
            with cols[1]:
                st.markdown(status_badge(rep.status), unsafe_allow_html=True)
            with cols[2]:
                st.markdown(
                    f"<div style='text-align:center'>"
                    f"<div style='font-size:0.7rem;color:#9ca3af'>BASELINE</div>"
                    f"<div style='font-weight:600'>{pct(bsc.overall_accuracy) if bsc else 'N/A'}</div></div>",
                    unsafe_allow_html=True,
                )
            with cols[3]:
                final_val = pct(fsc.overall_accuracy) if fsc else "N/A"
                st.markdown(
                    f"<div style='text-align:center'>"
                    f"<div style='font-size:0.7rem;color:#9ca3af'>FINAL</div>"
                    f"<div style='font-weight:600'>{final_val}</div></div>",
                    unsafe_allow_html=True,
                )
            with cols[4]:
                holdout = pct(fsc.holdout_accuracy) if fsc and fsc.holdout_accuracy is not None else "N/A"
                st.markdown(
                    f"<div style='text-align:center'>"
                    f"<div style='font-size:0.7rem;color:#9ca3af'>HOLDOUT</div>"
                    f"<div style='font-weight:600'>{holdout}</div></div>",
                    unsafe_allow_html=True,
                )
            with cols[5]:
                tools_list = ", ".join(t.name for t in rep.agent_definition.tools) if rep.agent_definition and rep.agent_definition.tools else "—"
                st.markdown(
                    f"<div style='text-align:center'>"
                    f"<div style='font-size:0.7rem;color:#9ca3af'>TOOLS</div>"
                    f"<div style='font-size:0.82rem'>{tools_list}</div></div>",
                    unsafe_allow_html=True,
                )
            st.markdown("<hr style='margin:8px 0;border-color:#ffffff06'>", unsafe_allow_html=True)

    # ── Sanity warnings across all runs ────────────────────────────────
    all_warnings = []
    for rid, _, rep in runs:
        for w in rep.sanity_warnings:
            all_warnings.append(f"**{rid}**: {w}")
    if all_warnings:
        section_header("Active Sanity Warnings")
        for w in all_warnings:
            st.warning(w)
