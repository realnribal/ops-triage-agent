"""Diagnosis through a real open-weight LLM over an OpenAI-compatible endpoint.

Default provider: Hugging Face Inference Providers (https://router.huggingface.co/v1)
with deepseek-ai/DeepSeek-V4.1-Flash. Any OpenAI-compatible server (Ollama, vLLM) works by
changing LLM_BASE_URL and LLM_MODEL.
"""

from __future__ import annotations

import json
import re
from typing import Any

import openai
from openai import OpenAI
from pydantic import ValidationError

from ops_triage.budget import BudgetLedger, tokens_from_text
from ops_triage.config import Settings
from ops_triage.contracts import LLMTriageOutput, RunbookExcerpt


class LLMConfigurationError(RuntimeError):
    """The LLM cannot be called because configuration (e.g. HF_TOKEN) is missing."""


class LLMUnavailableError(RuntimeError):
    """The LLM endpoint could not be reached or returned an error."""


class LLMOutputError(RuntimeError):
    """The LLM answered, but not with JSON matching the expected schema."""


SYSTEM_PROMPT = """You are an SRE incident triage assistant.
You receive incident logs, metrics, excerpts from operational runbooks, shared team notes and the requesting user's preferences.
Diagnose the most likely root cause and propose exactly ONE remediation.
Allowed actions: restart_service, rollback_deployment, purge_temp_logs.
You never execute anything: a human must approve the proposal.
Cite the runbook file names you relied on (for example "api-memory-leak.md").
Respect the user's preferences for the summary (for example language or concise style).
Answer with a single JSON object and nothing else, matching exactly this schema:
{
  "diagnosis": {
    "root_cause": string,
    "confidence": number between 0 and 1,
    "evidence": [string, ...],
    "cited_runbooks": [string, ...],
    "summary": string
  },
  "proposal": {
    "action": "restart_service" | "rollback_deployment" | "purge_temp_logs",
    "target": string,
    "risk_level": "low" | "medium" | "high",
    "rationale": string,
    "rollback_note": string
  }
}"""


def build_user_prompt(
    *,
    scenario_id: str,
    message: str,
    logs: list[str],
    metrics: dict[str, Any],
    runbooks: list[RunbookExcerpt],
    team_memory: dict[str, Any],
    user_memory: dict[str, Any],
) -> str:
    rb = "\n\n".join(f"[{r.runbook} | {r.section}]\n{r.excerpt}" for r in runbooks) or "(no runbook found)"
    return (
        f"Scenario: {scenario_id}\n"
        f"Incident message: {message}\n\n"
        f"Logs:\n" + "\n".join(logs) + "\n\n"
        f"Metrics:\n{json.dumps(metrics, ensure_ascii=False)}\n\n"
        f"Runbook excerpts (cite by file name):\n{rb}\n\n"
        f"Team memory (shared):\n{json.dumps(team_memory, ensure_ascii=False)}\n\n"
        f"User preferences:\n{json.dumps(user_memory, ensure_ascii=False)}\n"
    )


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _extract_json(text: str) -> Any:
    text = text.strip()
    fence = _FENCE.search(text)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError as exc:
                raise LLMOutputError(f"LLM response is not valid JSON: {exc}") from exc
        raise LLMOutputError("LLM response does not contain a JSON object")


class LLMDiagnoser:
    def __init__(self, settings: Settings, budget: BudgetLedger | None = None) -> None:
        self.settings = settings
        self.budget = budget
        self.run_id: str | None = None
        self._client: OpenAI | None = None

    @property
    def model(self) -> str:
        return self.settings.llm_model

    def _get_client(self) -> OpenAI:
        if not self.settings.llm_api_key:
            raise LLMConfigurationError(
                "No LLM credentials: set HF_TOKEN (Hugging Face Inference Providers) or LLM_API_KEY."
            )
        if self._client is None:
            self._client = OpenAI(
                base_url=self.settings.llm_base_url,
                api_key=self.settings.llm_api_key,
                timeout=self.settings.llm_timeout_seconds,
                max_retries=1,
            )
        return self._client

    def _guard_and_count_attempt(self) -> None:
        if self.budget is None or not self.run_id:
            return
        self.budget.authorize_llm_call(self.run_id)

    def diagnose(self, user_prompt: str) -> tuple[LLMTriageOutput, dict[str, Any]]:
        client = self._get_client()
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        try:
            try:
                self._guard_and_count_attempt()
                completion = client.chat.completions.create(
                    model=self.settings.llm_model,
                    messages=messages,
                    temperature=0,
                    response_format={"type": "json_object"},
                )
            except openai.BadRequestError:
                # Some OpenAI-compatible servers reject response_format; the prompt still demands JSON.
                self._guard_and_count_attempt()
                completion = client.chat.completions.create(
                    model=self.settings.llm_model, messages=messages, temperature=0
                )
        except openai.AuthenticationError as exc:
            raise LLMConfigurationError(
                f"LLM authentication failed: check HF_TOKEN / LLM_API_KEY (HTTP {exc.status_code})"
            ) from exc
        except (openai.APIConnectionError, openai.APITimeoutError) as exc:
            raise LLMUnavailableError(
                f"LLM endpoint {self.settings.llm_base_url} unreachable: {exc.__class__.__name__}"
            ) from exc
        except openai.APIStatusError as exc:
            raise LLMUnavailableError(f"LLM endpoint returned HTTP {exc.status_code}") from exc

        content = completion.choices[0].message.content if completion.choices else None
        usage = getattr(completion, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", None) or tokens_from_text(SYSTEM_PROMPT + user_prompt))
        completion_tokens = int(getattr(usage, "completion_tokens", None) or tokens_from_text(content or ""))
        cost = 0.0
        if self.budget is not None and self.run_id:
            # Count the call even when the answer is unusable: the provider already billed it.
            cost = self.budget.record_llm_call(self.run_id, prompt_tokens, completion_tokens)
        if not content:
            raise LLMOutputError("LLM returned an empty response")
        data = _extract_json(content)
        try:
            output = LLMTriageOutput.model_validate(data)
        except ValidationError as exc:
            raise LLMOutputError(
                f"LLM JSON does not match the triage schema: {exc.error_count()} error(s)"
            ) from exc

        meta = {
            "model": getattr(completion, "model", None) or self.settings.llm_model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "estimated_cost_usd": cost,
        }
        return output, meta
