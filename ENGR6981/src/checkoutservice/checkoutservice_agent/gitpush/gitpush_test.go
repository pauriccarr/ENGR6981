package gitpush

import (
	"archive/tar"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/registry"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/remote"
)

// fakeGitHub implements the Git Data API calls Commit uses, in memory.
type fakeGitHub struct {
	mu      sync.Mutex
	refs    map[string]string            // branch -> commit sha
	commits map[string]map[string]any    // sha -> {tree, parents, message}
	trees   map[string]map[string]string // sha -> path -> content
	n       int
	auth    string
	disp    []string
}

func newFake() *fakeGitHub {
	f := &fakeGitHub{refs: map[string]string{}, commits: map[string]map[string]any{}, trees: map[string]map[string]string{}}
	f.trees["t0"] = map[string]string{"README.md": "hi"}
	f.commits["c0"] = map[string]any{"tree": "t0"}
	f.refs["main"] = "c0"
	return f
}

func (f *fakeGitHub) id(p string) string { f.n++; return fmt.Sprintf("%s%d", p, f.n) }

func (f *fakeGitHub) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.auth = r.Header.Get("Authorization")
	p := strings.TrimPrefix(r.URL.Path, "/repos/o/r")
	var in map[string]any
	_ = json.NewDecoder(r.Body).Decode(&in)
	out := func(v any) { _ = json.NewEncoder(w).Encode(v) }
	switch {
	case r.Method == "GET" && p == "":
		out(map[string]any{"default_branch": "main"})
	case r.Method == "GET" && strings.HasPrefix(p, "/git/ref/heads/"):
		sha, ok := f.refs[strings.TrimPrefix(p, "/git/ref/heads/")]
		if !ok {
			w.WriteHeader(404)
			out(map[string]string{"message": "Not Found"})
			return
		}
		out(map[string]any{"object": map[string]string{"sha": sha}})
	case r.Method == "POST" && p == "/git/refs":
		f.refs[strings.TrimPrefix(in["ref"].(string), "refs/heads/")] = in["sha"].(string)
		w.WriteHeader(201)
		out(map[string]any{})
	case r.Method == "GET" && strings.HasPrefix(p, "/git/commits/"):
		c := f.commits[strings.TrimPrefix(p, "/git/commits/")]
		out(map[string]any{"tree": map[string]any{"sha": c["tree"]}})
	case r.Method == "POST" && p == "/git/trees":
		t := map[string]string{}
		for k, v := range f.trees[in["base_tree"].(string)] {
			t[k] = v
		}
		for _, e := range in["tree"].([]any) {
			m := e.(map[string]any)
			t[m["path"].(string)] = m["content"].(string)
		}
		sha := f.id("t")
		f.trees[sha] = t
		out(map[string]any{"sha": sha})
	case r.Method == "POST" && p == "/git/commits":
		sha := f.id("c")
		f.commits[sha] = in
		out(map[string]any{"sha": sha, "html_url": "https://github.com/o/r/commit/" + sha})
	case r.Method == "PATCH" && strings.HasPrefix(p, "/git/refs/heads/"):
		b := strings.TrimPrefix(p, "/git/refs/heads/")
		parent := f.commits[in["sha"].(string)]["parents"].([]any)[0].(string)
		if f.refs[b] != parent {
			w.WriteHeader(422)
			out(map[string]string{"message": "Update is not a fast forward"})
			return
		}
		f.refs[b] = in["sha"].(string)
		out(map[string]any{})
	case r.Method == "POST" && strings.HasSuffix(p, "/dispatches"):
		f.disp = append(f.disp, p+"@"+in["ref"].(string))
		w.WriteHeader(204)
	default:
		w.WriteHeader(404)
		out(map[string]string{"message": "unexpected " + r.Method + " " + p})
	}
}

func (f *fakeGitHub) file(branch, path string) string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.trees[f.commits[f.refs[branch]]["tree"].(string)][path]
}

func req(files ...string) Request {
	var r Request
	r.Repo, r.Branch, r.Path, r.Message = "o/r", "agent-ui-push", "src/currencyservice", "test push"
	for i := 0; i+1 < len(files); i += 2 {
		r.Files = append(r.Files, struct {
			Name    string `json:"name"`
			Content string `json:"content"`
		}{files[i], files[i+1]})
	}
	return r
}

// noDisk makes any temp-file use fail, as on readOnlyRootFilesystem with no /tmp.
func noDisk(t *testing.T) { t.Setenv("TMPDIR", "/nonexistent-readonly") }

func TestCommitNewBranchInMemory(t *testing.T) {
	noDisk(t)
	gh := newFake()
	srv := httptest.NewServer(gh)
	defer srv.Close()
	c := Config{Token: "tok", API: srv.URL, AllowedRepos: []string{"o/*"}}

	res, err := c.Push(context.Background(), req("test", "some text\n"))
	if err != nil {
		t.Fatal(err)
	}
	if !res.Commit.BranchCreated || res.Commit.Files[0] != "src/currencyservice/test" {
		t.Fatalf("unexpected result %+v", res.Commit)
	}
	if got := gh.file("agent-ui-push", "src/currencyservice/test"); got != "some text\n" {
		t.Fatalf("file content %q", got)
	}
	if gh.file("agent-ui-push", "README.md") != "hi" {
		t.Fatal("existing files must be kept (base_tree)")
	}
	if gh.file("main", "src/currencyservice/test") != "" {
		t.Fatal("main must not change")
	}
	if gh.auth != "Bearer tok" {
		t.Fatalf("auth header %q", gh.auth)
	}
	// second push to the now-existing branch builds on the first
	if _, err := c.Push(context.Background(), req("test2", "x")); err != nil {
		t.Fatal(err)
	}
	if gh.file("agent-ui-push", "src/currencyservice/test") == "" || gh.file("agent-ui-push", "src/currencyservice/test2") != "x" {
		t.Fatal("second commit lost files")
	}
}

func TestValidation(t *testing.T) {
	c := Config{Token: "t", API: "http://unused", AllowedRepos: []string{"o/*"}, Key: "k",
		AllowedImage: []string{"ghcr.io/o/"}}
	cases := map[string]func(*Request){
		"bad key":        func(r *Request) { r.Key = "nope" },
		"other owner":    func(r *Request) { r.Key = "k"; r.Repo = "evil/r" },
		"dotdot":         func(r *Request) { r.Key = "k"; r.Files[0].Name = "../../x" },
		"dot git":        func(r *Request) { r.Key = "k"; r.Files[0].Name = ".git/config" },
		"branch":         func(r *Request) { r.Key = "k"; r.Branch = "a..b" },
		"image not ours": func(r *Request) { r.Key = "k"; r.ImageTarget = "docker.io/x/y"; r.ImageSource = "a/b" },
		"no files":       func(r *Request) { r.Key = "k"; r.Files = nil },
	}
	for name, mod := range cases {
		r := req("test", "x")
		mod(&r)
		if _, err := c.Normalize(&r); err == nil {
			t.Errorf("%s: expected an error", name)
		}
	}
	r := req("test", "x")
	r.Key = "k"
	if _, err := c.Normalize(&r); err != nil {
		t.Fatalf("valid request refused: %v", err)
	}
	r.Key = "bad"
	if _, err := c.Normalize(&r); !errors.Is(err, ErrForbidden) {
		t.Fatalf("want ErrForbidden, got %v", err)
	}
}

func TestImagePushInMemory(t *testing.T) {
	noDisk(t)
	reg := httptest.NewServer(registry.New(registry.Logger(log.New(io.Discard, "", 0))))
	defer reg.Close()
	host := strings.TrimPrefix(reg.URL, "http://")
	src := host + "/o/base:v1"
	base, _ := random.Image(256, 2)
	if err := remote.Write(mustRef(t, src), base); err != nil {
		t.Fatal(err)
	}

	gh := newFake()
	api := httptest.NewServer(gh)
	defer api.Close()
	c := Config{Token: "tok", API: api.URL, Insecure: true, RegistryHost: host,
		AllowedImage: []string{host + "/o/"}}
	r := req("test", "some text\n")
	r.ImageSource, r.ImageTarget, r.ImageAddFiles = src, host+"/o/engr-checkout-agent:latest", true
	r.Workflow = "build.yml"
	res, err := c.Push(context.Background(), r)
	if err != nil {
		t.Fatal(err)
	}
	if res.ImageError != "" || res.Image == nil || res.WorkflowError != "" {
		t.Fatalf("result %+v", res)
	}
	if len(gh.disp) != 1 || !strings.Contains(gh.disp[0], "build.yml/dispatches@agent-ui-push") {
		t.Fatalf("dispatch %v", gh.disp)
	}

	img, err := remote.Image(mustRef(t, r.ImageTarget))
	if err != nil {
		t.Fatal(err)
	}
	layers, _ := img.Layers()
	if len(layers) != 3 {
		t.Fatalf("want base 2 layers + 1, got %d", len(layers))
	}
	rc := mutate.Extract(img)
	defer rc.Close()
	tr := tar.NewReader(rc)
	for {
		h, err := tr.Next()
		if err == io.EOF {
			t.Fatal("src/currencyservice/test not in pushed image")
		}
		if err != nil {
			t.Fatal(err)
		}
		if h.Name == "src/currencyservice/test" {
			b, _ := io.ReadAll(tr)
			if string(b) != "some text\n" {
				t.Fatalf("content %q", b)
			}
			return
		}
	}
}

func mustRef(t *testing.T, s string) name.Reference {
	ref, err := name.ParseReference(s, name.Insecure)
	if err != nil {
		t.Fatal(err)
	}
	return ref
}
