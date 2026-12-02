"""
In-pod build: committed source -> go test -> go build -> image pushed to ghcr.io -> Deployment updated.

Everything runs inside the recommender pod, started from the GUI. No CI, no Docker daemon,
no root, and the root filesystem stays read-only:

    1. source   GET /repos/{repo}/tarball/{sha} from GitHub, only the agent folder is unpacked
    2. test     go vet ./... && go test ./...  (the agent's fault suite on its mock backend;
                a generated fault that leaves no evidence fails here and nothing is pushed)
    3. build    CGO_ENABLED=0 go build  -> one static binary
    4. image    imgbuild (go-containerregistry): FROM-scratch image assembled in memory,
                pushed to IMAGE:<sha12> and IMAGE:fault-gen
    5. deploy   PATCH the Deployment's container image (pinned by digest) via the K8s API,
                wait for the rollout

Scratch space is BUILD_DIR (default /build), an emptyDir; the Go toolchain and every module
the agent needs are baked into the image (GOPROXY=off), so the build needs no internet
except GitHub and ghcr.io.

Env:
    BUILD_DIR           emptyDir mount for sources, Go cache and the binary (default /build)
    AGENT_IMAGE         default ghcr.io/pauriccarr/engr-checkout-agent
    AGENT_DEPLOYMENT    default checkoutservice-agent (container AGENT_CONTAINER, default server)
    REGISTRY_USER       ghcr.io user name (default pauriccarr); the token is GITHUB_TOKEN
    K8S_API / K8S_TOKEN only for running outside a cluster (tests)
"""
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import httpx

from app.github import Client

BUILD_DIR = Path(os.environ.get("BUILD_DIR", "/build"))
AGENT_IMAGE = os.environ.get("AGENT_IMAGE", "ghcr.io/pauriccarr/engr-checkout-agent")
DEPLOYMENT = os.environ.get("AGENT_DEPLOYMENT", "checkoutservice-agent")
CONTAINER = os.environ.get("AGENT_CONTAINER", "server")
IMGBUILD = os.environ.get("IMGBUILD", "imgbuild")
STEP_TIMEOUT = int(os.environ.get("BUILD_STEP_TIMEOUT", "900"))
ROLLOUT_TIMEOUT = int(os.environ.get("ROLLOUT_TIMEOUT", "300"))
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class BuildError(RuntimeError):
    pass


# ── 1. source ──────────────────────────────────────────────────────────────────

def fetch_source(gh: Client, repo: str, sha: str, agent_path: str, dest: Path) -> int:
    """Unpack only agent_path of repo@sha into dest. Returns the number of files."""
    r = gh.http.get(f"{gh.api}/repos/{repo}/tarball/{sha}", headers=gh.headers, follow_redirects=True,
                    timeout=httpx.Timeout(120.0, connect=5.0))
    if r.status_code >= 300:
        raise BuildError(f"download {repo}@{sha[:7]}: HTTP {r.status_code}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    prefix = agent_path.strip("/") + "/" if agent_path.strip("/") else ""
    n = 0
    gomods = []
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tf:
        for m in tf.getmembers():
            parts = m.name.split("/", 1)            # first part is <owner>-<repo>-<sha>/
            if len(parts) == 2 and m.isfile() and (parts[1] == "go.mod" or parts[1].endswith("/go.mod")):
                gomods.append(parts[1][: -len("go.mod")].rstrip("/") or "(repo root)")
            if len(parts) < 2 or not parts[1].startswith(prefix) or not (m.isfile() or m.isdir()):
                continue
            rel = parts[1][len(prefix):]
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            m.name = rel
            tf.extract(m, dest, filter="data")      # refuses absolute paths, .., links out of dest
            n += m.isfile()
    if not (dest / "go.mod").exists():
        hint = f" Folders with a go.mod: {', '.join(sorted(gomods)[:5])}. Put one in the builder's source path." if gomods else ""
        raise BuildError(f"no go.mod under {agent_path or '(repo root)'} in {repo}@{sha[:7]}.{hint}")
    return n


# ── 2-4. test, build, image ────────────────────────────────────────────────────

def go_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "GITHUB_", "REGISTRY_", "K8S_"))}
    env.update(HOME=str(BUILD_DIR), GOCACHE=str(BUILD_DIR / "gocache"), GOTMPDIR=str(BUILD_DIR / "tmp"),
               TMPDIR=str(BUILD_DIR / "tmp"), GOPATH=str(BUILD_DIR / "gopath"), CGO_ENABLED="0",
               GOTOOLCHAIN="local", GOFLAGS=os.environ.get("GOFLAGS", "-mod=mod"),
               GOPROXY=os.environ.get("GOPROXY", "off"), GOMODCACHE=os.environ.get("GOMODCACHE", "/opt/gomod"))
    for d in ("gocache", "tmp", "gopath"):
        (BUILD_DIR / d).mkdir(parents=True, exist_ok=True)
    return env


def run(cmd: list[str], cwd: Path, env: dict, log, timeout: int = STEP_TIMEOUT) -> str:
    log("$ " + " ".join(cmd))
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out = []

    def read():
        for line in p.stdout:
            out.append(line)
            log("  " + line.rstrip())
    t = threading.Thread(target=read, daemon=True)
    t.start()
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        raise BuildError(f"`{' '.join(cmd[:2])}` took longer than {timeout}s") from None
    t.join(5)
    if rc != 0:
        raise BuildError(f"`{' '.join(cmd[:3])}` failed (exit {rc})")
    return "".join(out)


def push_image(binary: Path, tag: str, log, extra_tags=("fault-gen",)) -> dict:
    env = dict(os.environ)
    env.setdefault("REGISTRY_USER", os.environ.get("REGISTRY_USER", "pauriccarr"))
    cmd = [IMGBUILD, "-binary", str(binary), "-target", f"{AGENT_IMAGE}:{tag}"]
    for t in extra_tags:
        cmd += ["-tag", t]
    if os.environ.get("REGISTRY_INSECURE") == "true":
        cmd.append("-insecure")
    out = run(cmd, BUILD_DIR, env, log, timeout=600)
    return json.loads(out.strip().splitlines()[-1])


# ── 5. deploy ──────────────────────────────────────────────────────────────────

def _k8s() -> httpx.Client:
    api, tok, verify = os.environ.get("K8S_API"), os.environ.get("K8S_TOKEN", ""), True
    if not api:
        if not (SA_DIR / "token").exists():
            raise BuildError("not running in a cluster: cannot update the Deployment")
        api = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        tok, verify = (SA_DIR / "token").read_text().strip(), str(SA_DIR / "ca.crt")
    return httpx.Client(base_url=api, verify=verify, timeout=httpx.Timeout(30.0, connect=5.0),
                        headers={"Authorization": f"Bearer {tok}"} if tok else {})


def namespace() -> str:
    if os.environ.get("POD_NAMESPACE"):
        return os.environ["POD_NAMESPACE"]
    f = SA_DIR / "namespace"
    return f.read_text().strip() if f.exists() else "default"


def deploy(image: str, log) -> dict:
    path = f"/apis/apps/v1/namespaces/{namespace()}/deployments/{DEPLOYMENT}"
    with _k8s() as k:
        r = k.patch(path, headers={"Content-Type": "application/strategic-merge-patch+json"},
                    content=json.dumps({"spec": {"template": {"spec": {"containers": [{"name": CONTAINER, "image": image}]}}}}))
        if r.status_code >= 300:
            raise BuildError(f"update deploy/{DEPLOYMENT}: HTTP {r.status_code} {r.text[:200]}")
        gen = r.json()["metadata"]["generation"]
        log(f"deploy/{DEPLOYMENT} {CONTAINER} -> {image}")
        t0 = time.time()
        while time.time() - t0 < ROLLOUT_TIMEOUT:
            d = k.get(path).json()
            st, want = d.get("status", {}), d["spec"].get("replicas", 1)
            done = (st.get("observedGeneration", 0) >= gen and st.get("updatedReplicas", 0) == want
                    and st.get("availableReplicas", 0) >= want and st.get("replicas", 0) == want)
            if done:
                log(f"rollout complete ({want}/{want} pods on the new image)")
                return {"deployment": DEPLOYMENT, "image": image, "seconds": round(time.time() - t0)}
            time.sleep(3)
    raise BuildError(f"rollout of {DEPLOYMENT} not finished after {ROLLOUT_TIMEOUT}s (kubectl rollout status deploy/{DEPLOYMENT})")


# ── the job ────────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_busy = {"mode": None}


def busy() -> str | None:
    return _busy["mode"]


def build_and_deploy(repo: str, sha: str, agent_path: str, log, gh: Client | None = None,
                     do_deploy: bool = True) -> dict:
    gh = gh or Client()
    src, out = BUILD_DIR / "src", BUILD_DIR / "out"
    t0 = time.time()
    log(f"[1/5] source: {repo}@{sha[:7]} {agent_path}")
    n = fetch_source(gh, repo, sha, agent_path, src)
    log(f"      {n} files")
    env = go_env()
    log("[2/5] test")
    run(["go", "vet", "./..."], src, env, log)
    run(["go", "test", "./...", "-count=1"], src, env, log)
    log("[3/5] build")
    out.mkdir(parents=True, exist_ok=True)
    run(["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(out / "checkoutservice"), "."], src, env, log)
    log("[4/5] image")
    img = push_image(out / "checkoutservice", sha[:12], log)
    log(f"      pushed {', '.join(img['refs'])} ({img['digest'][:19]})")
    result = {"image": img, "build_seconds": round(time.time() - t0)}
    if do_deploy:
        log("[5/5] deploy")
        result["deploy"] = deploy(img["pinned"], log)
    shutil.rmtree(src, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)
    return result


def start(mode: str, job, on_done) -> bool:
    with _lock:
        if _busy["mode"]:
            return False
        _busy["mode"] = mode

    def go():
        try:
            on_done(job(), None)
        except Exception as e:   # noqa: BLE001 - reported in the GUI
            on_done(None, f"{type(e).__name__}: {e}")
        finally:
            _busy["mode"] = None

    threading.Thread(target=go, daemon=True).start()
    return True
