"""
Fault code generator: turns one recommendation into a new fault file for an agent.

For the checkout agent (Go) a generated fault is one self-contained file,
agent/fault_gen_<mode>.go, that registers itself with agent.RegisterFault (see
the agent's agent/generated.go). The model never edits existing code, so a bad
answer can only add a fault that fails CI, not break the agent.

Providers:
    ollama     the in-cluster Ollama (OLLAMA_SERVICE_URL); no key, weaker code
    anthropic  the Claude API; needs ANTHROPIC_API_KEY (from a Secret);
               ANTHROPIC_MODEL defaults to claude-opus-5-5

The answer is checked here (package, imports, registration, forbidden calls)
before it can be pushed, and then compiled and tested in CI before it is built
into an image: the agent's faultlab test fails a generated fault that leaves
no evidence on the mock order.
"""
import os
import re
import time

import httpx

from app import llm

ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
ANTHROPIC_EFFORT = os.environ.get("ANTHROPIC_EFFORT", "medium")
MODE_RE = re.compile(r"^(FM_\d_\d+|BL_[A-Z0-9_]+|INF_[A-Z0-9_]+)$")
ALLOWED_IMPORTS = {"encoding/json", "fmt", "strings", "strconv", "math", "github.com/google/uuid"}
FORBIDDEN = [
    (r"\bos\.", "os package"), (r"\bexec\.", "os/exec"), (r"\bunsafe\b", "unsafe"), (r"\bsyscall\b", "syscall"),
    (r"\bnet\b|\bhttp\.", "network access"), (r"\bgo\s+func\b", "goroutines"), (r"\breflect\b", "reflect"),
    (r"//go:", "compiler directives"), (r"\bcgo\b|import\s+\"C\"", "cgo"), (r"\bpanic\(", "panic"),
    (r"\bfor\s*\{", "unbounded loop"), (r"\btime\.Sleep\b", "sleep"),
]
TOOLS = ["get_cart", "get_product", "convert_currency", "quote_shipping", "charge_card", "ship_order",
         "empty_cart", "send_order_confirmation"]


def anthropic_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def file_name(mode: str) -> str:
    return f"agent/fault_gen_{mode.lower()}.go"


# ── prompt ─────────────────────────────────────────────────────────────────────

GO_SYSTEM = """You write fault-injection code for a Go checkout agent used in fault-injection research.
The agent places an order by calling tools; each tool takes JSON arguments and returns JSON.
You add ONE new fault mode as ONE new Go file. You never change other files.

The file must look exactly like this skeleton (package agent, init() calling RegisterFault):

package agent

import "fmt"   // only if used; allowed imports: encoding/json, fmt, strings, strconv, math, github.com/google/uuid

func init() {
	RegisterFault(GeneratedFault{
		Mode: "<MODE>",
		Doc:  "<one line: what goes wrong>",
		Tool: "<tool it acts on>",
		// set ONLY the hooks you need, the rest stay out:
		// Fake:         func(toolName, args string) (result string, ok bool)       skip the real call, return a made-up JSON result
		// TamperArgs:   func(toolName, args string) (newArgs, why string)          change the arguments of a real call
		// TamperResult: func(toolName, result string) (newResult, why string)      change what a real call returned
	})
}

Rules:
- Every hook receives every tool call of the order: first check toolName and return the input unchanged (why "" / ok false) for other tools.
- Return a non-empty why (a short human sentence) only when you really changed something; that marks the infection point.
- Never panic, never loop forever, no goroutines, no I/O, no os/net/exec/unsafe/reflect.
- Helpers already in package agent you may call: jsonObject(s string) (map[string]any, bool) parses JSON;
  marshal(v any) string; num(v any) int64 reads a JSON number; money(nanos int64) string; nanosPerUnit (int64, 1e9 per unit).
- JSON numbers decode as float64 inside map[string]any: use num() to read them.

Tools, their arguments and results:
- get_cart            args {"user_id"}                              result {"user_id","items":[{"product_id","quantity"}]}
- get_product         args {"product_id"}                           result {"id","name","price_usd":{"currency_code","units","nanos"}}
- convert_currency    args {"units","nanos","from_currency","to_currency"}  result {"currency_code","units","nanos"}
- quote_shipping      args {"street_address","city","state","country","zip_code","items":[...]}  result {"cost_usd":{"currency_code","units","nanos"}}
- charge_card         args {"amount_units","amount_nanos","currency_code"}  result {"transaction_id"}
- ship_order          args {"street_address","city","state","country","zip_code","items":[{"product_id","quantity"}]}  result {"tracking_id"}
- empty_cart          args {"user_id"}                              result {"status":"ok"}
- send_order_confirmation args {"email","order_id","shipping_tracking_id","shipping_cost_units","shipping_cost_nanos","shipping_currency","items"}  result {"status":"sent"}

Correctness checks that may catch faults: charge_total, paid_once, shipped_once, items_match_cart,
ship_address, paid_before_ship, cart_emptied, confirmation.

Example of a complete answer for BL_WRONG_QUANTITY:

package agent

import "fmt"

func init() {
	RegisterFault(GeneratedFault{
		Mode: "BL_WRONG_QUANTITY",
		Doc:  "ships one more of the first item than the customer ordered",
		Tool: "ship_order",
		TamperArgs: func(toolName, args string) (string, string) {
			if toolName != "ship_order" {
				return args, ""
			}
			m, ok := jsonObject(args)
			if !ok {
				return args, ""
			}
			items, _ := m["items"].([]any)
			if len(items) == 0 {
				return args, ""
			}
			first, ok := items[0].(map[string]any)
			if !ok {
				return args, ""
			}
			q := num(first["quantity"])
			first["quantity"] = q + 1
			return marshal(m), fmt.Sprintf("shipped %d of %v instead of %d", q+1, first["product_id"], q)
		},
	})
}

Answer with the Go file only, in one ```go code block, nothing else."""


def go_prompt(rec: dict, existing: list[str]) -> str:
    return (f"Write the fault mode {rec['id']}.\n"
            f"Title: {rec.get('title', '')}\n"
            f"Target: {rec.get('target', '')}\n"
            f"What to inject: {rec.get('inject', '')}\n"
            f"Expected symptom: {rec.get('expected_symptom', '')}\n"
            f"Should be detected by: {rec.get('detect', '')}\n"
            f"Modes that already exist (do not reuse their names): {', '.join(existing)}\n"
            f"The fault must actually fire on a normal order (2+ cart items, USD or EUR) and change something, "
            f"so the test run records an infection point.")


# ── providers ──────────────────────────────────────────────────────────────────

def _ollama(system: str, user: str, model: str | None) -> tuple[str, dict]:
    model = model or llm.current_model()
    t = time.time()
    r = httpx.post(f"{llm.OLLAMA_URL}/api/chat", timeout=httpx.Timeout(llm.LLM_TIMEOUT, connect=5.0), json={
        "model": model, "stream": False, "options": {"temperature": 0.1},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    if r.status_code >= 400:
        raise RuntimeError(f"Ollama {r.status_code} for model {model}: {r.text[:200]}")
    b = r.json()
    return b["message"]["content"], {"provider": "ollama", "model": b.get("model", model),
                                     "input_tokens": b.get("prompt_eval_count", 0),
                                     "output_tokens": b.get("eval_count", 0),
                                     "duration_s": round(time.time() - t, 1)}


def _anthropic(system: str, user: str, model: str | None) -> tuple[str, dict]:
    if not anthropic_available():
        raise RuntimeError("no ANTHROPIC_API_KEY: create the anthropic-api Secret (see COMMANDS.md)")
    import anthropic   # imported here so the recommender still starts without the package

    model = model or ANTHROPIC_MODEL
    t = time.time()
    client = anthropic.Anthropic()
    try:
        resp = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": ANTHROPIC_EFFORT},
            # on a policy decline the API retries on a fallback model in the same call
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as e:
        raise RuntimeError(f"Anthropic rejected the API key: {e.message}") from e
    except anthropic.RateLimitError as e:
        raise RuntimeError("Anthropic rate limit hit; try again in a minute") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Anthropic API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError(f"cannot reach the Anthropic API: {e}") from e
    if resp.stop_reason == "refusal":
        cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
        raise RuntimeError(f"Claude declined to write this fault (category: {cat})")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Claude's answer was cut off (max_tokens)")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text, {"provider": "anthropic", "model": resp.model, "input_tokens": resp.usage.input_tokens,
                  "output_tokens": resp.usage.output_tokens, "duration_s": round(time.time() - t, 1)}


def extract_code(text: str) -> str:
    m = re.search(r"```(?:go|golang)?\s*\n(.*?)```", text, re.S)
    code = (m.group(1) if m else text).strip()
    return code + "\n"


# ── checks ─────────────────────────────────────────────────────────────────────

def _strip_comments_and_strings(code: str) -> str:
    code = re.sub(r"//[^\n]*", "", code)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    code = re.sub(r"`[^`]*`", '""', code)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', code)


def imports(code: str) -> list[str]:
    out = re.findall(r'^import\s+(?:\w+\s+)?"([^"]+)"', code, re.M)
    for block in re.findall(r"^import\s*\((.*?)\)", code, re.M | re.S):
        out += re.findall(r'"([^"]+)"', block)
    return out


def validate(code: str, mode: str) -> list[str]:
    """Problems that stop a push. Compiling and testing happen in CI."""
    problems = []
    if not MODE_RE.match(mode or ""):
        problems.append(f"mode {mode!r} must look like FM_x_y, BL_NAME or INF_NAME")
    if len(code) > 20_000:
        problems.append("file is longer than 20 KB")
    if not re.match(r"\s*(//[^\n]*\n\s*)*package agent\b", code):
        problems.append("file must start with `package agent`")
    for imp in imports(code):
        if imp not in ALLOWED_IMPORTS:
            problems.append(f"import {imp!r} is not allowed")
    bare = _strip_comments_and_strings(code)
    for pat, what in FORBIDDEN:
        if re.search(pat, bare):
            problems.append(f"uses {what}")
    if bare.count("RegisterFault(") != 1:
        problems.append("must call RegisterFault exactly once")
    if not re.search(r'Mode:\s*"' + re.escape(mode or "") + r'"', code):
        problems.append(f'RegisterFault must use Mode: "{mode}"')
    if not re.search(r"\b(Fake|TamperArgs|TamperResult):\s*func", code):
        problems.append("needs at least one hook (Fake, TamperArgs or TamperResult)")
    if not re.search(r"func\s+init\s*\(\s*\)", bare):
        problems.append("RegisterFault must be called from func init()")
    if code.count("{") != code.count("}"):
        problems.append("unbalanced braces (answer cut off?)")
    return problems


def header(rec: dict, usage: dict) -> str:
    return (f"// Code generated by fault-recommender for {rec['id']} ({usage.get('provider')} "
            f"{usage.get('model')}). Review before merging to main.\n"
            f"// {rec.get('title', '')}\n\n")


def generate(rec: dict, existing: list[str], provider: str = "ollama", model: str | None = None) -> dict:
    """One fault file for rec. Returns {mode, path, code, problems, usage}."""
    mode = rec["id"]
    if mode in existing:
        raise ValueError(f"{mode} already exists on the agent")
    user = go_prompt(rec, existing)
    call = _anthropic if provider == "anthropic" else _ollama
    text, usage = call(GO_SYSTEM, user, model)
    code = extract_code(text)
    if not code.lstrip().startswith("// Code generated"):
        code = header(rec, usage) + code
    return {"mode": mode, "path": file_name(mode), "code": code, "problems": validate(code, mode), "usage": usage}
