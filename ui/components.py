"""Shared UI components and helpers for the ForgeAI Streamlit app."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import streamlit as st

from forgeai.schemas import FinalReport, RunStatus


# ── Colour tokens ──────────────────────────────────────────────────────────
STATUS_COLORS: dict[RunStatus, tuple[str, str]] = {
    RunStatus.generated_and_passed: ("#10b981", "PASS"),
    RunStatus.generated_below_threshold: ("#f59e0b", "WARN"),
    RunStatus.generation_blocked: ("#ef4444", "BLOCKED"),
    RunStatus.error: ("#ef4444", "ERR"),
}


def status_badge(status: RunStatus) -> str:
    """Return a coloured HTML badge for a RunStatus."""
    color, _ = STATUS_COLORS.get(status, ("#6b7280", "INFO"))
    label = status.value.replace("_", " ").title()
    return (
        f'<span style="background:{color}18;color:{color};border:1px solid {color}40;'
        f'padding:3px 10px;border-radius:6px;font-size:0.78rem;font-weight:600;letter-spacing:0.02em">'
        f"{label}</span>"
    )


def metric_card(label: str, value: str, delta: str | None = None, color: str = "#6366f1") -> None:
    """Render a minimal metric tile."""
    delta_html = ""
    if delta is not None:
        delta_color = "#10b981" if delta.startswith("+") or delta.startswith("↑") else "#ef4444"
        delta_html = f'<div style="font-size:0.75rem;color:{delta_color};margin-top:2px">{delta}</div>'
    st.markdown(
        f"""
        <div style="background:#ffffff08;border:1px solid #ffffff12;border-radius:12px;
                     padding:20px 24px;text-align:center">
            <div style="font-size:0.78rem;color:#9ca3af;text-transform:uppercase;
                         letter-spacing:0.08em;margin-bottom:6px">{label}</div>
            <div style="font-size:1.9rem;font-weight:700;color:{color};line-height:1.1">{value}</div>
            {delta_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


def section_header(title: str, subtitle: str = "") -> None:
    sub_html = f'<span style="font-size:0.85rem;color:#9ca3af;margin-left:12px">{subtitle}</span>' if subtitle else ""
    st.markdown(
        f'<h3 style="margin:28px 0 12px 0;font-weight:600;letter-spacing:-0.01em">'
        f'{title}{sub_html}</h3>',
        unsafe_allow_html=True,
    )


def pct(val: float | None) -> str:
    return f"{val:.1%}" if val is not None else "N/A"


def load_runs(runs_root: Path) -> list[tuple[str, Path, FinalReport]]:
    """Discover all completed factory runs from the artifacts directory."""
    items: list[tuple[str, Path, FinalReport]] = []
    if not runs_root.exists():
        return items
    for sub in sorted(runs_root.iterdir(), reverse=True):
        rep_path = sub / "final_report.json"
        if sub.is_dir() and rep_path.exists():
            try:
                rep = FinalReport.model_validate(json.loads(rep_path.read_text(encoding="utf-8")))
                items.append((sub.name, sub, rep))
            except Exception:
                continue
    return items


def safe_json(obj: Any) -> Any:
    """Convert a Pydantic model or dict to JSON-safe dict."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    return obj
