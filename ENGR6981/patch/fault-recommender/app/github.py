"""
GitHub side of the fault pipeline, done with the REST API only: no clone, no
git binary, nothing written to disk, so the pod keeps readOnlyRootFilesystem.

    commit()        one commit on a branch (created from the default branch if new)
                    via the Git Data API: tree with the file inline, commit, move ref
    (the image is built in this pod from the commit, see builder.py)

Env:
    GITHUB_TOKEN    from the github-push Secret: a classic PAT with `repo` and
                    `write:packages` (commits here, image push to ghcr.io in builder.py).
    GITHUB_API      default https://api.github.com
"""
import os
from urllib.parse import quote

import httpx

API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")


class GitHubError(RuntimeError):
    def __init__(self, status: int, msg: str):
        super().__init__(f"GitHub HTTP {status}: {msg}")
        self.status = status


def token() -> str:
    return os.environ.get("GITHUB_TOKEN", "").strip()


def _ref(branch: str) -> str:
    return "/".join(quote(p, safe="") for p in branch.split("/"))


class Client:
    def __init__(self, tok: str | None = None, api: str | None = None, http: httpx.Client | None = None):
        self.http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0))
        self.api = (api or API).rstrip("/")
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                        "User-Agent": "fault-recommender"}
        if tok if tok is not None else token():
            self.headers["Authorization"] = f"Bearer {tok if tok is not None else token()}"

    def _do(self, method: str, path: str, json=None, params=None):
        r = self.http.request(method, self.api + path, json=json, params=params, headers=self.headers)
        if r.status_code >= 300:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise GitHubError(r.status_code, msg[:300])
        return r.json() if r.content else {}

    def head(self, repo: str, branch: str, base: str | None = None) -> tuple[str, bool]:
        """SHA the branch points at; creates it from base (or the default branch) if missing."""
        try:
            return self._do("GET", f"/repos/{repo}/git/ref/heads/{_ref(branch)}")["object"]["sha"], False
        except GitHubError as e:
            if e.status != 404:
                raise
        base = base or self._do("GET", f"/repos/{repo}")["default_branch"]
        sha = self._do("GET", f"/repos/{repo}/git/ref/heads/{_ref(base)}")["object"]["sha"]
        self._do("POST", f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})
        return sha, True

    def commit(self, repo: str, branch: str, files: dict[str, str], message: str, base: str | None = None) -> dict:
        """Write files ({path: content}) as one commit on top of the branch head."""
        head, created = self.head(repo, branch, base)
        tree_sha = self._do("GET", f"/repos/{repo}/git/commits/{head}")["tree"]["sha"]
        tree = self._do("POST", f"/repos/{repo}/git/trees", json={
            "base_tree": tree_sha,
            "tree": [{"path": p, "mode": "100644", "type": "blob", "content": c} for p, c in files.items()]})
        c = self._do("POST", f"/repos/{repo}/git/commits",
                     json={"message": message, "tree": tree["sha"], "parents": [head]})
        # not forced: if someone pushed meanwhile this fails instead of dropping their commit
        self._do("PATCH", f"/repos/{repo}/git/refs/heads/{_ref(branch)}", json={"sha": c["sha"], "force": False})
        return {"repo": repo, "branch": branch, "sha": c["sha"], "url": c.get("html_url"),
                "files": list(files), "branch_created": created}

    def exists(self, repo: str, branch: str | None, path: str) -> bool:
        """path exists on branch (None = the default branch); False if the branch doesn't exist."""
        try:
            self._do("GET", f"/repos/{repo}/contents/{quote(path)}", params={"ref": branch} if branch else None)
            return True
        except GitHubError as e:
            if e.status == 404:
                return False
            raise

    def go_modules(self, repo: str, ref: str | None = None) -> list[dict]:
        """Every folder in the repo with a go.mod, best match first: folders that look like
        the checkout agent (agent/faults.go next to go.mod) come first."""
        if not ref:
            ref = self._do("GET", f"/repos/{repo}")["default_branch"]
        try:
            tree = self._do("GET", f"/repos/{repo}/git/trees/{_ref(ref)}", params={"recursive": "1"})
        except GitHubError as e:
            if e.status != 404:
                raise
            ref = self._do("GET", f"/repos/{repo}")["default_branch"]
            tree = self._do("GET", f"/repos/{repo}/git/trees/{_ref(ref)}", params={"recursive": "1"})
        paths = {t["path"] for t in tree.get("tree", []) if t.get("type") == "blob"}
        out = []
        for p in paths:
            if p == "go.mod" or p.endswith("/go.mod"):
                d = p[: -len("go.mod")].rstrip("/")
                pre = d + "/" if d else ""
                out.append({"path": d, "agent": f"{pre}agent/faults.go" in paths,
                            "plugin": f"{pre}agent/generated.go" in paths})
        out.sort(key=lambda m: (not m["plugin"], not m["agent"], m["path"]))
        return out
