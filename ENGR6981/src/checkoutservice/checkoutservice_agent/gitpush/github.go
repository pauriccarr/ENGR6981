// Package gitpush commits files to a GitHub repo and pushes container images
// to a registry without touching the local disk, so it works in a pod with
// readOnlyRootFilesystem: true and no git binary (the image is FROM scratch).
//
// Git side: the GitHub Git Data REST API. There is no clone and no working
// tree: one tree (with the file contents inline) and one commit are created
// on the server on top of the branch head, then the branch ref is moved.
// Image side: go-containerregistry, which streams blobs registry to registry
// and builds any extra layer from an in-memory tar.
package gitpush

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// GitHub is a minimal GitHub REST client.
type GitHub struct {
	API   string // https://api.github.com (overridable for tests / GHE)
	Token string
	HTTP  *http.Client
}

// File is one file to write, path relative to the repo root.
type File struct {
	Path    string `json:"path"`
	Content string `json:"content"`
}

// CommitResult says what was written.
type CommitResult struct {
	Repo          string   `json:"repo"`
	Branch        string   `json:"branch"`
	SHA           string   `json:"sha"`
	URL           string   `json:"url"`
	Files         []string `json:"files"`
	BranchCreated bool     `json:"branch_created"`
}

type apiError struct {
	Status int
	Msg    string
}

func (e *apiError) Error() string { return fmt.Sprintf("github: HTTP %d: %s", e.Status, e.Msg) }

func (g *GitHub) do(ctx context.Context, method, path string, in, out any) error {
	var body io.Reader
	if in != nil {
		b, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, strings.TrimRight(g.API, "/")+path, body)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	req.Header.Set("User-Agent", "checkoutservice-agent-gitpush")
	if g.Token != "" {
		req.Header.Set("Authorization", "Bearer "+g.Token)
	}
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	hc := g.HTTP
	if hc == nil {
		hc = &http.Client{Timeout: 30 * time.Second}
	}
	resp, err := hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode >= 300 {
		var m struct {
			Message string `json:"message"`
		}
		_ = json.Unmarshal(b, &m)
		if m.Message == "" {
			m.Message = strings.TrimSpace(string(b))
		}
		return &apiError{resp.StatusCode, m.Message}
	}
	if out != nil && len(b) > 0 {
		return json.Unmarshal(b, out)
	}
	return nil
}

func isNotFound(err error) bool {
	e, ok := err.(*apiError)
	return ok && e.Status == http.StatusNotFound
}

func refPath(repo, branch string) string {
	return "/repos/" + repo + "/git/ref/heads/" + escapeRef(branch)
}

// escapeRef keeps the slashes of a branch like feature/x but escapes the rest.
func escapeRef(b string) string {
	parts := strings.Split(b, "/")
	for i, p := range parts {
		parts[i] = url.PathEscape(p)
	}
	return strings.Join(parts, "/")
}

// headOf returns the commit SHA a branch points at, creating the branch from
// base (or the repo's default branch) when it does not exist yet.
func (g *GitHub) headOf(ctx context.Context, repo, branch, base string) (sha string, created bool, err error) {
	var ref struct {
		Object struct {
			SHA string `json:"sha"`
		} `json:"object"`
	}
	err = g.do(ctx, "GET", refPath(repo, branch), nil, &ref)
	if err == nil {
		return ref.Object.SHA, false, nil
	}
	if !isNotFound(err) {
		return "", false, err
	}
	if base == "" {
		var r struct {
			DefaultBranch string `json:"default_branch"`
		}
		if err := g.do(ctx, "GET", "/repos/"+repo, nil, &r); err != nil {
			return "", false, fmt.Errorf("repo %s: %w", repo, err)
		}
		base = r.DefaultBranch
	}
	if err := g.do(ctx, "GET", refPath(repo, base), nil, &ref); err != nil {
		return "", false, fmt.Errorf("base branch %q: %w", base, err)
	}
	err = g.do(ctx, "POST", "/repos/"+repo+"/git/refs",
		map[string]string{"ref": "refs/heads/" + branch, "sha": ref.Object.SHA}, nil)
	if err != nil {
		return "", false, fmt.Errorf("create branch %q: %w", branch, err)
	}
	return ref.Object.SHA, true, nil
}

// Commit writes files to repo@branch as a single commit on top of the branch
// head. Nothing is written locally.
func (g *GitHub) Commit(ctx context.Context, repo, branch, base, message string, files []File) (*CommitResult, error) {
	head, created, err := g.headOf(ctx, repo, branch, base)
	if err != nil {
		return nil, err
	}
	var parent struct {
		Tree struct {
			SHA string `json:"sha"`
		} `json:"tree"`
	}
	if err := g.do(ctx, "GET", "/repos/"+repo+"/git/commits/"+head, nil, &parent); err != nil {
		return nil, fmt.Errorf("read head commit: %w", err)
	}

	type entry struct {
		Path    string `json:"path"`
		Mode    string `json:"mode"`
		Type    string `json:"type"`
		Content string `json:"content"`
	}
	entries := make([]entry, 0, len(files))
	names := make([]string, 0, len(files))
	for _, f := range files {
		entries = append(entries, entry{f.Path, "100644", "blob", f.Content})
		names = append(names, f.Path)
	}
	var tree struct {
		SHA string `json:"sha"`
	}
	if err := g.do(ctx, "POST", "/repos/"+repo+"/git/trees",
		map[string]any{"base_tree": parent.Tree.SHA, "tree": entries}, &tree); err != nil {
		return nil, fmt.Errorf("create tree: %w", err)
	}
	var commit struct {
		SHA     string `json:"sha"`
		HTMLURL string `json:"html_url"`
	}
	if err := g.do(ctx, "POST", "/repos/"+repo+"/git/commits",
		map[string]any{"message": message, "tree": tree.SHA, "parents": []string{head}}, &commit); err != nil {
		return nil, fmt.Errorf("create commit: %w", err)
	}
	// force=false: if someone pushed to the branch meanwhile, fail instead of
	// overwriting their commit.
	if err := g.do(ctx, "PATCH", "/repos/"+repo+"/git/refs/heads/"+escapeRef(branch),
		map[string]any{"sha": commit.SHA, "force": false}, nil); err != nil {
		return nil, fmt.Errorf("move branch %q: %w", branch, err)
	}
	return &CommitResult{Repo: repo, Branch: branch, SHA: commit.SHA, URL: commit.HTMLURL,
		Files: names, BranchCreated: created}, nil
}

// Dispatch starts a workflow_dispatch run of workflow (file name such as
// build.yml) on ref, for a real image build in CI.
func (g *GitHub) Dispatch(ctx context.Context, repo, workflow, ref string, inputs map[string]string) error {
	body := map[string]any{"ref": ref}
	if len(inputs) > 0 {
		body["inputs"] = inputs
	}
	return g.do(ctx, "POST", "/repos/"+repo+"/actions/workflows/"+url.PathEscape(workflow)+"/dispatches", body, nil)
}
