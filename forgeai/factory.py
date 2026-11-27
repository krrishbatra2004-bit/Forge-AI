"""Phase 8: End-to-end ForgeAI factory orchestrator."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable

from forgeai.config import ForgeConfig, check_model_readiness, load_config
from forgeai.eval_gen import generate_eval_set
from forgeai.generator import generate_agent_definition
from forgeai.ingestion import (
    DocumentRetriever,
    chunk_units,
    load_documents,
    recommend_retrieval_config,
)
from forgeai.intake import requirements_to_markdown, run_groundability_guard, run_intake
from forgeai.judge import calibrate_judge
from forgeai.llm import BudgetTracker, LLMClient, LLMError
from forgeai.optimizer import run_critic_optimizer
from forgeai.reporter import build_final_report, report_to_markdown
from forgeai.schemas import (
    AgentDefinition,
    CalibrationResult,
    CaseEvalResult,
    EvalSet,
    EvalValidationLog,
    FinalReport,
    GroundabilityReport,
    IngestionResult,
    IterationLog,
    RequirementsDoc,
    Scorecard,
)
from forgeai.utils import generate_run_id, write_json, write_text


def _copy_input_folder(src_docs: Path, dst_input: Path, brief: str) -> None:
    dst_input.mkdir(parents=True, exist_ok=True)
    write_text(dst_input / "_brief.txt", brief.strip() + "\n")
    if src_docs.exists() and src_docs.is_dir():
        for item in src_docs.rglob("*"):
            if item.is_file():
                rel = item.relative_to(src_docs)
                target = dst_input / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)


def run_factory(
    brief: str,
    docs_dir: Path,
    non_interactive: bool = True,
    run_id: str | None = None,
    config: ForgeConfig | None = None,
    llm: LLMClient | None = None,
    check_readiness: bool = True,
    min_eval_answerable: int = 10,
    min_eval_out_of_scope: int = 5,
    min_eval_edge_case: int = 5,
    stage_callback: Callable[[str, str, str], None] | None = None,
    prompt_fn: Callable[[str, str], str] | None = None,
    precomputed_questions: list[tuple[str, str]] | None = None,
) -> tuple[FinalReport, Path]:
    """Execute the full ForgeAI factory pipeline and persist all run artifacts."""
    def _emit(stage: str, status: str, detail: str = "") -> None:
        if stage_callback is not None:
            stage_callback(stage, status, detail)
    cfg = config or load_config()
    rid = run_id or generate_run_id("forge")
    run_dir = cfg.artifacts_dir / rid
    if run_dir.exists():
        raise FileExistsError(f"Run directory already exists (never overwrite runs): {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=False)

    input_copy_dir = run_dir / "input"
    _copy_input_folder(Path(docs_dir), input_copy_dir, brief)

    budget = llm.budget if llm is not None else BudgetTracker(cfg.max_run_minutes, cfg.max_llm_calls)
    active_llm = llm or LLMClient(cfg, budget=budget, log_path=run_dir / "llm_calls.jsonl")

    ingestion: IngestionResult | None = None
    requirements: RequirementsDoc | None = None
    groundability: GroundabilityReport | None = None
    agent_def: AgentDefinition | None = None
    eval_set: EvalSet | None = None
    eval_val: EvalValidationLog | None = None
    calibration: CalibrationResult | None = None
    baseline_sc: Scorecard | None = None
    final_sc: Scorecard | None = None
    final_results: list[CaseEvalResult] | None = None
    iter_log: IterationLog | None = None
    error_message: str | None = None

    try:
        if check_readiness and llm is None:
            errs = check_model_readiness(cfg, check_ollama_http=True)
            if errs:
                raise RuntimeError("Model readiness failed: " + " | ".join(errs))

        # 1. Ingestion & baseline retrieval index
        _emit("ingestion", "running", "Loading and chunking documents...")
        units, ingestion = load_documents(Path(docs_dir))
        rec_rc = recommend_retrieval_config(ingestion)
        chunks = chunk_units(units, chunk_size=rec_rc.chunk_size, overlap=rec_rc.overlap)
        retriever = DocumentRetriever(chunks, strategy=rec_rc.strategy)
        _emit("ingestion", "done", f"Ingested {len(ingestion.inventory)} document(s), {len(chunks)} chunk(s).")

        if not chunks:
            _emit("groundability", "running", "Checking groundability...")
            groundability = GroundabilityReport(
                generation_blocked=True,
                block_reason="No readable document chunks were ingested from the documents folder.",
            )
            write_json(run_dir / "groundability_report.json", groundability)
            _emit("groundability", "error", groundability.block_reason or "Generation blocked.")
        else:
            # 2. Intake & Groundability Guard
            _emit("intake", "running", "Running intake interview and requirements synthesis...")
            requirements = run_intake(
                brief=brief,
                ingestion=ingestion,
                llm=active_llm,
                non_interactive=non_interactive,
                prompt_fn=prompt_fn,
                precomputed_questions=precomputed_questions,
            )
            _emit("intake", "done", f"Synthesized requirements for {requirements.agent_name}.")

            _emit("groundability", "running", "Validating topic groundability against documents...")
            requirements, groundability = run_groundability_guard(
                requirements=requirements,
                retriever=retriever,
                llm=active_llm,
                non_interactive=non_interactive,
            )
            write_json(run_dir / "requirements.json", requirements)
            write_text(
                run_dir / "requirements.md",
                requirements_to_markdown(requirements, groundability),
            )
            write_json(run_dir / "groundability_report.json", groundability)
            if groundability.generation_blocked:
                _emit("groundability", "error", groundability.block_reason or "Generation blocked.")
            else:
                _emit(
                    "groundability",
                    "done",
                    f"Supported: {groundability.supported_count}, Partial: {groundability.partial_count}, "
                    f"Unsupported: {groundability.unsupported_count}",
                )

        if groundability is not None and groundability.generation_blocked:
            _emit("reporting", "running", "Writing blocked-run report...")
            report = build_final_report(
                run_id=rid,
                brief=brief,
                config=cfg,
                ingestion=ingestion,
                requirements=requirements,
                groundability=groundability,
                budget_status=budget.to_dict(),
            )
            write_json(run_dir / "final_report.json", report)
            write_text(run_dir / "final_report.md", report_to_markdown(report))
            _emit("reporting", "done", "Final report saved.")
            return report, run_dir

        assert requirements is not None and groundability is not None and ingestion is not None

        # 3. Agent Generator + Tool Post-Check
        _emit("generation", "running", "Generating agent definition and validating tools...")
        agent_def, tool_rejections = generate_agent_definition(
            brief=brief,
            requirements=requirements,
            groundability=groundability,
            ingestion=ingestion,
            llm=active_llm,
            version=1,
        )
        if tool_rejections:
            agent_def = agent_def.model_copy(
                update={
                    "limitations": list(dict.fromkeys([*agent_def.limitations, *tool_rejections]))
                }
            )
        write_json(run_dir / "agent_definition.json", agent_def)
        _emit("generation", "done", f"Generated {agent_def.name} ({agent_def.agent_id}).")

        # 4. Eval Generation + Validation + Freeze + Holdout
        _emit("eval_gen", "running", "Generating and validating frozen evaluation suite...")
        eval_chunks = chunk_units(
            units,
            chunk_size=agent_def.retrieval_config.chunk_size,
            overlap=agent_def.retrieval_config.overlap,
        )
        eval_retriever = DocumentRetriever(eval_chunks, strategy=agent_def.retrieval_config.strategy)
        eval_set, eval_val = generate_eval_set(
            requirements=requirements,
            chunks=eval_chunks,
            retriever=eval_retriever,
            llm=active_llm,
            min_answerable=min_eval_answerable,
            min_out_of_scope=min_eval_out_of_scope,
            min_edge_case=min_eval_edge_case,
        )
        write_json(run_dir / "evals" / "generated_eval_set.json", eval_set)
        write_json(run_dir / "evals" / "eval_generation_metadata.json", eval_set.metadata)
        write_json(run_dir / "evals" / "validation_log.json", eval_val)
        _emit("eval_gen", "done", f"Froze {eval_set.metadata.total_cases} eval cases.")

        # 5. Judge Calibration
        _emit("calibration", "running", "Calibrating evaluation judge...")
        calibration = calibrate_judge(active_llm)
        _emit("calibration", "done", f"Judge agreement: {calibration.agreement_rate:.1%}.")

        # 6. Critic-Optimizer Loop
        _emit("optimization", "running", "Running baseline evaluation and critic-optimizer loop...")
        agent_def, baseline_sc, final_sc, final_results, iter_log = run_critic_optimizer(
            initial_definition=agent_def,
            docs_dir=input_copy_dir,
            eval_set=eval_set,
            llm=active_llm,
            config=cfg,
            run_dir=run_dir,
        )
        write_json(run_dir / "agent_definition.json", agent_def)
        write_json(run_dir / "scorecard.json", final_sc)
        write_json(run_dir / "iteration_log.json", iter_log)
        _emit(
            "optimization",
            "done",
            f"Baseline {baseline_sc.overall_accuracy:.1%} -> Final {final_sc.overall_accuracy:.1%}.",
        )

    except (LLMError, Exception) as exc:
        error_message = f"{type(exc).__name__}: {exc}"
        _emit("error", "error", error_message)

    _emit("reporting", "running", "Assembling final quality report...")
    report = build_final_report(
        run_id=rid,
        brief=brief,
        config=cfg,
        ingestion=ingestion,
        requirements=requirements,
        groundability=groundability,
        agent_definition=agent_def,
        eval_validation=eval_val,
        eval_metadata=eval_set.metadata if eval_set else None,
        calibration=calibration,
        baseline_scorecard=baseline_sc,
        final_scorecard=final_sc,
        iteration_log=iter_log,
        final_results=final_results,
        budget_status=budget.to_dict(),
        error_message=error_message,
    )
    write_json(run_dir / "final_report.json", report)
    write_text(run_dir / "final_report.md", report_to_markdown(report))
    _emit("reporting", "done", "Final report complete.")
    return report, run_dir
