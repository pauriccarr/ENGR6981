package gitpush

import (
	"context"
	"crypto/subtle"
	"errors"
	"fmt"
	"os"
	"path"
	"regexp"
	"strings"
)

// Config comes from the environment (see FromEnv). The token comes from a
// Kubernetes Secret and is never sent to, or typed into, the browser.
type Config struct {
	Token        string   // GITHUB_TOKEN: classic PAT with repo (+ write:packages for ghcr)
	User         string   // GITHUB_USER: registry user name for ghcr.io
	API          string   // GITHUB_API, default https://api.github.com
	Key          string   // GITPUSH_KEY: if set, the UI must send it (the /ui has no login)
	AllowedRepos []string // GITPUSH_ALLOWED_REPOS: owner/repo or owner/*; empty = any
	AllowedImage []string // GITPUSH_ALLOWED_IMAGES: target prefixes; empty = any
	Defaults     Defaults
	RegistryHost string // host the token is sent to, default ghcr.io
	Insecure     bool   // tests only
}

// Defaults pre-fill the form.
type Defaults struct {
	Repo        string `json:"repo"`
	Branch      string `json:"branch"`
	Path        string `json:"path"`
	Message     string `json:"message"`
	ImageSource string `json:"image_source"`
	ImageTarget string `json:"image_target"`
	Workflow    string `json:"workflow"`
}

func env(k, def string) string {
	if v := strings.TrimSpace(os.Getenv(k)); v != "" {
		return v
	}
	return def
}

func list(k string) []string {
	var out []string
	for _, s := range strings.Split(os.Getenv(k), ",") {
		if s = strings.TrimSpace(s); s != "" {
			out = append(out, s)
		}
	}
	return out
}

// FromEnv reads the config.
func FromEnv() Config {
	return Config{
		Token:        strings.TrimSpace(os.Getenv("GITHUB_TOKEN")),
		User:         env("GITHUB_USER", "x-access-token"),
		API:          env("GITHUB_API", "https://api.github.com"),
		Key:          os.Getenv("GITPUSH_KEY"),
		AllowedRepos: list("GITPUSH_ALLOWED_REPOS"),
		AllowedImage: list("GITPUSH_ALLOWED_IMAGES"),
		RegistryHost: env("GITPUSH_REGISTRY", "ghcr.io"),
		Defaults: Defaults{
			Repo:        env("GITPUSH_REPO", ""),
			Branch:      env("GITPUSH_BRANCH", "agent-ui-push"),
			Path:        env("GITPUSH_PATH", "src/checkoutservice_agent"),
			Message:     env("GITPUSH_MESSAGE", "Update from checkoutservice-agent UI"),
			ImageSource: env("SELF_IMAGE", ""),
			ImageTarget: env("GITPUSH_IMAGE_TARGET", ""),
			Workflow:    env("GITPUSH_WORKFLOW", ""),
		},
	}
}

// Info is what the form shows; it never contains the token or the key.
type Info struct {
	Enabled         bool     `json:"enabled"`
	TokenConfigured bool     `json:"token_configured"`
	KeyRequired     bool     `json:"key_required"`
	AllowedRepos    []string `json:"allowed_repos"`
	AllowedImages   []string `json:"allowed_images"`
	Defaults        Defaults `json:"defaults"`
}

func (c Config) Info() Info {
	return Info{Enabled: c.Token != "", TokenConfigured: c.Token != "", KeyRequired: c.Key != "",
		AllowedRepos: c.AllowedRepos, AllowedImages: c.AllowedImage, Defaults: c.Defaults}
}

// Request is one push from the form.
type Request struct {
	Key     string `json:"key"`
	Repo    string `json:"repo"`
	Branch  string `json:"branch"`
	Base    string `json:"base"` // branch to start from if Branch is new; empty = default branch
	Path    string `json:"path"` // directory in the repo, e.g. src/currencyservice
	Message string `json:"message"`
	Files   []struct {
		Name    string `json:"name"`
		Content string `json:"content"`
	} `json:"files"`
	Extra []File `json:"-"` // added server side (e.g. fault results)

	ImageSource   string `json:"image_source"`
	ImageTarget   string `json:"image_target"`
	ImageAddFiles bool   `json:"image_add_files"`
	Workflow      string `json:"workflow"`
}

// Result of a push. Git and image are separate steps: a failed image push
// still reports the commit that was made.
type Result struct {
	Commit        *CommitResult `json:"commit,omitempty"`
	Image         *ImageResult  `json:"image,omitempty"`
	ImageError    string        `json:"image_error,omitempty"`
	Workflow      string        `json:"workflow,omitempty"`
	WorkflowError string        `json:"workflow_error,omitempty"`
}

// ErrForbidden marks a request the config does not allow; ErrInvalid a bad form.
var (
	ErrForbidden = errors.New("forbidden")
	ErrInvalid   = errors.New("invalid")
)

func bad(format string, a ...any) error {
	return fmt.Errorf("%w: "+format, append([]any{ErrInvalid}, a...)...)
}

var (
	repoRe   = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	branchRe = regexp.MustCompile(`^[A-Za-z0-9._/-]+$`)
	wfRe     = regexp.MustCompile(`^[A-Za-z0-9._-]+\.ya?ml$`)
)

const (
	maxFiles = 20
	maxBytes = 1 << 20
)

func validBranch(b string) bool {
	return branchRe.MatchString(b) && !strings.Contains(b, "..") && !strings.HasPrefix(b, "-") &&
		!strings.HasPrefix(b, "/") && !strings.HasSuffix(b, "/") && !strings.HasSuffix(b, ".lock") &&
		!strings.Contains(b, "//")
}

// repoPath joins dir and name into a clean repo-relative path, refusing
// anything that leaves the repo or touches .git.
func repoPath(dir, name string) (string, error) {
	// the folder and the file name may not climb out with ".."
	for _, part := range strings.Split(dir+"/"+name, "/") {
		if strings.TrimSpace(part) == ".." {
			return "", bad("bad path %q: no .. allowed", path.Join(dir, name))
		}
	}
	p := path.Clean(strings.TrimPrefix(path.Join(strings.TrimSpace(dir), strings.TrimSpace(name)), "/"))
	if p == "." || p == "" || strings.HasPrefix(p, "../") || p == ".." {
		return "", bad("bad path %q", path.Join(dir, name))
	}
	for _, part := range strings.Split(p, "/") {
		if part == ".git" || part == ".." {
			return "", bad("bad path %q", p)
		}
	}
	return p, nil
}

func allowedRepo(allow []string, repo string) bool {
	if len(allow) == 0 {
		return true
	}
	owner := strings.SplitN(repo, "/", 2)[0]
	for _, a := range allow {
		if strings.EqualFold(a, repo) || strings.EqualFold(a, owner+"/*") {
			return true
		}
	}
	return false
}

func allowedImage(allow []string, img string) bool {
	if len(allow) == 0 {
		return true
	}
	for _, a := range allow {
		if strings.HasPrefix(strings.ToLower(img), strings.ToLower(a)) {
			return true
		}
	}
	return false
}

// Normalize fills defaults and validates; it returns the files to commit.
func (c Config) Normalize(r *Request) ([]File, error) {
	if c.Key != "" && subtle.ConstantTimeCompare([]byte(r.Key), []byte(c.Key)) != 1 {
		return nil, fmt.Errorf("%w: wrong or missing push key", ErrForbidden)
	}
	d := c.Defaults
	r.Repo = strings.TrimSuffix(strings.TrimSpace(r.Repo), ".git")
	r.Repo = strings.TrimPrefix(r.Repo, "https://github.com/")
	if r.Repo == "" {
		r.Repo = d.Repo
	}
	if r.Branch = strings.TrimSpace(r.Branch); r.Branch == "" {
		r.Branch = d.Branch
	}
	if r.Message = strings.TrimSpace(r.Message); r.Message == "" {
		r.Message = d.Message
	}
	r.Base = strings.TrimSpace(r.Base)
	r.ImageSource = strings.TrimSpace(r.ImageSource)
	r.ImageTarget = strings.TrimSpace(r.ImageTarget)
	r.Workflow = strings.TrimSpace(r.Workflow)

	if !repoRe.MatchString(r.Repo) {
		return nil, bad("repo must look like owner/name, got %q", r.Repo)
	}
	if !allowedRepo(c.AllowedRepos, r.Repo) {
		return nil, fmt.Errorf("%w: repo %s is not in GITPUSH_ALLOWED_REPOS", ErrForbidden, r.Repo)
	}
	if !validBranch(r.Branch) || (r.Base != "" && !validBranch(r.Base)) {
		return nil, bad("bad branch name")
	}
	if r.Workflow != "" && !wfRe.MatchString(r.Workflow) {
		return nil, bad("workflow must be a file name like build.yml")
	}

	var files []File
	total := 0
	for _, f := range r.Files {
		if strings.TrimSpace(f.Name) == "" {
			continue
		}
		p, err := repoPath(r.Path, f.Name)
		if err != nil {
			return nil, err
		}
		files = append(files, File{p, f.Content})
		total += len(f.Content)
	}
	for _, f := range r.Extra {
		p, err := repoPath(r.Path, f.Path)
		if err != nil {
			return nil, err
		}
		files = append(files, File{p, f.Content})
		total += len(f.Content)
	}
	if len(files) == 0 {
		return nil, bad("nothing to commit: add at least one file")
	}
	if len(files) > maxFiles || total > maxBytes {
		return nil, bad("too much: at most %d files and 1 MiB per push", maxFiles)
	}
	seen := map[string]bool{}
	for _, f := range files {
		if seen[f.Path] {
			return nil, bad("file %s listed twice", f.Path)
		}
		seen[f.Path] = true
	}

	if r.ImageTarget != "" {
		if r.ImageSource == "" {
			r.ImageSource = d.ImageSource
		}
		if r.ImageSource == "" {
			return nil, bad("image push needs a source image (set SELF_IMAGE or fill it in)")
		}
		if !allowedImage(c.AllowedImage, r.ImageTarget) {
			return nil, fmt.Errorf("%w: image %s is not under GITPUSH_ALLOWED_IMAGES", ErrForbidden, r.ImageTarget)
		}
	}
	return files, nil
}

// Push commits the files, then (optionally) pushes the image and starts a
// workflow on the branch.
func (c Config) Push(ctx context.Context, r Request) (*Result, error) {
	if c.Token == "" {
		return nil, bad("no GitHub token: create the github-push Secret (see COMMANDS.md)")
	}
	files, err := c.Normalize(&r)
	if err != nil {
		return nil, err
	}
	gh := &GitHub{API: c.API, Token: c.Token}
	commit, err := gh.Commit(ctx, r.Repo, r.Branch, r.Base, r.Message, files)
	if err != nil {
		return nil, err
	}
	res := &Result{Commit: commit}

	if r.ImageTarget != "" {
		reg := &Registry{AuthHost: c.RegistryHost, User: c.User, Token: c.Token, Insecure: c.Insecure}
		var layer []File
		if r.ImageAddFiles {
			layer = files
		}
		if img, err := reg.Push(ctx, r.ImageSource, r.ImageTarget, layer); err != nil {
			res.ImageError = err.Error()
		} else {
			res.Image = img
		}
	}
	if r.Workflow != "" {
		if err := gh.Dispatch(ctx, r.Repo, r.Workflow, r.Branch, nil); err != nil {
			res.WorkflowError = err.Error()
		} else {
			res.Workflow = "https://github.com/" + r.Repo + "/actions/workflows/" + r.Workflow
		}
	}
	return res, nil
}
