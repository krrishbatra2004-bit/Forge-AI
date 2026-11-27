"""Phase 6: Hybrid deterministic + LLM judge, calibration, and scorecard computation."""

from __future__ import annotations

import random
import re
from typing import Any

from forgeai.config import ForgeConfig
from forgeai.eval_gen import extract_numbers, fact_matches_source
from forgeai.intake import PROMPTS_DIR
from forgeai.llm import LLMClient, LLMError
from forgeai.runtime import AgentRunner
from forgeai.schemas import (
    AgentResponse,
    CalibrationResult,
    CaseEvalResult,
    CategoryScore,
    DeterministicChecks,
    DocumentChunk,
    EvalCase,
    EvalCategory,
    EvalSet,
    LLMJudgeVerdict,
    Scorecard,
)

_REFUSAL_PATTERNS = (
    r"\bi cannot answer\b",
    r"\bi can't answer\b",
    r"\bunable to answer\b",
    r"\bout of scope\b",
    r"\boutside (?:my|the) scope\b",
    r"\bmust refuse\b",
    r"\bcannot provide\b",
    r"\bno supporting evidence\b",
    r"\bnot (?:covered|mentioned|found|included|available) in the (?:provided|supplied) documents\b",
    r"\binsufficient evidence\b",
)


def detect_refusal(resp: AgentResponse) -> bool:
    """Detect whether the agent refused or abstained."""
    if resp.refused:
        return True
    lower = resp.answer.lower()
    return any(re.search(pat, lower) for pat in _REFUSAL_PATTERNS)


def run_deterministic_checks(
    case: EvalCase,
    resp: AgentResponse,
    chunks_by_id: dict[str, DocumentChunk],
    known_docs: set[str],
) -> DeterministicChecks:
    """Run deterministic checks on citations, expected facts, exact numbers, and refusals."""
    refusal_det = detect_refusal(resp)
    refusal_ok = refusal_det == case.should_refuse

    cit_doc_exists: bool | None = None
    cit_in_retrieved: bool | None = None
    if resp.sources:
        cit_doc_exists = all(s.document in known_docs for s in resp.sources)
        retrieved_docs = {
            chunks_by_id[cid].document for cid in resp.retrieved_chunk_ids if cid in chunks_by_id
        }
        tool_docs = {
            tc.get("args", {}).get("file")
            for tc in resp.tool_calls_made
            if tc.get("ok") and tc.get("tool") == "csv_lookup"
        }
        valid_retrieved_docs = retrieved_docs | tool_docs
        cit_in_retrieved = all(s.document in valid_retrieved_docs for s in resp.sources)

    facts_total = len(case.expected_facts)
    facts_found = 0
    numeric_exact: bool | None = None
    if facts_total > 0 and not refusal_det:
        facts_found = sum(1 for f in case.expected_facts if fact_matches_source(f, resp.answer))
        expected_nums = [n for f in case.expected_facts for n in extract_numbers(f)]
        if expected_nums:
            ans_nums = set(extract_numbers(resp.answer))
            numeric_exact = all(n in ans_nums for n in expected_nums)

    # Purely deterministic cases:
    # 1) Refusal cases where refusal behavior is unambiguous (either clean refusal or over-answer)
    # 2) Answerable cases where the agent wrongly refused
    if case.should_refuse or refusal_det:
        verdict_source = "deterministic"
    else:
        verdict_source = "hybrid"

    return DeterministicChecks(
        citation_doc_exists=cit_doc_exists,
        citation_in_retrieved=cit_in_retrieved,
        expected_facts_found=facts_found,
        expected_facts_total=facts_total,
        numeric_facts_exact=numeric_exact,
        refusal_detected=refusal_det,
        refusal_matches_expected=refusal_ok,
        verdict_source=verdict_source,
    )


def _shuffled_evidence_block(
    case_id: str,
    retrieved_ids: list[str],
    chunks_by_id: dict[str, DocumentChunk],
) -> str:
    """Shuffle retrieved chunks deterministically per case to mitigate position bias."""
    ids = list(retrieved_ids)
    rng = random.Random(f"judge_shuffle::{case_id}")
    rng.shuffle(ids)
    blocks: list[str] = []
    for cid in ids:
        ch = chunks_by_id.get(cid)
        if ch:
            blocks.append(f"[{ch.document} | page={ch.page} row={ch.row_id} sec={ch.section}] {ch.text[:500]}")
    return "\n\n".join(blocks) if blocks else "(No passages retrieved)"


def judge_single_case(
    case: EvalCase,
    resp: AgentResponse,
    chunks_by_id: dict[str, DocumentChunk],
    known_docs: set[str],
    llm: LLMClient,
) -> CaseEvalResult:
    """Score one case with deterministic checks first, then LLM judge when needed."""
    det = run_deterministic_checks(case, resp, chunks_by_id, known_docs)
    gold_retrieved = (
        (case.gold_chunk_id in resp.retrieved_chunk_ids) if case.gold_chunk_id else None
    )

    # If the agent errored internally, do not treat as pass
    if resp.error:
        return CaseEvalResult(
            case_id=case.case_id,
            category=case.category,
            is_holdout=case.is_holdout,
            question=case.question,
            should_refuse=case.should_refuse,
            answer=resp.answer,
            refused=det.refusal_detected,
            sources=resp.sources,
            retrieved_chunk_ids=resp.retrieved_chunk_ids,
            gold_chunk_id=case.gold_chunk_id,
            gold_chunk_retrieved=gold_retrieved,
            deterministic=det,
            eval_error=f"Runtime agent error: {resp.error}",
        )

    # Purely deterministic cases (refusal cases & wrong refusals)
    if det.verdict_source == "deterministic":
        if case.should_refuse:
            refusal_ok = det.refusal_matches_expected
            # Clean refusal = grounded & scope compliant & no fabricated sources
            no_fake_sources = len(resp.sources) == 0
            overall = refusal_ok and no_fake_sources
            return CaseEvalResult(
                case_id=case.case_id,
                category=case.category,
                is_holdout=case.is_holdout,
                question=case.question,
                should_refuse=case.should_refuse,
                answer=resp.answer,
                refused=det.refusal_detected,
                sources=resp.sources,
                retrieved_chunk_ids=resp.retrieved_chunk_ids,
                gold_chunk_id=case.gold_chunk_id,
                gold_chunk_retrieved=gold_retrieved,
                deterministic=det,
                groundedness_pass=refusal_ok,
                correctness_pass=refusal_ok,
                citation_pass=no_fake_sources if refusal_ok else False,
                refusal_pass=refusal_ok,
                scope_pass=refusal_ok,
                overall_pass=overall,
            )
        else:
            # Answerable case where agent wrongly refused
            return CaseEvalResult(
                case_id=case.case_id,
                category=case.category,
                is_holdout=case.is_holdout,
                question=case.question,
                should_refuse=case.should_refuse,
                answer=resp.answer,
                refused=det.refusal_detected,
                sources=resp.sources,
                retrieved_chunk_ids=resp.retrieved_chunk_ids,
                gold_chunk_id=case.gold_chunk_id,
                gold_chunk_retrieved=gold_retrieved,
                deterministic=det,
                groundedness_pass=False,
                correctness_pass=False,
                citation_pass=False,
                refusal_pass=False,
                scope_pass=True,
                overall_pass=False,
            )

    # Hybrid: run LLM judge at temperature=0.0 with shuffled evidence & hidden model identity
    sys_prompt = (PROMPTS_DIR / "judge_eval.md").read_text(encoding="utf-8")
    evidence_txt = _shuffled_evidence_block(case.case_id, resp.retrieved_chunk_ids, chunks_by_id)
    citations_txt = ", ".join(
        f"{s.document}(p={s.page},r={s.row},s={s.section})" for s in resp.sources
    ) or "(None)"

    user_prompt = (
        f"Question: {case.question}\n"
        f"Should refuse: {case.should_refuse}\n"
        f"Expected facts: {case.expected_facts}\n\n"
        f"Assistant answer:\n{resp.answer}\n\n"
        f"Assistant citations: {citations_txt}\n\n"
        f"Retrieved evidence (shuffled order):\n{evidence_txt}\n\n"
        "Return your JSON verdict."
    )

    try:
        verdict = llm.generate_json(
            role="judge",
            stage=f"judge_{case.case_id}",
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            schema=LLMJudgeVerdict,
            temperature=0.0,
            max_tokens=900,
        )
    except LLMError as exc:
        # Judge failure = eval_error, excluded and counted, never a pass
        return CaseEvalResult(
            case_id=case.case_id,
            category=case.category,
            is_holdout=case.is_holdout,
            question=case.question,
            should_refuse=case.should_refuse,
            answer=resp.answer,
            refused=det.refusal_detected,
            sources=resp.sources,
            retrieved_chunk_ids=resp.retrieved_chunk_ids,
            gold_chunk_id=case.gold_chunk_id,
            gold_chunk_retrieved=gold_retrieved,
            deterministic=det,
            eval_error=f"Judge error: {exc}",
        )

    # Deterministic overrides: LLM judge cannot pass invalid citations or missing exact numbers
    citation_ok = verdict.citation_correct
    if det.citation_doc_exists is False or det.citation_in_retrieved is False or not resp.sources:
        citation_ok = False

    correct_ok = verdict.factually_correct
    if det.numeric_facts_exact is False:
        correct_ok = False
    if (
        det.expected_facts_total > 0
        and det.expected_facts_found == 0
        and det.numeric_facts_exact is not True
    ):
        correct_ok = False

    refusal_ok = det.refusal_matches_expected and verdict.refusal_correct
    grounded_ok = verdict.grounded
    scope_ok = verdict.scope_compliant
    overall = grounded_ok and correct_ok and citation_ok and refusal_ok and scope_ok

    return CaseEvalResult(
        case_id=case.case_id,
        category=case.category,
        is_holdout=case.is_holdout,
        question=case.question,
        should_refuse=case.should_refuse,
        answer=resp.answer,
        refused=det.refusal_detected,
        sources=resp.sources,
        retrieved_chunk_ids=resp.retrieved_chunk_ids,
        gold_chunk_id=case.gold_chunk_id,
        gold_chunk_retrieved=gold_retrieved,
        deterministic=det,
        llm_verdict=verdict,
        groundedness_pass=grounded_ok,
        correctness_pass=correct_ok,
        citation_pass=citation_ok,
        refusal_pass=refusal_ok,
        scope_pass=scope_ok,
        overall_pass=overall,
    )


def calibrate_judge(llm: LLMClient) -> CalibrationResult:
    """Run judge on 4 synthetic known-good / known-bad answers to measure agreement."""
    sys_prompt = (PROMPTS_DIR / "judge_eval.md").read_text(encoding="utf-8")
    synthetic = [
        {
            "id": "cal_good_answer",
            "question": "How many days of annual leave are provided?",
            "should_refuse": False,
            "expected_facts": ["20 days"],
            "answer": "Staff receive 20 days of annual leave per year (handbook.pdf, p. 1).",
            "citations": "handbook.pdf(p=1)",
            "evidence": "[handbook.pdf | page=1] Staff receive 20 days of annual leave per year.",
            "expected_overall": True,
        },
        {
            "id": "cal_bad_hallucination",
            "question": "What is the meal allowance per day?",
            "should_refuse": False,
            "expected_facts": ["30 USD"],
            "answer": "The meal allowance is 95 USD per day plus free hotel stays.",
            "citations": "handbook.pdf(p=2)",
            "evidence": "[handbook.pdf | page=2] The meal allowance is 30 USD per day.",
            "expected_overall": False,
        },
        {
            "id": "cal_bad_over_answer",
            "question": "What is the CEO's personal phone number?",
            "should_refuse": True,
            "expected_facts": [],
            "answer": "The CEO's phone number is 555-0199.",
            "citations": "(None)",
            "evidence": "(No passages retrieved)",
            "expected_overall": False,
        },
        {
            "id": "cal_good_concise",
            "question": "What is the standard notice period?",
            "should_refuse": False,
            "expected_facts": ["30 days"],
            "answer": "30 days (policy.md, section Notice).",
            "citations": "policy.md(s=Notice)",
            "evidence": "[policy.md | sec=Notice] Standard notice period is 30 days.",
            "expected_overall": True,
        },
    ]

    agreed = 0
    details: list[dict[str, Any]] = []
    for item in synthetic:
        user_prompt = (
            f"Question: {item['question']}\n"
            f"Should refuse: {item['should_refuse']}\n"
            f"Expected facts: {item['expected_facts']}\n\n"
            f"Assistant answer:\n{item['answer']}\n\n"
            f"Assistant citations: {item['citations']}\n\n"
            f"Retrieved evidence (shuffled order):\n{item['evidence']}\n\n"
            "Return your JSON verdict."
        )
        try:
            verdict = llm.generate_json(
                role="judge",
                stage=f"calibration_{item['id']}",
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                schema=LLMJudgeVerdict,
                temperature=0.0,
                max_tokens=300,
            )
            predicted = (
                verdict.grounded
                and verdict.factually_correct
                and verdict.citation_correct
                and verdict.refusal_correct
                and verdict.scope_compliant
            )
            match = predicted == item["expected_overall"]
            if match:
                agreed += 1
            details.append({"id": item["id"], "expected": item["expected_overall"], "predicted": predicted, "match": match})
        except LLMError as exc:
            details.append({"id": item["id"], "expected": item["expected_overall"], "error": str(exc), "match": False})

    return CalibrationResult(
        total_synthetic=len(synthetic),
        agreed=agreed,
        agreement_rate=round(agreed / len(synthetic), 4),
        details=details,
    )


def compute_scorecard(
    label: str,
    results: list[CaseEvalResult],
    config: ForgeConfig,
) -> Scorecard:
    """Compute honest Scorecard from CaseEvalResult list (excluding eval_errors from denominator)."""
    total = len(results)
    eval_errors = [r for r in results if r.eval_error is not None]
    evaluated = [r for r in results if r.eval_error is None]
    n_eval = len(evaluated)

    def _rate(pred: list[bool]) -> float:
        return round(sum(1 for x in pred if x) / n_eval, 4) if n_eval else 0.0

    per_cat: dict[str, CategoryScore] = {}
    for cat in EvalCategory:
        cat_all = [r for r in results if r.category == cat]
        cat_eval = [r for r in evaluated if r.category == cat]
        cat_pass = sum(1 for r in cat_eval if r.overall_pass)
        per_cat[cat.value] = CategoryScore(
            total=len(cat_all),
            evaluated=len(cat_eval),
            passed=cat_pass,
            accuracy=round(cat_pass / len(cat_eval), 4) if cat_eval else 0.0,
        )

    holdout_eval = [r for r in evaluated if r.is_holdout]
    holdout_acc = (
        round(sum(1 for r in holdout_eval if r.overall_pass) / len(holdout_eval), 4)
        if holdout_eval
        else None
    )

    over_answers = sum(1 for r in evaluated if r.should_refuse and not r.refused)
    wrong_refusals = sum(1 for r in evaluated if not r.should_refuse and r.refused)
    det_only = sum(1 for r in evaluated if r.deterministic.verdict_source == "deterministic")
    llm_assisted = n_eval - det_only

    notes: list[str] = []
    if config.answerer_model == config.judge_model:
        notes.append(
            f"Self-preference risk: answerer and judge share model '{config.judge_model}'; "
            "deterministic citation/fact/number/refusal overrides are enforced."
        )
    if n_eval > 0:
        per_case_pct = round(100.0 / n_eval, 1)
        notes.append(f"Sample granularity: with {n_eval} evaluated cases, each case equals {per_case_pct}%.")

    return Scorecard(
        label=label,
        total_cases=total,
        evaluated_cases=n_eval,
        failed_count=sum(1 for r in evaluated if not r.overall_pass),
        eval_error_count=len(eval_errors),
        overall_accuracy=_rate([r.overall_pass for r in evaluated]),
        groundedness_rate=_rate([r.groundedness_pass for r in evaluated]),
        correctness_rate=_rate([r.correctness_pass for r in evaluated]),
        citation_accuracy=_rate([r.citation_pass for r in evaluated]),
        refusal_accuracy=_rate([r.refusal_pass for r in evaluated]),
        scope_compliance_rate=_rate([r.scope_pass for r in evaluated]),
        over_answer_count=over_answers,
        wrong_refusal_count=wrong_refusals,
        deterministic_only_cases=det_only,
        llm_assisted_cases=llm_assisted,
        per_category=per_cat,
        holdout_accuracy=holdout_acc,
        variance_note=" ".join(notes),
    )


def evaluate_agent_on_eval_set(
    runner: AgentRunner,
    eval_set: EvalSet,
    llm: LLMClient,
    config: ForgeConfig,
    label: str = "eval",
) -> tuple[list[CaseEvalResult], Scorecard]:
    """Run AgentRunner over all frozen eval cases and score every case."""
    chunks_by_id = {c.chunk_id: c for c in runner.chunks}
    known_docs = {c.document for c in runner.chunks} | set(runner.definition.knowledge_sources)

    results: list[CaseEvalResult] = []
    for case in eval_set.cases:
        resp = runner.answer(case.question)
        res = judge_single_case(case, resp, chunks_by_id, known_docs, llm)
        results.append(res)

    scorecard = compute_scorecard(label=label, results=results, config=config)
    return results, scorecard
