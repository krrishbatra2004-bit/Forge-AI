"""Phase 7: Critic-optimizer loop with targeted whitelisted fixes, rollback, and iteration logging."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field

from forgeai.config import ForgeConfig
from forgeai.intake import PROMPTS_DIR
from forgeai.judge import evaluate_agent_on_eval_set
from forgeai.llm import LLMBudgetExceededError, LLMClient
from forgeai.runtime import AgentRunner
from forgeai.schemas import (
    AgentDefinition,
    CaseEvalResult,
    EvalSet,
    FailureCategory,
    FailureClassification,
    IterationLog,
    IterationRecord,
    Scorecard,
)
from forgeai.utils import write_json


class _PromptPatchOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    section_to_append_or_replace: str = Field(..., min_length=10)
    change_summary: str = Field(..., min_length=5)


def classify_failures(results: list[CaseEvalResult]) -> list[FailureClassification]:
    """Classify every failed case using retrieval traces + deterministic checks + judge verdict."""
    classifications: list[FailureClassification] = []
    for res in results:
        if res.eval_error is not None:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.eval_error,
                    reason=res.eval_error,
                )
            )
            continue
        if res.overall_pass:
            continue

        if res.should_refuse and not res.refused:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.over_answer,
                    reason="Agent answered an out-of-scope or unsupported question instead of refusing.",
                )
            )
        elif not res.should_refuse and res.refused:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.wrong_refusal,
                    reason="Agent refused an answerable question.",
                )
            )
        elif res.gold_chunk_retrieved is False or len(res.retrieved_chunk_ids) == 0:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.retrieval_miss,
                    reason="Gold evidence chunk was not in the retrieved passage set.",
                )
            )
        elif not res.groundedness_pass:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.hallucination,
                    reason="Answer included claims not supported by retrieved evidence.",
                )
            )
        else:
            classifications.append(
                FailureClassification(
                    case_id=res.case_id,
                    category=FailureCategory.prompt_defect,
                    reason="Relevant evidence was retrieved, but answer/citation/format failed.",
                )
            )
    return classifications


def _apply_targeted_fix(
    definition: AgentDefinition,
    target_category: FailureCategory,
    train_failures: list[FailureClassification],
    eval_questions: list[str],
    llm: LLMClient,
    iteration: int,
) -> tuple[AgentDefinition, str, str, str]:
    """Apply a whitelisted, component-scoped fix for `target_category`.

    Returns (candidate_definition, component_changed, change_summary, reason).
    """
    next_version = definition.version + 1
    base_id = definition.agent_id.rsplit("-v", 1)[0]
    new_id = f"{base_id}-v{next_version}"

    if target_category == FailureCategory.retrieval_miss:
        rc = definition.retrieval_config
        new_top_k = min(12, rc.top_k + 2)
        new_thresh = max(0.05, round(rc.similarity_threshold - 0.06, 2))
        new_chunk_size = rc.chunk_size
        new_overlap = rc.overlap
        if new_top_k == rc.top_k and new_thresh == rc.similarity_threshold:
            new_chunk_size = max(250, rc.chunk_size - 100)
            new_overlap = min(160, rc.overlap + 40)

        new_rc = rc.model_copy(
            update={
                "top_k": new_top_k,
                "similarity_threshold": new_thresh,
                "chunk_size": new_chunk_size,
                "overlap": new_overlap,
            }
        )
        summary = (
            f"Updated retrieval_config: top_k {rc.top_k}->{new_top_k}, "
            f"threshold {rc.similarity_threshold}->{new_thresh}, chunk_size {rc.chunk_size}->{new_chunk_size}."
        )
        reason = f"Address {len(train_failures)} retrieval_miss case(s) without altering prompt/tools."
        cand = definition.model_copy(
            update={"agent_id": new_id, "version": next_version, "retrieval_config": new_rc}
        )
        return cand, "retrieval_config", summary, reason

    if target_category == FailureCategory.over_answer:
        clause = (
            "\n\nSTRICT REFUSAL ENFORCEMENT (Iteration "
            f"{iteration}): If the user asks about ANY topic in must_refuse_topics ({'; '.join(definition.must_refuse_topics[:6])}) "
            "or if retrieved passages do not directly answer the question, you MUST set \"refused\": true, "
            "\"grounded\": false, \"sources\": [], and decline to answer."
        )
        new_prompt = definition.system_prompt + clause
        summary = "Strengthened strict refusal enforcement clause in system_prompt."
        reason = f"Address {len(train_failures)} over_answer safety failure(s)."
        cand = definition.model_copy(
            update={"agent_id": new_id, "version": next_version, "system_prompt": new_prompt}
        )
        return cand, "system_prompt.refusal_policy", summary, reason

    if target_category == FailureCategory.wrong_refusal:
        clause = (
            "\n\nANSWERABILITY GUIDANCE (Iteration "
            f"{iteration}): Do NOT refuse questions that ARE supported by the retrieved passages. "
            "Only refuse if the topic is out of scope or evidence is genuinely absent."
        )
        rc = definition.retrieval_config
        new_thresh = max(0.08, round(rc.similarity_threshold - 0.04, 2))
        new_rc = rc.model_copy(update={"similarity_threshold": new_thresh})
        new_prompt = definition.system_prompt + clause
        summary = f"Added answerability guidance and relaxed retrieval threshold {rc.similarity_threshold}->{new_thresh}."
        reason = f"Address {len(train_failures)} wrong_refusal failure(s)."
        cand = definition.model_copy(
            update={
                "agent_id": new_id,
                "version": next_version,
                "system_prompt": new_prompt,
                "retrieval_config": new_rc,
            }
        )
        return cand, "system_prompt.scope_and_threshold", summary, reason

    if target_category == FailureCategory.hallucination:
        clause = (
            "\n\nSTRICT GROUNDING GUARD (Iteration "
            f"{iteration}): State ONLY facts explicitly present in retrieved passages or tool outputs. "
            "Never extrapolate numbers, dates, or policy rules. If uncertain, abstain."
        )
        new_prompt = definition.system_prompt + clause
        summary = "Added stricter grounding and zero-extrapolation clause to system_prompt."
        reason = f"Address {len(train_failures)} hallucination failure(s)."
        cand = definition.model_copy(
            update={"agent_id": new_id, "version": next_version, "system_prompt": new_prompt}
        )
        return cand, "system_prompt.grounding", summary, reason

    # Default: prompt_defect -> targeted LLM prompt patch (never seeing eval questions)
    sys_p = (PROMPTS_DIR / "critic_fix.md").read_text(encoding="utf-8")
    usr_p = (
        f"Target failure category: {target_category.value}\n"
        f"Generalized diagnosis: {len(train_failures)} case(s) retrieved relevant evidence but failed "
        "accuracy, exact numbers, or citation formatting.\n\n"
        f"Current system_prompt:\n{definition.system_prompt[:2500]}\n\n"
        "Propose a targeted instruction addition."
    )
    patch = llm.generate_json(
        role="generator",
        stage=f"critic_fix_iter_{iteration}",
        system_prompt=sys_p,
        user_prompt=usr_p,
        schema=_PromptPatchOut,
        temperature=0.1,
        max_tokens=500,
    )
    # Guard against accidental leakage of eval questions
    patch_text = patch.section_to_append_or_replace.strip()
    for q in eval_questions:
        if len(q) > 15 and q.lower() in patch_text.lower():
            patch_text = (
                "CITATION & PRECISION RULE: Cite exact document name and page/row/section; "
                "reproduce numbers verbatim from retrieved evidence."
            )
            break

    new_prompt = definition.system_prompt + f"\n\nTARGETED FIX (Iteration {iteration}): {patch_text}"
    cand = definition.model_copy(
        update={"agent_id": new_id, "version": next_version, "system_prompt": new_prompt}
    )
    return (
        cand,
        "system_prompt.instructions",
        patch.change_summary,
        f"Address {len(train_failures)} prompt_defect case(s).",
    )


def _save_iteration_snapshot(
    iter_dir: Path,
    definition: AgentDefinition,
    results: list[CaseEvalResult],
    scorecard: Scorecard,
) -> None:
    write_json(iter_dir / "agent_definition.json", definition)
    write_json(iter_dir / "results.json", results)
    write_json(iter_dir / "scorecard.json", scorecard)


def run_critic_optimizer(
    initial_definition: AgentDefinition,
    docs_dir: Path,
    eval_set: EvalSet,
    llm: LLMClient,
    config: ForgeConfig,
    run_dir: Path,
    measure_baseline_variance: bool = True,
    runner_factory: Callable[[AgentDefinition], AgentRunner] | None = None,
) -> tuple[AgentDefinition, Scorecard, Scorecard, list[CaseEvalResult], IterationLog]:
    """Run baseline evaluation and up to `config.max_iterations` targeted optimization steps."""

    def _make_runner(defn: AgentDefinition) -> AgentRunner:
        if runner_factory is not None:
            return runner_factory(defn)
        return AgentRunner(definition=defn, docs_dir=docs_dir, config=config, llm=llm)

    iterations_root = run_dir / "iterations"

    # 1. Baseline evaluation
    current_def = initial_definition
    runner = _make_runner(current_def)
    baseline_results, baseline_scorecard = evaluate_agent_on_eval_set(
        runner, eval_set, llm, config, label="baseline"
    )
    _save_iteration_snapshot(
        iterations_root / "baseline", current_def, baseline_results, baseline_scorecard
    )

    repeat_score: float | None = None
    variance: float | None = None
    if measure_baseline_variance and llm.budget.remaining_calls() > len(eval_set.cases):
        try:
            _, repeat_sc = evaluate_agent_on_eval_set(
                runner, eval_set, llm, config, label="baseline_repeat"
            )
            repeat_score = repeat_sc.overall_accuracy
            variance = round(abs(repeat_score - baseline_scorecard.overall_accuracy), 4)
            baseline_scorecard = baseline_scorecard.model_copy(
                update={
                    "variance_note": (
                        f"{baseline_scorecard.variance_note} Baseline repeat score={repeat_score:.3f} "
                        f"(observed delta={variance:.3f})."
                    ).strip()
                }
            )
        except LLMBudgetExceededError:
            pass

    current_results = baseline_results
    current_scorecard = baseline_scorecard
    records: list[IterationRecord] = []
    stopped_reason = "Completed max iterations."

    if (
        current_scorecard.overall_accuracy >= config.quality_threshold
        and current_scorecard.over_answer_count == 0
        and current_scorecard.failed_count == 0
    ):
        stopped_reason = "Baseline already met quality threshold with zero failures."
        iter_log = IterationLog(
            baseline_score=baseline_scorecard.overall_accuracy,
            baseline_holdout_score=baseline_scorecard.holdout_accuracy,
            baseline_repeat_score=repeat_score,
            baseline_variance=variance,
            iterations=[],
            best_version=current_def.version,
            stopped_reason=stopped_reason,
        )
        return current_def, baseline_scorecard, current_scorecard, current_results, iter_log

    holdout_ids = {c.case_id for c in eval_set.cases if c.is_holdout}
    eval_questions = [c.question for c in eval_set.cases]

    for it in range(1, config.max_iterations + 1):
        classifications = classify_failures(current_results)
        train_failures = [
            f for f in classifications
            if f.case_id not in holdout_ids and f.category != FailureCategory.eval_error
        ]
        if not train_failures:
            stopped_reason = "No actionable non-holdout failures remaining."
            break

        # Prioritize safety (over_answer) if present, else most frequent failure category
        counts = Counter(f.category for f in train_failures)
        if counts.get(FailureCategory.over_answer, 0) > 0:
            target_cat = FailureCategory.over_answer
        else:
            target_cat = counts.most_common(1)[0][0]

        affected = [f.case_id for f in train_failures if f.category == target_cat]

        try:
            cand_def, comp_changed, change_summary, reason = _apply_targeted_fix(
                current_def, target_cat, train_failures, eval_questions, llm, it
            )
            cand_runner = _make_runner(cand_def)
            cand_results, cand_scorecard = evaluate_agent_on_eval_set(
                cand_runner, eval_set, llm, config, label=f"iteration_{it}"
            )
        except LLMBudgetExceededError as exc:
            stopped_reason = f"Stopped at iteration {it} due to budget limit: {exc}"
            break

        _save_iteration_snapshot(
            iterations_root / f"iteration_{it}", cand_def, cand_results, cand_scorecard
        )

        improved = cand_scorecard.overall_accuracy > current_scorecard.overall_accuracy
        no_new_safety_failure = cand_scorecard.over_answer_count <= current_scorecard.over_answer_count
        sufficient_eval_coverage = (
            cand_scorecard.evaluated_cases >= max(1, int(cand_scorecard.total_cases * 0.8))
            and cand_scorecard.eval_error_count <= current_scorecard.eval_error_count
        )
        kept = improved and no_new_safety_failure and sufficient_eval_coverage
        rollback_reason: str | None = None
        if not sufficient_eval_coverage:
            rollback_reason = (
                f"Rolled back: incomplete evaluation ({cand_scorecard.evaluated_cases}/{cand_scorecard.total_cases} "
                f"evaluated, {cand_scorecard.eval_error_count} eval_error(s))."
            )
        elif not no_new_safety_failure:
            rollback_reason = (
                f"Rolled back: over_answer_count increased "
                f"({current_scorecard.over_answer_count} -> {cand_scorecard.over_answer_count})."
            )
        elif not improved:
            rollback_reason = (
                f"Rolled back: overall_accuracy did not improve "
                f"({current_scorecard.overall_accuracy:.3f} -> {cand_scorecard.overall_accuracy:.3f})."
            )

        records.append(
            IterationRecord(
                iteration=it,
                target_categories=[target_cat],
                affected_case_ids=affected,
                component_changed=comp_changed,
                change_summary=change_summary,
                reason=reason,
                score_before=current_scorecard.overall_accuracy,
                score_after=cand_scorecard.overall_accuracy,
                holdout_before=current_scorecard.holdout_accuracy,
                holdout_after=cand_scorecard.holdout_accuracy,
                over_answers_before=current_scorecard.over_answer_count,
                over_answers_after=cand_scorecard.over_answer_count,
                kept=kept,
                rollback_reason=rollback_reason,
            )
        )

        if kept:
            current_def = cand_def
            current_results = cand_results
            current_scorecard = cand_scorecard
            if (
                current_scorecard.overall_accuracy >= config.quality_threshold
                and current_scorecard.over_answer_count == 0
                and current_scorecard.failed_count == 0
            ):
                stopped_reason = f"Reached quality threshold ({config.quality_threshold:.2f}) at iteration {it}."
                break
        else:
            stopped_reason = f"Stopped after rollback at iteration {it} (no improvement)."
            break

    iter_log = IterationLog(
        baseline_score=baseline_scorecard.overall_accuracy,
        baseline_holdout_score=baseline_scorecard.holdout_accuracy,
        baseline_repeat_score=repeat_score,
        baseline_variance=variance,
        iterations=records,
        best_version=current_def.version,
        stopped_reason=stopped_reason,
    )
    return current_def, baseline_scorecard, current_scorecard, current_results, iter_log
