import json
import os
import threading
from contextlib import contextmanager

import httpx

OLLAMA_URL = os.environ.get("OLLAMA_SERVICE_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3")   # default when the UI/request names no model
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "240"))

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


def chat_json(system: str, user: str, model: str | None = None) -> tuple[dict, dict]:
    """One Ollama chat call in JSON mode. Returns (parsed JSON, usage)."""
    model = model or current_model()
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
    usage = {"input_tokens": body.get("prompt_eval_count", 0), "output_tokens": body.get("eval_count", 0),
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
    have = models()
    if have and model not in have and f"{model}:latest" not in have:
        raise ValueError(f"model '{model}' is not pulled in Ollama (have: {', '.join(have)})")
    return model


def available() -> bool:
    try:
        return httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3.0).status_code == 200
    except httpx.HTTPError:
        return False
