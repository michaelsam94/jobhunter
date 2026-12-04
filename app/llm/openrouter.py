from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx

from ..config import Settings

log = logging.getLogger(__name__)


class OpenRouter:
    """Minimal async OpenRouter (OpenAI-compatible) client with retries."""

    def __init__(self, settings: Settings):
        if not settings.openrouter_api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        self.s = settings
        self.client = httpx.AsyncClient(
            base_url=settings.openrouter_base_url,
            timeout=httpx.Timeout(180.0, connect=20.0),
            headers={
                "Authorization": f"Bearer {settings.openrouter_api_key}",
                "HTTP-Referer": "https://github.com/jobhunter",
                "X-Title": "JobHunter",
            },
        )
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    async def chat(self, model: str, system: str, user: str, *, temperature: float = 0.3,
                   max_tokens: int = 4000, json_mode: bool = False) -> str:
        body = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        delay = 4.0
        for attempt in range(5):
            try:
                r = await self.client.post("/chat/completions", json=body)
                if r.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError("retryable", request=r.request, response=r)
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    raise RuntimeError(data["error"])
                u = data.get("usage") or {}
                self.usage["prompt_tokens"] += u.get("prompt_tokens", 0)
                self.usage["completion_tokens"] += u.get("completion_tokens", 0)
                self.usage["calls"] += 1
                return data["choices"][0]["message"]["content"] or ""
            except (httpx.HTTPStatusError, httpx.TransportError) as e:
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (400, 401, 402, 403):
                    raise RuntimeError(f"OpenRouter {e.response.status_code}: {e.response.text[:300]}") from e
                if attempt == 4:
                    raise
                log.warning("OpenRouter retry %d after %s", attempt + 1, e)
                await asyncio.sleep(delay)
                delay *= 2
        raise RuntimeError("unreachable")

    async def close(self):
        await self.client.aclose()


def parse_json(text: str) -> dict:
    """Models sometimes wrap JSON in ``` fences or add prose; pull the first object out."""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end != -1:
            text = text[start:end + 1]
    return json.loads(text)
