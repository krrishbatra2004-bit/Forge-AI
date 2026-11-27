"""Phase 3 unit tests: intake 5-question cap, non-interactive assumptions, and groundability guard."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.ingestion import DocumentRetriever, chunk_units, load_documents
from forgeai.intake import requirements_to_markdown, run_groundability_guard, run_intake
from forgeai.llm import LLMClient
from forgeai.schemas import RequirementsDoc, SupportStatus


def test_intake_enforces_five_question_cap_and_records_assumptions(tmp_path: Path) -> None:
    (tmp_path / "guide.md").write_text(
        "# Leave\nEmployees receive 20 days annual leave.\n# Hours\nCore hours are 09:00-17:00.\n",
        encoding="utf-8",
    )
    _, ingestion = load_documents(tmp_path)

    def mock_completion(**kwargs):
        sys_msg = kwargs["messages"][0]["content"]
        if "propose at most 5" in sys_msg.lower() or "clarifying questions" in sys_msg.lower():
            # Deliberately return 7 questions to verify code-level hard cap of 5
            qs = [
                {"question": f"Clarifying question {i}?", "conservative_default": f"Default {i}"}
                for i in range(1, 8)
            ]
            return {"choices": [{"message": {"content": json.dumps({"questions": qs})}}]}
        req_payload = {
            "agent_name": "Policy Helper",
            "purpose": "Answer policy questions from uploaded guides.",
            "audience": "Staff",
            "scope": "Leave and working hours only.",
            "must_answer_topics": ["Annual leave", "Working hours"],
            "must_refuse_topics": ["Salary"],
            "tone": "concise and factual",
            "response_format": "short bullets with citations",
            "citation_policy": "Cite document and section.",
            "fallback_behavior": "Refuse unsupported topics.",
            "assumptions": [],
            "limitations": [],
        }
        return {"choices": [{"message": {"content": json.dumps(req_payload)}}]}

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    req = run_intake("Need a policy Q&A helper.", ingestion, llm, non_interactive=True)
    assert len(req.clarifications) == 5
    assert all(c.assumed for c in req.clarifications)
    assert len(req.assumptions) >= 5

    md = requirements_to_markdown(req)
    assert "# Requirements: Policy Helper" in md
    assert "Annual leave" in md


def test_groundability_guard_moves_unsupported_topics_and_triggers_floor(tmp_path: Path) -> None:
    (tmp_path / "policy.md").write_text(
        "# Annual Leave\nFull-time staff receive 24 days of paid annual leave per year.\n",
        encoding="utf-8",
    )
    units, _ = load_documents(tmp_path)
    chunks = chunk_units(units)
    retriever = DocumentRetriever(chunks, strategy="bm25")

    req = RequirementsDoc(
        agent_name="Policy Helper",
        purpose="Answer staff policy questions",
        audience="Staff",
        scope="Staff policies",
        must_answer_topics=["Annual leave entitlement", "Crypto wallet reimbursement"],
        must_refuse_topics=["Personal legal advice"],
    )

    llm_calls = 0

    def mock_completion(**kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"status": "supported", "rationale": "policy.md states 24 days."}
                        )
                    }
                }
            ]
        }

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    updated_req, report = run_groundability_guard(req, retriever, llm, non_interactive=True)

    assert report.generation_blocked is False
    assert report.supported_count == 1
    assert report.unsupported_count == 1
    assert "Crypto wallet reimbursement" in report.moved_to_refuse
    assert "Crypto wallet reimbursement" not in updated_req.must_answer_topics
    assert "Crypto wallet reimbursement" in updated_req.must_refuse_topics
    assert any("Crypto wallet reimbursement" in lim for lim in updated_req.limitations)

    crypto_entry = [t for t in report.topics if t.topic == "Crypto wallet reimbursement"][0]
    assert crypto_entry.status == SupportStatus.unsupported
    assert crypto_entry.deterministic_floor_triggered is True
    assert llm_calls == 1  # Floor prevented LLM from even being called for unsupported topic


def test_groundability_guard_blocks_when_nothing_supported(tmp_path: Path) -> None:
    (tmp_path / "unrelated.txt").write_text("Cafeteria serves lunch from 12:00 to 14:00.", encoding="utf-8")
    units, _ = load_documents(tmp_path)
    chunks = chunk_units(units)
    retriever = DocumentRetriever(chunks, strategy="bm25")

    req = RequirementsDoc(
        agent_name="TaxBot",
        purpose="Answer tax filing rules",
        audience="Staff",
        scope="Corporate tax",
        must_answer_topics=["Corporate tax filing deadlines", "VAT exemptions"],
    )

    def fail_if_called(**kwargs):
        raise AssertionError("LLM should not be called when deterministic floor blocks everything.")

    llm = LLMClient(ForgeConfig(), completion_fn=fail_if_called)
    _, report = run_groundability_guard(req, retriever, llm, non_interactive=True)
    assert report.generation_blocked is True
    assert report.coverage_percent == 0.0
    assert report.block_reason is not None
