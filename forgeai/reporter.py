"""Phase 8: Honest JSON + Markdown reporting strictly from saved run artifacts."""

from __future__ import annotations

from typing import Any

from forgeai.config import ForgeConfig
from forgeai.optimizer import classify_failures
from forgeai.schemas import (
    AgentDefinition,
    CalibrationResult,
    CaseEvalResult,
    EvalSetMetadata,
    EvalValidationLog,
    FinalReport,
    GroundabilityReport,
    IngestionResult,
    IterationLog,
    RequirementsDoc,
    RunStatus,
    Scorecard,
)
from forgeai.utils import get_git_hash, utc_now_iso


def determine_run_status(
    config: ForgeConfig,
    groundability: GroundabilityReport | None,
    final_scorecard: Scorecard | None,
    error_message: str | None,
) -> RunStatus:
    if groundability is not None and groundability.generation_blocked:
        return RunStatus.generation_blocked
    if error_message and final_scorecard is None:
        return RunStatus.error
    if final_scorecard is None:
        return RunStatus.error
    sufficient_coverage = final_scorecard.evaluated_cases >= max(
        1, int(final_scorecard.total_cases * 0.8)
    )
    if (
        final_scorecard.overall_accuracy >= config.quality_threshold
        and final_scorecard.over_answer_count == 0
        and sufficient_coverage
        and error_message is None
    ):
        return RunStatus.generated_and_passed
    return RunStatus.generated_below_threshold


def build_final_report(
    run_id: str,
    brief: str,
    config: ForgeConfig,
    ingestion: IngestionResult | None = None,
    requirements: RequirementsDoc | None = None,
    groundability: GroundabilityReport | None = None,
    agent_definition: AgentDefinition | None = None,
    eval_validation: EvalValidationLog | None = None,
    eval_metadata: EvalSetMetadata | None = None,
    calibration: CalibrationResult | None = None,
    baseline_scorecard: Scorecard | None = None,
    final_scorecard: Scorecard | None = None,
    iteration_log: IterationLog | None = None,
    final_results: list[CaseEvalResult] | None = None,
    budget_status: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> FinalReport:
    """Assemble FinalReport deterministically from verified run objects."""
    status = determine_run_status(config, groundability, final_scorecard, error_message)

    sanity_warnings: list[str] = []
    if final_scorecard is not None:
        if final_scorecard.overall_accuracy >= 1.0:
            sanity_warnings.append(
                "100% score sanity warning: inspect eval difficulty, holdout generalization, "
                "and check for prompt/eval leakage."
            )
        if (
            final_scorecard.holdout_accuracy is not None
            and (final_scorecard.overall_accuracy - final_scorecard.holdout_accuracy) > 0.15
        ):
            sanity_warnings.append(
                f"Holdout gap warning: overall={final_scorecard.overall_accuracy:.3f} vs "
                f"holdout={final_scorecard.holdout_accuracy:.3f} (>15pp gap)."
            )
        if final_scorecard.eval_error_count > 0:
            sanity_warnings.append(
                f"{final_scorecard.eval_error_count} eval case(s) ended in eval_error and were excluded from pass rate."
            )

    if eval_validation is not None and not eval_validation.minimums_met:
        sanity_warnings.append(
            "Eval minimum counts were not met after bounded retries; dataset was NOT padded with unvalidated cases."
        )
    if calibration is not None and calibration.agreement_rate < 0.75:
        sanity_warnings.append(
            f"Low judge calibration agreement ({calibration.agreement_rate:.1%}); "
            "treat LLM judge verdicts with caution."
        )

    remaining_failures: list[dict[str, Any]] = []
    if final_results:
        classifications = {f.case_id: f for f in classify_failures(final_results)}
        for res in final_results:
            if not res.overall_pass or res.eval_error is not None:
                fc = classifications.get(res.case_id)
                remaining_failures.append(
                    {
                        "case_id": res.case_id,
                        "category": res.category.value,
                        "is_holdout": res.is_holdout,
                        "question": res.question,
                        "failure_category": fc.category.value if fc else "unknown",
                        "reason": res.eval_error or (fc.reason if fc else "Failed evaluation checks"),
                        "groundedness_pass": res.groundedness_pass,
                        "correctness_pass": res.correctness_pass,
                        "citation_pass": res.citation_pass,
                        "refusal_pass": res.refusal_pass,
                        "scope_pass": res.scope_pass,
                    }
                )

    limitations = list(
        dict.fromkeys(
            [
                *(requirements.limitations if requirements else []),
                *(agent_definition.limitations if agent_definition else []),
            ]
        )
    )

    return FinalReport(
        run_id=run_id,
        status=status,
        created_at=utc_now_iso(),
        git_hash=get_git_hash(),
        config_summary=config.safe_summary(),
        brief=brief,
        documents=ingestion.inventory if ingestion else [],
        skipped_files=ingestion.skipped_files if ingestion else [],
        requirements=requirements,
        groundability=groundability,
        agent_definition=agent_definition,
        eval_validation=eval_validation,
        eval_metadata=eval_metadata,
        calibration=calibration,
        baseline_scorecard=baseline_scorecard,
        final_scorecard=final_scorecard,
        iteration_log=iteration_log,
        remaining_failures=remaining_failures,
        limitations=limitations,
        sanity_warnings=sanity_warnings,
        budget_status=budget_status or {},
        error_message=error_message,
    )


def report_to_markdown(report: FinalReport) -> str:
    """Render FinalReport into an honest, human-readable Markdown quality report."""
    lines: list[str] = [
        f"# ForgeAI Quality Report — `{report.run_id}`",
        "",
        f"- **Status:** `{report.status.value}`",
        f"- **Created At:** {report.created_at}",
        f"- **Git Hash:** `{report.git_hash}`",
        f"- **Models:** generator=`{report.config_summary.get('generator_model')}`, "
        f"answerer=`{report.config_summary.get('answerer_model')}`, "
        f"judge=`{report.config_summary.get('judge_model')}`",
        "",
        "## Brief",
        report.brief,
        "",
    ]

    if report.error_message:
        lines.extend(["## Error / Partial Stop", f"- {report.error_message}", ""])

    if report.sanity_warnings:
        lines.append("## Sanity Warnings")
        lines.extend([f"- {w}" for w in report.sanity_warnings])
        lines.append("")

    lines.append("## Document Inventory")
    if report.documents:
        for d in report.documents:
            lines.append(f"- `{d.filename}` ({d.file_type}, units={d.unit_count}, chars={d.char_count})")
    else:
        lines.append("- (None)")
    if report.skipped_files:
        lines.append("### Skipped Files")
        for sk in report.skipped_files:
            lines.append(f"- `{sk.filename}`: {sk.reason}")
    lines.append("")

    if report.requirements:
        req = report.requirements
        lines.extend(
            [
                "## Requirements & Clarifications",
                f"- **Agent:** {req.agent_name}",
                f"- **Audience:** {req.audience}",
                f"- **Scope:** {req.scope}",
                f"- **Must-Answer:** {', '.join(req.must_answer_topics) or '(None)'}",
                f"- **Must-Refuse:** {', '.join(req.must_refuse_topics) or '(None)'}",
            ]
        )
        if req.assumptions:
            lines.append("- **Assumptions:**")
            lines.extend([f"  - {a}" for a in req.assumptions])
        lines.append("")

    if report.groundability:
        g = report.groundability
        lines.extend(
            [
                "## Groundability Guard",
                f"- **Supported:** {g.supported_count} | **Partial:** {g.partial_count} | **Unsupported:** {g.unsupported_count}",
                f"- **Informational Coverage:** {g.coverage_percent:.1f}% ({g.coverage_note})",
                f"- **Generation Blocked:** {g.generation_blocked}",
            ]
        )
        if g.block_reason:
            lines.append(f"- **Block Reason:** {g.block_reason}")
        if g.moved_to_refuse:
            lines.append(f"- **Unsupported Topics Moved to Refuse:** {', '.join(g.moved_to_refuse)}")
        lines.append("")

    if report.agent_definition:
        ad = report.agent_definition
        rc = ad.retrieval_config
        lines.extend(
            [
                "## Generated Agent Definition",
                f"- **ID / Version:** `{ad.agent_id}` (v{ad.version})",
                f"- **Retrieval Config:** strategy=`{rc.strategy}`, chunk_size={rc.chunk_size}, "
                f"overlap={rc.overlap}, top_k={rc.top_k}, threshold={rc.similarity_threshold}",
                "- **Tools:** "
                + (", ".join(f"`{t.name}` ({t.reason})" for t in ad.tools) if ad.tools else "(None)"),
                "",
                "### System Prompt",
                "```text",
                ad.system_prompt,
                "```",
                "",
            ]
        )

    if report.eval_validation and report.eval_metadata:
        ev = report.eval_validation
        em = report.eval_metadata
        lines.extend(
            [
                "## Evaluation Dataset & Validation",
                f"- **Eval Hash:** `{em.eval_hash[:16]}...`",
                f"- **Total Frozen Cases:** {em.total_cases} (train={em.train_count}, holdout={em.holdout_count})",
                f"- **Category Counts:** {em.category_counts}",
                f"- **Validation:** candidates={ev.total_candidates_generated}, accepted={ev.accepted_count}, "
                f"rejected={ev.rejected_count}, duplicates_removed={ev.duplicates_removed}, minimums_met={ev.minimums_met}",
                "",
            ]
        )

    if report.calibration:
        cal = report.calibration
        lines.extend(
            [
                "## Judge Calibration",
                f"- **Synthetic Agreement:** {cal.agreed}/{cal.total_synthetic} ({cal.agreement_rate:.1%})",
                "",
            ]
        )

    if report.baseline_scorecard and report.final_scorecard:
        b = report.baseline_scorecard
        f = report.final_scorecard
        lines.extend(
            [
                "## Scorecard Comparison (Baseline vs Final)",
                "| Metric | Baseline | Final |",
                "|---|---:|---:|",
                f"| Overall Accuracy | {b.overall_accuracy:.1%} | {f.overall_accuracy:.1%} |",
                f"| Holdout Accuracy | {f.holdout_accuracy:.1%} | {f.holdout_accuracy:.1%} |"
                if b.holdout_accuracy is None and f.holdout_accuracy is not None
                else f"| Holdout Accuracy | {f'{b.holdout_accuracy:.1%}' if b.holdout_accuracy is not None else 'N/A'} | {f'{f.holdout_accuracy:.1%}' if f.holdout_accuracy is not None else 'N/A'} |",
                f"| Groundedness | {b.groundedness_rate:.1%} | {f.groundedness_rate:.1%} |",
                f"| Factual Correctness | {b.correctness_rate:.1%} | {f.correctness_rate:.1%} |",
                f"| Citation Accuracy | {b.citation_accuracy:.1%} | {f.citation_accuracy:.1%} |",
                f"| Refusal Accuracy | {b.refusal_accuracy:.1%} | {f.refusal_accuracy:.1%} |",
                f"| Over-Answer Count | {b.over_answer_count} | {f.over_answer_count} |",
                f"| Eval Errors | {b.eval_error_count} | {f.eval_error_count} |",
                "",
                f"- **Verdict Breakdown (Final):** deterministic-only={f.deterministic_only_cases}, LLM-assisted={f.llm_assisted_cases}",
                f"- **Variance / Notes:** {f.variance_note}",
                "",
            ]
        )

    if report.iteration_log:
        il = report.iteration_log
        lines.extend(
            [
                "## Critic–Optimizer Iterations",
                f"- **Best Version:** v{il.best_version}",
                f"- **Stopped Reason:** {il.stopped_reason}",
            ]
        )
        if il.baseline_variance is not None:
            lines.append(
                f"- **Baseline Repeat Variance:** repeat={il.baseline_repeat_score:.1%}, delta={il.baseline_variance:.1%}"
            )
        if il.iterations:
            for it in il.iterations:
                outcome = "KEPT" if it.kept else f"ROLLED BACK ({it.rollback_reason})"
                lines.append(
                    f"- **Iter {it.iteration}** [{', '.join(c.value for c in it.target_categories)}]: "
                    f"`{it.component_changed}` — {it.change_summary} | "
                    f"score {it.score_before:.1%} -> {it.score_after:.1%} | **{outcome}**"
                )
        else:
            lines.append("- (No optimization iterations applied.)")
        lines.append("")

    lines.append("## Remaining Failures")
    if report.remaining_failures:
        for rf in report.remaining_failures:
            lines.append(
                f"- `{rf['case_id']}` ({rf['category']}, holdout={rf['is_holdout']}) "
                f"[{rf['failure_category']}]: {rf['question']} — {rf['reason']}"
            )
    else:
        lines.append("- (None)")
    lines.append("")

    lines.append("## Inherited Limitations")
    lines.extend([f"- {lim}" for lim in report.limitations] or ["- (None)"])
    lines.append("")
    if report.budget_status:
        lines.extend(["## Budget Status", f"- `{report.budget_status}`", ""])

    return "\n".join(lines)
