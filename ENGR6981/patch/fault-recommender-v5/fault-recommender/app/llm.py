import json
import os
import re
import threading
import time
from contextlib import contextmanager

import httpx

OLLAMA_URL = os.environ.get("OLLAMA_SERVICE_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3")   # default when the UI/request names no model
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "240"))

# Claude (Anthropic API) as a second provider. A model name starting "claude-" goes to the Anthropic API,
# anything else to Ollama, so the same dropdown / "model" field picks either.
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
ANTHROPIC_MODELS = [m.strip() for m in os.environ.get(
    "ANTHROPIC_MODELS", f"{ANTHROPIC_MODEL},claude-sonnet-5-5,claude-haiku-5-5").split(",") if m.strip()]
ANTHROPIC_EFFORT = os.environ.get("ANTHROPIC_EFFORT", "medium")

# Each scan / campaign runs in its own thread, so the model picked in the GUI is kept per thread:
#   with llm.using(model): recommend(...)   ->  every chat_json inside uses that model
_local = threading.local()


def current_model() -> str:
    return getattr(_local, "model", None) or OLLAMA_MODEL


@contextmanager
def using(model: str | None):
    prev = getattr(_local, "model", None)
    _local.model = model or None
    try:
        yield current_model()
    finally:
        _local.model = prev


def is_claude(model: str | None) -> bool:
    return bool(model) and model.strip().lower().startswith("claude-")


def claude_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def claude_models() -> list[str]:
    return list(dict.fromkeys(ANTHROPIC_MODELS))


def claude_chat(system: str, user: str, model: str | None = None, max_tokens: int = 16000,
                what: str = "answer this") -> tuple[str, dict]:
    """One Claude call. Returns (text, usage). Shared by the recommender (JSON) and the fault builder (Go code)."""
    if not claude_available():
        raise RuntimeError("no ANTHROPIC_API_KEY: create the anthropic-api Secret (see COMMANDS.md)")
    import anthropic   # imported here so the recommender still starts without the package

    model = model or ANTHROPIC_MODEL
    t = time.time()
    client = anthropic.Anthropic(timeout=LLM_TIMEOUT)
    try:
        resp = client.beta.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": ANTHROPIC_EFFORT},
            # on a policy decline the API retries on a fallback model in the same call
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as e:
        raise RuntimeError(f"Anthropic rejected the API key: {e.message}") from e
    except anthropic.NotFoundError as e:
        raise RuntimeError(f"Anthropic has no model '{model}': {e.message}") from e
    except anthropic.RateLimitError as e:
        raise RuntimeError("Anthropic rate limit hit; try again in a minute") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Anthropic API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError(f"cannot reach the Anthropic API: {e}") from e
    if resp.stop_reason == "refusal":
        cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
        raise RuntimeError(f"Claude declined to {what} (category: {cat})")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Claude's answer was cut off (max_tokens)")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text, {"provider": "anthropic", "model": resp.model, "input_tokens": resp.usage.input_tokens,
                  "output_tokens": resp.usage.output_tokens, "duration_s": round(time.time() - t, 2)}


def parse_json(text: str) -> dict:
    """The JSON object in a reply: tolerates ```json fences or a sentence around it."""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        i, j = text.find("{"), text.rfind("}")
        if i < 0 or j <= i:
            raise ValueError(f"no JSON object in the model's reply: {text[:200]!r}") from None
        return json.loads(text[i:j + 1])


def chat_json(system: str, user: str, model: str | None = None) -> tuple[dict, dict]:
    """One chat call that returns JSON: Ollama in JSON mode, or Claude for claude-* models.
    Returns (parsed JSON, usage)."""
    model = model or current_model()
    if is_claude(model):
        text, usage = claude_chat(system + "\n\nReply with a single JSON object and nothing else.", user, model,
                                  max_tokens=16000, what="answer this request")
        return parse_json(text), usage
    r = httpx.post(f"{OLLAMA_URL}/api/chat", timeout=httpx.Timeout(LLM_TIMEOUT, connect=5.0), json={
        "model": model,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    })
    if r.status_code >= 400:   # Ollama explains itself in the body, e.g. "model 'llama3.1' not found"
        raise RuntimeError(f"Ollama {r.status_code} for model {model}: {r.text[:200]}")
    body = r.json()
    usage = {"provider": "ollama", "input_tokens": body.get("prompt_eval_count", 0), "output_tokens": body.get("eval_count", 0),
             "model": body.get("model", model),
             "duration_s": round((body.get("total_duration") or 0) / 1e9, 2)}
    return json.loads(body["message"]["content"]), usage


def models() -> list[str]:
    """Models pulled in Ollama (GET /api/tags), sorted. Empty list if Ollama is unreachable."""
    try:
        r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3.0)
        r.raise_for_status()
        return sorted(m["name"] for m in r.json().get("models", []) if m.get("name"))
    except (httpx.HTTPError, ValueError, KeyError):
        return []


def resolve(model: str | None) -> str:
    """The model to use for a request: the one asked for, or the env default.
    Raises ValueError if Ollama is up and the model is not pulled ("llama3" matches "llama3:latest")."""
    model = (model or "").strip() or OLLAMA_MODEL
    if is_claude(model):
        if not claude_available():
            raise ValueError(f"'{model}' needs ANTHROPIC_API_KEY: create the anthropic-api Secret (see COMMANDS.md)")
        return model
    have = models()
    if have and model not in have and f"{model}:latest" not in have:
        raise ValueError(f"model '{model}' is not pulled in Ollama (have: {', '.join(have)})")
    return model


def available() -> bool:
    """Can the current model be called? (Claude: API key present; Ollama: server up)"""
    if is_claude(current_model()):
        return claude_available()
    try:
        return httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3.0).status_code == 200
    except httpx.HTTPError:
        return False
