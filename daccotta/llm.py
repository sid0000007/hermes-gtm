"""OpenRouter client: cheapest no-retention provider, JSON answers validated with pydantic,
spend recorded per call and capped per day."""
from __future__ import annotations

import json
import re
import time
from typing import Type, TypeVar

from openai import APIConnectionError, APIStatusError, OpenAI, RateLimitError
from pydantic import BaseModel, ValidationError

from .config import Settings, env
from .db import DB

T = TypeVar("T", bound=BaseModel)


class BudgetExceeded(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


class LLM:
    def __init__(self, settings: Settings, db: DB):  # db: anything with log_llm + llm_spend_today
        self.settings = settings
        self.db = db
        self._client: OpenAI | None = None

    @property
    def client(self) -> OpenAI:
        if self._client is None:
            self._client = OpenAI(
                base_url="https://openrouter.ai/api/v1",
                api_key=env("OPENROUTER_API_KEY", required=True),
                max_retries=0,  # we retry slowly ourselves; speed is not a goal
                timeout=180,
            )
        return self._client

    def budget_left(self) -> float:
        limit = self.db.budget_usd() if hasattr(self.db, "budget_usd") else \
            float(self.settings.get("limits.daily_llm_budget_usd", 1.0))
        return limit - self.db.llm_spend_today()

    def json(self, agent: str, system: str, user: str, schema: Type[T], max_tokens: int = 1500) -> T:
        """Ask for a JSON object matching `schema`. Retries on bad JSON and transient errors."""
        if self.budget_left() <= 0:
            raise BudgetExceeded(f"daily LLM budget reached (${self.db.llm_spend_today():.3f})")

        model = self.settings.model_for(agent)
        schema_json = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        messages = [
            {"role": "system", "content": f"{system}\n\nReply with only a JSON object matching this JSON Schema:\n{schema_json}"},
            {"role": "user", "content": user},
        ]
        last_error = ""
        for attempt in range(4):
            try:
                resp = self.client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    extra_body={
                        "provider": self.settings.get("models.provider") or {},
                        "usage": {"include": True},  # OpenRouter returns the call's cost
                    },
                )
            except RateLimitError as e:
                last_error = f"rate limited: {e}"
                time.sleep(30 * (attempt + 1))
                continue
            except APIConnectionError as e:
                last_error = f"connection: {e}"
                time.sleep(15 * (attempt + 1))
                continue
            except APIStatusError as e:
                if e.status_code >= 500:
                    last_error = f"server {e.status_code}"
                    time.sleep(20 * (attempt + 1))
                    continue
                raise LLMError(f"OpenRouter {e.status_code}: {e.message}") from e

            self._record(agent, model, resp)
            text = (resp.choices[0].message.content or "") if resp.choices else ""
            try:
                return schema.model_validate(_parse_json(text))
            except (ValueError, ValidationError) as e:
                last_error = f"invalid JSON: {e}"
                messages = messages[:2] + [
                    {"role": "assistant", "content": text[:4000]},
                    {"role": "user", "content": f"That was not valid for the schema ({str(e)[:300]}). Reply with the corrected JSON object only."},
                ]
        raise LLMError(f"{agent}: gave up after retries ({last_error})")

    def _record(self, agent: str, model: str, resp) -> None:
        usage = resp.usage
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        completion = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
        cost = None
        if usage is not None:
            cost = getattr(usage, "cost", None)
            if cost is None and getattr(usage, "model_extra", None):
                cost = usage.model_extra.get("cost")
        if cost is None:
            price = self.settings.get("models.fallback_price_per_m") or {}
            cost = prompt / 1e6 * float(price.get("prompt", 0)) + completion / 1e6 * float(price.get("completion", 0))
        self.db.log_llm(agent, getattr(resp, "model", model) or model, prompt, completion, float(cost))


def _parse_json(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in reply")
        text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data
