"""
Fault pipeline: recommendation -> generated code -> GitHub -> build in this pod -> live -> test run.

    generate   codegen.generate()                    LLM writes agent/fault_gen_<mode>.go
    publish    github.Client.commit()                 one commit on GIT_BRANCH (default fault-gen)
    build      builder.build_and_deploy()             in this pod: go test, go build, push the image
                                                      to ghcr.io, update the agent's Deployment
    live       GET {agent}/ui/modes                   the new pod lists the mode
    test       POST {agent}/ui/run ["NONE", mode]     the agent's own test runner, as campaigns do

State is kept in memory (one entry per mode) and is lost on restart; the commit
and the CI run on GitHub are the record.

Env:
    AGENT_REPOS   JSON {service: {"repo": "owner/name", "path": "src/checkoutservice_agent",
                  "branch": "fault-gen"}}. Without it, GIT_REPO (+ GIT_BRANCH) configures the
                  checkout agent only.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

import httpx

from app import builder, codegen
from app.campaign import run_on_agent
from app.github import Client, token


def _now():
    return datetime.now(timezone.utc).isoformat()


def repos() -> dict:
    raw = os.environ.get("AGENT_REPOS", "").strip()
    if raw:
        return json.loads(raw)
    repo = os.environ.get("GIT_REPO", "").strip()
    if not repo:
        return {}
    return {"checkoutservice-agent": {"repo": repo, "path": os.environ.get("GIT_AGENT_PATH", "src/checkoutservice_agent"),
                                      "branch": os.environ.get("GIT_BRANCH", "fault-gen")}}


def repo_for(service: str) -> dict | None:
    """Exact name first, then by base name (checkout = checkoutservice-agent)."""
    from app.discovery import base_name
    cfg = repos()
    if service in cfg:
        return cfg[service]
    return next((v for k, v in cfg.items() if base_name(k) == base_name(service)), None)


_lock = threading.Lock()
_state: dict[str, dict] = {}   # mode -> pipeline entry


def entry(mode: str) -> dict:
    return _state.get(mode) or {}


def all_entries() -> list[dict]:
    return sorted(_state.values(), key=lambda e: e.get("updated_at") or "", reverse=True)


def _set(mode: str, **kw):
    with _lock:
        e = _state.setdefault(mode, {"mode": mode})
        e.update(kw, updated_at=_now())
        return dict(e)


def remember_generated(service: str, gen: dict):
    _set(gen["mode"], service=service, stage="generated", code=gen["code"], path=gen["path"],
         problems=gen["problems"], usage=gen["usage"], commit=None, build=None, test=None, error=None)


REPO_RE = __import__("re").compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = __import__("re").compile(r"^[A-Za-z0-9._/-]+$")


def source(service: str, repo: str | None = None, branch: str | None = None, path: str | None = None) -> dict:
    """Where the agent's source lives: GUI values win, then AGENT_REPOS / GIT_* env."""
    cfg = dict(repo_for(service) or {})
    repo = (repo or cfg.get("repo") or "").strip().removeprefix("https://github.com/").removesuffix(".git")
    branch = (branch or cfg.get("branch") or "fault-gen").strip()
    path = (path if path is not None else cfg.get("path", "")).strip().strip("/")
    if not REPO_RE.match(repo):
        raise ValueError(f"repo must look like owner/name, got {repo!r} (set it in the builder or GIT_REPO)")
    if not BRANCH_RE.match(branch) or ".." in branch or branch.startswith(("-", "/")):
        raise ValueError(f"bad branch name {branch!r}")
    if ".." in path.split("/") or path.startswith(".git"):
        raise ValueError(f"bad source path {path!r}")
    return {"repo": repo, "branch": branch, "path": path, "base": cfg.get("base")}


def locate(service: str, repo: str | None = None, branch: str | None = None, client: Client | None = None) -> dict:
    """Folders with a go.mod in the repo (branch if it exists, else the default branch)."""
    src = source(service, repo, branch, "")
    gh = client or Client()
    return {"repo": src["repo"], "candidates": gh.go_modules(src["repo"], src["branch"])}


def _check_path(gh: Client, src: dict):
    gomod = f"{src['path']}/go.mod" if src["path"] else "go.mod"
    if gh.exists(src["repo"], src["branch"], gomod) or gh.exists(src["repo"], None, gomod):
        return
    try:
        cands = [c["path"] or "(repo root)" for c in gh.go_modules(src["repo"], src["branch"])[:5]]
    except Exception:   # noqa: BLE001 - suggestions are best effort
        cands = []
    hint = f" Folders with a go.mod: {', '.join(cands)}." if cands else ""
    raise ValueError(f"no go.mod at {src['repo']}/{gomod or 'go.mod'}: the source path is wrong.{hint}")


def publish(service: str, mode: str, code: str, message: str | None = None, overwrite: bool = False,
            client: Client | None = None, repo: str | None = None, branch: str | None = None,
            path: str | None = None) -> dict:
    if not (client or token()):
        raise ValueError("no GitHub token: create the github-push Secret (see COMMANDS.md)")
    src = source(service, repo, branch, path)
    problems = codegen.validate(code, mode)
    if problems:
        raise ValueError("the code has problems: " + "; ".join(problems))
    gh = client or Client()
    _check_path(gh, src)
    fpath = f"{src['path']}/{codegen.file_name(mode)}" if src["path"] else codegen.file_name(mode)
    if not overwrite and gh.exists(src["repo"], src["branch"], fpath):
        raise ValueError(f"{fpath} is already on {src['branch']}; tick 'replace' to overwrite it")
    commit = gh.commit(src["repo"], src["branch"], {fpath: code},
                       message or f"Add generated fault {mode}\n\nGenerated by fault-recommender; built and deployed from its pod.",
                       base=src.get("base"))
    return _set(mode, service=service, stage="committed", code=code, path=fpath, src=src, commit=commit,
                build=None, test=None, error=None)


def _agent_modes(url: str) -> list[str]:
    try:
        return httpx.get(f"{url.rstrip('/')}/ui/modes", timeout=5.0).json().get("modes") or []
    except (httpx.HTTPError, ValueError):
        return []


def start_build(mode: str) -> bool:
    """Build the committed source in this pod, push the image, update the Deployment."""
    e = entry(mode)
    if not e.get("commit"):
        raise ValueError(f"{mode} has no commit yet: push it to GitHub first")
    src = e.get("src") or source(e["service"])
    lines: list[str] = []

    def log(s):
        lines.append(s)
        with _lock:
            _state[mode]["build"]["log"] = "\n".join(lines[-400:])

    def job():
        return builder.build_and_deploy(e["commit"]["repo"], e["commit"]["sha"], src["path"], log)

    def done(res, err):
        b = {"running": False, "finished_at": _now(), "log": "\n".join(lines[-400:])}
        if err:
            _set(mode, stage="build_failed", build={**b, "error": err})
        else:
            _set(mode, stage="deployed", build={**b, **res})

    if builder.busy():
        return False
    _set(mode, stage="building", build={"running": True, "started_at": _now(), "log": ""}, test=None, error=None)
    if not builder.start(mode, job, done):
        _set(mode, stage="committed", build=None)
        return False
    return True


def refresh(mode: str, agent_url: str | None) -> dict:
    """Live once the agent's new pod lists the mode in /ui/modes."""
    e = entry(mode)
    if not e:
        raise KeyError(mode)
    if e.get("stage") in ("deployed", "generated", "committed") and agent_url and mode in _agent_modes(agent_url):
        e = _set(mode, stage="live", live_at=_now())
    return e


def start_test(mode: str, agent_url: str, log=print) -> bool:
    e = entry(mode)
    if (e.get("test") or {}).get("running"):
        return False
    _set(mode, test={"running": True, "started_at": _now(), "log": ""})

    def run():
        lines = []

        def tlog(s):
            lines.append(f"{time.strftime('%H:%M:%S')} {s}")
            _state[mode]["test"]["log"] = "\n".join(lines[-200:])
        try:
            res = run_on_agent(agent_url, ["NONE", mode], tlog)
            rows = {r.get("fault_mode"): r for r in res.get("results") or []}
            row, base = rows.get(mode), rows.get("NONE")
            verdict = "no result"
            if row:
                caught = row.get("failed_checks") or ([] if row.get("detected_by") != "agent" else ["agent"])
                verdict = ("caught by " + ", ".join(caught)) if caught else (
                    "GAP: entered, not caught" if row.get("infection_point") else "no evidence (fault did not fire)")
            _set(mode, stage="tested", test={"running": False, "finished_at": _now(), "row": row, "baseline": base,
                                             "verdict": verdict, "log": "\n".join(lines[-200:])})
        except Exception as ex:   # noqa: BLE001 - shown to the user
            _set(mode, test={"running": False, "finished_at": _now(), "error": f"{type(ex).__name__}: {ex}",
                             "log": "\n".join(lines[-200:])})

    threading.Thread(target=run, daemon=True).start()
    return True
