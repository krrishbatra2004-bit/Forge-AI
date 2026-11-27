"""ForgeAI Pipeline View — visualize factory pipeline stages for a run."""

from __future__ import annotations

import streamlit as st

from ui.components import load_runs, section_header, status_badge


PIPELINE_STAGES = [
    ("Document Ingestion", "documents", "Documents parsed and inventoried"),
    ("Intake Interview", "requirements", "Requirements generated from brief"),
    ("Groundability Guard", "groundability", "Document evidence coverage validated"),
    ("Agent Generation", "agent_definition", "Agent definition and tools created"),
    ("Eval Generation", "eval_metadata", "Evaluation test cases built"),
    ("Judge Calibration", "calibration", "Evaluation judge calibrated"),
    ("Baseline Testing", "baseline_scorecard", "Baseline evaluation completed"),
    ("Optimization", "iteration_log", "Critic-optimizer loop completed"),
    ("Final Report", "final_scorecard", "Quality report generated"),
]


def render(runs_root):
    runs = load_runs(runs_root)
    if not runs:
        st.info("No completed runs found. Run the factory to see pipeline stages.")
        return

    selected_id = st.selectbox("Select Run", [r[0] for r in runs])
    _, run_dir, rep = next(r for r in runs if r[0] == selected_id)

    cols = st.columns([2, 1])
    with cols[0]:
        st.markdown(status_badge(rep.status), unsafe_allow_html=True)
    with cols[1]:
        st.caption(f"Created: {rep.created_at}")

    st.markdown("---")
    section_header("Pipeline Stages")

    stage_status: list[str] = []
    for _, attr, _ in PIPELINE_STAGES:
        val = getattr(rep, attr, None)
        if val is not None:
            if isinstance(val, list) and len(val) == 0:
                stage_status.append("pending")
            else:
                stage_status.append("done")
        else:
            stage_status.append("pending")

    if rep.error_message:
        last_done = -1
        for i, s in enumerate(stage_status):
            if s == "done":
                last_done = i
        if last_done < len(stage_status) - 1:
            stage_status[last_done + 1] = "error"

    stage_html_parts = []
    for i, (name, _, _) in enumerate(PIPELINE_STAGES):
        status = stage_status[i]
        tag = {"done": "DONE", "error": "ERROR", "pending": "PENDING"}.get(status, "RUNNING")
        stage_html_parts.append(
            f'<div class="pipeline-stage {status}">{name} · {tag}</div>'
        )
        if i < len(PIPELINE_STAGES) - 1:
            arrow_color = "#10b981" if status == "done" else "#6b7280"
            stage_html_parts.append(
                f'<span style="color:{arrow_color};font-size:1rem;margin:0 2px">→</span>'
            )

    st.markdown(
        '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:4px;padding:12px 0">'
        + "".join(stage_html_parts)
        + "</div>",
        unsafe_allow_html=True,
    )

    st.markdown("---")
    section_header("Stage Details")

    for i, (name, attr, desc) in enumerate(PIPELINE_STAGES):
        status = stage_status[i]
        status_label = {"done": "Complete", "error": "Error", "pending": "Not Reached"}.get(status, "Unknown")

        with st.expander(f"{name} — {status_label}", expanded=(status == "error")):
            st.markdown(f"*{desc}*")

            if status == "done":
                if attr == "documents" and rep.documents:
                    for d in rep.documents:
                        st.markdown(f"- `{d.filename}` ({d.file_type}, {d.unit_count} units, {d.char_count:,} chars)")
                elif attr == "requirements" and rep.requirements:
                    st.markdown(f"**Agent:** {rep.requirements.agent_name} · **Scope:** {rep.requirements.scope}")
                    st.markdown(f"**Topics:** {len(rep.requirements.must_answer_topics)} must-answer, {len(rep.requirements.must_refuse_topics)} must-refuse")
                elif attr == "groundability" and rep.groundability:
                    g = rep.groundability
                    st.markdown(f"Supported: {g.supported_count} · Partial: {g.partial_count} · Unsupported: {g.unsupported_count}")
                    st.markdown(f"Coverage: {g.coverage_percent:.1f}%")
                    if g.generation_blocked:
                        st.error(f"Generation blocked: {g.block_reason}")
                elif attr == "agent_definition" and rep.agent_definition:
                    ad = rep.agent_definition
                    st.markdown(f"**{ad.name}** (`{ad.agent_id}` v{ad.version})")
                    st.markdown(f"Tools: {', '.join(t.name for t in ad.tools) if ad.tools else 'None'}")
                elif attr == "eval_metadata" and rep.eval_metadata:
                    em = rep.eval_metadata
                    st.markdown(f"Cases: {em.total_cases} (train={em.train_count}, holdout={em.holdout_count})")
                    st.markdown(f"Categories: {em.category_counts}")
                elif attr == "calibration" and rep.calibration:
                    cal = rep.calibration
                    st.markdown(f"Agreement: {cal.agreed}/{cal.total_synthetic} ({cal.agreement_rate:.1%})")
                elif attr == "baseline_scorecard" and rep.baseline_scorecard:
                    bsc = rep.baseline_scorecard
                    st.markdown(f"Baseline accuracy: **{bsc.overall_accuracy:.1%}**")
                elif attr == "iteration_log" and rep.iteration_log:
                    il = rep.iteration_log
                    st.markdown(f"Best version: v{il.best_version} · Stopped: {il.stopped_reason}")
                    st.markdown(f"Iterations: {len(il.iterations)}")
                elif attr == "final_scorecard" and rep.final_scorecard:
                    fsc = rep.final_scorecard
                    if fsc.holdout_accuracy is not None:
                        st.markdown(f"Final accuracy: **{fsc.overall_accuracy:.1%}** · Holdout: {fsc.holdout_accuracy:.1%}")
                    else:
                        st.markdown(f"Final accuracy: **{fsc.overall_accuracy:.1%}**")
                else:
                    st.caption("Data available.")
            elif status == "error":
                st.error(f"Error: {rep.error_message or 'Unknown error'}")
            else:
                st.caption("This stage was not reached during the pipeline run.")

    if rep.budget_status:
        section_header("Budget Status")
        bs = rep.budget_status
        bc1, bc2, bc3 = st.columns(3)
        with bc1:
            st.metric("LLM Calls", f"{bs.get('calls_used', '?')}/{bs.get('max_calls', '?')}")
        with bc2:
            elapsed = bs.get("elapsed_minutes", 0)
            st.metric("Time Elapsed", f"{elapsed:.1f} min" if isinstance(elapsed, (int, float)) else str(elapsed))
        with bc3:
            st.metric("Budget Exhausted", "Yes" if bs.get("exhausted") else "No")
