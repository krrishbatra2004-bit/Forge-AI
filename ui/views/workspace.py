"""ForgeAI Agent Workspace — deep dive into a generated agent's configuration."""

from __future__ import annotations

import streamlit as st

from ui.components import load_runs, metric_card, pct, section_header, status_badge


def render(runs_root, cfg):
    runs = load_runs(runs_root)
    if not runs:
        st.info("No completed runs found. Create a new agent first.")
        return

    selected_id = st.selectbox("Select Agent Run", [r[0] for r in runs])
    _, run_dir, rep = next(r for r in runs if r[0] == selected_id)

    cols = st.columns([2, 1, 1, 1])
    with cols[0]:
        st.markdown(status_badge(rep.status), unsafe_allow_html=True)
        st.caption(f"Created: {rep.created_at} · Git: `{rep.git_hash[:8]}`")
    with cols[1]:
        if rep.final_scorecard:
            metric_card("Final Score", pct(rep.final_scorecard.overall_accuracy))
    with cols[2]:
        if rep.final_scorecard and rep.final_scorecard.holdout_accuracy is not None:
            metric_card("Holdout", pct(rep.final_scorecard.holdout_accuracy))
    with cols[3]:
        if rep.final_scorecard:
            metric_card(
                "Over-Answers",
                str(rep.final_scorecard.over_answer_count),
                color="#10b981" if rep.final_scorecard.over_answer_count == 0 else "#ef4444",
            )

    st.markdown("---")

    tab_names = [
        "Overview", "Requirements", "Knowledge Sources", "System Prompt",
        "Retrieval Configuration", "Selected Tools", "Evaluation Results",
        "Optimization History", "Final Report", "Chat with Agent",
    ]
    tabs = st.tabs(tab_names)

    with tabs[0]:
        st.markdown(f"**Brief:** {rep.brief}")
        if rep.agent_definition:
            ad = rep.agent_definition
            st.markdown(f"**Agent Name:** {ad.name}")
            st.markdown(f"**Agent ID:** `{ad.agent_id}` (v{ad.version})")
            st.markdown(f"**Description:** {ad.description}")
            st.markdown(f"**Scope:** {ad.scope}")
            if ad.limitations:
                section_header("Limitations")
                for lim in ad.limitations:
                    st.markdown(f"- {lim}")
        if rep.sanity_warnings:
            section_header("Sanity Warnings")
            for w in rep.sanity_warnings:
                st.warning(w)
        if rep.error_message:
            st.error(f"**Error:** {rep.error_message}")

    with tabs[1]:
        if rep.requirements:
            req = rep.requirements
            col1, col2 = st.columns(2)
            with col1:
                st.markdown(f"**Agent Name:** {req.agent_name}")
                st.markdown(f"**Purpose:** {req.purpose}")
                st.markdown(f"**Audience:** {req.audience}")
                st.markdown(f"**Scope:** {req.scope}")
                st.markdown(f"**Tone:** {req.tone}")
            with col2:
                st.markdown(f"**Citation Policy:** {req.citation_policy}")
                st.markdown(f"**Fallback:** {req.fallback_behavior}")
                st.markdown(f"**Response Format:** {req.response_format}")

            if req.must_answer_topics:
                section_header("Must Answer Topics")
                for t in req.must_answer_topics:
                    st.markdown(f"- [ANSWER] {t}")
            if req.must_refuse_topics:
                section_header("Must Refuse Topics")
                for t in req.must_refuse_topics:
                    st.markdown(f"- [REFUSE] {t}")
            if req.clarifications:
                section_header("Clarifications")
                for c in req.clarifications:
                    st.markdown(f"**Q:** {c.question}")
                    st.markdown(f"**A:** {c.answer} {'*(assumed)*' if c.assumed else ''}")
            if req.assumptions:
                section_header("Assumptions")
                for a in req.assumptions:
                    st.markdown(f"- {a}")
        else:
            st.info("No requirements generated for this run.")

    with tabs[2]:
        if rep.documents:
            section_header("Document Inventory", f"{len(rep.documents)} documents ingested")
            for d in rep.documents:
                with st.container():
                    cols = st.columns([3, 1, 1, 1])
                    with cols[0]:
                        st.markdown(f"**{d.filename}**")
                    with cols[1]:
                        st.caption(f"Type: `{d.file_type}`")
                    with cols[2]:
                        st.caption(f"Units: {d.unit_count}")
                    with cols[3]:
                        st.caption(f"Chars: {d.char_count:,}")
                    if d.preview:
                        st.text(d.preview[:200] + ("…" if len(d.preview) > 200 else ""))
                    if d.warnings:
                        for w in d.warnings:
                            st.warning(w)
                    st.markdown("<hr style='margin:4px 0;border-color:#ffffff06'>", unsafe_allow_html=True)
        if rep.skipped_files:
            section_header("Skipped Files")
            for sk in rep.skipped_files:
                st.markdown(f"- `{sk.filename}`: {sk.reason}")

        if rep.groundability:
            g = rep.groundability
            section_header("Groundability Assessment")
            gc1, gc2, gc3 = st.columns(3)
            with gc1:
                metric_card("Supported", str(g.supported_count), color="#10b981")
            with gc2:
                metric_card("Partial", str(g.partial_count), color="#f59e0b")
            with gc3:
                metric_card("Unsupported", str(g.unsupported_count), color="#ef4444")
            st.caption(f"Coverage: {g.coverage_percent:.1f}% — {g.coverage_note}")

            if g.topics:
                for t in g.topics:
                    tag = t.status.value.upper()
                    with st.expander(f"[{tag}] {t.topic}", expanded=False):
                        st.markdown(f"**Evidence count:** {t.evidence_count} · **Max score:** {t.max_normalized_score:.3f}")
                        if t.matched_documents:
                            st.markdown(f"**Matched docs:** {', '.join(t.matched_documents)}")
                        if t.rationale:
                            st.markdown(f"**Rationale:** {t.rationale}")

    with tabs[3]:
        if rep.agent_definition:
            st.code(rep.agent_definition.system_prompt, language="text")
            st.caption(f"Prompt length: {len(rep.agent_definition.system_prompt):,} chars")
        else:
            st.info("No agent generated for this run.")

    with tabs[4]:
        if rep.agent_definition:
            rc = rep.agent_definition.retrieval_config
            cols = st.columns(5)
            with cols[0]:
                metric_card("Strategy", rc.strategy.upper(), color="#6366f1")
            with cols[1]:
                metric_card("Chunk Size", str(rc.chunk_size), color="#8b5cf6")
            with cols[2]:
                metric_card("Overlap", str(rc.overlap), color="#8b5cf6")
            with cols[3]:
                metric_card("Top-K", str(rc.top_k), color="#8b5cf6")
            with cols[4]:
                metric_card("Threshold", f"{rc.similarity_threshold:.2f}", color="#8b5cf6")

            section_header("Output Contract")
            oc = rep.agent_definition.output_contract
            st.markdown(f"- **Format:** {oc.format}")
            st.markdown(f"- **Require Citations:** {'Yes' if oc.require_citations else 'No'}")
            st.markdown(f"- **Abstain on Weak Evidence:** {'Yes' if oc.abstain_on_weak_evidence else 'No'}")
        else:
            st.info("No retrieval config available.")

    with tabs[5]:
        if rep.agent_definition and rep.agent_definition.tools:
            for tool in rep.agent_definition.tools:
                st.markdown(
                    f"<div style='background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);"
                    f"border-radius:8px;padding:14px 18px;margin-bottom:10px'>"
                    f"<div style='font-weight:600;font-size:0.95rem'><code>{tool.name}</code></div>"
                    f"<div style='font-size:0.85rem;color:#9ca3af;margin-top:4px'>{tool.reason}</div>"
                    f"</div>",
                    unsafe_allow_html=True,
                )
        elif rep.agent_definition:
            st.info("No tools attached to this agent.")
        else:
            st.info("No agent generated.")

    with tabs[6]:
        if rep.eval_validation and rep.eval_metadata:
            ev = rep.eval_validation
            em = rep.eval_metadata
            section_header("Evaluation Dataset")
            ec1, ec2, ec3, ec4 = st.columns(4)
            with ec1:
                metric_card("Total Cases", str(em.total_cases), color="#6366f1")
            with ec2:
                metric_card("Train", str(em.train_count), color="#8b5cf6")
            with ec3:
                metric_card("Holdout", str(em.holdout_count), color="#8b5cf6")
            with ec4:
                minimums_color = "#10b981" if ev.minimums_met else "#ef4444"
                metric_card("Minimums Met", "Yes" if ev.minimums_met else "No", color=minimums_color)

            if em.category_counts:
                section_header("Category Distribution")
                st.json(em.category_counts)

            section_header("Validation Summary")
            st.markdown(
                f"- Candidates generated: **{ev.total_candidates_generated}**\n"
                f"- Accepted: **{ev.accepted_count}**\n"
                f"- Rejected: **{ev.rejected_count}**\n"
                f"- Duplicates removed: **{ev.duplicates_removed}**"
            )
            if ev.warnings:
                for w in ev.warnings:
                    st.warning(w)

        if rep.calibration:
            cal = rep.calibration
            section_header("Judge Calibration")
            st.markdown(
                f"**Agreement:** {cal.agreed}/{cal.total_synthetic} ({cal.agreement_rate:.1%})"
            )
            if cal.agreement_rate < 0.75:
                st.warning("Low calibration agreement — LLM judge verdicts should be treated with caution.")
        else:
            st.info("No evaluation data available.")

    with tabs[7]:
        if rep.iteration_log:
            il = rep.iteration_log
            section_header("Optimization History", f"Best version: v{il.best_version}")
            st.markdown(f"**Baseline score:** {pct(il.baseline_score)}")
            if il.baseline_holdout_score is not None:
                st.markdown(f"**Baseline holdout:** {pct(il.baseline_holdout_score)}")
            if il.baseline_variance is not None:
                st.markdown(f"**Baseline variance:** {pct(il.baseline_variance)}")
            st.markdown(f"**Stopped reason:** {il.stopped_reason}")

            if il.iterations:
                for it in il.iterations:
                    outcome = "KEPT" if it.kept else "ROLLED BACK"
                    with st.expander(
                        f"[{outcome}] Iteration {it.iteration}: {it.component_changed} "
                        f"({pct(it.score_before)} → {pct(it.score_after)})",
                        expanded=False,
                    ):
                        st.markdown(f"**Target failures:** {', '.join(c.value for c in it.target_categories)}")
                        st.markdown(f"**Change:** {it.change_summary}")
                        st.markdown(f"**Reason:** {it.reason}")
                        if it.affected_case_ids:
                            st.markdown(f"**Affected cases:** {', '.join(it.affected_case_ids)}")
                        if it.holdout_before is not None:
                            st.markdown(f"**Holdout:** {pct(it.holdout_before)} → {pct(it.holdout_after)}")
                        st.markdown(f"**Over-answers:** {it.over_answers_before} → {it.over_answers_after}")
                        if it.rollback_reason:
                            st.warning(f"Rollback reason: {it.rollback_reason}")
            else:
                st.info("No optimization iterations were applied.")
        else:
            st.info("No optimization data available.")

    with tabs[8]:
        md_path = run_dir / "final_report.md"
        if md_path.exists():
            st.markdown(md_path.read_text(encoding="utf-8"))
        else:
            st.info("No final report markdown available.")

        if rep.remaining_failures:
            section_header("Remaining Failures", f"{len(rep.remaining_failures)} case(s)")
            for rf in rep.remaining_failures:
                with st.expander(
                    f"FAIL: {rf['case_id']} [{rf['failure_category']}] — {rf['category']}",
                    expanded=False,
                ):
                    st.markdown(f"**Question:** {rf['question']}")
                    st.markdown(f"**Reason:** {rf['reason']}")
                    st.markdown(f"**Holdout:** {'Yes' if rf['is_holdout'] else 'No'}")
                    checks = []
                    for ck in ["groundedness_pass", "correctness_pass", "citation_pass", "refusal_pass", "scope_pass"]:
                        tag = "PASS" if rf.get(ck) else "FAIL"
                        checks.append(f"[{tag}] {ck.replace('_pass','').title()}")
                    st.markdown(" · ".join(checks))

    with tabs[9]:
        def_path = run_dir / "agent_definition.json"
        if def_path.exists():
            from ui.views.chat import render_chat_panel

            render_chat_panel(def_path, selected_id, cfg, key_prefix="workspace_chat")
        else:
            st.info("No agent definition was generated for this run.")
