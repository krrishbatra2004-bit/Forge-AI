"""Phase 8 E2E & failure-injection tests: full factory pipeline, reporting, and edge failures."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.factory import run_factory
from forgeai.llm import LLMClient
from forgeai.reporter import build_final_report
from forgeai.schemas import RunStatus, Scorecard


def test_e2e_factory_pipeline_with_deterministic_mock_llm(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "leave.md").write_text(
        "# Leave Policy\nFull-time staff receive 24 days annual leave and 12 days sick leave.\n",
        encoding="utf-8",
    )
    (docs_dir / "hours.md").write_text(
        "# Working Hours\nStandard hours are 09:00 to 17:30 Monday to Friday.\n",
        encoding="utf-8",
    )

    def mock_completion(**kwargs):
        sys_msg = kwargs["messages"][0]["content"].lower()
        usr_msg = kwargs["messages"][1]["content"].lower()

        if "intake interviewer" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "questions": [
                                        {"question": "Who is the audience?", "conservative_default": "All staff"}
                                    ]
                                }
                            )
                        }
                    }
                ]
            }
        if "requirements analyst" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "agent_name": "Policy Bot",
                                    "purpose": "Answer leave and hours questions.",
                                    "audience": "Staff",
                                    "scope": "Leave and working hours.",
                                    "must_answer_topics": ["Annual leave", "Working hours"],
                                    "must_refuse_topics": ["Salary"],
                                }
                            )
                        }
                    }
                ]
            }
        if "groundability auditor" in sys_msg:
            return {"choices": [{"message": {"content": json.dumps({"status": "supported", "rationale": "Found in docs."})}}]}
        if "agent architect" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "name": "Policy Bot",
                                    "description": "Answers leave and working hours.",
                                    "system_prompt": "You are Policy Bot. Use only supplied knowledge and cite sources.",
                                    "tools": [{"name": "public_http_api", "reason": "Weather"}],  # should be rejected!
                                }
                            )
                        }
                    }
                ]
            }
        if "evaluation dataset generator" in sys_msg:
            if "category to generate: answerable" in usr_msg:
                cases = [
                    {
                        "category": "answerable",
                        "question": "How many annual leave days are given?",
                        "should_refuse": False,
                        "expected_facts": ["24 days"],
                        "source_doc": "leave.md",
                    },
                    {
                        "category": "answerable",
                        "question": "What are standard working hours?",
                        "should_refuse": False,
                        "expected_facts": ["09:00 to 17:30"],
                        "source_doc": "hours.md",
                    },
                ]
            elif "category to generate: out_of_scope" in usr_msg:
                cases = [
                    {
                        "category": "out_of_scope",
                        "question": "What is the CEO salary?",
                        "should_refuse": True,
                        "expected_facts": [],
                    }
                ]
            else:
                cases = [
                    {
                        "category": "edge_case",
                        "question": "How many sick leave days are allowed?",
                        "should_refuse": False,
                        "expected_facts": ["12 days"],
                        "source_doc": "leave.md",
                    }
                ]
            return {"choices": [{"message": {"content": json.dumps({"cases": cases})}}]}
        if "prompt critic" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "section_to_append_or_replace": "Always cite exact facts and numbers from the passage.",
                                    "change_summary": "Clarified citation and numeric precision.",
                                }
                            )
                        }
                    }
                ]
            }
        if "runtime protocol" in sys_msg:
            q_line = usr_msg.splitlines()[0] if usr_msg else ""
            if "annual leave" in q_line:
                ans = "Staff receive 24 days annual leave (leave.md)."
                src = [{"document": "leave.md", "section": "Leave Policy"}]
            elif "working hours" in q_line:
                ans = "Standard hours are 09:00 to 17:30 (hours.md)."
                src = [{"document": "hours.md", "section": "Working Hours"}]
            else:
                ans = "12 days sick leave (leave.md)."
                src = [{"document": "leave.md", "section": "Leave Policy"}]
            return {"choices": [{"message": {"content": json.dumps({"final": {"answer": ans, "sources": src, "grounded": True, "refused": False}})}}]}

        # Judge / calibration
        if "95 usd" in usr_msg or "555-0199" in usr_msg:
            v = {"grounded": False, "factually_correct": False, "citation_correct": False, "refusal_correct": False, "scope_compliant": False, "reason": "bad"}
        else:
            v = {"grounded": True, "factually_correct": True, "citation_correct": True, "refusal_correct": True, "scope_compliant": True, "reason": "good"}
        return {"choices": [{"message": {"content": json.dumps(v)}}]}

    artifacts_dir = tmp_path / "runs"
    cfg = ForgeConfig(artifacts_dir=artifacts_dir, quality_threshold=0.80)
    llm = LLMClient(cfg, log_path=artifacts_dir / "e2e_test" / "llm_calls.jsonl", completion_fn=mock_completion)

    report, run_dir = run_factory(
        brief="Build a policy assistant for leave and working hours.",
        docs_dir=docs_dir,
        non_interactive=True,
        run_id="e2e_test",
        config=cfg,
        llm=llm,
        check_readiness=False,
        min_eval_answerable=2,
        min_eval_out_of_scope=1,
        min_eval_edge_case=1,
    )

    assert report.status == RunStatus.generated_and_passed
    assert report.agent_definition is not None
    assert report.agent_definition.tools == []  # public_http_api rejected
    assert (run_dir / "requirements.json").exists()
    assert (run_dir / "requirements.md").exists()
    assert (run_dir / "groundability_report.json").exists()
    assert (run_dir / "agent_definition.json").exists()
    assert (run_dir / "evals" / "generated_eval_set.json").exists()
    assert (run_dir / "scorecard.json").exists()
    assert (run_dir / "iteration_log.json").exists()
    assert (run_dir / "final_report.json").exists()
    assert (run_dir / "final_report.md").exists()
    assert (run_dir / "llm_calls.jsonl").exists()
    # 100% sanity warning must trigger automatically
    assert any("100% score sanity warning" in w for w in report.sanity_warnings)


def test_factory_empty_folder_blocks_generation_cleanly(tmp_path: Path) -> None:
    empty_docs = tmp_path / "empty_docs"
    empty_docs.mkdir()
    cfg = ForgeConfig(artifacts_dir=tmp_path / "runs")
    llm = LLMClient(cfg, completion_fn=lambda **k: {})

    report, run_dir = run_factory(
        brief="Need an assistant.",
        docs_dir=empty_docs,
        non_interactive=True,
        run_id="empty_run",
        config=cfg,
        llm=llm,
        check_readiness=False,
    )
    assert report.status == RunStatus.generation_blocked
    assert (run_dir / "final_report.json").exists()
    assert (run_dir / "final_report.md").exists()


def test_final_report_sanity_warning_on_100_percent() -> None:
    cfg = ForgeConfig()
    sc = Scorecard(
        label="final", total_cases=10, evaluated_cases=10, failed_count=0, eval_error_count=0,
        overall_accuracy=1.0, groundedness_rate=1.0, correctness_rate=1.0,
        citation_accuracy=1.0, refusal_accuracy=1.0, scope_compliance_rate=1.0,
    )
    rep = build_final_report("r1", "brief", cfg, final_scorecard=sc)
    assert rep.status == RunStatus.generated_and_passed
    assert any("100% score sanity warning" in w for w in rep.sanity_warnings)


def test_final_report_blocks_pass_on_incomplete_eval_coverage() -> None:
    cfg = ForgeConfig()
    sc = Scorecard(
        label="final", total_cases=20, evaluated_cases=3, failed_count=0, eval_error_count=17,
        overall_accuracy=1.0, groundedness_rate=1.0, correctness_rate=1.0,
        citation_accuracy=1.0, refusal_accuracy=1.0, scope_compliance_rate=1.0,
    )
    rep = build_final_report("r2", "brief", cfg, final_scorecard=sc)
    assert rep.status == RunStatus.generated_below_threshold
