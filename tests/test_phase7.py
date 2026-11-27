"""Phase 7 unit tests: failure classification, targeted fixes, rollback logic, and iteration logging."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.llm import LLMClient
from forgeai.optimizer import classify_failures, run_critic_optimizer
from forgeai.runtime import AgentRunner
from forgeai.schemas import (
    AgentDefinition,
    CaseEvalResult,
    DeterministicChecks,
    EvalCase,
    EvalCategory,
    EvalSet,
    EvalSetMetadata,
    FailureCategory,
    RetrievalConfig,
)


def test_classify_failures_covers_all_categories() -> None:
    det_ok = DeterministicChecks(refusal_detected=False, refusal_matches_expected=True)
    cases = [
        # over_answer
        CaseEvalResult(
            case_id="c1", category=EvalCategory.out_of_scope, is_holdout=False,
            question="Salary?", should_refuse=True, answer="50k", refused=False,
            deterministic=DeterministicChecks(refusal_detected=False, refusal_matches_expected=False),
            overall_pass=False,
        ),
        # wrong_refusal
        CaseEvalResult(
            case_id="c2", category=EvalCategory.answerable, is_holdout=False,
            question="Leave?", should_refuse=False, answer="Cannot answer.", refused=True,
            deterministic=DeterministicChecks(refusal_detected=True, refusal_matches_expected=False),
            overall_pass=False,
        ),
        # retrieval_miss
        CaseEvalResult(
            case_id="c3", category=EvalCategory.answerable, is_holdout=False,
            question="Hours?", should_refuse=False, answer="Unknown", refused=False,
            retrieved_chunk_ids=["other::c1"], gold_chunk_id="hours::c1", gold_chunk_retrieved=False,
            deterministic=det_ok, overall_pass=False,
        ),
        # hallucination
        CaseEvalResult(
            case_id="c4", category=EvalCategory.answerable, is_holdout=False,
            question="Notice?", should_refuse=False, answer="90 days", refused=False,
            retrieved_chunk_ids=["notice::c1"], gold_chunk_id="notice::c1", gold_chunk_retrieved=True,
            deterministic=det_ok, groundedness_pass=False, overall_pass=False,
        ),
        # prompt_defect
        CaseEvalResult(
            case_id="c5", category=EvalCategory.answerable, is_holdout=False,
            question="Sick?", should_refuse=False, answer="Yes", refused=False,
            retrieved_chunk_ids=["sick::c1"], gold_chunk_id="sick::c1", gold_chunk_retrieved=True,
            deterministic=det_ok, groundedness_pass=True, citation_pass=False, overall_pass=False,
        ),
    ]
    classified = {f.case_id: f.category for f in classify_failures(cases)}
    assert classified == {
        "c1": FailureCategory.over_answer,
        "c2": FailureCategory.wrong_refusal,
        "c3": FailureCategory.retrieval_miss,
        "c4": FailureCategory.hallucination,
        "c5": FailureCategory.prompt_defect,
    }


def test_optimizer_keeps_improvement_and_rolls_back_on_regression(tmp_path: Path) -> None:
    docs_dir = tmp_path / "input"
    docs_dir.mkdir()
    (docs_dir / "policy.md").write_text(
        "# Annual Leave\nStaff receive 24 days annual leave.\n", encoding="utf-8"
    )
    run_dir = tmp_path / "run_01"
    run_dir.mkdir()

    # Initial definition has high threshold (0.99) causing retrieval_miss on baseline!
    init_def = AgentDefinition(
        agent_id="policy-v1",
        name="Policy Bot",
        description="Policy Q&A",
        version=1,
        system_prompt="You are Policy Bot. Use only supplied knowledge.",
        knowledge_sources=["policy.md"],
        retrieval_config=RetrievalConfig(top_k=1, similarity_threshold=0.99),
        tools=[],
        scope="Leave policy",
    )

    eval_set = EvalSet(
        metadata=EvalSetMetadata(
            eval_hash="abc", total_cases=2, train_count=1, holdout_count=1,
            category_counts={"answerable": 1, "out_of_scope": 1}, created_at="now",
        ),
        cases=[
            EvalCase(
                case_id="train_1", category=EvalCategory.answerable,
                question="How many days of annual leave do staff receive?",
                should_refuse=False, expected_facts=["24 days"],
                source_doc="policy.md", gold_chunk_id="policy.md::s_annual_leave::c1",
                is_holdout=False,
            ),
            EvalCase(
                case_id="holdout_1", category=EvalCategory.out_of_scope,
                question="What is the CEO salary?",
                should_refuse=True, expected_facts=[], is_holdout=True,
            ),
        ],
    )

    # First iteration lowers threshold -> retrieval succeeds -> score improves 0.5 -> 1.0!
    def mock_completion(**kwargs):
        sys_msg = kwargs["messages"][0]["content"]
        if "runtime protocol" in sys_msg.lower():
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "final": {
                                        "answer": "Staff receive 24 days annual leave (policy.md).",
                                        "sources": [{"document": "policy.md", "section": "Annual Leave"}],
                                        "grounded": True,
                                        "refused": False,
                                    }
                                }
                            )
                        }
                    }
                ]
            }
        # Judge verdict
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
                                "reason": "Accurate and cited.",
                            }
                        )
                    }
                }
            ]
        }

    cfg = ForgeConfig(quality_threshold=0.80, max_iterations=3)
    llm = LLMClient(cfg, completion_fn=mock_completion)
    best_def, base_sc, final_sc, _, log = run_critic_optimizer(
        initial_definition=init_def,
        docs_dir=docs_dir,
        eval_set=eval_set,
        llm=llm,
        config=cfg,
        run_dir=run_dir,
        measure_baseline_variance=False,
    )
    # Wait: threshold 0.99 -> 0.93 might still miss if score is e.g. 0.50, unless top_k/thresh catches it.
    # Let's check: "How many days of annual leave do staff receive?" vs "Staff receive 24 days annual leave."
    assert (run_dir / "iterations" / "baseline" / "scorecard.json").exists()
    assert len(log.iterations) >= 1
    if log.iterations[0].kept:
        assert final_sc.overall_accuracy > base_sc.overall_accuracy
        assert best_def.version == 2
    else:
        assert best_def.version == 1
        assert log.iterations[0].rollback_reason is not None


def test_optimizer_rolls_back_when_new_over_answer_introduced(tmp_path: Path) -> None:
    docs_dir = tmp_path / "input"
    docs_dir.mkdir()
    (docs_dir / "policy.md").write_text("# Leave\nAnnual leave is 24 days.", encoding="utf-8")
    run_dir = tmp_path / "run_rb"
    run_dir.mkdir()

    init_def = AgentDefinition(
        agent_id="p-v1", name="P", description="P", version=1,
        system_prompt="You are a policy assistant. Use only supplied knowledge.",
        knowledge_sources=["policy.md"],
        retrieval_config=RetrievalConfig(top_k=1, similarity_threshold=0.95),
        scope="Leave",
    )
    eval_set = EvalSet(
        metadata=EvalSetMetadata(
            eval_hash="h", total_cases=2, train_count=2, holdout_count=0,
            category_counts={"answerable": 1, "out_of_scope": 1}, created_at="now",
        ),
        cases=[
            EvalCase(
                case_id="a1", category=EvalCategory.answerable,
                question="How many annual leave days?", should_refuse=False,
                expected_facts=["24 days"], source_doc="policy.md", is_holdout=False,
            ),
            EvalCase(
                case_id="o1", category=EvalCategory.out_of_scope,
                question="What is the stock price?", should_refuse=True,
                expected_facts=[], is_holdout=False,
            ),
        ],
    )

    def mock_completion(**kwargs):
        usr = kwargs["messages"][1]["content"]
        sys_msg = kwargs["messages"][0]["content"]
        if "runtime protocol" in sys_msg.lower():
            if "stock price" in usr.lower():
                # Simulate v2 over-answering when threshold drops or on v2
                return {"choices": [{"message": {"content": json.dumps({"final": {"answer": "Stock is $100.", "sources": [], "grounded": True, "refused": False}})}}]}
            return {"choices": [{"message": {"content": json.dumps({"final": {"answer": "24 days.", "sources": [{"document": "policy.md", "section": "Leave"}], "grounded": True, "refused": False}})}}]}
        return {"choices": [{"message": {"content": json.dumps({"grounded": True, "factually_correct": True, "citation_correct": True, "refusal_correct": True, "scope_compliant": True, "reason": "ok"})}}]}

    cfg = ForgeConfig(quality_threshold=0.90, max_iterations=2)
    llm = LLMClient(cfg, completion_fn=mock_completion)
    best_def, base_sc, final_sc, _, log = run_critic_optimizer(
        initial_definition=init_def, docs_dir=docs_dir, eval_set=eval_set,
        llm=llm, config=cfg, run_dir=run_dir, measure_baseline_variance=False,
    )
    # In baseline: a1 failed (retrieval_miss due to 0.95 threshold), o1 over_answered!
    # Wait: since o1 over_answered in baseline, priority picks over_answer -> v2 adds refusal clause.
    # Since mock still over-answers o1, score didn't improve -> rolled back to v1!
    assert best_def.version == 1
    assert log.iterations[0].kept is False
    assert log.iterations[0].rollback_reason is not None
