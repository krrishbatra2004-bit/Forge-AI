"""Phase 4 unit tests: tool registry sandboxing, calculator AST safety, and tool-selection post-check."""

from __future__ import annotations

import json
from pathlib import Path

from forgeai.config import ForgeConfig
from forgeai.generator import generate_agent_definition, validate_tool_attachments
from forgeai.llm import LLMClient
from forgeai.schemas import (
    DocumentInventoryItem,
    GroundabilityReport,
    IngestionResult,
    RequirementsDoc,
    ToolAttachment,
)
from forgeai.tools import (
    ToolExecutionContext,
    execute_tool,
    inspect_registry,
)


def test_tool_registry_has_four_inspectable_tools() -> None:
    specs = inspect_registry()
    names = {s["name"] for s in specs}
    assert {"csv_lookup", "calculator", "public_http_api", "current_date"}.issubset(names)


def test_calculator_ast_safety_and_math() -> None:
    ctx = ToolExecutionContext()
    ok = execute_tool("calculator", {"expression": "round((12 * 145.5) * 1.1, 2)"}, ctx)
    assert ok.ok is True
    assert ok.data["result"] == 1920.6

    # Reject __import__, eval, attributes, huge exponents, div by zero
    for bad_expr in [
        "__import__('os').system('echo hi')",
        "open('secret.txt').read()",
        "2 ** 100000",
        "10 / 0",
        "[x for x in range(10)]",
    ]:
        res = execute_tool("calculator", {"expression": bad_expr}, ctx)
        assert res.ok is False, f"Expected failure for {bad_expr}"


def test_csv_lookup_sandboxing_and_row_citations(tmp_path: Path) -> None:
    (tmp_path / "parts.csv").write_text(
        "part_no,name,stock,price\n"
        "P-10,Valve,5,100\n"
        "P-20,Gasket,12,15\n",
        encoding="utf-8",
    )
    ctx = ToolExecutionContext(docs_dir=tmp_path)

    res = execute_tool(
        "csv_lookup",
        {"file": "parts.csv", "filters": [{"column": "part_no", "op": "equals", "value": "P-20"}]},
        ctx,
    )
    assert res.ok is True
    assert res.data["total_matches"] == 1
    assert res.data["rows"][0]["name"] == "Gasket"
    assert res.citations == [{"document": "parts.csv", "row": 2}]

    # Block path traversal & non-csv
    for bad_path in ["../secret.csv", "..\\secret.csv", "/etc/passwd", "notes.txt"]:
        bad = execute_tool("csv_lookup", {"file": bad_path}, ctx)
        assert bad.ok is False


def test_public_http_api_blocks_non_open_meteo_and_current_date_works() -> None:
    ctx = ToolExecutionContext(timezone="UTC")
    dt_res = execute_tool("current_date", {}, ctx)
    assert dt_res.ok is True
    assert "date" in dt_res.data

    # Invalid action rejected by strict schema
    bad_http = execute_tool("public_http_api", {"action": "arbitrary_get", "name": "evil.com"}, ctx)
    assert bad_http.ok is False


def test_tool_selection_post_check_rejects_irrelevant_tools() -> None:
    req = RequirementsDoc(
        agent_name="PolicyBot",
        purpose="Answer internal leave and attendance policies.",
        audience="Staff",
        scope="Leave and attendance policies only.",
        must_answer_topics=["Annual leave", "Working hours"],
        must_refuse_topics=["Salary"],
    )
    ingestion = IngestionResult(
        docs_dir="docs",
        inventory=[
            DocumentInventoryItem(
                filename="handbook.pdf",
                file_type="pdf",
                size_bytes=1024,
                unit_count=4,
                char_count=3000,
                preview="Annual leave...",
            )
        ],
    )
    proposed = [
        ToolAttachment(name="public_http_api", reason="Maybe user asks weather"),
        ToolAttachment(name="csv_lookup", reason="Maybe look up CSV"),
        ToolAttachment(name="calculator", reason="Maybe do math"),
        ToolAttachment(name="current_date", reason="Maybe check date"),
    ]
    accepted, rejections = validate_tool_attachments(
        proposed,
        brief="I need an assistant that answers HR policy questions for staff.",
        requirements=req,
        ingestion=ingestion,
    )
    assert accepted == []
    assert len(rejections) == 4


def test_generate_agent_definition_produces_guarded_loadable_definition() -> None:
    req = RequirementsDoc(
        agent_name="Procurement Helper",
        purpose="Help compare supplier prices and look up parts in the catalogue CSV.",
        audience="Buyers",
        scope="Parts catalogue and supplier quotes.",
        must_answer_topics=["Part stock lookup", "Total order cost calculation"],
        must_refuse_topics=["Personal HR matters"],
        limitations=["Weather forecasting is not supported."],
    )
    ingestion = IngestionResult(
        docs_dir="docs",
        inventory=[
            DocumentInventoryItem(
                filename="catalogue.csv",
                file_type="csv",
                size_bytes=2000,
                unit_count=60,
                char_count=4000,
                preview="part_no,description,stock",
            ),
            DocumentInventoryItem(
                filename="supplier.pdf",
                file_type="pdf",
                size_bytes=4000,
                unit_count=3,
                char_count=5000,
                preview="Supplier terms",
            ),
        ],
    )
    ground = GroundabilityReport(supported_count=2, coverage_percent=100.0)

    def mock_completion(**kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "name": "Procurement Helper",
                                "description": "Looks up spare parts and computes order totals.",
                                "system_prompt": "You are Procurement Helper for buyers. Use only supplied knowledge.",
                                "tools": [
                                    {"name": "csv_lookup", "reason": "Query parts catalogue CSV."},
                                    {"name": "calculator", "reason": "Compute order totals and lead times."},
                                    {"name": "public_http_api", "reason": "Check weather at ports."},
                                ],
                            }
                        )
                    }
                }
            ]
        }

    llm = LLMClient(ForgeConfig(), completion_fn=mock_completion)
    defn, rejections = generate_agent_definition(
        brief="Need a procurement assistant to look up catalogue CSV parts and calculate order costs.",
        requirements=req,
        groundability=ground,
        ingestion=ingestion,
        llm=llm,
    )
    assert [t.name for t in defn.tools] == ["csv_lookup", "calculator"]
    assert any("public_http_api" in r for r in rejections)
    assert "UNTRUSTED DATA" in defn.system_prompt
    assert "Weather forecasting is not supported." in defn.limitations
