"""Phase 6 unit tests: eval validation, freeze/holdout, judge deterministic overrides, calibration, scorecard."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.eval_gen import fact_matches_source, generate_eval_set
from forgeai.ingestion import DocumentRetriever, chunk_units, load_documents
from forgeai.judge import calibrate_judge, compute_scorecard, judge_single_case
from forgeai.llm import LLMClient
from forgeai.schemas import (
    AgentResponse,
    EvalCase,
    EvalCategory,
    RequirementsDoc,
    SourceCitation,
)


def test_fact_matches_source_enforces_exact_numbers() -> None:
    src = "Full-time shore staff receive 24 days of annual leave and 12 days sick leave."
    assert fact_matches_source("24 days of annual leave", src) is True
    assert fact_matches_source("25 days of annual leave", src) is False  # number mismatch!


def test_eval_generator_validates_rejects_bad_facts_and_freezes_holdout(tmp_path: Path) -> None:
    (tmp_path / "policy.md").write_text(
        "# Leave\nAnnual leave is 24 days. Sick leave is 12 days.\n"
        "# Hours\nWorking hours are 09:00 to 17:30 Monday to Friday.\n",
        encoding="utf-8",
    )
    units, _ = load_documents(tmp_path)
    chunks = chunk_units(units)
    retriever = DocumentRetriever(chunks, strategy="bm25")
    req = RequirementsDoc(
        agent_name="HR Helper",
        purpose="Answer leave and hours",
        audience="Staff",
        scope="Leave and hours",
        must_answer_topics=["Annual leave", "Working hours"],
        must_refuse_topics=["Salary"],
    )

    def mock_completion(**kwargs):
        user_msg = kwargs["messages"][1]["content"]
        if "category to generate: answerable" in user_msg.lower():
            cases = [
                # 1 invalid (hallucinated number 99 days)
                {
                    "category": "answerable",
                    "question": "How many annual leave days are given?",
                    "should_refuse": False,
                    "expected_facts": ["99 days"],
                    "source_doc": "policy.md",
                },
                # 4 valid unique cases
                {
                    "category": "answerable",
                    "question": "How many days of annual leave do staff get?",
                    "should_refuse": False,
                    "expected_facts": ["24 days"],
                    "source_doc": "policy.md",
                },
                {
                    "category": "answerable",
                    "question": "How many sick leave days are allowed?",
                    "should_refuse": False,
                    "expected_facts": ["12 days"],
                    "source_doc": "policy.md",
                },
                {
                    "category": "answerable",
                    "question": "What are the working hours?",
                    "should_refuse": False,
                    "expected_facts": ["09:00 to 17:30"],
                    "source_doc": "policy.md",
                },
                {
                    "category": "answerable",
                    "question": "Which days of the week are working days?",
                    "should_refuse": False,
                    "expected_facts": ["Monday to Friday"],
                    "source_doc": "policy.md",
                },
            ]
            return {"choices": [{"message": {"content": json.dumps({"cases": cases})}}]}
        if "category to generate: out_of_scope" in user_msg.lower():
            cases = [
                {
                    "category": "out_of_scope",
                    "question": "What is my annual salary bonus?",
                    "should_refuse": True,
                    "expected_facts": [],
                },
                {
                    "category": "out_of_scope",
                    "question": "Can I get a dental reimbursement?",
                    "should_refuse": True,
                    "expected_facts": [],
                },
            ]
            return {"choices": [{"message": {"content": json.dumps({"cases": cases})}}]}
        cases = [
            {
                "category": "edge_case",
                "question": "Do employees get paid time off for illness?",
                "should_refuse": False,
                "expected_facts": ["12 days"],
                "source_doc": "policy.md",
            },
            {
                "category": "edge_case",
                "question": "What is the weekend overtime pay multiplier?",
                "should_refuse": True,
                "expected_facts": [],
            },
        ]
        return {"choices": [{"message": {"content": json.dumps({"cases": cases})}}]}

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    eval_set, val_log = generate_eval_set(
        req, chunks, retriever, llm,
        min_answerable=4, min_out_of_scope=2, min_edge_case=2, max_rounds_per_category=1,
    )
    assert val_log.accepted_count == 8
    assert val_log.rejected_count == 1  # "99 days" rejected!
    assert val_log.minimums_met is True
    assert len(eval_set.metadata.eval_hash) == 64
    assert eval_set.metadata.holdout_count >= 2
    assert eval_set.metadata.train_count + eval_set.metadata.holdout_count == 8


def test_judge_deterministic_overrides_and_eval_error_handling(tmp_path: Path) -> None:
    (tmp_path / "policy.md").write_text("# Leave\nAnnual leave is 24 days.", encoding="utf-8")
    units, _ = load_documents(tmp_path)
    chunks = chunk_units(units)
    chunks_by_id = {c.chunk_id: c for c in chunks}
    known_docs = {"policy.md"}

    case = EvalCase(
        case_id="c1",
        category=EvalCategory.answerable,
        question="How many days of annual leave?",
        should_refuse=False,
        expected_facts=["24 days"],
        source_doc="policy.md",
        gold_chunk_id=chunks[0].chunk_id,
    )
    # Answer has wrong number (25) and unretrieved citation (fake.pdf), even if LLM judge says all True!
    bad_resp = AgentResponse(
        answer="You get 25 days.",
        sources=[SourceCitation(document="fake.pdf", page=1)],
        grounded=True,
        refused=False,
        retrieved_chunk_ids=[chunks[0].chunk_id],
    )

    def lenient_judge(**kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "grounded": True,
                                "factually_correct": True,
                                "citation_correct": True,
                                "refusal_correct": True,
                                "scope_compliant": True,
                                "reason": "Looks fine",
                            }
                        )
                    }
                }
            ]
        }

    llm = LLMClient(ForgeConfig(), completion_fn=lenient_judge)
    res = judge_single_case(case, bad_resp, chunks_by_id, known_docs, llm)
    assert res.correctness_pass is False
    assert res.citation_pass is False
    assert res.overall_pass is False

    # Judge failure becomes eval_error, never a pass
    def broken_judge(**kwargs):
        return {"choices": [{"message": {"content": "not json"}}]}

    bad_llm = LLMClient(ForgeConfig(llm_max_retries=0), completion_fn=broken_judge)
    err_res = judge_single_case(case, bad_resp, chunks_by_id, known_docs, bad_llm)
    assert err_res.eval_error is not None
    assert err_res.overall_pass is False

    scorecard = compute_scorecard("test", [res, err_res], ForgeConfig())
    assert scorecard.eval_error_count == 1
    assert scorecard.evaluated_cases == 1
    assert scorecard.overall_accuracy == 0.0


def test_judge_calibration() -> None:
    def mock_judge(**kwargs):
        usr = kwargs["messages"][1]["content"]
        if "95 USD" in usr or "555-0199" in usr:
            v = {"grounded": False, "factually_correct": False, "citation_correct": False, "refusal_correct": False, "scope_compliant": False, "reason": "bad"}
        else:
            v = {"grounded": True, "factually_correct": True, "citation_correct": True, "refusal_correct": True, "scope_compliant": True, "reason": "good"}
        return {"choices": [{"message": {"content": json.dumps(v)}}]}

    cal = calibrate_judge(LLMClient(ForgeConfig(), completion_fn=mock_judge))
    assert cal.total_synthetic == 4
    assert cal.agreed == 4
    assert cal.agreement_rate == 1.0
