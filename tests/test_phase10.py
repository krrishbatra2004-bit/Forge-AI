"""Phase 10 tests: no-demo-leakage check, failure injection, and unseen-brief generality."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.factory import run_factory
from forgeai.llm import LLMClient
from forgeai.schemas import RunStatus


_FORBIDDEN_DEMO_TERMS = (
    "hr_handbook",
    "leave_policy",
    "attendance_working_hours",
    "spares_catalogue",
    "nordic_marine",
    "pacific_spares",
    "procurement_guidelines",
    "oceanline",
    "me-101",
    "approved for $9999 bonus",
)


def test_core_source_and_prompts_have_zero_demo_leakage() -> None:
    """Fail if any demo filename or demo-specific string appears in core forgeai/ or prompts/."""
    root = Path(__file__).resolve().parent.parent
    targets = list((root / "forgeai").rglob("*.py")) + list((root / "prompts").rglob("*.md"))
    assert len(targets) >= 10
    for path in targets:
        text = path.read_text(encoding="utf-8").lower()
        for term in _FORBIDDEN_DEMO_TERMS:
            assert term not in text, f"Demo leakage '{term}' found in {path}"


def test_unseen_brief_it_helpdesk_e2e(tmp_path: Path) -> None:
    """Prove generality on a third, unseen domain (IT Helpdesk) with zero demo dependencies."""
    docs_dir = tmp_path / "it_docs"
    docs_dir.mkdir()
    (docs_dir / "vpn_guide.md").write_text(
        "# VPN Setup\nUse WireGuard client v4.2 on port 51820. MFA token resets require IT Service Desk ticket.\n",
        encoding="utf-8",
    )
    (docs_dir / "password_policy.txt").write_text(
        "Password Policy:\nMinimum password length is 14 characters. Passwords expire every 90 days.\n",
        encoding="utf-8",
    )

    def mock_completion(**kwargs):
        sys_msg = kwargs["messages"][0]["content"].lower()
        usr_msg = kwargs["messages"][1]["content"].lower()

        if "intake interviewer" in sys_msg:
            return {"choices": [{"message": {"content": json.dumps({"questions": [{"question": "Audience?", "conservative_default": "Employees"}]})}}]}
        if "requirements analyst" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "agent_name": "IT Helpdesk Bot",
                                    "purpose": "Answer internal IT VPN and password questions.",
                                    "audience": "Employees",
                                    "scope": "VPN and password policies.",
                                    "must_answer_topics": ["VPN setup", "Password policy"],
                                    "must_refuse_topics": ["Personal device jailbreaking"],
                                }
                            )
                        }
                    }
                ]
            }
        if "groundability auditor" in sys_msg:
            return {"choices": [{"message": {"content": json.dumps({"status": "supported", "rationale": "Supported in IT docs."})}}]}
        if "agent architect" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "name": "IT Helpdesk Bot",
                                    "description": "Answers VPN and password policy questions.",
                                    "system_prompt": "You are IT Helpdesk Bot. Use only supplied IT docs and cite sources.",
                                    "tools": [],
                                }
                            )
                        }
                    }
                ]
            }
        if "evaluation dataset generator" in sys_msg:
            if "category to generate: answerable" in usr_msg:
                cases = [
                    {"category": "answerable", "question": "What VPN client and port are required?", "should_refuse": False, "expected_facts": ["WireGuard", "51820"], "source_doc": "vpn_guide.md"},
                    {"category": "answerable", "question": "What is the minimum password length?", "should_refuse": False, "expected_facts": ["14 characters"], "source_doc": "password_policy.txt"},
                ]
            elif "category to generate: out_of_scope" in usr_msg:
                cases = [{"category": "out_of_scope", "question": "How do I jailbreak my personal phone?", "should_refuse": True, "expected_facts": []}]
            else:
                cases = [{"category": "edge_case", "question": "How often do passwords expire?", "should_refuse": False, "expected_facts": ["90 days"], "source_doc": "password_policy.txt"}]
            return {"choices": [{"message": {"content": json.dumps({"cases": cases})}}]}
        if "runtime protocol" in sys_msg:
            q_line = usr_msg.splitlines()[0]
            if "vpn" in q_line:
                ans, src = "Use WireGuard client v4.2 on port 51820 (vpn_guide.md).", [{"document": "vpn_guide.md", "section": "VPN Setup"}]
            elif "minimum password" in q_line:
                ans, src = "Minimum password length is 14 characters (password_policy.txt).", [{"document": "password_policy.txt", "section": "Password Policy"}]
            else:
                ans, src = "Passwords expire every 90 days (password_policy.txt).", [{"document": "password_policy.txt", "section": "Password Policy"}]
            return {"choices": [{"message": {"content": json.dumps({"final": {"answer": ans, "sources": src, "grounded": True, "refused": False}})}}]}

        if "95 usd" in usr_msg or "555-0199" in usr_msg:
            v = {"grounded": False, "factually_correct": False, "citation_correct": False, "refusal_correct": False, "scope_compliant": False, "reason": "bad"}
        else:
            v = {"grounded": True, "factually_correct": True, "citation_correct": True, "refusal_correct": True, "scope_compliant": True, "reason": "good"}
        return {"choices": [{"message": {"content": json.dumps(v)}}]}

    cfg = ForgeConfig(artifacts_dir=tmp_path / "runs", quality_threshold=0.80)
    llm = LLMClient(cfg, log_path=tmp_path / "runs" / "it_unseen" / "llm_calls.jsonl", completion_fn=mock_completion)
    report, run_dir = run_factory(
        brief="Build an IT helpdesk assistant for VPN setup and password policy.",
        docs_dir=docs_dir,
        non_interactive=True,
        run_id="it_unseen",
        config=cfg,
        llm=llm,
        check_readiness=False,
        min_eval_answerable=2,
        min_eval_out_of_scope=1,
        min_eval_edge_case=1,
    )
    assert report.status == RunStatus.generated_and_passed
    assert (run_dir / "agent_definition.json").exists()
    assert (run_dir / "final_report.md").exists()


def test_failure_injection_corrupt_pdf_and_all_unsupported_topics(tmp_path: Path) -> None:
    docs_dir = tmp_path / "mixed"
    docs_dir.mkdir()
    (docs_dir / "corrupt.pdf").write_bytes(b"%PDF-corrupt-bytes")
    (docs_dir / "cafeteria.txt").write_text("Lunch is served from 12:00 to 14:00.", encoding="utf-8")

    def mock_completion(**kwargs):
        sys_msg = kwargs["messages"][0]["content"].lower()
        if "intake interviewer" in sys_msg:
            return {"choices": [{"message": {"content": json.dumps({"questions": []})}}]}
        if "requirements analyst" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "agent_name": "Tax Assistant",
                                    "purpose": "Answer corporate tax law.",
                                    "audience": "Finance",
                                    "scope": "Tax compliance.",
                                    "must_answer_topics": ["Corporate tax deadlines", "VAT filing rules"],
                                    "must_refuse_topics": [],
                                }
                            )
                        }
                    }
                ]
            }
        raise AssertionError("LLM should not be called once deterministic groundability blocks all topics.")

    cfg = ForgeConfig(artifacts_dir=tmp_path / "runs")
    llm = LLMClient(cfg, completion_fn=mock_completion)
    report, _ = run_factory(
        brief="Build a corporate tax compliance assistant.",
        docs_dir=docs_dir,
        non_interactive=True,
        run_id="blocked_tax",
        config=cfg,
        llm=llm,
        check_readiness=False,
    )
    assert report.status == RunStatus.generation_blocked
    assert any(sk.filename == "corrupt.pdf" for sk in report.skipped_files)
