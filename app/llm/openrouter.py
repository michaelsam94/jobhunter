"""OpenAI-compatible chat client for OpenRouter (paid) or Google Gemini API (free tier).

LLM_PROVIDER=openrouter -> https://openrouter.ai/api/v1             key: OPENROUTER_API_KEY
LLM_PROVIDER=gemini     -> https://generativelanguage.googleapis.com/v1beta/openai   key: GEMINI_API_KEY
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from ..config import Settings

log = logging.getLogger(__name__)

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


class LLMConfigError(RuntimeError):
    """Bad key, unknown model, no credits: retrying cannot help, so the run stops scoring."""


class LLMTransientError(RuntimeError):
    """Provider overloaded / rate limited after all retries: try again next run, don't fail the job."""


class LLMQuotaError(LLMConfigError):
    """Daily free quota used up: scoring pauses until the quota resets."""


class _RateLimiter:
    """Spaces requests to stay under the provider's requests-per-minute limit."""

    def __init__(self, rpm: int):
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self):
        if not self.interval:
            return
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


def _retry_after(r: httpx.Response) -> float | None:
    if ra := r.headers.get("retry-after"):
        try:
            return float(ra)
        except ValueError:
            pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', r.text)  # Gemini error body
    return float(m.group(1)) if m else None


# model -> UTC time its daily quota resets; shared by all client instances in this process
_EXHAUSTED: dict[str, datetime] = {}


def _next_pacific_midnight() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:  # noqa: BLE001 - no tz database in the image
        tz = timezone(timedelta(hours=-8))
    now = datetime.now(tz)
    return (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0).astimezone(timezone.utc)


def _available(model: str) -> bool:
    until = _EXHAUSTED.get(model)
    if until and until > datetime.now(timezone.utc):
        return False
    _EXHAUSTED.pop(model, None)
    return True


def _is_daily_quota(r: httpx.Response) -> bool:
    t = r.text
    return r.status_code == 429 and bool(re.search(r"PerDay|per day|daily", t, re.I))


class OpenRouter:
    """Async OpenAI-compatible client with retries, rate limiting and clear config errors."""

    def __init__(self, settings: Settings, provider: str | None = None):
        self.s = settings
        self.provider = provider or settings.llm_provider
        if self.provider == "gemini":
            key, base, name = settings.gemini_api_key, GEMINI_BASE, "Gemini"
            headers = {"Authorization": f"Bearer {key}"}
        else:
            key, base, name = settings.openrouter_api_key, settings.openrouter_base_url, "OpenRouter"
            headers = {"Authorization": f"Bearer {key}", "HTTP-Referer": "https://github.com/jobhunter",
                       "X-Title": "JobHunter"}
        if not key:
            raise LLMConfigError(f"{name} API key is not set")
        self.name = name
        self.client = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(180.0, connect=20.0), headers=headers)
        self.limiter = _RateLimiter(settings.llm_rpm if self.provider == settings.llm_provider else 0)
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
        if self.s.llm_reasoning_effort:
            body["reasoning_effort"] = self.s.llm_reasoning_effort
        # On overload (5xx) the next attempt uses the next fallback model, because overload is per model.
        # Each model has its own free daily quota: skip models that ran out today.
        fallbacks = self.s.llm_fallback_models if self.provider == self.s.llm_provider else []
        all_models = [model] + [m for m in fallbacks if m and m != model]
        models = [m for m in all_models if _available(m)]
        if not models:
            resume = min(_EXHAUSTED[m] for m in all_models)
            raise LLMQuotaError(f"{self.name} daily quota used up on all models ({', '.join(all_models)}) "
                                f"- scoring resumes after {resume:%H:%M} UTC")
        delay, attempts = 4.0, 4 + len(models) - 1
        last = ""
        idx = 0
        for attempt in range(attempts):
            if len(models) > 1:
                idx = max(idx, min(attempt // 2, len(models) - 1))
            body["model"] = models[idx]
            await self.limiter.wait()
            try:
                r = await self.client.post("/chat/completions", json=body)
            except httpx.TransportError as e:
                last = f"network error: {e}"
                log.warning("%s retry %d after %s", self.name, attempt + 1, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
                continue

            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):  # some Gemini errors come back as a list
                    data = data[0] if data else {}
                if "error" in data:
                    raise RuntimeError(data["error"])
                u = data.get("usage") or {}
                self.usage["prompt_tokens"] += u.get("prompt_tokens", 0) or 0
                self.usage["completion_tokens"] += u.get("completion_tokens", 0) or 0
                self.usage["calls"] += 1
                if body["model"] != model:
                    log.info("%s: answered by fallback model %s", self.name, body["model"])
                return data["choices"][0]["message"].get("content") or ""

            code, detail = r.status_code, r.text[:400]
            if _is_daily_quota(r):
                _EXHAUSTED[body["model"]] = _next_pacific_midnight()
                log.warning("%s daily quota used up for %s", self.name, body["model"])
                if idx + 1 < len(models):
                    idx += 1  # next model has its own quota
                    continue
                resume = min(_EXHAUSTED[m] for m in all_models if m in _EXHAUSTED)
                raise LLMQuotaError(f"{self.name} daily quota used up on all models ({', '.join(all_models)}) "
                                    f"- scoring resumes after {resume:%H:%M} UTC")
            if code in (400, 401, 402, 403, 404):
                hint = {401: "check the API key", 403: "check the API key / that the API is enabled",
                        402: "add credits", 404: f"model '{body['model']}' does not exist - fix SCORING_MODEL / TAILORING_MODEL / LLM_FALLBACK_MODELS",
                        }.get(code, "")
                raise LLMConfigError(f"{self.name} {code} ({hint}): {detail}")
            last = f"{code} {'overloaded' if code == 503 else 'rate limited' if code == 429 else 'server error'}"
            wait = _retry_after(r) or delay
            log.warning("%s %s on %s, retry %d in %.0fs", self.name, code, body["model"], attempt + 1, wait)
            await asyncio.sleep(min(wait, 60))
            delay = min(delay * 2, 30)
        raise LLMTransientError(f"{self.name} {last} - will retry next run")

    async def check_models(self, *models: str) -> None:
        """Fail fast with suggestions when a configured model id does not exist."""
        try:
            r = await self.client.get("/models")
        except httpx.HTTPError:
            return  # can't verify right now; the real call will report problems
        if r.status_code != 200:
            return
        ids = {str(m.get("id", "")).removeprefix("models/") for m in r.json().get("data", [])}
        if not ids:
            return
        missing = [m for m in dict.fromkeys(models) if m and m.removeprefix("models/") not in ids]
        if missing:
            import difflib
            tips = []
            for m in missing:
                family = m.split("/")[0] if "/" in m else m.split("-")[0]
                pool = sorted(i for i in ids if i.startswith(family)) or sorted(ids)
                near = difflib.get_close_matches(m, pool, n=4, cutoff=0.3)
                tips.append(f"'{m}' not found on {self.name}" + (f" - similar: {', '.join(near)}" if near else ""))
            raise LLMConfigError("; ".join(tips))

    async def close(self):
        await self.client.aclose()


class FallbackLLM:
    """Gemini (free) first; OpenRouter (paid) when Gemini is out of quota or overloaded.

    After a quota error Gemini is skipped until its models reset; after an overload it is
    skipped for PRIMARY_COOLDOWN, then tried again.
    """
    PRIMARY_COOLDOWN = timedelta(minutes=15)

    def __init__(self, settings: Settings):
        self.s = settings
        self.primary = OpenRouter(settings, "gemini")
        self.secondary = OpenRouter(settings, "openrouter")
        self.name = "Gemini+OpenRouter"

    # shared across instances: the pipeline creates a new client for every batch
    _skip_primary_until: datetime | None = None

    @property
    def usage(self) -> dict:
        return {k: self.primary.usage[k] + self.secondary.usage[k] for k in self.primary.usage}

    def _map(self, model: str) -> str:
        if model == self.s.scoring_model:
            return self.s.openrouter_scoring_model
        return self.s.openrouter_tailoring_model

    async def chat(self, model: str, system: str, user: str, **kw) -> str:
        now = datetime.now(timezone.utc)
        if not self._skip_primary_until or self._skip_primary_until <= now:
            try:
                return await self.primary.chat(model, system, user, **kw)
            except LLMQuotaError as e:
                FallbackLLM._skip_primary_until = min(
                    [d for d in _EXHAUSTED.values() if d > now] or [now + self.PRIMARY_COOLDOWN])
                log.warning("Gemini quota used up -> OpenRouter until %s UTC (%s)",
                            f"{self._skip_primary_until:%H:%M}", str(e)[:120])
            except LLMTransientError as e:
                FallbackLLM._skip_primary_until = now + self.PRIMARY_COOLDOWN
                log.warning("Gemini unavailable -> OpenRouter for %d min (%s)",
                            self.PRIMARY_COOLDOWN.seconds // 60, e)
        return await self.secondary.chat(self._map(model), system, user, **kw)

    async def check_models(self, *models: str) -> None:
        await self.primary.check_models(*models)
        try:
            await self.secondary.check_models(self.s.openrouter_scoring_model, self.s.openrouter_tailoring_model)
        except LLMConfigError as e:
            log.error("OpenRouter fallback misconfigured (Gemini still used): %s", e)

    async def close(self):
        await self.primary.close()
        await self.secondary.close()


def make_llm(settings: Settings):
    """The client for the configured provider, with OpenRouter fallback when both keys are set."""
    if settings.llm_provider == "gemini" and settings.openrouter_api_key and settings.gemini_api_key:
        return FallbackLLM(settings)
    return OpenRouter(settings)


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
