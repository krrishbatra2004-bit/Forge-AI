"""LiteLLM wrapper with JSON extraction/repair, Pydantic validation, budgets, and JSONL logging."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from forgeai.config import ForgeConfig, redact_secrets
from forgeai.schemas import LLMCallRecord
from forgeai.utils import sha256_text, utc_now_iso

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    """Base error for LLM interactions."""


class LLMUnavailableError(LLMError):
    """Provider unreachable, missing key, or missing model."""


class LLMTimeoutError(LLMError):
    """Per-call timeout exceeded."""


class LLMRateLimitError(LLMError):
    """Rate limit exceeded after retries."""


class LLMValidationError(LLMError):
    """Model output failed JSON parsing or Pydantic validation after repair & retries."""


class LLMBudgetExceededError(LLMError):
    """Wall-clock or LLM call budget exhausted."""


class BudgetTracker:
    """Enforces per-run wall-clock and LLM-call budgets."""

    def __init__(self, max_minutes: float, max_llm_calls: int) -> None:
        self.max_seconds = max_minutes * 60.0
        self.max_llm_calls = max_llm_calls
        self.start_time = time.monotonic()
        self.calls_made = 0

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.start_time

    def remaining_seconds(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed_seconds())

    def remaining_calls(self) -> int:
        return max(0, self.max_llm_calls - self.calls_made)

    def check_budget(self, stage: str = "") -> None:
        if self.calls_made >= self.max_llm_calls:
            raise LLMBudgetExceededError(
                f"LLM call budget exhausted ({self.calls_made}/{self.max_llm_calls}) at stage '{stage}'."
            )
        elapsed = self.elapsed_seconds()
        if elapsed >= self.max_seconds:
            raise LLMBudgetExceededError(
                f"Wall-clock budget exhausted ({elapsed:.1f}s/{self.max_seconds:.1f}s) at stage '{stage}'."
            )

    def record_call(self) -> None:
        self.calls_made += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls_made": self.calls_made,
            "max_llm_calls": self.max_llm_calls,
            "elapsed_seconds": round(self.elapsed_seconds(), 2),
            "max_seconds": round(self.max_seconds, 2),
        }


def extract_json_text(raw: str) -> str:
    """Extract the first JSON object or array from raw LLM text."""
    text = raw.strip()
    # Strip <think>...</think> blocks produced by reasoning models
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

    # Prefer fenced ```json ... ``` or ``` ... ``` block
    fence_match = re.search(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()

    # Scan for first balanced JSON object or array
    start_idx = -1
    open_ch = ""
    close_ch = ""
    for i, ch in enumerate(text):
        if ch in "{[":
            start_idx = i
            open_ch = ch
            close_ch = "}" if ch == "{" else "]"
            break
    if start_idx == -1:
        return text

    depth = 0
    in_string = False
    escape = False
    for j in range(start_idx, len(text)):
        ch = text[j]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start_idx : j + 1]
    return text[start_idx:]


def light_repair_json(raw: str) -> str:
    """Apply safe deterministic repairs for common small-model JSON glitches."""
    candidate = extract_json_text(raw)
    # Remove trailing commas before } or ]
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
    # Replace Python True/False/None outside quotes if clearly JSON literals
    candidate = re.sub(r":\s*True\b", ": true", candidate)
    candidate = re.sub(r":\s*False\b", ": false", candidate)
    candidate = re.sub(r":\s*None\b", ": null", candidate)
    return candidate


def _default_litellm_completion(**kwargs: Any) -> Any:
    import litellm

    litellm.suppress_debug_info = True
    return litellm.completion(**kwargs)


class LLMClient:
    """Structured LLM client with retry, JSON repair, budget checks, and JSONL call logging."""

    def __init__(
        self,
        config: ForgeConfig,
        budget: BudgetTracker | None = None,
        log_path: Path | None = None,
        completion_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.budget = budget or BudgetTracker(config.max_run_minutes, config.max_llm_calls)
        self.log_path = log_path
        self._completion_fn = completion_fn or _default_litellm_completion

    def model_for_role(self, role: Literal["generator", "answerer", "judge"]) -> str:
        if role == "generator":
            return self.config.generator_model
        if role == "answerer":
            return self.config.answerer_model
        return self.config.judge_model

    def _log_record(self, record: LLMCallRecord) -> None:
        if self.log_path is None:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        safe_rec = record.model_copy(
            update={
                "error_message": redact_secrets(record.error_message) if record.error_message else None
            }
        )
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(safe_rec.model_dump_json() + "\n")

    def _invoke_raw(
        self,
        role: Literal["generator", "answerer", "judge"],
        stage: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> tuple[str, int | None, int | None, float]:
        """Execute a single completion call with budget check and provider error mapping."""
        self.budget.check_budget(stage=stage)
        model = self.model_for_role(role)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": self.config.llm_timeout_seconds,
        }
        if model.lower().startswith("ollama/"):
            kwargs["api_base"] = self.config.ollama_api_base
        elif model.lower().startswith("openai/") and self.config.openai_api_base:
            kwargs["api_base"] = self.config.openai_api_base

        self.budget.record_call()
        t0 = time.monotonic()
        response = self._completion_fn(**kwargs)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)

        # Support both LiteLLM ModelResponse objects and simple dicts (for tests)
        if isinstance(response, dict):
            content = response["choices"][0]["message"]["content"]
            usage = response.get("usage") or {}
        else:
            content = response.choices[0].message.content
            usage = getattr(response, "usage", None) or {}
            if hasattr(usage, "model_dump"):
                usage = usage.model_dump()
            elif not isinstance(usage, dict):
                usage = {
                    "prompt_tokens": getattr(usage, "prompt_tokens", None),
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                }

        if content is None:
            content = ""
        return (
            str(content),
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            latency_ms,
        )

    def _repair_via_llm(
        self,
        role: Literal["generator", "answerer", "judge"],
        stage: str,
        bad_output: str,
        error_detail: str,
        schema_example: str,
    ) -> tuple[str, int | None, int | None, float]:
        repair_sys = (
            "You are a strict JSON repair tool. Fix the malformed JSON so it matches the schema. "
            "Output ONLY valid JSON with no markdown or extra prose."
        )
        repair_user = (
            f"Validation error:\n{error_detail[:600]}\n\n"
            f"Expected JSON schema example:\n{schema_example[:1200]}\n\n"
            f"Malformed output:\n{bad_output[:2000]}"
        )
        return self._invoke_raw(
            role=role,
            stage=f"{stage}:json_repair",
            messages=[
                {"role": "system", "content": repair_sys},
                {"role": "user", "content": repair_user},
            ],
            temperature=0.0,
            max_tokens=1500,
        )

    def generate_json(
        self,
        role: Literal["generator", "answerer", "judge"],
        stage: str,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        schema_example: str = "",
        temperature: float | None = None,
        max_tokens: int = 1500,
    ) -> T:
        """Call LLM expecting JSON conforming to `schema`, with deterministic repair, LLM repair, and retries."""
        temp = 0.0 if (temperature is None and role == "judge") else (0.1 if temperature is None else temperature)
        model = self.model_for_role(role)
        prompt_hash = sha256_text(f"{system_prompt}\n---\n{user_prompt}")
        max_retries = self.config.llm_max_retries
        last_error: Exception | None = None
        repair_attempted = False
        rate_limit_waits = 0

        attempt = 0
        while attempt <= max_retries:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if attempt > 0 and last_error is not None:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your previous output was invalid ({redact_secrets(str(last_error))[:300]}). "
                            "Return ONLY valid JSON matching the requested schema."
                        ),
                    }
                )

            try:
                raw_text, p_tok, c_tok, latency_ms = self._invoke_raw(
                    role=role,
                    stage=stage,
                    messages=messages,
                    temperature=temp,
                    max_tokens=max_tokens,
                )
            except LLMBudgetExceededError:
                raise
            except TimeoutError as exc:
                last_error = LLMTimeoutError(f"LLM call timed out at stage '{stage}': {exc}")
                self._log_record(
                    LLMCallRecord(
                        timestamp=utc_now_iso(),
                        stage=stage,
                        role=role,
                        model=model,
                        prompt_hash=prompt_hash,
                        latency_ms=float(self.config.llm_timeout_seconds * 1000),
                        retries=attempt,
                        repair_attempted=repair_attempted,
                        success=False,
                        error_type="LLMTimeoutError",
                        error_message=str(last_error),
                    )
                )
                attempt += 1
                continue
            except Exception as exc:
                err_name = type(exc).__name__
                err_msg = redact_secrets(str(exc))
                lower_msg = err_msg.lower()
                if "timeout" in lower_msg or "timed out" in err_msg.lower():
                    last_error = LLMTimeoutError(f"LLM call timed out: {err_msg}")
                    self._log_record(
                        LLMCallRecord(
                            timestamp=utc_now_iso(),
                            stage=stage,
                            role=role,
                            model=model,
                            prompt_hash=prompt_hash,
                            latency_ms=0.0,
                            retries=attempt,
                            repair_attempted=repair_attempted,
                            success=False,
                            error_type="LLMTimeoutError",
                            error_message=err_msg,
                        )
                    )
                    attempt += 1
                    continue
                if "rate" in lower_msg or "429" in lower_msg:
                    last_error = LLMRateLimitError(f"Rate limit at stage '{stage}': {err_msg}")
                    self._log_record(
                        LLMCallRecord(
                            timestamp=utc_now_iso(),
                            stage=stage,
                            role=role,
                            model=model,
                            prompt_hash=prompt_hash,
                            latency_ms=0.0,
                            retries=attempt,
                            repair_attempted=repair_attempted,
                            success=False,
                            error_type="LLMRateLimitError",
                            error_message=err_msg,
                        )
                    )
                    if rate_limit_waits < 6:
                        rate_limit_waits += 1
                        wait_match = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*s", lower_msg)
                        wait_s = (float(wait_match.group(1)) + 2.0) if wait_match else min(5.0 * (2**rate_limit_waits), 30.0)
                        wait_s = min(max(wait_s, 2.0), 65.0)
                        if self.budget.remaining_seconds() > wait_s:
                            time.sleep(wait_s)
                            continue
                    attempt += 1
                    continue
                if (
                    "auth" in lower_msg
                    or "api key" in lower_msg
                    or "connection" in lower_msg
                    or "model_not_found" in lower_msg
                    or "notfounderror" in err_name.lower()
                ):
                    self._log_record(
                        LLMCallRecord(
                            timestamp=utc_now_iso(),
                            stage=stage,
                            role=role,
                            model=model,
                            prompt_hash=prompt_hash,
                            latency_ms=0.0,
                            retries=attempt,
                            repair_attempted=repair_attempted,
                            success=False,
                            error_type="LLMUnavailableError",
                            error_message=err_msg,
                        )
                    )
                    raise LLMUnavailableError(f"LLM provider unavailable ({err_name}): {err_msg}") from exc
                last_error = LLMError(f"{err_name}: {err_msg}")
                self._log_record(
                    LLMCallRecord(
                        timestamp=utc_now_iso(),
                        stage=stage,
                        role=role,
                        model=model,
                        prompt_hash=prompt_hash,
                        latency_ms=0.0,
                        retries=attempt,
                        repair_attempted=repair_attempted,
                        success=False,
                        error_type=err_name,
                        error_message=err_msg,
                    )
                )
                attempt += 1
                continue

            # Try parsing + Pydantic validation
            try:
                repaired_local = light_repair_json(raw_text)
                parsed = json.loads(repaired_local)
                result = schema.model_validate(parsed)
                self._log_record(
                    LLMCallRecord(
                        timestamp=utc_now_iso(),
                        stage=stage,
                        role=role,
                        model=model,
                        prompt_hash=prompt_hash,
                        latency_ms=latency_ms,
                        retries=attempt,
                        repair_attempted=repair_attempted,
                        success=True,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                    )
                )
                return result
            except (json.JSONDecodeError, ValidationError, ValueError) as val_exc:
                # Attempt one LLM JSON-repair pass if budget allows
                repair_err: Exception = val_exc
                if not repair_attempted and self.budget.remaining_calls() > 0:
                    repair_attempted = True
                    try:
                        rep_raw, rp_tok, rc_tok, rep_lat = self._repair_via_llm(
                            role=role,
                            stage=stage,
                            bad_output=raw_text,
                            error_detail=str(val_exc),
                            schema_example=schema_example or json.dumps(schema.model_json_schema()),
                        )
                        rep_parsed = json.loads(light_repair_json(rep_raw))
                        result = schema.model_validate(rep_parsed)
                        self._log_record(
                            LLMCallRecord(
                                timestamp=utc_now_iso(),
                                stage=stage,
                                role=role,
                                model=model,
                                prompt_hash=prompt_hash,
                                latency_ms=round(latency_ms + rep_lat, 2),
                                retries=attempt,
                                repair_attempted=True,
                                success=True,
                                prompt_tokens=(p_tok or 0) + (rp_tok or 0) if (p_tok or rp_tok) else None,
                                completion_tokens=(c_tok or 0) + (rc_tok or 0) if (c_tok or rc_tok) else None,
                            )
                        )
                        return result
                    except LLMBudgetExceededError:
                        raise
                    except Exception as rep_exc:
                        repair_err = rep_exc

                last_error = LLMValidationError(
                    f"Output failed schema {schema.__name__}: {repair_err}"
                )
                self._log_record(
                    LLMCallRecord(
                        timestamp=utc_now_iso(),
                        stage=stage,
                        role=role,
                        model=model,
                        prompt_hash=prompt_hash,
                        latency_ms=latency_ms,
                        retries=attempt,
                        repair_attempted=repair_attempted,
                        success=False,
                        error_type="LLMValidationError",
                        error_message=str(last_error)[:500],
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                    )
                )
            attempt += 1

        if isinstance(last_error, (LLMTimeoutError, LLMRateLimitError, LLMUnavailableError)):
            raise last_error
        raise LLMValidationError(
            f"Stage '{stage}' failed after {max_retries + 1} attempts: {last_error}"
        )
