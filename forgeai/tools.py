"""Phase 4: Centralized, inspectable tool registry with strict sandboxing and validation."""

from __future__ import annotations

import ast
import math
import operator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ToolExecutionContext(BaseModel):
    """Execution sandbox context passed to tools at runtime."""

    docs_dir: Path | None = None
    timezone: str = "UTC"
    http_timeout_seconds: float = 8.0


class ToolResult(BaseModel):
    """Standardized tool execution result."""

    tool: str
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


# ---------------------------------------------------------------------------
# 1. csv_lookup
# ---------------------------------------------------------------------------


class CsvFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str = Field(..., min_length=1)
    op: str = Field(default="contains", pattern="^(equals|contains)$")
    value: str = Field(...)


class CsvLookupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: str = Field(..., min_length=1, description="CSV filename inside the run's input folder.")
    filters: list[CsvFilter] = Field(default_factory=list)
    limit: int = Field(default=10, ge=1, le=25)


class CsvLookupOutput(BaseModel):
    file: str
    total_matches: int
    rows: list[dict[str, Any]]


def _resolve_safe_csv(docs_dir: Path | None, rel_file: str) -> Path:
    if docs_dir is None:
        raise ValueError("No documents directory configured for csv_lookup.")
    if Path(rel_file).is_absolute() or ".." in Path(rel_file).parts:
        raise PermissionError(f"Path traversal blocked: '{rel_file}'")
    base = docs_dir.resolve()
    target = (base / rel_file).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise PermissionError(f"Path escapes documents folder: '{rel_file}'") from exc
    if target.suffix.lower() != ".csv":
        raise ValueError(f"csv_lookup only supports .csv files, got '{target.suffix}'.")
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"CSV file not found: '{rel_file}'")
    return target


def run_csv_lookup(args: CsvLookupInput, ctx: ToolExecutionContext) -> ToolResult:
    target = _resolve_safe_csv(ctx.docs_dir, args.file)
    df = pd.read_csv(target, dtype=str, keep_default_na=False)
    df["_row_id"] = [i + 1 for i in range(len(df))]

    mask = pd.Series([True] * len(df), index=df.index)
    for flt in args.filters:
        # Match column case-insensitively if exact match missing
        col_map = {c.lower(): c for c in df.columns if c != "_row_id"}
        col = flt.column if flt.column in df.columns else col_map.get(flt.column.lower())
        if not col:
            raise ValueError(f"Column '{flt.column}' not found in '{args.file}'. Available: {list(col_map.values())}")
        series = df[col].astype(str)
        if flt.op == "equals":
            mask &= series.str.strip().str.lower() == flt.value.strip().lower()
        else:
            mask &= series.str.lower().str.contains(flt.value.strip().lower(), regex=False, na=False)

    matched = df[mask]
    total_matches = int(len(matched))
    subset = matched.head(args.limit)
    rows: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    for _, r in subset.iterrows():
        row_id = int(r["_row_id"])
        rec = {k: v for k, v in r.items() if k != "_row_id"}
        rec["row_id"] = row_id
        rows.append(rec)
        citations.append({"document": args.file, "row": row_id})

    out = CsvLookupOutput(file=args.file, total_matches=total_matches, rows=rows)
    return ToolResult(tool="csv_lookup", ok=True, data=out.model_dump(), citations=citations)


# ---------------------------------------------------------------------------
# 2. calculator (AST whitelist, no eval/exec)
# ---------------------------------------------------------------------------


class CalculatorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expression: str = Field(..., min_length=1, max_length=200)


class CalculatorOutput(BaseModel):
    expression: str
    result: float | int


_BIN_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_SAFE_FUNCS: dict[str, Callable[..., float]] = {
    "abs": abs,
    "round": lambda x, n=0: float(round(x, int(n))),
    "min": min,
    "max": max,
    "sqrt": math.sqrt,
    "ceil": math.ceil,
    "floor": math.floor,
}


def _eval_ast_node(node: ast.AST, depth: int = 0) -> float:
    if depth > 25:
        raise ValueError("Expression nesting depth exceeded limit.")
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            val = float(node.value)
            if abs(val) > 1e15:
                raise ValueError("Numeric literal exceeds safe magnitude limit.")
            return val
        raise ValueError(f"Unsupported constant type: {type(node.value).__name__}")
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError(f"Disallowed unary operator: {type(node.op).__name__}")
        return op_fn(_eval_ast_node(node.operand, depth + 1))
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError(f"Disallowed binary operator: {type(node.op).__name__}")
        left = _eval_ast_node(node.left, depth + 1)
        right = _eval_ast_node(node.right, depth + 1)
        if isinstance(node.op, ast.Pow):
            if abs(right) > 100 or (abs(left) > 1e6 and abs(right) > 10):
                raise ValueError("Exponent exceeds safe limit (max |exponent| = 100).")
        if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
            raise ValueError("Division or modulo by zero.")
        res = float(op_fn(left, right))
        if not math.isfinite(res) or abs(res) > 1e18:
            raise ValueError("Arithmetic result overflowed safe bounds.")
        return res
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise ValueError("Only simple whitelisted math function calls are allowed.")
        fn = _SAFE_FUNCS.get(node.func.id)
        if fn is None:
            raise ValueError(f"Function '{node.func.id}' is not whitelisted.")
        if not node.args or len(node.args) > 10:
            raise ValueError("Function argument count out of bounds.")
        eval_args = [_eval_ast_node(a, depth + 1) for a in node.args]
        res = float(fn(*eval_args))
        if not math.isfinite(res):
            raise ValueError("Function result is not finite.")
        return res
    raise ValueError(f"Disallowed AST expression node: {type(node).__name__}")


def run_calculator(args: CalculatorInput, ctx: ToolExecutionContext) -> ToolResult:
    tree = ast.parse(args.expression.strip(), mode="eval")
    val = _eval_ast_node(tree)
    clean_val: float | int = int(val) if val.is_integer() else round(val, 6)
    out = CalculatorOutput(expression=args.expression.strip(), result=clean_val)
    return ToolResult(tool="calculator", ok=True, data=out.model_dump())


# ---------------------------------------------------------------------------
# 3. public_http_api (Open-Meteo only, allowlisted hosts)
# ---------------------------------------------------------------------------


_OPEN_METEO_HOSTS = frozenset({"geocoding-api.open-meteo.com", "api.open-meteo.com"})


class PublicHttpApiInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(..., pattern="^(geocode|forecast)$")
    name: str | None = Field(default=None, max_length=120)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    forecast_days: int = Field(default=3, ge=1, le=7)


class PublicHttpApiOutput(BaseModel):
    action: str
    url: str
    payload: dict[str, Any]


def _validate_open_meteo_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc not in _OPEN_METEO_HOSTS:
        raise PermissionError(f"Host not in Open-Meteo allowlist: '{parsed.netloc}'")


def run_public_http_api(args: PublicHttpApiInput, ctx: ToolExecutionContext) -> ToolResult:
    if args.action == "geocode":
        if not args.name or not args.name.strip():
            raise ValueError("Action 'geocode' requires non-empty 'name'.")
        url = "https://geocoding-api.open-meteo.com/v1/search"
        params: dict[str, Any] = {"name": args.name.strip(), "count": 3, "language": "en", "format": "json"}
    else:
        if args.latitude is None or args.longitude is None:
            raise ValueError("Action 'forecast' requires 'latitude' and 'longitude'.")
        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": args.latitude,
            "longitude": args.longitude,
            "current": "temperature_2m,wind_speed_10m,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
            "forecast_days": args.forecast_days,
            "timezone": "auto",
        }

    _validate_open_meteo_url(url)
    resp = httpx.get(url, params=params, timeout=min(ctx.http_timeout_seconds, 10.0))
    resp.raise_for_status()
    data = resp.json()
    out = PublicHttpApiOutput(action=args.action, url=url, payload=data)
    return ToolResult(tool="public_http_api", ok=True, data=out.model_dump())


# ---------------------------------------------------------------------------
# 4. current_date
# ---------------------------------------------------------------------------


class CurrentDateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timezone: str | None = Field(default=None, max_length=64)


class CurrentDateOutput(BaseModel):
    date: str
    datetime_iso: str
    weekday: str
    timezone: str


def run_current_date(args: CurrentDateInput, ctx: ToolExecutionContext) -> ToolResult:
    tz_name = (args.timezone or ctx.timezone or "UTC").strip()
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    out = CurrentDateOutput(
        date=now.date().isoformat(),
        datetime_iso=now.isoformat(),
        weekday=now.strftime("%A"),
        timezone=tz_name,
    )
    return ToolResult(tool="current_date", ok=True, data=out.model_dump())


# ---------------------------------------------------------------------------
# Centralized Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: type[BaseModel]
    output_schema: type[BaseModel]
    handler: Callable[[Any, ToolExecutionContext], ToolResult]
    example_args: dict[str, Any]

    def execute(self, raw_args: dict[str, Any], ctx: ToolExecutionContext) -> ToolResult:
        try:
            validated = self.input_schema.model_validate(raw_args)
        except ValidationError as exc:
            return ToolResult(tool=self.name, ok=False, error=f"Invalid tool arguments: {exc}")
        try:
            return self.handler(validated, ctx)
        except Exception as exc:
            return ToolResult(tool=self.name, ok=False, error=f"{type(exc).__name__}: {exc}")


TOOL_REGISTRY: dict[str, ToolSpec] = {
    "csv_lookup": ToolSpec(
        name="csv_lookup",
        description=(
            "Query rows from a CSV file inside the run's input folder using column filters "
            "(equals or contains) and return matching rows with row_id citations."
        ),
        input_schema=CsvLookupInput,
        output_schema=CsvLookupOutput,
        handler=run_csv_lookup,
        example_args={
            "file": "catalogue.csv",
            "filters": [{"column": "part_no", "op": "contains", "value": "101"}],
            "limit": 5,
        },
    ),
    "calculator": ToolSpec(
        name="calculator",
        description=(
            "Safely evaluate arithmetic expressions (+, -, *, /, **, %, parentheses, "
            "abs, round, min, max, sqrt, ceil, floor) for totals, markups, or unit math."
        ),
        input_schema=CalculatorInput,
        output_schema=CalculatorOutput,
        handler=run_calculator,
        example_args={"expression": "(12 * 145.0) * 1.1"},
    ),
    "public_http_api": ToolSpec(
        name="public_http_api",
        description=(
            "Query Open-Meteo keyless public weather API ONLY (geocode city names or fetch "
            "weather forecast for latitude/longitude)."
        ),
        input_schema=PublicHttpApiInput,
        output_schema=PublicHttpApiOutput,
        handler=run_public_http_api,
        example_args={"action": "geocode", "name": "Singapore"},
    ),
    "current_date": ToolSpec(
        name="current_date",
        description="Get the current date, weekday, and ISO timestamp in the configured timezone.",
        input_schema=CurrentDateInput,
        output_schema=CurrentDateOutput,
        handler=run_current_date,
        example_args={},
    ),
}


def inspect_registry() -> list[dict[str, Any]]:
    """Return inspectable metadata for all registered tools."""
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.input_schema.model_json_schema(),
            "output_schema": spec.output_schema.model_json_schema(),
            "example_args": spec.example_args,
        }
        for spec in TOOL_REGISTRY.values()
    ]


def execute_tool(
    name: str,
    raw_args: dict[str, Any],
    ctx: ToolExecutionContext,
    allowed_tools: set[str] | None = None,
) -> ToolResult:
    """Execute a registered tool if it exists and is permitted for this agent."""
    if allowed_tools is not None and name not in allowed_tools:
        return ToolResult(
            tool=name,
            ok=False,
            error=f"Tool '{name}' is not attached to this agent.",
        )
    spec = TOOL_REGISTRY.get(name)
    if spec is None:
        return ToolResult(tool=name, ok=False, error=f"Unknown tool '{name}'.")
    return spec.execute(raw_args, ctx)
