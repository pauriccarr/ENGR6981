"""Fault builder checks (no cluster, no LLM, no GitHub):  python -m pytest -q tests"""
from pathlib import Path

from app import codegen, pipeline

GOOD = (Path(__file__).parent / "fault_gen_example.go").read_text()


def test_example_passes_checks():
    assert codegen.validate(GOOD, "BL_WRONG_QUANTITY") == []


def test_checks_catch_unsafe_or_broken_code():
    bad = {
        "os": GOOD.replace('import "fmt"', 'import (\n\t"fmt"\n\t"os"\n)'),
        "no register": GOOD.replace("RegisterFault(", "Register("),
        "wrong mode": GOOD.replace('"BL_WRONG_QUANTITY"', '"BL_OTHER"'),
        "goroutine": GOOD.replace("q := num", "go func() {}()\n\t\t\tq := num"),
        "cut off": GOOD[: len(GOOD) // 2],
        "package": GOOD.replace("package agent", "package main"),
    }
    for name, code in bad.items():
        assert codegen.validate(code, "BL_WRONG_QUANTITY"), name


def test_strings_and_comments_do_not_trip_the_checks():
    code = GOOD.replace('"ships one more', '"no os. or net here, ships one more')
    assert codegen.validate(code, "BL_WRONG_QUANTITY") == []


def test_extract_code_from_markdown():
    assert codegen.extract_code("Sure:\n```go\npackage agent\n```\nbye").strip() == "package agent"


class FakeGH:
    def __init__(self, root="src/checkoutservice_agent/"):
        self.commits = []
        self.root = root

    def exists(self, repo, branch, path):
        return path.endswith("go.mod") and path.startswith(self.root) or any(path in c[2] for c in self.commits)

    def go_modules(self, repo, ref=None):
        return [{"path": self.root.rstrip("/"), "agent": True, "plugin": True}]

    def commit(self, repo, branch, files, message, base=None):
        self.commits.append((repo, branch, files, message))
        return {"repo": repo, "branch": branch, "sha": "abc1234def", "url": "u", "files": list(files)}



def test_publish_commits_one_file_under_the_agent(monkeypatch):
    monkeypatch.setenv("GIT_REPO", "o/r")
    monkeypatch.delenv("AGENT_REPOS", raising=False)
    gh = FakeGH()
    e = pipeline.publish("checkout", "BL_WRONG_QUANTITY", GOOD, client=gh)
    repo, branch, files, _ = gh.commits[0]
    assert (repo, branch) == ("o/r", "fault-gen")
    assert list(files) == ["src/checkoutservice_agent/agent/fault_gen_bl_wrong_quantity.go"]
    assert e["stage"] == "committed"
    try:
        pipeline.publish("checkout", "BL_WRONG_QUANTITY", GOOD, client=gh)
        raise AssertionError("second publish should need overwrite")
    except ValueError:
        pass
    assert pipeline.refresh("BL_WRONG_QUANTITY", None)["stage"] == "committed"


def test_publish_refuses_code_with_problems(monkeypatch):
    monkeypatch.setenv("GIT_REPO", "o/r")
    try:
        pipeline.publish("checkout", "BL_X", "package agent\n", client=FakeGH())
        raise AssertionError("should refuse")
    except ValueError as e:
        assert "problems" in str(e)


def test_fetch_source_unpacks_only_the_agent_folder(tmp_path):
    import io
    import tarfile

    import httpx

    from app.builder import BuildError, fetch_source
    from app.github import Client

    def tarball(files):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in files.items():
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    body = tarball({"o-r-abc/src/checkoutservice_agent/go.mod": b"module x\n",
                    "o-r-abc/src/checkoutservice_agent/agent/a.go": b"package agent\n",
                    "o-r-abc/src/other/secret.txt": b"no",
                    "o-r-abc/src/checkoutservice_agent/../../../escape.txt": b"no"})
    gh = Client("t", "http://gh", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))))
    dest = tmp_path / "src"
    n = fetch_source(gh, "o/r", "abc", "src/checkoutservice_agent", dest)
    assert n == 2 and (dest / "agent" / "a.go").exists()
    assert not (tmp_path / "escape.txt").exists() and not list(tmp_path.rglob("secret.txt"))

    empty = tarball({"o-r-abc/README.md": b"x"})
    gh = Client("t", "http://gh", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=empty))))
    try:
        fetch_source(gh, "o/r", "abc", "src/checkoutservice_agent", tmp_path / "s2")
        raise AssertionError("should fail without go.mod")
    except BuildError:
        pass


def test_gui_source_path_wins_and_wrong_path_is_refused_before_commit(monkeypatch):
    monkeypatch.setenv("GIT_REPO", "o/r")
    monkeypatch.delenv("AGENT_REPOS", raising=False)
    gh = FakeGH(root="ENGR6981/src/checkoutservice_agent/")
    try:
        pipeline.publish("checkout", "BL_A_ONE", GOOD.replace("BL_WRONG_QUANTITY", "BL_A_ONE"), client=gh)
        raise AssertionError("default path should be refused")
    except ValueError as e:
        assert "ENGR6981/src/checkoutservice_agent" in str(e)   # suggestion
    assert gh.commits == []                                    # nothing committed
    e = pipeline.publish("checkout", "BL_A_ONE", GOOD.replace("BL_WRONG_QUANTITY", "BL_A_ONE"), client=gh,
                         repo="o/r", branch="faults-x", path="/ENGR6981/src/checkoutservice_agent/")
    assert e["src"] == {"repo": "o/r", "branch": "faults-x", "path": "ENGR6981/src/checkoutservice_agent", "base": None}
    assert list(gh.commits[0][2]) == ["ENGR6981/src/checkoutservice_agent/agent/fault_gen_bl_a_one.go"]
    for bad in ({"path": "../x"}, {"repo": "nope"}, {"branch": "a..b"}):
        try:
            pipeline.source("checkout", **bad)
            raise AssertionError(bad)
        except ValueError:
            pass
