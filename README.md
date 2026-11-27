# ForgeAI — Autonomous Agent Factory

ForgeAI takes **(a) a one-paragraph brief** and **(b) a folder of documents**, and autonomously interviews the requester, verifies document groundability, generates a declarative agent definition with justified tools, synthesizes & deterministically validates a frozen evaluation suite, runs a hybrid deterministic + LLM judge, applies targeted critic–optimizer fixes with rollback, and ships an honest quality report alongside a generic chat runner.

---

## Quickstart & Installation

Requires **Python 3.11+**.

```powershell
# 1. Create virtual environment and install dependencies
uv venv --system-site-packages
uv pip install -e ".[ui,dev]"

# 2. Configure environment
Copy-Item .env.example .env
```

---

## Model Configuration (`.env`)

ForgeAI configures **Generator**, **Answerer** (runtime agent), and **Judge** models independently via environment variables (no secrets are ever logged).

### Option A: Local-First Ollama (Zero API Keys)
```powershell
winget install Ollama.Ollama
ollama pull qwen2.5:3b
ollama pull llama3.1:8b
```
```env
FORGEAI_GENERATOR_MODEL=ollama/qwen2.5:3b
FORGEAI_ANSWERER_MODEL=ollama/qwen2.5:3b
FORGEAI_JUDGE_MODEL=ollama/llama3.1:8b
OLLAMA_API_BASE=http://localhost:11434
```

### Option B: Hosted / Hybrid (Groq + Local Ollama)
```env
FORGEAI_GENERATOR_MODEL=groq/qwen/qwen3.8-27b
FORGEAI_ANSWERER_MODEL=ollama/qwen2.5:3b
FORGEAI_JUDGE_MODEL=groq/qwen/qwen3.8-27b
GROQ_API_KEY=gsk_your_key_here
```

Verify readiness (prints config summary without secrets):
```powershell
.venv\Scripts\python.exe main.py doctor
```

---

## CLI Commands

### 1. Run Factory Pipeline (Unattended or Interactive)
```powershell
# Unattended mode (used for automated review)
.venv\Scripts\python.exe main.py factory `
  --brief "I need an assistant that answers..." `
  --docs path\to\docs `
  --non-interactive `
  --max-minutes 20 `
  --max-llm-calls 300

# Interactive clarification dialogue (max 5 questions)
.venv\Scripts\python.exe main.py factory --brief "..." --docs path\to\docs --interactive
```

### 2. Generic Chat Runner
Loads any `agent_definition.json` with zero dependency on demo artifacts:
```powershell
# Interactive REPL
.venv\Scripts\python.exe main.py chat --definition artifacts\runs\demo_hr_assistant_v2\agent_definition.json

# Single-question JSON mode for scripting
.venv\Scripts\python.exe main.py chat `
  --definition artifacts\runs\demo_ship_spares_v4\agent_definition.json `
  -q "Look up part ME-101 in spares_catalogue.csv and calculate the cost of 10 units."
```

### 3. Run Test Suite
```powershell
.venv\Scripts\python.exe -m pytest -v
```

### 4. Launch Streamlit UI
```powershell
.venv\Scripts\streamlit.exe run ui\app.py
```

---

## Architecture Overview

1. **Ingestion & Retrieval (`forgeai/ingestion.py`)**:
   - Parsers for PDF (`pypdf`, preserves 1-based `page`), DOCX (`python-docx`, preserves `section` & tables), CSV (`pandas`, preserves 1-based `row_id`), and MD/TXT (preserves headings). Corrupt, empty, scanned, or unsupported files are skipped with logged warnings.
   - Retrieval uses `BM25Okapi` with negative-IDF clamping and per-query normalized scoring weighted by content-term coverage (`[0.0, 1.0]`), making `similarity_threshold` meaningful without absolute BM25 score cutoffs. Optional `sentence-transformers` hybrid mode falls back cleanly to BM25 when absent.
2. **Intake & Groundability Guard (`forgeai/intake.py`)**:
   - Enforces a hard cap of `5` clarifying questions in code + Pydantic validator.
   - Evaluates each `must_answer_topics` entry via retrieval + deterministic relevance floor (`0.15`) + LLM check. Unsupported topics are moved to `must_refuse_topics` and `limitations`; if nothing is supported, generation stops with `generation_blocked`.
3. **Tool Registry & Agent Generator (`forgeai/tools.py`, `forgeai/generator.py`)**:
   - Four sandboxed tools: `csv_lookup` (path-traversal blocked inside `input/`), `calculator` (AST whitelist, no `eval`/`exec`, blocks huge exponents), `public_http_api` (Open-Meteo only), and `current_date` (configured `ZoneInfo`).
   - Deterministic post-check rejects any tool not justified by the brief, requirements, and ingested file types.
   - System prompts wrap passages in `<untrusted_passage ...>` delimiters to defend against prompt injection.
4. **Eval Generator & Hybrid Judge (`forgeai/eval_gen.py`, `forgeai/judge.py`)**:
   - Generates `>=20` cases (`>=10` answerable, `>=5` out-of-scope, `>=5` edge cases), validates expected facts (normalized/fuzzy + exact numbers) and out-of-scope non-support, deduplicates, splits a ~25% stratified holdout, and freezes with SHA-256 `eval_hash`.
   - Hybrid scoring runs deterministic citation/fact/number/refusal checks first, then `temperature=0.0` LLM judge with per-case shuffled evidence and hidden model identity, plus 4-case synthetic calibration.
5. **Critic–Optimizer & Honest Reporting (`forgeai/optimizer.py`, `forgeai/reporter.py`)**:
   - Classifies failures (`retrieval_miss`, `prompt_defect`, `hallucination`, `wrong_refusal`, `over_answer`, `eval_error`) using retrieval traces + judge, applies whitelisted component-scoped fixes (max 3 iterations), rolls back on non-improvement, new `over_answer` failures, or incomplete evaluations (`<80%` evaluated), and emits `final_report.{json,md}` strictly from saved artifacts.

---

## Committed Demo Runs

| Demo | Run Folder | Tools | Eval Set | Baseline -> Final | Status |
|---|---|---|---|---|---|
| HR Policy Assistant | [demo_hr_assistant_v2](file:///c:/Users/krris/OneDrive%20-%20UPES/SEM-7/Projects/Ocean-AI_ForgeAI/artifacts/runs/demo_hr_assistant_v2/final_report.md) | `(None)` | 20 cases (10/5/5) | 90.0% -> 90.0% (Iter 1 rolled back) | `generated_and_passed` |
| Ship-Spares Procurement | [demo_ship_spares_v4](file:///c:/Users/krris/OneDrive%20-%20UPES/SEM-7/Projects/Ocean-AI_ForgeAI/artifacts/runs/demo_ship_spares_v4/final_report.md) | `csv_lookup`, `calculator` | 20 cases (10/5/5) | 50.0% -> 50.0% (Iter 1 rolled back) | `generated_below_threshold` |

---

## Known Limitations & Future Work

- **Small-model tool-step reliability**: 3B local models (`qwen2.5:3b`) occasionally repeat `csv_lookup` calls or exceed the 4-step tool budget on multi-document procurement queries (`demo_ship_spares_v4` scored 50.0%, honestly reported).
- **BM25 lexical matching**: Purely lexical BM25 can miss synonymous phrasing when `sentence-transformers` is not installed.
- **Future Work**: Prompt tournament across candidate system prompts, regression mode when source docs change, and human-in-the-loop requirement checkpointing in the Streamlit UI.
