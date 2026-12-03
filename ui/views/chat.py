"""ForgeAI Chat Interface — functional chat with any generated agent."""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

from forgeai.schemas import AgentDefinition


def render_citations(citations: list[dict]) -> None:
    """Render citations in a clean, readable format."""
    if not citations:
        return
    parts = []
    for c in citations:
        doc = c.get("document", "?")
        loc = ""
        if c.get("page") is not None:
            loc = f"p.{c['page']}"
        elif c.get("row") is not None:
            loc = f"row {c['row']}"
        elif c.get("section"):
            loc = c["section"]
        parts.append(f"`{doc}`{f' ({loc})' if loc else ''}")

    st.markdown(
        f'<div style="background:rgba(99,102,241,0.08);border:1px solid rgba(99,102,241,0.25);'
        f'border-radius:6px;padding:8px 12px;font-size:0.82rem;margin-top:8px">'
        f'<strong>Sources:</strong> {" · ".join(parts)}</div>',
        unsafe_allow_html=True,
    )


def _render_status_notices(refused: bool, not_grounded: bool) -> None:
    if refused:
        st.markdown(
            '<div style="background:rgba(239,68,68,0.1);border:1px solid rgba(239,68,68,0.3);'
            'border-radius:6px;padding:8px 12px;font-size:0.82rem;color:#fca5a5;margin-top:8px">'
            '<strong>Refused:</strong> Insufficient supporting evidence or out-of-scope query.'
            '</div>',
            unsafe_allow_html=True,
        )
    elif not_grounded:
        st.markdown(
            '<div style="background:rgba(245,158,11,0.1);border:1px solid rgba(245,158,11,0.3);'
            'border-radius:6px;padding:8px 12px;font-size:0.82rem;color:#fcd34d;margin-top:8px">'
            '<strong>Low Grounding:</strong> Response may lack sufficient supporting evidence.'
            '</div>',
            unsafe_allow_html=True,
        )


def render_chat_panel(chosen_path: Path, run_key: str, cfg, key_prefix: str = "chat") -> None:
    """Reusable chat panel for a specific agent_definition.json."""
    defn = AgentDefinition.model_validate(json.loads(chosen_path.read_text(encoding="utf-8")))

    st.markdown(
        f"<div style='background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);"
        f"border-radius:8px;padding:10px 16px;margin-bottom:14px;display:flex;"
        f"justify-content:space-between;align-items:center'>"
        f"<div><strong>{defn.name}</strong> "
        f"<span style='color:#9ca3af;font-size:0.82rem;margin-left:8px'>"
        f"<code>{defn.agent_id}</code> · v{defn.version} · {defn.retrieval_config.strategy.upper()}"
        f"</span></div>"
        f"<div style='font-size:0.8rem;color:#9ca3af'>Tools: "
        f"{', '.join(t.name for t in defn.tools) if defn.tools else 'None'}</div>"
        f"</div>",
        unsafe_allow_html=True,
    )

    hist_key = f"{key_prefix}_messages"
    agent_key = f"{key_prefix}_agent_id"
    if hist_key not in st.session_state:
        st.session_state[hist_key] = []
    if agent_key not in st.session_state:
        st.session_state[agent_key] = None

    if st.session_state[agent_key] != run_key:
        st.session_state[hist_key] = []
        st.session_state[agent_key] = run_key

    for msg in st.session_state[hist_key]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg.get("error"):
                st.error(f"Runtime Error: {msg['error']}")
            if msg.get("citations"):
                render_citations(msg["citations"])
            if not msg.get("error"):
                _render_status_notices(bool(msg.get("refused")), bool(msg.get("not_grounded")))
            if msg.get("tool_calls"):
                with st.expander("Tool Calls", expanded=False):
                    for tc in msg["tool_calls"]:
                        label = "OK" if tc.get("ok") else "ERR"
                        st.markdown(f"[{label}] `{tc.get('tool', '?')}` — args: `{tc.get('args', {})}`")
                        if tc.get("error"):
                            st.caption(f"Error: {tc['error']}")

    if prompt := st.chat_input("Ask the agent a question...", key=f"{key_prefix}_input"):
        st.session_state[hist_key].append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        with st.chat_message("assistant"):
            with st.spinner("Running agent..."):
                try:
                    from forgeai.runtime import AgentRunner

                    runner = AgentRunner.from_definition_file(chosen_path, config=cfg)
                    resp = runner.answer(prompt)
                    st.markdown(resp.answer)

                    msg_data: dict = {"role": "assistant", "content": resp.answer}
                    if resp.error:
                        st.error(f"Runtime Error: {resp.error}")
                        msg_data["error"] = resp.error
                    if resp.sources:
                        cits = [s.model_dump() for s in resp.sources]
                        render_citations(cits)
                        msg_data["citations"] = cits

                    not_grounded = not resp.grounded and not resp.refused
                    if not resp.error:
                        _render_status_notices(resp.refused, not_grounded)
                    if resp.refused:
                        msg_data["refused"] = True
                    if not_grounded:
                        msg_data["not_grounded"] = True

                    if resp.tool_calls_made:
                        with st.expander("Tool Calls", expanded=False):
                            for tc in resp.tool_calls_made:
                                label = "OK" if tc.get("ok") else "ERR"
                                st.markdown(f"[{label}] `{tc.get('tool', '?')}` — args: `{tc.get('args', {})}`")
                                if tc.get("error"):
                                    st.caption(f"Error: {tc['error']}")
                        msg_data["tool_calls"] = resp.tool_calls_made

                    st.session_state[hist_key].append(msg_data)
                except Exception as exc:
                    error_msg = f"Error: {type(exc).__name__}: {exc}"
                    st.error(error_msg)
                    st.session_state[hist_key].append({"role": "assistant", "content": error_msg})

    if st.session_state[hist_key]:
        if st.button("Clear Conversation", key=f"{key_prefix}_clear"):
            st.session_state[hist_key] = []
            st.rerun()


def render(runs_root: Path, cfg) -> None:
    def_files: list[tuple[str, Path]] = []
    if runs_root.exists():
        for sub in sorted(runs_root.iterdir(), reverse=True):
            def_path = sub / "agent_definition.json"
            if def_path.exists():
                def_files.append((sub.name, def_path))

    if not def_files:
        st.info("No agents available for chat. Create one first.")
        return

    selected_run = st.selectbox(
        "Select Agent",
        [name for name, _ in def_files],
    )
    chosen_path = next(p for name, p in def_files if name == selected_run)
    render_chat_panel(chosen_path, selected_run, cfg, key_prefix="main_chat")
