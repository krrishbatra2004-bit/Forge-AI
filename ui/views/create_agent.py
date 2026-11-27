"""ForgeAI New Agent Creation page — brief, documents, interactive clarification, live pipeline."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import streamlit as st

from forgeai.config import check_model_readiness
from forgeai.ingestion import load_documents
from forgeai.intake import propose_clarifications
from forgeai.llm import LLMClient
from ui.components import section_header

STAGE_ORDER = [
    ("ingestion", "Document Ingestion"),
    ("intake", "Intake & Requirements"),
    ("groundability", "Groundability Guard"),
    ("generation", "Agent Generation"),
    ("eval_gen", "Evaluation Generation"),
    ("calibration", "Judge Calibration"),
    ("optimization", "Baseline & Optimization"),
    ("reporting", "Final Reporting"),
]


def _render_stage_tracker(container, states: dict[str, tuple[str, str]]) -> None:
    parts = []
    for key, label in STAGE_ORDER:
        status, detail = states.get(key, ("pending", ""))
        tag = {"done": "DONE", "running": "RUNNING", "error": "ERROR", "pending": "PENDING"}.get(status, "PENDING")
        parts.append(f'<div class="pipeline-stage {status}">{label} · {tag}</div>')
    html = '<div style="display:flex;flex-wrap:wrap;gap:6px;padding:8px 0">' + "".join(parts) + "</div>"
    details = [
        f"- **{dict(STAGE_ORDER).get(k, k)}**: {d}"
        for k, (_, d) in states.items()
        if d
    ]
    with container.container():
        st.markdown(html, unsafe_allow_html=True)
        if details:
            st.markdown("\n".join(details))


def render(runs_root: Path, cfg) -> None:
    section_header("New Agent Configuration")

    # LLM Configuration Status
    with st.expander("LLM Configuration Status", expanded=False):
        summary = cfg.safe_summary()
        c1, c2, c3 = st.columns(3)
        c1.markdown(f"**Generator:** `{summary['generator_model']}`")
        c2.markdown(f"**Answerer:** `{summary['answerer_model']}`")
        c3.markdown(f"**Judge:** `{summary['judge_model']}`")

        readiness_errors = check_model_readiness(cfg, check_ollama_http=True)
        if readiness_errors:
            for err in readiness_errors:
                st.error(err)
        else:
            st.success("All configured models and credentials are ready.")

        st.caption(
            f"Timeout: {summary['llm_timeout_seconds']}s · Max calls: {summary['max_llm_calls']} · "
            f"Quality threshold: {summary['quality_threshold']:.0%} · Max iterations: {summary['max_iterations']}"
        )

    brief = st.text_area(
        "Agent Brief",
        placeholder=(
            "Describe the agent's purpose, target audience, scope, and refusal boundaries.\n"
            "Example: Build an HR policy assistant over the uploaded handbook and leave PDFs."
        ),
        height=130,
    )

    source_mode = st.radio(
        "Knowledge Source Input",
        ["Upload Files", "Local Folder Path"],
        horizontal=True,
    )

    uploaded_files = None
    local_folder_str = ""
    if source_mode == "Upload Files":
        uploaded_files = st.file_uploader(
            "Upload Documents (PDF, CSV, TXT, MD, DOCX)",
            type=["pdf", "csv", "txt", "md", "docx"],
            accept_multiple_files=True,
        )
        if uploaded_files:
            st.caption(f"{len(uploaded_files)} file(s) selected: {', '.join(f.name for f in uploaded_files)}")
    else:
        local_folder_str = st.text_input(
            "Local Documents Folder Path",
            placeholder="e.g. demos/hr_assistant/docs",
        )

    # Interactive Clarification Section
    section_header("Interactive Clarification", "Optional — refine scope before running the factory")
    if "clarify_pairs" not in st.session_state:
        st.session_state.clarify_pairs = []
    if "clarify_answers" not in st.session_state:
        st.session_state.clarify_answers = {}

    has_docs = bool(uploaded_files) or (bool(local_folder_str.strip()) and Path(local_folder_str.strip()).is_dir())

    if st.button("Generate Clarification Questions", disabled=not (brief.strip() and has_docs)):
        tmp_clarify: Path | None = None
        try:
            if uploaded_files:
                tmp_clarify = Path(tempfile.mkdtemp(prefix="forgeai_clarify_"))
                for uf in uploaded_files:
                    (tmp_clarify / uf.name).write_bytes(uf.getvalue())
                docs_path = tmp_clarify
            else:
                docs_path = Path(local_folder_str.strip())

            with st.spinner("Inspecting documents and generating clarifying questions..."):
                _, ingestion = load_documents(docs_path)
                llm = LLMClient(cfg)
                pairs = propose_clarifications(brief=brief.strip(), ingestion=ingestion, llm=llm)
                st.session_state.clarify_pairs = pairs
                st.session_state.clarify_answers = {q: d for q, d in pairs}
        except Exception as exc:
            st.error(f"Could not generate clarification questions: {type(exc).__name__}: {exc}")
        finally:
            if tmp_clarify is not None:
                shutil.rmtree(tmp_clarify, ignore_errors=True)

    if st.session_state.clarify_pairs:
        st.caption("Review or edit the clarification answers below. Leave defaults if acceptable.")
        for idx, (q, default_ans) in enumerate(st.session_state.clarify_pairs):
            val = st.text_input(
                f"Q{idx + 1}: {q}",
                value=st.session_state.clarify_answers.get(q, default_ans),
                key=f"clarify_q_{idx}",
            )
            st.session_state.clarify_answers[q] = val

    with st.expander("Advanced Options", expanded=False):
        run_id = st.text_input("Custom Run ID (optional)", placeholder="Auto-generated if blank")

    start_clicked = st.button(
        "Start Factory",
        type="primary",
        disabled=not (brief.strip() and has_docs),
    )

    if start_clicked and brief.strip() and has_docs:
        tmp_dir: Path | None = None
        try:
            if uploaded_files:
                tmp_dir = Path(tempfile.mkdtemp(prefix="forgeai_upload_"))
                for uf in uploaded_files:
                    (tmp_dir / uf.name).write_bytes(uf.getvalue())
                docs_path = tmp_dir
            else:
                docs_path = Path(local_folder_str.strip())

            st.markdown("---")
            section_header("Live Pipeline Execution")
            tracker = st.empty()
            stage_states: dict[str, tuple[str, str]] = {}
            _render_stage_tracker(tracker, stage_states)

            def _on_stage(stage: str, status: str, detail: str) -> None:
                stage_states[stage] = (status, detail)
                _render_stage_tracker(tracker, stage_states)

            use_clarifications = bool(st.session_state.clarify_pairs)
            answers_map = dict(st.session_state.clarify_answers)

            def _prompt_fn(question: str, default: str) -> str:
                return answers_map.get(question, default)

            from forgeai.factory import run_factory

            report, run_dir = run_factory(
                brief=brief.strip(),
                docs_dir=docs_path,
                non_interactive=not use_clarifications,
                run_id=run_id.strip() if run_id and run_id.strip() else None,
                config=cfg,
                stage_callback=_on_stage,
                prompt_fn=_prompt_fn if use_clarifications else None,
                precomputed_questions=st.session_state.clarify_pairs if use_clarifications else None,
            )

            if report.status.value == "generated_and_passed":
                score_txt = f" ({report.final_scorecard.overall_accuracy:.1%})" if report.final_scorecard else ""
                st.success(f"Run `{report.run_id}` completed and passed{score_txt}.")
            elif report.status.value == "generated_below_threshold":
                score_txt = f" ({report.final_scorecard.overall_accuracy:.1%})" if report.final_scorecard else ""
                st.warning(f"Run `{report.run_id}` generated below threshold{score_txt}.")
            elif report.status.value == "generation_blocked":
                reason = report.groundability.block_reason if report.groundability else "Insufficient evidence"
                st.error(f"Generation blocked: {reason}")
            else:
                st.error(f"Factory run ended with error: {report.error_message or 'Unknown error'}")

            st.info("Open **Agent Workspace**, **Evaluation Dashboard**, or **Chat** to inspect the result.")
        except Exception as exc:
            st.error(f"Factory error: {type(exc).__name__}: {exc}")
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
