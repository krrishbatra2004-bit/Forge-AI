"""
ForgeAI — Autonomous Agent Factory
"Describe it. Build it. Test it. Ship it."
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import streamlit as st

from forgeai.config import load_config
from ui.style import FORGE_CSS

st.set_page_config(
    page_title="ForgeAI — Agent Factory",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Sync Streamlit Cloud secrets into os.environ when deployed
try:
    for _k, _v in st.secrets.items():
        if isinstance(_v, str) and _k not in os.environ:
            os.environ[_k] = _v
except Exception:
    pass

st.markdown(FORGE_CSS, unsafe_allow_html=True)

cfg = load_config()
runs_root = cfg.artifacts_dir

with st.sidebar:
    st.markdown(
        """
        <div class="forge-brand">
            <h1>ForgeAI</h1>
            <p>Describe it. Build it. Test it. Ship it.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.markdown("---")

    page = st.radio(
        "Navigation",
        [
            "Dashboard",
            "New Agent",
            "Pipeline View",
            "Agent Workspace",
            "Evaluation Dashboard",
            "Chat",
        ],
        label_visibility="collapsed",
    )

    st.markdown("---")

    with st.expander("Configuration", expanded=False):
        summary = cfg.safe_summary()
        st.caption(f"Generator: `{summary['generator_model']}`")
        st.caption(f"Answerer: `{summary['answerer_model']}`")
        st.caption(f"Judge: `{summary['judge_model']}`")
        keys = summary.get("configured_keys", {})
        active_keys = [k.upper() for k, v in keys.items() if v]
        st.caption(f"Keys: {', '.join(active_keys) or 'None'}")

    st.caption("ForgeAI v0.1.0")

if page == "Dashboard":
    st.markdown("# Dashboard")
    st.caption("Factory overview and recent runs")
    from ui.views.dashboard import render
    render(runs_root)

elif page == "New Agent":
    st.markdown("# New Agent")
    st.caption("Describe your agent, attach documents, and run the factory pipeline")
    from ui.views.create_agent import render
    render(runs_root, cfg)

elif page == "Pipeline View":
    st.markdown("# Factory Pipeline View")
    st.caption("Stage-by-stage execution status and artifacts")
    from ui.views.pipeline import render
    render(runs_root)

elif page == "Agent Workspace":
    st.markdown("# Agent Workspace")
    st.caption("Inspect requirements, knowledge sources, prompts, evals, and chat")
    from ui.views.workspace import render
    render(runs_root, cfg)

elif page == "Evaluation Dashboard":
    st.markdown("# Evaluation Dashboard")
    st.caption("Baseline vs final scorecards, failure distribution, and failing cases")
    from ui.views.eval_dashboard import render
    render(runs_root)

elif page == "Chat":
    st.markdown("# Chat with Agent")
    st.caption("Interactive groundedness and citation testing")
    from ui.views.chat import render
    render(runs_root, cfg)
