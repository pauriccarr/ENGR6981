"""
Fault Injection Recommender: scans the services in the namespace and recommends fault injections.

Config (env):
    AGENTS              same JSON map as the dashboard (ConfigMap faultlab-dashboard)
    OLLAMA_SERVICE_URL  in-cluster Ollama, e.g. http://ollama.pauric-test.svc.cluster.local:11434
    OLLAMA_MODEL        default model (the GUI can pick another per scan/campaign, see /api/models)
    RESULTS_DIR         where recommendations.json is written (default /results)
    SCAN_ON_START       run a scan when the pod starts (default true)
    SCAN_INTERVAL       seconds between automatic scans, 0 = off (default 0)
    GITHUB_TOKEN        (Secret github-push) lets the fault builder commit generated faults
    GIT_REPO            owner/name the agents' source lives in (or AGENT_REPOS, see pipeline.py)
    ANTHROPIC_API_KEY   (Secret anthropic-api, optional) lets scans, campaigns and the fault builder use Claude
    ANTHROPIC_MODELS    Claude models offered in the model dropdown (comma separated)
"""
import json
import os
import shutil
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse

from app import builder, codegen, llm, pipeline
from app.github import GitHubError, token as github_token
from app.campaign import canary_pick, run_campaign
from app.discovery import discover
from app.recommender import recommend

RESULTS = Path(os.environ.get("RESULTS_DIR", "/results")) / "recommendations.json"
CAMPAIGNS = RESULTS.with_name("campaigns.json")
SCAN_ON_START = os.environ.get("SCAN_ON_START", "true").lower() == "true"
SCAN_INTERVAL = int(os.environ.get("SCAN_INTERVAL", "0"))

_lock = threading.Lock()
_state = {"running": False, "log": "", "started_at": None, "finished_at": None, "progress": ""}
_latest: dict = {}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _log(line: str):
    _state["log"] += f"{time.strftime('%H:%M:%S')} {line}\n"


def _scan(only: list[str] | None, use_llm: bool, model: str | None = None):
    with llm.using(model):
        _scan_inner(only, use_llm)


def _scan_inner(only: list[str] | None, use_llm: bool):
    global _latest
    try:
        _state.update(log="", started_at=_now(), finished_at=None)
        d = discover()
        names = [n for n in d["services"] if not only or n in only]
        _log(f"discovered {len(d['services'])} services in '{d['namespace']}' via {d['source']}")
        use_llm = use_llm and llm.available()
        _log(f"LLM {'on (' + llm.current_model() + ')' if use_llm else 'off or unreachable, rules only'}")
        t_scan, llm_s, llm_tok = time.time(), 0.0, 0
        out = dict(_latest.get("services", {})) if only else {}
        for i, name in enumerate(names, 1):
            _state["progress"] = f"{i}/{len(names)} {name}"
            t = time.time()
            out[name] = recommend(d["services"][name], use_llm=use_llm)
            out[name]["profile"] = d["services"][name]
            err = out[name]["llm_error"]
            u = out[name].get("llm_usage") or {}
            llm_s += u.get("duration_s") or 0
            llm_tok += (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)
            _log(f"{name}: {len(out[name]['recommendations'])} recs in {time.time() - t:.1f}s"
                 + (f" (LLM error: {err})" if err else ""))
        _latest = {"generated_at": _now(), "namespace": d["namespace"], "source": d["source"],
                   "llm": llm.current_model() if use_llm else None,
                   "elapsed_s": round(time.time() - t_scan, 1), "llm_seconds": round(llm_s, 1), "llm_tokens": llm_tok, "services": out}
        try:
            RESULTS.parent.mkdir(parents=True, exist_ok=True)
            RESULTS.write_text(json.dumps(_latest, indent=2))
        except OSError as e:
            _log(f"could not save {RESULTS}: {e}")
        _log("done")
    except Exception as e:
        _log(f"scan failed: {type(e).__name__}: {e}")
    finally:
        _state.update(running=False, finished_at=_now(), progress="")


def start_scan(only=None, use_llm=True, model=None) -> bool:
    with _lock:
        if _state["running"]:
            return False
        _state["running"] = True
    threading.Thread(target=_scan, args=(only, use_llm, model), daemon=True).start()
    return True


# ── automated campaigns (recommend -> plan -> run -> judge -> learn) ─────────

_camp_lock = threading.Lock()
_camp = {"running": False, "log": "", "started_at": None, "finished_at": None, "request": None, "error": None}
_campaigns: list = []


def _clog(line: str):
    _camp["log"] += f"{time.strftime('%H:%M:%S')} {line}\n"


def _run_campaign(req: dict):
    try:
        _camp.update(log="", started_at=_now(), finished_at=None, error=None, request=req)
        rep = run_campaign(req["service"], budget=int(req.get("budget", 4)), rounds=int(req.get("rounds", 1)),
                           strategy=req.get("strategy", "llm"), use_llm=req.get("llm", True), log=_clog,
                           model=req.get("model"))
        profile = rep.pop("_profile")
        _campaigns.append(rep)
        del _campaigns[:-20]
        try:
            CAMPAIGNS.parent.mkdir(parents=True, exist_ok=True)
            CAMPAIGNS.write_text(json.dumps(_campaigns, indent=2))
        except OSError as e:
            _clog(f"could not save {CAMPAIGNS}: {e}")
        # keep the recommendations tab in step with what the campaign learned
        svc = rep["service"]
        _latest.setdefault("services", {})
        _latest.setdefault("generated_at", rep["finished_at"])
        _latest.setdefault("namespace", profile.get("namespace", ""))
        _latest.setdefault("source", "campaign")
        _latest.setdefault("llm", rep["llm"])
        _latest["services"][svc] = {**(_latest["services"].get(svc) or {}), "service": svc, "base": profile.get("base"),
                                    "is_agent": True, "lang": rep["lang"], "profile": profile,
                                    "recommendations": rep["next_recommendations"],
                                    "summary": rep.get("summary") or (_latest["services"].get(svc) or {}).get("summary", ""),
                                    "llm_error": None, "campaign_at": rep["finished_at"]}
    except Exception as e:
        _camp["error"] = f"{type(e).__name__}: {e}"
        _clog(f"campaign failed: {_camp['error']}")
    finally:
        _camp.update(running=False, finished_at=_now())


def _scheduler():
    while True:
        time.sleep(SCAN_INTERVAL)
        start_scan()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _latest
    try:
        _latest = json.loads(RESULTS.read_text())
    except (OSError, ValueError):
        pass
    try:
        _campaigns.extend(json.loads(CAMPAIGNS.read_text()))
    except (OSError, ValueError):
        pass
    if SCAN_ON_START:
        start_scan()
    if SCAN_INTERVAL > 0:
        threading.Thread(target=_scheduler, daemon=True).start()
    yield


app = FastAPI(title="Fault Injection Recommender", lifespan=lifespan)


@app.get("/api/services")
def services():
    """Live discovery only (no LLM): what the recommender can see right now."""
    return discover()


def _model(body: dict) -> str | None:
    """Validate the model a request asks for; 400 if Ollama is up and it isn't pulled,
    or if it's a claude-* model and there is no ANTHROPIC_API_KEY."""
    if not body.get("llm", True):
        return None
    try:
        return llm.resolve(body.get("model"))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/models")
def models():
    """Models the GUI can pick from: what Ollama has pulled, plus the env default, plus Claude models
    (Anthropic API, usable when the anthropic-api Secret provides ANTHROPIC_API_KEY)."""
    have = llm.models()
    up = bool(have)
    if not up:
        with llm.using(llm.OLLAMA_MODEL):
            up = llm.available()
    return {"default": llm.OLLAMA_MODEL, "models": have, "ollama_up": up,
            "claude": {"available": llm.claude_available(), "models": llm.claude_models(),
                       "default": llm.ANTHROPIC_MODEL}}


@app.post("/api/scan")
def scan(body: dict | None = None):
    """{"llm": true, "model": "qwen2.5:3b" | "claude-opus-5-5", "services": [...]}; model defaults to OLLAMA_MODEL"""
    body = body or {}
    if not start_scan(body.get("services") or None, body.get("llm", True), _model(body)):
        return {"status": "busy"}
    return {"status": "started"}


@app.get("/api/status")
def status():
    return _state


@app.get("/api/recommendations")
def recommendations():
    return _latest or {"services": {}}


@app.get("/api/recommendations/{service}")
def recommendation(service: str):
    s = (_latest.get("services") or {}).get(service)
    if not s:
        raise HTTPException(404, f"no recommendations for '{service}' yet")
    return s


@app.get("/api/recommendations/{service}/stubs", response_class=PlainTextResponse)
def stubs(service: str):
    """Paste-ready maybe_* helpers and the ALL_MODES line for the agent's fault_injection.py."""
    s = recommendation(service)
    new = [r for r in s["recommendations"] if r.get("stub") and r["status"] == "new"]
    modes = (s["profile"].get("agent") or {}).get("modes") or ["NONE"]
    if s.get("lang") == "go":
        head = f"// {service}: add to agent/faults.go\n// var Modes = []string{{{', '.join(chr(34) + m + chr(34) for m in modes + [r['id'] for r in new])}}}\n\n"
    else:
        head = f"# {service}: add to fault_injection.py\n# ALL_MODES = {modes + [r['id'] for r in new]}\n\n"
    return head + "\n\n".join(r["stub"] for r in new)


@app.post("/api/campaign")
def campaign(body: dict):
    """{"service": "checkoutservice-agent", "budget": 4, "rounds": 1, "strategy": "llm|rules|all", "llm": true,
        "model": "llama3.2:3b"}   model defaults to OLLAMA_MODEL"""
    if not body.get("service"):
        raise HTTPException(400, "service is required")
    if body.get("strategy", "llm") not in ("llm", "rules", "all"):
        raise HTTPException(400, "strategy must be llm, rules or all")
    body = {**body, "model": _model(body)}
    with _camp_lock:
        if _camp["running"]:
            return {"status": "busy"}
        _camp["running"] = True
    threading.Thread(target=_run_campaign, args=(body,), daemon=True).start()
    return {"status": "started"}


@app.get("/api/campaign")
def campaign_status():
    """Progress of the current campaign plus the latest report."""
    return {**_camp, "latest": _campaigns[-1] if _campaigns else None}


@app.get("/api/campaigns")
def campaigns():
    """Every saved campaign, one summary row each (for comparing strategies in the report)."""
    return [{"service": c["service"], "strategy": c["strategy"], "llm": c["llm"], "model": c["llm"],
             "started_at": c["started_at"], "elapsed_s": c["elapsed_s"], "rounds": len(c["rounds"]), **c["score"],
             "llm_tokens": c["llm_usage"]["input_tokens"] + c["llm_usage"]["output_tokens"],
             "llm_seconds": c["llm_usage"].get("llm_seconds")} for c in _campaigns]


@app.get("/api/canary-fault/{service}")
def canary_fault(service: str):
    """The fault to use for the canary rollback demo, picked from the agent's latest evidence."""
    d = discover()
    from app.campaign import _find
    try:
        p = _find(d, service)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    for c in reversed(_campaigns):   # campaign history covers more modes than the agent's last run
        if c["service"] == p["name"]:
            return {**c["canary_pick"], "source": "campaign"}
    return {**canary_pick((p.get("agent") or {}).get("results")), "source": "agent results"}


# ── fault builder: recommendation -> code -> GitHub -> build in this pod -> deploy -> test

def _agent(service: str) -> dict:
    from app.campaign import _find
    try:
        p = _find(discover(), service)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    if not p.get("agent") or not p["agent"].get("url"):
        raise HTTPException(400, f"{service} is not an agent with a /ui test runner")
    return p


@app.get("/api/builder")
def builder_config():
    """What the fault builder can do: providers, repos, token, and every fault in the pipeline."""
    return {"providers": {"ollama": {"default_model": llm.OLLAMA_MODEL},
                          "anthropic": {"available": codegen.anthropic_available(), "default_model": codegen.ANTHROPIC_MODEL}},
            "github_token": bool(github_token()), "repos": pipeline.repos(),
            "image": builder.AGENT_IMAGE, "deployment": builder.DEPLOYMENT, "building": builder.busy(),
            "go": bool(shutil.which("go")), "imgbuild": bool(shutil.which(builder.IMGBUILD)),
            "pipeline": [{k: v for k, v in e.items() if k != "code"} for e in pipeline.all_entries()]}


@app.post("/api/generate")
def generate(body: dict):
    """{"service": "checkoutservice-agent", "fault": "BL_DOUBLE_CHARGE", "provider": "ollama|anthropic", "model": ""}"""
    service, fault = body.get("service"), body.get("fault")
    provider = body.get("provider", "ollama")
    if provider not in ("ollama", "anthropic"):
        raise HTTPException(400, "provider must be ollama or anthropic")
    s = (_latest.get("services") or {}).get(service)
    if not s:
        raise HTTPException(404, f"no recommendations for '{service}' yet: run a scan")
    if s.get("lang") != "go":
        raise HTTPException(400, f"code generation supports the Go checkout agent; {service} is {s.get('lang')}")
    rec = next((r for r in s["recommendations"] if r["id"] == fault), None)
    if not rec:
        raise HTTPException(404, f"{fault} is not among the recommendations for {service}")
    existing = (s.get("profile", {}).get("agent") or {}).get("modes") or []
    model = body.get("model") or None
    if provider == "ollama":
        try:
            model = llm.resolve(model)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    try:
        gen = codegen.generate(rec, existing, provider, model)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:   # noqa: BLE001 - LLM/provider failures go back to the GUI
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e
    pipeline.remember_generated(service, gen)
    return gen


@app.get("/api/source/{service}")
def source_defaults(service: str):
    """Default repo / branch / source path for an agent (from AGENT_REPOS or GIT_* env)."""
    try:
        return pipeline.source(service)
    except ValueError:
        cfg = pipeline.repo_for(service) or {}
        return {"repo": cfg.get("repo", ""), "branch": cfg.get("branch", "fault-gen"), "path": cfg.get("path", "")}


@app.post("/api/locate")
def locate(body: dict):
    """{"service", "repo"?, "branch"?} -> folders in the repo that have a go.mod (agent-looking ones first)."""
    try:
        return pipeline.locate(body.get("service", ""), body.get("repo"), body.get("branch"))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except GitHubError as e:
        raise HTTPException(502, str(e)) from e


@app.post("/api/validate")
def validate(body: dict):
    """{"mode": "BL_X", "code": "..."} -> problems (for edits made in the GUI)"""
    return {"problems": codegen.validate(body.get("code", ""), body.get("mode", ""))}


@app.post("/api/publish")
def publish(body: dict):
    """{"service", "mode", "code", "repo"?, "branch"?, "path"?, "message"?, "overwrite"?, "build"?}:
    commit the fault file (repo/branch/path from the GUI, else GIT_* env),
    then (build=true, the default) build, push and deploy it from this pod."""
    try:
        e = pipeline.publish(body.get("service", ""), body.get("mode", ""), body.get("code", ""),
                             body.get("message"), bool(body.get("overwrite")), repo=body.get("repo"),
                             branch=body.get("branch"), path=body.get("path"))
        if body.get("build", True):
            pipeline.start_build(e["mode"])
            e = pipeline.entry(e["mode"])
        return e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except GitHubError as e:
        raise HTTPException(502, str(e)) from e


@app.get("/api/pipeline/{mode}")
def pipeline_status(mode: str):
    """Commit -> build in the pod (test, image, deploy) -> live on the agent -> test result."""
    e = pipeline.entry(mode)
    if not e:
        raise HTTPException(404, f"{mode} is not in the pipeline")
    url = None
    try:
        url = _agent(e["service"])["agent"]["url"]
    except HTTPException:
        pass
    return pipeline.refresh(mode, url)


@app.post("/api/pipeline/{mode}/build")
def pipeline_build(mode: str):
    """Build the committed fault in this pod: go test, go build, push image, update the Deployment."""
    if not pipeline.entry(mode):
        raise HTTPException(404, f"{mode} is not in the pipeline")
    try:
        ok = pipeline.start_build(mode)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"status": "started" if ok else "busy", "busy_with": builder.busy()}


@app.post("/api/pipeline/{mode}/test")
def pipeline_test(mode: str):
    """Run NONE + the new mode on the agent's test runner."""
    e = pipeline.entry(mode)
    if not e:
        raise HTTPException(404, f"{mode} is not in the pipeline")
    url = _agent(e["service"])["agent"]["url"]
    if not pipeline.start_test(mode, url):
        return {"status": "busy"}
    return {"status": "started"}


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).with_name("ui.html")).read_text()
