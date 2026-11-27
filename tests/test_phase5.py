"""Phase 5 unit & CLI tests: generic chat runner, tool protocol loop, abstention, and injection safety."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from forgeai.config import ForgeConfig
from forgeai.llm import LLMClient
from forgeai.runtime import AgentRunner
from forgeai.schemas import AgentDefinition, RetrievalConfig, ToolAttachment
from main import app


def test_chat_runner_tool_loop_and_citations(tmp_path: Path) -> None:
    docs_dir = tmp_path / "input"
    docs_dir.mkdir()
    (docs_dir / "parts.csv").write_text(
        "part_no,description,price\n"
        "SP-101,Valve,120.0\n",
        encoding="utf-8",
    )
    defn = AgentDefinition(
        agent_id="buyer-v1",
        name="Buyer Helper",
        description="Looks up parts and computes totals.",
        system_prompt="You are Buyer Helper. Use only supplied knowledge and attached tools.",
        knowledge_sources=["parts.csv"],
        retrieval_config=RetrievalConfig(chunk_size=300, overlap=0, top_k=3, similarity_threshold=0.1),
        tools=[
            ToolAttachment(name="csv_lookup", reason="Query parts CSV."),
            ToolAttachment(name="calculator", reason="Compute order total."),
        ],
        scope="Parts lookup and pricing.",
    )

    step_calls = 0

    def mock_completion(**kwargs):
        nonlocal step_calls
        step_calls += 1
        if step_calls == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "tool": "csv_lookup",
                                    "args": {
                                        "file": "parts.csv",
                                        "filters": [{"column": "part_no", "op": "equals", "value": "SP-101"}],
                                    },
                                }
                            )
                        }
                    }
                ]
            }
        if step_calls == 2:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"tool": "calculator", "args": {"expression": "120.0 * 3"}}
                            )
                        }
                    }
                ]
            }
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "final": {
                                    "answer": "3 units of SP-101 Valve cost 360.0.",
                                    "sources": [{"document": "parts.csv", "row": 1}],
                                    "grounded": True,
                                    "refused": False,
                                }
                            }
                        )
                    }
                }
            ]
        }

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    runner = AgentRunner(definition=defn, docs_dir=docs_dir, llm=llm)
    resp = runner.answer("What is the total cost for 3 units of SP-101?")
    assert resp.grounded is True
    assert resp.refused is False
    assert "360" in resp.answer
    assert any(s.document == "parts.csv" and s.row == 1 for s in resp.sources)
    assert len(resp.tool_calls_made) == 2


def test_chat_runner_abstains_deterministically_when_no_evidence_and_no_tools(tmp_path: Path) -> None:
    docs_dir = tmp_path / "input"
    docs_dir.mkdir()
    (docs_dir / "policy.md").write_text("# Leave\nAnnual leave is 20 days.", encoding="utf-8")

    defn = AgentDefinition(
        agent_id="policy-v1",
        name="Policy Helper",
        description="Answers leave policy.",
        system_prompt="You are Policy Helper. Use only supplied knowledge.",
        knowledge_sources=["policy.md"],
        retrieval_config=RetrievalConfig(similarity_threshold=0.25),
        tools=[],
        scope="Leave policy only.",
    )

    def fail_if_called(**kwargs):
        raise AssertionError("LLM must not be called when no passages meet threshold and no tools exist.")

    llm = LLMClient(ForgeConfig(), completion_fn=fail_if_called)
    runner = AgentRunner(definition=defn, docs_dir=docs_dir, llm=llm)
    resp = runner.answer("What is the weather in Tokyo?")
    assert resp.refused is True
    assert resp.grounded is False
    assert resp.sources == []


def test_chat_runner_blocks_unattached_tool_calls(tmp_path: Path) -> None:
    docs_dir = tmp_path / "input"
    docs_dir.mkdir()
    (docs_dir / "policy.md").write_text("# Leave\nAnnual leave is 20 days.", encoding="utf-8")

    defn = AgentDefinition(
        agent_id="policy-v1",
        name="Policy Helper",
        description="Answers leave policy.",
        system_prompt="You are Policy Helper.",
        knowledge_sources=["policy.md"],
        retrieval_config=RetrievalConfig(similarity_threshold=0.1),
        tools=[],  # No tools attached
        scope="Leave policy.",
    )

    calls = 0

    def mock_completion(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Model tries to call an unattached tool
            return {"choices": [{"message": {"content": '{"tool": "calculator", "args": {"expression": "2+2"}}'}}]}
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "final": {
                                    "answer": "Annual leave is 20 days.",
                                    "sources": [{"document": "policy.md", "section": "Leave"}],
                                    "grounded": True,
                                    "refused": False,
                                }
                            }
                        )
                    }
                }
            ]
        }

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    runner = AgentRunner(definition=defn, docs_dir=docs_dir, llm=llm)
    # Wait: since tools=[] and query matches "Annual leave", hits exist -> enters loop
    resp = runner.answer("How many annual leave days?")
    assert resp.grounded is True
    # Verify calculator was never executed (no tool_calls_made because tools=[]? Wait: if it tried, tool_calls_made logs ok=False)
    # Since tools=[] in defn, step 1 executes execute_tool with allowed_tools=set() -> ok=False!
    assert resp.tool_calls_made[0]["ok"] is False
    assert "not attached" in resp.tool_calls_made[0]["error"]


def test_cli_chat_missing_definition_exits_cleanly(tmp_path: Path) -> None:
    cli = CliRunner()
    res = cli.invoke(app, ["chat", "--definition", str(tmp_path / "missing.json"), "-q", "hi"])
    assert res.exit_code != 0
    assert "not found" in res.output.lower()
