"""Environment-driven configuration and model readiness checks (never logs secrets)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class ForgeConfig(BaseModel):
    """Runtime configuration loaded from environment variables."""

    generator_model: str = Field(default="ollama/qwen2.5:3b")
    answerer_model: str = Field(default="ollama/qwen2.5:3b")
    judge_model: str = Field(default="ollama/llama3.1:8b")

    ollama_api_base: str = Field(default="http://localhost:11434")
    openai_api_base: str | None = Field(default=None)

    llm_timeout_seconds: int = Field(default=60, ge=5, le=600)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    max_run_minutes: float = Field(default=20.0, gt=0.1, le=240.0)
    max_llm_calls: int = Field(default=150, ge=1, le=2000)

    quality_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    max_iterations: int = Field(default=3, ge=0, le=3)

    timezone: str = Field(default="UTC")
    artifacts_dir: Path = Field(default=Path("artifacts/runs"))

    def safe_summary(self) -> dict[str, Any]:
        """Return config metadata safe for logging and reports (no secrets)."""
        return {
            "generator_model": self.generator_model,
            "answerer_model": self.answerer_model,
            "judge_model": self.judge_model,
            "same_answerer_and_judge": self.answerer_model == self.judge_model,
            "ollama_api_base": self.ollama_api_base,
            "openai_api_base": self.openai_api_base,
            "llm_timeout_seconds": self.llm_timeout_seconds,
            "llm_max_retries": self.llm_max_retries,
            "max_run_minutes": self.max_run_minutes,
            "max_llm_calls": self.max_llm_calls,
            "quality_threshold": self.quality_threshold,
            "max_iterations": self.max_iterations,
            "timezone": self.timezone,
            "artifacts_dir": str(self.artifacts_dir),
            "configured_keys": {
                "gemini": bool(os.getenv("GEMINI_API_KEY", "").strip()),
                "groq": bool(os.getenv("GROQ_API_KEY", "").strip()),
                "openai": bool(os.getenv("OPENAI_API_KEY", "").strip()),
            },
        }


def load_config(
    env_file: Path | None = None,
    max_minutes: float | None = None,
    max_llm_calls: int | None = None,
    artifacts_dir: Path | None = None,
) -> ForgeConfig:
    """Load ForgeConfig from environment variables with optional CLI overrides."""
    if env_file and env_file.exists():
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    def _int_env(name: str, default: int) -> int:
        val = os.getenv(name, "").strip()
        return int(val) if val else default

    def _float_env(name: str, default: float) -> float:
        val = os.getenv(name, "").strip()
        return float(val) if val else default

    openai_base = os.getenv("OPENAI_API_BASE", "").strip() or None

    return ForgeConfig(
        generator_model=os.getenv("FORGEAI_GENERATOR_MODEL", "ollama/qwen2.5:3b").strip(),
        answerer_model=os.getenv("FORGEAI_ANSWERER_MODEL", "ollama/qwen2.5:3b").strip(),
        judge_model=os.getenv("FORGEAI_JUDGE_MODEL", "ollama/llama3.1:8b").strip(),
        ollama_api_base=os.getenv("OLLAMA_API_BASE", "http://localhost:11434").strip().rstrip("/"),
        openai_api_base=openai_base,
        llm_timeout_seconds=_int_env("FORGEAI_LLM_TIMEOUT_SECONDS", 60),
        llm_max_retries=_int_env("FORGEAI_LLM_MAX_RETRIES", 2),
        max_run_minutes=max_minutes if max_minutes is not None else _float_env("FORGEAI_MAX_RUN_MINUTES", 20.0),
        max_llm_calls=max_llm_calls if max_llm_calls is not None else _int_env("FORGEAI_MAX_LLM_CALLS", 150),
        quality_threshold=_float_env("FORGEAI_QUALITY_THRESHOLD", 0.80),
        max_iterations=_int_env("FORGEAI_MAX_ITERATIONS", 3),
        timezone=os.getenv("FORGEAI_TIMEZONE", "UTC").strip() or "UTC",
        artifacts_dir=artifacts_dir or Path(os.getenv("FORGEAI_ARTIFACTS_DIR", "artifacts/runs").strip()),
    )


_SECRET_ENV_NAMES = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "HUGGINGFACE_API_KEY",
    "HF_TOKEN",
)


def redact_secrets(text: str) -> str:
    """Scrub known API keys and Bearer/sk- tokens from loggable strings."""
    if not text:
        return text
    cleaned = text
    for var in _SECRET_ENV_NAMES:
        secret = os.getenv(var, "").strip()
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(sk-|AIza|gsk_)[A-Za-z0-9_\-]{8,}\b", "[REDACTED]", cleaned)
    return cleaned


def check_model_readiness(config: ForgeConfig, check_ollama_http: bool = True) -> list[str]:
    """Validate credentials and local Ollama reachability for configured models.

    Returns a list of human-readable error strings (empty list means ready).
    """
    errors: list[str] = []
    models = {
        "generator": config.generator_model,
        "answerer": config.answerer_model,
        "judge": config.judge_model,
    }
    ollama_models_checked = False
    available_ollama_tags: set[str] | None = None

    for role, model in models.items():
        if not model:
            errors.append(f"Missing model configuration for role '{role}'.")
            continue
        lower = model.lower()
        if lower.startswith("gemini/") and not os.getenv("GEMINI_API_KEY", "").strip():
            errors.append(f"Role '{role}' uses '{model}', but GEMINI_API_KEY is not set.")
        elif lower.startswith("groq/") and not os.getenv("GROQ_API_KEY", "").strip():
            errors.append(f"Role '{role}' uses '{model}', but GROQ_API_KEY is not set.")
        elif lower.startswith("openai/") and not config.openai_api_base and not os.getenv("OPENAI_API_KEY", "").strip():
            errors.append(
                f"Role '{role}' uses '{model}', but OPENAI_API_KEY is not set and OPENAI_API_BASE is unset."
            )
        elif lower.startswith("ollama/") and check_ollama_http:
            if not ollama_models_checked:
                ollama_models_checked = True
                try:
                    resp = httpx.get(f"{config.ollama_api_base}/api/tags", timeout=3.0)
                    if resp.status_code != 200:
                        errors.append(
                            f"Ollama at {config.ollama_api_base} returned HTTP {resp.status_code}."
                        )
                    else:
                        data = resp.json()
                        available_ollama_tags = {
                            m.get("name", "") for m in data.get("models", []) if m.get("name")
                        }
                except Exception as exc:
                    errors.append(
                        f"Ollama is unreachable at {config.ollama_api_base} ({type(exc).__name__}). "
                        "Start Ollama or configure a hosted model in .env."
                    )
            if available_ollama_tags is not None:
                model_tag = model.split("/", 1)[1]
                # Match either exact tag or implicit :latest
                candidates = {model_tag}
                if ":" not in model_tag:
                    candidates.add(f"{model_tag}:latest")
                if not (candidates & available_ollama_tags):
                    errors.append(
                        f"Ollama model '{model_tag}' for role '{role}' is not pulled. "
                        f"Available: {sorted(available_ollama_tags) or 'none'}."
                    )
    return errors
