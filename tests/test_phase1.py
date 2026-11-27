"""Phase 1 unit tests: config, schemas, JSON repair, LLM client retries, budgets, and logging."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from forgeai.config import ForgeConfig, check_model_readiness, load_config, redact_secrets
from forgeai.llm import (
    BudgetTracker,
    LLMBudgetExceededError,
    LLMClient,
    LLMTimeoutError,
    LLMValidationError,
    extract_json_text,
    light_repair_json,
)
from forgeai.schemas import ClarificationQA, RequirementsDoc
from forgeai.utils import generate_run_id, normalize_text


class _SampleOut(BaseModel):
    answer: str = Field(..., min_length=1)
    score: int = Field(..., ge=0, le=10)


def test_config_never_leaks_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySuperSecretValue123456")
    monkeypatch.setenv("FORGEAI_GENERATOR_MODEL", "gemini/gemini-2.0-flash")
    monkeypatch.setenv("FORGEAI_ANSWERER_MODEL", "ollama/qwen2.5:3b")
    monkeypatch.setenv("FORGEAI_JUDGE_MODEL", "ollama/llama3.1:8b")

    cfg = load_config(artifacts_dir=tmp_path)
    summary_str = json.dumps(cfg.safe_summary())
    assert "AIzaSySuperSecretValue123456" not in summary_str
    assert cfg.safe_summary()["configured_keys"]["gemini"] is True
    assert cfg.generator_model == "gemini/gemini-2.0-flash"
    assert cfg.answerer_model == "ollama/qwen2.5:3b"
    assert cfg.judge_model == "ollama/llama3.1:8b"

    redacted = redact_secrets("Error using key AIzaSySuperSecretValue123456 and Bearer tok_abcdefghij")
    assert "AIzaSySuperSecretValue123456" not in redacted
    assert "tok_abcdefghij" not in redacted
    assert "[REDACTED]" in redacted


def test_check_model_readiness_detects_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    cfg = ForgeConfig(
        generator_model="gemini/gemini-2.0-flash",
        answerer_model="groq/llama-3.1-8b-instant",
        judge_model="ollama/llama3.1:8b",
        ollama_api_base="http://127.0.0.1:19999",  # unreachable port
    )
    errs = check_model_readiness(cfg, check_ollama_http=True)
    assert any("GEMINI_API_KEY" in e for e in errs)
    assert any("GROQ_API_KEY" in e for e in errs)
    assert any("unreachable" in e.lower() for e in errs)


def test_requirements_five_question_hard_cap() -> None:
    qas = [ClarificationQA(question=f"Q{i}?", answer=f"A{i}") for i in range(6)]
    with pytest.raises(ValueError, match="cannot exceed 5"):
        RequirementsDoc(
            agent_name="TestBot",
            purpose="Answer policy questions",
            audience="Staff",
            scope="HR policies",
            clarifications=qas,
        )
    ok = RequirementsDoc(
        agent_name="TestBot",
        purpose="Answer policy questions",
        audience="Staff",
        scope="HR policies",
        clarifications=qas[:5],
    )
    assert len(ok.clarifications) == 5


def test_extract_and_light_repair_json() -> None:
    raw = """<think>let me think carefully</think>
    Here is the output:
    ```json
    {
      "answer": "hello",
      "score": 8,
    }
    ```
    """
    repaired = light_repair_json(raw)
    data = json.loads(repaired)
    assert data == {"answer": "hello", "score": 8}

    raw_py = '{"answer": "ok", "ok": True, "missing": None}'
    assert json.loads(light_repair_json(raw_py)) == {"answer": "ok", "ok": True, "missing": None}
    assert extract_json_text('prefix {"a": {"b": 1}} suffix') == '{"a": {"b": 1}}'


def test_llm_client_repair_pass_and_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secretkey99999999")
    log_path = tmp_path / "llm_calls.jsonl"
    cfg = ForgeConfig(llm_max_retries=1)
    calls: list[dict] = []

    def mock_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"choices": [{"message": {"content": "not json at all {bad"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        # Repair call
        return {"choices": [{"message": {"content": '{"answer": "fixed", "score": 9}'}}], "usage": {"prompt_tokens": 12, "completion_tokens": 8}}

    client = LLMClient(cfg, log_path=log_path, completion_fn=mock_completion)
    out = client.generate_json(
        role="generator",
        stage="unit_test",
        system_prompt="Return JSON.",
        user_prompt="Say fixed.",
        schema=_SampleOut,
        schema_example='{"answer": "str", "score": 5}',
    )
    assert out.answer == "fixed"
    assert out.score == 9
    assert len(calls) == 2

    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["success"] is True
    assert lines[0]["repair_attempted"] is True
    assert lines[0]["prompt_tokens"] == 22


def test_llm_client_validation_failure_never_accepted(tmp_path: Path) -> None:
    log_path = tmp_path / "llm_calls.jsonl"
    cfg = ForgeConfig(llm_max_retries=1)

    def bad_completion(**kwargs):
        return {"choices": [{"message": {"content": '{"answer": "", "score": 99}'}}]}

    client = LLMClient(cfg, log_path=log_path, completion_fn=bad_completion)
    with pytest.raises(LLMValidationError):
        client.generate_json(
            role="judge",
            stage="judge_test",
            system_prompt="Return JSON.",
            user_prompt="Rate.",
            schema=_SampleOut,
        )
    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert all(not row["success"] for row in lines)


def test_llm_client_timeout_and_secret_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk_verysecretvalue1234")
    log_path = tmp_path / "llm_calls.jsonl"
    cfg = ForgeConfig(llm_max_retries=1, llm_timeout_seconds=5)

    def timeout_completion(**kwargs):
        raise TimeoutError("Timed out using gsk_verysecretvalue1234")

    client = LLMClient(cfg, log_path=log_path, completion_fn=timeout_completion)
    with pytest.raises(LLMTimeoutError):
        client.generate_json(
            role="answerer",
            stage="timeout_test",
            system_prompt="sys",
            user_prompt="usr",
            schema=_SampleOut,
        )
    raw_log = log_path.read_text(encoding="utf-8")
    assert "gsk_verysecretvalue1234" not in raw_log
    assert "[REDACTED]" in raw_log


def test_budget_enforcement() -> None:
    budget_calls = BudgetTracker(max_minutes=10.0, max_llm_calls=2)
    cfg = ForgeConfig(llm_max_retries=0, max_llm_calls=2)

    def ok_completion(**kwargs):
        return {"choices": [{"message": {"content": '{"answer": "ok", "score": 5}'}}]}

    client = LLMClient(cfg, budget=budget_calls, completion_fn=ok_completion)
    client.generate_json("generator", "s1", "sys", "usr", _SampleOut)
    client.generate_json("generator", "s2", "sys", "usr", _SampleOut)
    with pytest.raises(LLMBudgetExceededError):
        client.generate_json("generator", "s3", "sys", "usr", _SampleOut)

    # Wall-clock check
    budget_time = BudgetTracker(max_minutes=0.001, max_llm_calls=10)
    time.sleep(0.08)
    with pytest.raises(LLMBudgetExceededError):
        budget_time.check_budget("wall_clock")


def test_utils_helpers() -> None:
    r1 = generate_run_id("hr demo")
    r2 = generate_run_id("hr demo")
    assert r1 != r2
    assert r1.startswith("hr_demo_")
    assert normalize_text("  Section 2.1: Leave — 20 Days! ") == "section 2.1 leave 20 days"
