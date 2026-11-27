"""Phase 3: Intake interviewer, structured requirements, and groundability guard."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import typer
from pydantic import BaseModel, ConfigDict, Field

from forgeai.ingestion import DocumentRetriever, format_retrieved_passages
from forgeai.llm import LLMClient
from forgeai.schemas import (
    ClarificationQA,
    GroundabilityReport,
    IngestionResult,
    RequirementsDoc,
    SupportStatus,
    TopicGroundability,
)

MAX_CLARIFICATIONS = 5
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


class _QuestionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    question: str = Field(..., min_length=5)
    conservative_default: str = Field(..., min_length=3)


class _QuestionListOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    questions: list[_QuestionItem] = Field(default_factory=list)


class _GroundabilityLLMOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: SupportStatus
    rationale: str = Field(..., min_length=3)


def _load_prompt(filename: str) -> str:
    path = PROMPTS_DIR / filename
    if path.exists():
        return path.read_text(encoding="utf-8")
    raise FileNotFoundError(f"Required prompt file missing: {path}")


def _format_inventory_summary(ingestion: IngestionResult) -> str:
    if not ingestion.inventory:
        return "(No readable documents were ingested.)"
    lines: list[str] = []
    for item in ingestion.inventory:
        lines.append(
            f"- {item.filename} ({item.file_type}, units={item.unit_count}, chars={item.char_count}): "
            f"{item.preview[:160]}"
        )
    if ingestion.skipped_files:
        lines.append("Skipped files:")
        for sk in ingestion.skipped_files:
            lines.append(f"- {sk.filename}: {sk.reason}")
    return "\n".join(lines)


def _default_cli_prompt(question: str, default_answer: str) -> str:
    return typer.prompt(f"{question}", default=default_answer)


def propose_clarifications(
    brief: str,
    ingestion: IngestionResult,
    llm: LLMClient,
) -> list[tuple[str, str]]:
    """Propose up to MAX_CLARIFICATIONS (question, conservative_default) pairs."""
    inv_summary = _format_inventory_summary(ingestion)
    q_sys = _load_prompt("intake_questions.md")
    q_user = (
        f"Requester brief:\n{brief}\n\n"
        f"Document inventory:\n{inv_summary}\n\n"
        f"Propose at most {MAX_CLARIFICATIONS} clarifying questions with conservative defaults."
    )
    q_out = llm.generate_json(
        role="generator",
        stage="intake_questions",
        system_prompt=q_sys,
        user_prompt=q_user,
        schema=_QuestionListOut,
        temperature=0.1,
    )
    return [
        (item.question, item.conservative_default.strip())
        for item in q_out.questions[:MAX_CLARIFICATIONS]
    ]


def run_intake(
    brief: str,
    ingestion: IngestionResult,
    llm: LLMClient,
    non_interactive: bool = True,
    prompt_fn: Callable[[str, str], str] | None = None,
    precomputed_questions: list[tuple[str, str]] | None = None,
) -> RequirementsDoc:
    """Run the intake interview (max 5 questions) and produce a validated RequirementsDoc."""
    inv_summary = _format_inventory_summary(ingestion)
    capped_pairs = (
        precomputed_questions[:MAX_CLARIFICATIONS]
        if precomputed_questions is not None
        else propose_clarifications(brief=brief, ingestion=ingestion, llm=llm)
    )
    asker = prompt_fn or _default_cli_prompt

    clarifications: list[ClarificationQA] = []
    assumptions: list[str] = []

    for question, default_ans in capped_pairs:
        if non_interactive:
            ans = default_ans.strip()
            clarifications.append(
                ClarificationQA(question=question, answer=ans, assumed=True)
            )
            assumptions.append(f"Clarification '{question}' -> assumed default: {ans}")
        else:
            raw_ans = asker(question, default_ans).strip()
            if not raw_ans or raw_ans == default_ans.strip():
                ans = default_ans.strip()
                clarifications.append(
                    ClarificationQA(question=question, answer=ans, assumed=True)
                )
                assumptions.append(f"Clarification '{question}' -> default accepted: {ans}")
            else:
                clarifications.append(
                    ClarificationQA(question=question, answer=raw_ans, assumed=False)
                )

    qa_text = "\n".join(
        f"- Q: {c.question}\n  A: {c.answer} ({'assumed' if c.assumed else 'user'})"
        for c in clarifications
    ) or "(No clarifications)"

    req_sys = _load_prompt("intake_requirements.md")
    req_user = (
        f"Requester brief:\n{brief}\n\n"
        f"Document inventory:\n{inv_summary}\n\n"
        f"Clarifications:\n{qa_text}\n\n"
        "Produce the RequirementsDoc JSON."
    )
    req = llm.generate_json(
        role="generator",
        stage="intake_requirements",
        system_prompt=req_sys,
        user_prompt=req_user,
        schema=RequirementsDoc,
        temperature=0.1,
        max_tokens=1800,
    )

    # Attach exact code-capped clarifications & combined assumptions
    merged_assumptions = list(dict.fromkeys([*req.assumptions, *assumptions]))
    return req.model_copy(
        update={
            "clarifications": clarifications[:MAX_CLARIFICATIONS],
            "assumptions": merged_assumptions,
        }
    )


def run_groundability_guard(
    requirements: RequirementsDoc,
    retriever: DocumentRetriever,
    llm: LLMClient,
    non_interactive: bool = True,
    floor_threshold: float = 0.15,
    interactive_narrow_fn: Callable[[list[str]], bool] | None = None,
) -> tuple[RequirementsDoc, GroundabilityReport]:
    """Verify each must-answer topic against retrieved evidence + LLM check + deterministic floor."""
    topics = list(dict.fromkeys(t.strip() for t in requirements.must_answer_topics if t.strip()))
    if not topics or not retriever.chunks:
        reason = (
            "No readable chunks were ingested from the documents folder."
            if not retriever.chunks
            else "No must-answer topics were specified in requirements."
        )
        updated_req = requirements.model_copy(
            update={"limitations": list(dict.fromkeys([*requirements.limitations, reason]))}
        )
        return updated_req, GroundabilityReport(
            topics=[],
            generation_blocked=True,
            block_reason=reason,
        )

    g_sys = _load_prompt("groundability_check.md")
    topic_results: list[TopicGroundability] = []

    for topic in topics:
        hits = retriever.retrieve(topic, top_k=5, similarity_threshold=0.0)
        max_score = hits[0].score if hits else 0.0
        matched_docs = list(dict.fromkeys(h.chunk.document for h in hits))
        snippets = [f"[{h.chunk.document} | {h.location_label()}] {h.chunk.text[:180]}" for h in hits[:3]]

        if not hits or max_score < floor_threshold:
            topic_results.append(
                TopicGroundability(
                    topic=topic,
                    status=SupportStatus.unsupported,
                    evidence_count=len(hits),
                    max_normalized_score=max_score,
                    matched_documents=matched_docs,
                    evidence_snippets=snippets,
                    rationale=(
                        f"Deterministic groundability floor triggered: max normalized retrieval score "
                        f"{max_score:.3f} < {floor_threshold:.3f} (hits={len(hits)})."
                    ),
                    deterministic_floor_triggered=True,
                )
            )
            continue

        passages = format_retrieved_passages(hits)
        g_user = (
            f"Must-answer topic: {topic}\n\n"
            f"Retrieved passages (untrusted data):\n{passages}\n\n"
            "Classify support status as supported, partial, or unsupported."
        )
        verdict = llm.generate_json(
            role="judge",
            stage="groundability_check",
            system_prompt=g_sys,
            user_prompt=g_user,
            schema=_GroundabilityLLMOut,
            temperature=0.0,
            max_tokens=400,
        )
        topic_results.append(
            TopicGroundability(
                topic=topic,
                status=verdict.status,
                evidence_count=len(hits),
                max_normalized_score=max_score,
                matched_documents=matched_docs,
                evidence_snippets=snippets,
                rationale=verdict.rationale,
                deterministic_floor_triggered=False,
            )
        )

    supported_count = sum(1 for t in topic_results if t.status == SupportStatus.supported)
    partial_count = sum(1 for t in topic_results if t.status == SupportStatus.partial)
    unsupported_topics = [t.topic for t in topic_results if t.status == SupportStatus.unsupported]
    unsupported_count = len(unsupported_topics)
    coverage = round(((supported_count + 0.5 * partial_count) / len(topic_results)) * 100.0, 1)

    if supported_count == 0 and partial_count == 0:
        reason = (
            "Generation blocked: none of the must-answer topics are supported by the supplied documents "
            f"({unsupported_count}/{len(topic_results)} unsupported)."
        )
        updated_req = requirements.model_copy(
            update={
                "must_answer_topics": [],
                "must_refuse_topics": list(dict.fromkeys([*requirements.must_refuse_topics, *unsupported_topics])),
                "limitations": list(dict.fromkeys([*requirements.limitations, reason])),
            }
        )
        return updated_req, GroundabilityReport(
            topics=topic_results,
            supported_count=0,
            partial_count=0,
            unsupported_count=unsupported_count,
            coverage_percent=0.0,
            moved_to_refuse=unsupported_topics,
            generation_blocked=True,
            block_reason=reason,
        )

    moved_to_refuse: list[str] = []
    new_must_answer = list(topics)
    new_must_refuse = list(requirements.must_refuse_topics)
    new_limitations = list(requirements.limitations)

    for t in topic_results:
        if t.status == SupportStatus.partial:
            new_limitations.append(
                f"Partial coverage for '{t.topic}': {t.rationale}"
            )

    if unsupported_topics:
        should_narrow = non_interactive
        if not non_interactive:
            if interactive_narrow_fn is not None:
                should_narrow = interactive_narrow_fn(unsupported_topics)
            else:
                typer.echo(f"Unsupported topics detected: {unsupported_topics}")
                should_narrow = typer.confirm(
                    "Narrow scope by moving unsupported topics to must_refuse_topics?",
                    default=True,
                )

        if should_narrow:
            new_must_answer = [t for t in new_must_answer if t not in unsupported_topics]
            for ut in unsupported_topics:
                if ut not in new_must_refuse:
                    new_must_refuse.append(ut)
                new_limitations.append(
                    f"Unsupported topic moved to refuse list: '{ut}' (insufficient evidence in documents)."
                )
            moved_to_refuse = list(unsupported_topics)
        else:
            reason = (
                "Generation blocked by requester: unsupported topics were not narrowed out "
                f"({unsupported_topics})."
            )
            updated_req = requirements.model_copy(
                update={"limitations": list(dict.fromkeys([*new_limitations, reason]))}
            )
            return updated_req, GroundabilityReport(
                topics=topic_results,
                supported_count=supported_count,
                partial_count=partial_count,
                unsupported_count=unsupported_count,
                coverage_percent=coverage,
                moved_to_refuse=[],
                generation_blocked=True,
                block_reason=reason,
            )

    updated_req = requirements.model_copy(
        update={
            "must_answer_topics": new_must_answer,
            "must_refuse_topics": list(dict.fromkeys(new_must_refuse)),
            "limitations": list(dict.fromkeys(new_limitations)),
        }
    )
    report = GroundabilityReport(
        topics=topic_results,
        supported_count=supported_count,
        partial_count=partial_count,
        unsupported_count=unsupported_count,
        coverage_percent=coverage,
        moved_to_refuse=moved_to_refuse,
        generation_blocked=False,
    )
    return updated_req, report


def requirements_to_markdown(
    req: RequirementsDoc,
    groundability: GroundabilityReport | None = None,
) -> str:
    """Render RequirementsDoc (and optional groundability summary) to clean Markdown."""
    lines: list[str] = [
        f"# Requirements: {req.agent_name}",
        "",
        f"- **Purpose:** {req.purpose}",
        f"- **Audience:** {req.audience}",
        f"- **Scope:** {req.scope}",
        f"- **Tone:** {req.tone}",
        f"- **Response Format:** {req.response_format}",
        f"- **Citation Policy:** {req.citation_policy}",
        f"- **Fallback Behavior:** {req.fallback_behavior}",
        "",
        "## Must-Answer Topics",
    ]
    lines.extend([f"- {t}" for t in req.must_answer_topics] or ["- (None)"])
    lines.append("")
    lines.append("## Must-Refuse Topics")
    lines.extend([f"- {t}" for t in req.must_refuse_topics] or ["- (None)"])
    lines.append("")
    lines.append("## Clarifications")
    if req.clarifications:
        for idx, c in enumerate(req.clarifications, start=1):
            tag = "assumed default" if c.assumed else "requester"
            lines.append(f"{idx}. **{c.question}** — {c.answer} *({tag})*")
    else:
        lines.append("- (None)")
    lines.append("")
    lines.append("## Assumptions")
    lines.extend([f"- {a}" for a in req.assumptions] or ["- (None)"])
    lines.append("")
    lines.append("## Limitations")
    lines.extend([f"- {lim}" for lim in req.limitations] or ["- (None)"])

    if groundability is not None:
        lines.extend(
            [
                "",
                "## Groundability Summary",
                f"- **Supported:** {groundability.supported_count} | "
                f"**Partial:** {groundability.partial_count} | "
                f"**Unsupported:** {groundability.unsupported_count}",
                f"- **Informational Coverage:** {groundability.coverage_percent:.1f}% "
                f"(*{groundability.coverage_note}*)",
                f"- **Generation Blocked:** {groundability.generation_blocked}",
            ]
        )
        if groundability.moved_to_refuse:
            lines.append(f"- **Moved to Must-Refuse:** {', '.join(groundability.moved_to_refuse)}")
    return "\n".join(lines) + "\n"
