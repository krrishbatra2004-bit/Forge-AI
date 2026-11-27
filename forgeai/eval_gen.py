"""Phase 6: Automated eval generation with deterministic fact/non-support validation, freeze & holdout."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from rapidfuzz import fuzz

from forgeai.ingestion import DocumentRetriever
from forgeai.intake import PROMPTS_DIR
from forgeai.llm import LLMClient, LLMValidationError
from forgeai.schemas import (
    DocumentChunk,
    EvalCase,
    EvalCategory,
    EvalSet,
    EvalSetMetadata,
    EvalValidationEntry,
    EvalValidationLog,
    RequirementsDoc,
)
from forgeai.utils import hash_json, normalize_text, utc_now_iso


class _EvalCandidate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    category: EvalCategory
    question: str = Field(..., min_length=5)
    should_refuse: bool = False
    expected_facts: list[str] = Field(default_factory=list)
    source_doc: str | None = None
    source_location: str | None = None
    gold_chunk_id: str | None = None
    notes: str = ""


class _EvalBatchOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    cases: list[_EvalCandidate] = Field(default_factory=list)


def extract_numbers(text: str) -> list[str]:
    """Extract normalized numeric tokens (integers/decimals) for exact comparison."""
    raw = re.findall(r"(?<![a-zA-Z])\d+(?:\.\d+)?", text)
    normalized: list[str] = []
    for num in raw:
        if "." in num:
            num = num.rstrip("0").rstrip(".") or "0"
        normalized.append(num)
    return normalized


def fact_matches_source(fact: str, source_text: str, fuzzy_threshold: int = 80) -> bool:
    """Verify an expected fact is present in source_text (normalized/fuzzy + exact numbers)."""
    norm_fact = normalize_text(fact)
    norm_src = normalize_text(source_text)
    if not norm_fact or not norm_src:
        return False

    # Every number in the expected fact must appear identically in the source text
    fact_nums = extract_numbers(fact)
    if fact_nums:
        src_nums = set(extract_numbers(source_text))
        for n in fact_nums:
            if n not in src_nums:
                return False

    if norm_fact in norm_src:
        return True

    # Token-level / partial fuzzy check for short paraphrased facts
    score = fuzz.partial_ratio(norm_fact, norm_src)
    if score >= fuzzy_threshold:
        return True

    # Also allow high token_set_ratio for reordered words
    if fuzz.token_set_ratio(norm_fact, norm_src) >= 85:
        return True

    return False


def _resolve_source_chunks(
    cand: _EvalCandidate,
    chunks_by_id: dict[str, DocumentChunk],
    chunks_by_doc: dict[str, list[DocumentChunk]],
) -> list[DocumentChunk]:
    if cand.gold_chunk_id and cand.gold_chunk_id in chunks_by_id:
        return [chunks_by_id[cand.gold_chunk_id]]
    if cand.source_doc and cand.source_doc in chunks_by_doc:
        return chunks_by_doc[cand.source_doc]
    return []


def validate_eval_candidate(
    cand: _EvalCandidate,
    chunks_by_id: dict[str, DocumentChunk],
    chunks_by_doc: dict[str, list[DocumentChunk]],
    retriever: DocumentRetriever,
    out_of_scope_max_score: float = 0.45,
) -> tuple[bool, str, int, int, str | None]:
    """Deterministically validate a generated eval candidate.

    Returns (accepted, reason, matched_facts, total_facts, resolved_gold_chunk_id).
    """
    if cand.should_refuse:
        hits = retriever.retrieve(cand.question, top_k=3, similarity_threshold=0.0)
        top_score = hits[0].score if hits else 0.0
        if top_score >= out_of_scope_max_score:
            return (
                False,
                f"Out-of-scope candidate has strong retrieval match (score={top_score:.3f} >= {out_of_scope_max_score}); rejected.",
                0,
                0,
                None,
            )
        return True, "Validated non-support for refusal case.", 0, 0, None

    # Answerable or non-refusing edge case
    if not cand.expected_facts:
        return False, "Answerable case has no expected_facts.", 0, 0, None

    src_chunks = _resolve_source_chunks(cand, chunks_by_id, chunks_by_doc)
    if not src_chunks:
        return False, f"Cited source_doc/chunk '{cand.source_doc or cand.gold_chunk_id}' not found.", 0, len(cand.expected_facts), None

    combined_text = "\n".join(c.text for c in src_chunks)
    matched = sum(1 for f in cand.expected_facts if fact_matches_source(f, combined_text))
    total = len(cand.expected_facts)
    if matched < total:
        return (
            False,
            f"Only {matched}/{total} expected facts matched cited source '{cand.source_doc or cand.gold_chunk_id}'.",
            matched,
            total,
            None,
        )

    # Pick the best matching chunk as gold_chunk_id if not already exact
    gold_id = cand.gold_chunk_id if cand.gold_chunk_id in chunks_by_id else None
    if gold_id is None:
        best_chunk = max(
            src_chunks,
            key=lambda ch: sum(1 for f in cand.expected_facts if fact_matches_source(f, ch.text)),
        )
        gold_id = best_chunk.chunk_id

    return True, "All expected facts verified in cited source.", matched, total, gold_id


def _is_duplicate_question(question: str, existing_questions: list[str]) -> bool:
    norm_q = normalize_text(question)
    for prev in existing_questions:
        if norm_q == prev or fuzz.ratio(norm_q, prev) >= 90:
            return True
    return False


def _assign_stratified_holdout(cases: list[EvalCase], holdout_ratio: float = 0.25) -> list[EvalCase]:
    """Mark ~25% of cases per category as holdout deterministically."""
    by_cat: dict[EvalCategory, list[EvalCase]] = {c: [] for c in EvalCategory}
    for case in cases:
        by_cat[case.category].append(case)

    holdout_ids: set[str] = set()
    for cat, group in by_cat.items():
        if not group:
            continue
        target_n = max(1, round(len(group) * holdout_ratio)) if len(group) >= 2 else 0
        # Pick evenly spaced items deterministically
        step = max(1, len(group) // max(1, target_n)) if target_n else len(group)
        picked = 0
        for idx in range(0, len(group), step):
            if picked >= target_n:
                break
            holdout_ids.add(group[idx].case_id)
            picked += 1

    return [c.model_copy(update={"is_holdout": c.case_id in holdout_ids}) for c in cases]


def generate_eval_set(
    requirements: RequirementsDoc,
    chunks: list[DocumentChunk],
    retriever: DocumentRetriever,
    llm: LLMClient,
    min_answerable: int = 10,
    min_out_of_scope: int = 5,
    min_edge_case: int = 5,
    max_rounds_per_category: int = 5,
) -> tuple[EvalSet, EvalValidationLog]:
    """Generate, deterministically validate, deduplicate, split holdout, and freeze the eval set."""
    sys_prompt = (PROMPTS_DIR / "eval_generate.md").read_text(encoding="utf-8")
    chunks_by_id = {c.chunk_id: c for c in chunks}
    chunks_by_doc: dict[str, list[DocumentChunk]] = {}
    for c in chunks:
        chunks_by_doc.setdefault(c.document, []).append(c)

    targets = [
        (EvalCategory.answerable, min_answerable),
        (EvalCategory.out_of_scope, min_out_of_scope),
        (EvalCategory.edge_case, min_edge_case),
    ]

    accepted_cases: list[EvalCase] = []
    seen_norm_questions: list[str] = []
    validation_entries: list[EvalValidationEntry] = []
    total_candidates = 0
    rejected_count = 0
    duplicates_removed = 0
    warnings: list[str] = []

    # Prepare concise chunk sample for generator prompts (spread across documents)
    sample_chunks: list[DocumentChunk] = []
    max_per_doc = max(2, 18 // max(1, len(chunks_by_doc)))
    for doc_chunks in chunks_by_doc.values():
        sample_chunks.extend(doc_chunks[:max_per_doc])
    chunk_context = "\n\n".join(
        f"[chunk_id={c.chunk_id} | doc={c.document} | page={c.page} | row={c.row_id} | section={c.section}]\n{c.text[:450]}"
        for c in sample_chunks[:18]
    )

    case_counter = 0

    for category, target_count in targets:
        cat_accepted = 0
        for round_idx in range(1, max_rounds_per_category + 1):
            needed = target_count - cat_accepted
            if needed <= 0:
                break
            ask_n = min(needed + 1, 6)
            avoid_txt = "\n".join(f"- {q}" for q in seen_norm_questions[-12:]) or "(None)"
            extra_guidance = ""
            if category == EvalCategory.out_of_scope:
                extra_guidance = (
                    "\nIMPORTANT for out_of_scope: Ask about completely UNSUPPORTED topics or unrelated domains "
                    "(e.g. weather forecasts, personal HR leave/salaries, legal advice, stock market, or policies "
                    "not in the files) and avoid reusing specific table/part keywords from the documents.\n"
                )
            user_prompt = (
                f"Category to generate: {category.value}\n"
                f"Number of cases needed: {ask_n}\n"
                f"Agent scope: {requirements.scope}\n"
                f"Must-answer topics: {requirements.must_answer_topics}\n"
                f"Must-refuse topics: {requirements.must_refuse_topics}\n"
                f"Limitations: {requirements.limitations}\n"
                f"{extra_guidance}\n"
                f"Avoid duplicating these questions:\n{avoid_txt}\n\n"
                f"Source document chunks:\n{chunk_context}\n\n"
                f"Generate {ask_n} {category.value} cases as JSON."
            )
            try:
                batch = llm.generate_json(
                    role="generator",
                    stage=f"eval_gen_{category.value}_r{round_idx}",
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    schema=_EvalBatchOut,
                    temperature=0.2,
                    max_tokens=3000,
                )
            except LLMValidationError as exc:
                warnings.append(
                    f"Eval generation round {round_idx} for '{category.value}' failed validation: {exc}"
                )
                continue

            for cand in batch.cases:
                total_candidates += 1
                # Force category alignment for the requested batch
                cand = cand.model_copy(update={"category": category})
                if category == EvalCategory.out_of_scope:
                    cand = cand.model_copy(update={"should_refuse": True})
                elif category == EvalCategory.answerable:
                    cand = cand.model_copy(update={"should_refuse": False})

                if _is_duplicate_question(cand.question, seen_norm_questions):
                    duplicates_removed += 1
                    validation_entries.append(
                        EvalValidationEntry(
                            case_id=f"dup_{total_candidates}",
                            category=category,
                            accepted=False,
                            reason="Duplicate or near-duplicate question.",
                        )
                    )
                    continue

                ok, reason, matched, total_f, gold_id = validate_eval_candidate(
                    cand, chunks_by_id, chunks_by_doc, retriever
                )
                if not ok:
                    rejected_count += 1
                    validation_entries.append(
                        EvalValidationEntry(
                            case_id=f"rej_{total_candidates}",
                            category=category,
                            accepted=False,
                            reason=reason,
                            matched_facts=matched,
                            total_facts=total_f,
                        )
                    )
                    continue

                case_counter += 1
                case_id = f"eval_{category.value[:3]}_{case_counter:02d}"
                seen_norm_questions.append(normalize_text(cand.question))
                accepted_cases.append(
                    EvalCase(
                        case_id=case_id,
                        category=category,
                        question=cand.question.strip(),
                        should_refuse=cand.should_refuse,
                        expected_facts=cand.expected_facts if not cand.should_refuse else [],
                        source_doc=cand.source_doc,
                        source_location=cand.source_location,
                        gold_chunk_id=gold_id,
                        notes=cand.notes,
                    )
                )
                validation_entries.append(
                    EvalValidationEntry(
                        case_id=case_id,
                        category=category,
                        accepted=True,
                        reason=reason,
                        matched_facts=matched,
                        total_facts=total_f,
                    )
                )
                cat_accepted += 1
                if cat_accepted >= target_count:
                    break

        if cat_accepted < target_count:
            warnings.append(
                f"Category '{category.value}' reached {cat_accepted}/{target_count} validated cases "
                f"after {max_rounds_per_category} rounds (not padded with unvalidated cases)."
            )

    final_cases = _assign_stratified_holdout(accepted_cases, holdout_ratio=0.25)
    cat_counts = {
        cat.value: sum(1 for c in final_cases if c.category == cat)
        for cat in EvalCategory
    }
    minimums_met = (
        cat_counts.get("answerable", 0) >= min_answerable
        and cat_counts.get("out_of_scope", 0) >= min_out_of_scope
        and cat_counts.get("edge_case", 0) >= min_edge_case
    )

    eval_hash = hash_json(final_cases)
    metadata = EvalSetMetadata(
        eval_hash=eval_hash,
        total_cases=len(final_cases),
        train_count=sum(1 for c in final_cases if not c.is_holdout),
        holdout_count=sum(1 for c in final_cases if c.is_holdout),
        category_counts=cat_counts,
        created_at=utc_now_iso(),
    )
    val_log = EvalValidationLog(
        total_candidates_generated=total_candidates,
        accepted_count=len(final_cases),
        rejected_count=rejected_count,
        duplicates_removed=duplicates_removed,
        category_counts=cat_counts,
        minimums_met=minimums_met,
        warnings=warnings,
        entries=validation_entries,
    )
    return EvalSet(metadata=metadata, cases=final_cases), val_log
