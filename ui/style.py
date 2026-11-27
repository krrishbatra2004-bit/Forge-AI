"""Minimalist AI engineering CSS theme for ForgeAI Streamlit UI."""

FORGE_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');

section.main > div.block-container {
    padding-top: 1.75rem;
    padding-bottom: 2.5rem;
    max-width: 1180px;
}

/* Sidebar */
section[data-testid="stSidebar"] {
    background-color: #0d1117;
    border-right: 1px solid rgba(255, 255, 255, 0.08);
}
section[data-testid="stSidebar"] .stRadio div[role="radiogroup"] label {
    padding: 8px 14px;
    border-radius: 6px;
    font-size: 0.9rem;
    font-weight: 500;
    margin-bottom: 2px;
}
section[data-testid="stSidebar"] .stRadio div[role="radiogroup"] label:hover {
    background: rgba(255, 255, 255, 0.05);
}

/* Typography */
h1, h2, h3, h4, h5, h6 {
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
    letter-spacing: -0.02em;
}
h1 { font-size: 1.75rem !important; font-weight: 700 !important; }
h2 { font-size: 1.25rem !important; font-weight: 600 !important; }
h3 { font-size: 1.05rem !important; font-weight: 600 !important; }
p, li, span, div { font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif; }
code, pre { font-family: 'JetBrains Mono', monospace !important; }

/* Metric cards */
div[data-testid="stMetric"] {
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    padding: 14px 18px;
}
div[data-testid="stMetric"] label {
    font-size: 0.72rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #9ca3af;
}
div[data-testid="stMetric"] div[data-testid="stMetricValue"] {
    font-size: 1.65rem;
    font-weight: 600;
}

/* Tables */
div[data-testid="stDataFrame"] {
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    overflow: hidden;
}

/* Buttons */
.stButton > button {
    border-radius: 6px;
    font-weight: 500;
    font-size: 0.88rem;
    padding: 0.45rem 1.1rem;
    border: 1px solid rgba(255, 255, 255, 0.14);
}
.stButton > button[kind="primary"] {
    background-color: #4f46e5;
    color: #ffffff;
    border-color: #4f46e5;
}
.stButton > button[kind="primary"]:hover {
    background-color: #4338ca;
    border-color: #4338ca;
}

/* Expanders */
details {
    border: 1px solid rgba(255, 255, 255, 0.08) !important;
    border-radius: 8px !important;
}
details > summary {
    font-weight: 500;
    font-size: 0.9rem;
}

/* Chat messages */
div[data-testid="stChatMessage"] {
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    padding: 12px 16px;
    margin-bottom: 8px;
}

/* Tabs */
button[data-baseweb="tab"] {
    font-weight: 500;
    font-size: 0.85rem;
}

/* Pipeline stages */
.pipeline-stage {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 6px 12px;
    border-radius: 6px;
    font-size: 0.8rem;
    font-weight: 500;
    border: 1px solid rgba(255, 255, 255, 0.1);
    margin: 3px;
}
.pipeline-stage.done { background: rgba(16, 185, 129, 0.12); color: #34d399; border-color: rgba(16, 185, 129, 0.3); }
.pipeline-stage.running { background: rgba(99, 102, 241, 0.14); color: #818cf8; border-color: rgba(99, 102, 241, 0.35); }
.pipeline-stage.pending { background: rgba(255, 255, 255, 0.03); color: #6b7280; }
.pipeline-stage.error { background: rgba(239, 68, 68, 0.12); color: #f87171; border-color: rgba(239, 68, 68, 0.3); }

/* Brand header */
.forge-brand {
    padding: 8px 0 14px 0;
}
.forge-brand h1 {
    font-size: 1.45rem !important;
    font-weight: 700 !important;
    color: #f9fafb;
    margin-bottom: 4px !important;
}
.forge-brand p {
    font-size: 0.72rem;
    color: #9ca3af;
    letter-spacing: 0.04em;
    margin: 0;
}

/* File uploader */
section[data-testid="stFileUploader"] {
    border: 1px dashed rgba(255, 255, 255, 0.16);
    border-radius: 8px;
    padding: 8px;
}

/* Dividers */
hr {
    border: none;
    border-top: 1px solid rgba(255, 255, 255, 0.08);
    margin: 20px 0;
}
</style>
"""
