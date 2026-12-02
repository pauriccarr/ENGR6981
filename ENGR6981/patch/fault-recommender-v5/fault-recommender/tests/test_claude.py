"""Claude in the model picker: claude-* models go to the Anthropic API (a local fake here), others to Ollama."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import llm

SEEN = []


class FakeAnthropic(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        SEEN.append({"path": self.path, "body": body, "beta": self.headers.get("anthropic-beta")})
        text = '```json\n{"summary": "ok", "recommendations": [{"id": "BL_WRONG_QUANTITY"}]}\n```'
        out = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                          "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                          "stop_sequence": None, "usage": {"input_tokens": 120, "output_tokens": 30}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def fake(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), FakeAnthropic)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    SEEN.clear()
    yield
    srv.shutdown()


def test_claude_model_routes_to_anthropic(fake):
    with llm.using("claude-sonnet-5-5"):
        assert llm.available()
        data, usage = llm.chat_json("You recommend faults.", "profile ...")
    assert data["recommendations"][0]["id"] == "BL_WRONG_QUANTITY"
    assert usage == {"provider": "anthropic", "model": "claude-sonnet-5-5", "input_tokens": 120,
                     "output_tokens": 30, "duration_s": usage["duration_s"]}
    req = SEEN[0]
    assert req["path"].startswith("/v1/messages") and req["body"]["model"] == "claude-sonnet-5-5"
    assert "JSON" in req["body"]["system"] and req["body"]["output_config"] == {"effort": llm.ANTHROPIC_EFFORT}
    assert req["body"]["fallbacks"] == "default" and "server-side-fallback" in (req["beta"] or "")


def test_resolve_needs_key_for_claude(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="anthropic-api"):
        llm.resolve("claude-opus-5-5")
    with llm.using("claude-opus-5-5"):
        assert not llm.available()     # scan falls back to rules only instead of calling Ollama with a claude name


def test_models_endpoint_lists_claude(fake, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setattr(llm, "models", lambda: ["gemma3:1b", "llama3.2:1b"])
    m = TestClient(app).get("/api/models").json()
    assert m["models"] == ["gemma3:1b", "llama3.2:1b"]
    assert m["claude"]["available"] and "claude-opus-5-5" in m["claude"]["models"]


def test_parse_json_tolerates_prose():
    assert llm.parse_json('Here you go:\n{"plan": []}\nThanks') == {"plan": []}
