// Package ui serves the HTTP side of the agent on :8080: /health and the
// fault-injection endpoints the FaultLab dashboard drives
// (/ui, /ui/modes, /ui/run, /ui/status, /ui/results), plus the Push to GitHub
// panel (/ui/git, /ui/git/push).
package ui

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"checkoutservice-agent/agent"
	"checkoutservice-agent/faultlab"
	"checkoutservice-agent/gitpush"

	"github.com/prometheus/client_golang/prometheus/promhttp"
	"github.com/sirupsen/logrus"
)

// Server runs the fault suite in the background and serves its state.
type Server struct {
	runner *faultlab.Runner
	log    *logrus.Logger
	dir    string

	mu      sync.Mutex
	status  map[string]any
	results *faultlab.Results
	logBuf  strings.Builder

	git    gitpush.Config
	pushMu sync.Mutex // one push at a time
}

// New serves the fault suite run by r (faultlab.Live or a mock Runner).
func New(r *faultlab.Runner, log *logrus.Logger) *Server {
	dir := os.Getenv("RESULTS_DIR")
	if dir == "" {
		dir = "/results"
	}
	s := &Server{runner: r, log: log, dir: dir, git: gitpush.FromEnv(),
		status: map[string]any{"running": false, "log": "", "backend": r.Backend}}
	r.Logf = s.logf
	// Results survive a restart if /results is a volume.
	if b, err := os.ReadFile(filepath.Join(dir, faultlab.ResultsFile)); err == nil {
		var res faultlab.Results
		if json.Unmarshal(b, &res) == nil {
			s.results = &res
		}
	}
	return s
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", promhttp.Handler())
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, map[string]string{"status": "ok"})
	})
	mux.HandleFunc("GET /ui/modes", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, map[string]any{"modes": agent.Modes, "checkpoints": agent.ExpectedCheckpoints})
	})
	mux.HandleFunc("POST /ui/run", s.run)
	mux.HandleFunc("GET /ui/status", func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		out := map[string]any{}
		for k, v := range s.status {
			out[k] = v
		}
		out["log"] = s.logBuf.String()
		writeJSON(w, out)
	})
	mux.HandleFunc("GET /ui/results", func(w http.ResponseWriter, _ *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.results == nil {
			writeJSON(w, map[string]any{"results": []any{}})
			return
		}
		writeJSON(w, s.results)
	})
	mux.HandleFunc("GET /ui/git", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, s.git.Info())
	})
	mux.HandleFunc("POST /ui/git/push", s.push)
	mux.HandleFunc("GET /ui", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		fmt.Fprint(w, page)
	})
	return mux
}

func (s *Server) run(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Modes []string `json:"modes"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	modes := faultlab.FilterModes(body.Modes)

	s.mu.Lock()
	if s.status["running"] == true {
		s.mu.Unlock()
		writeJSON(w, map[string]string{"status": "busy"})
		return
	}
	s.status = map[string]any{"running": true, "started_at": now(), "modes": modes, "backend": s.runner.Backend}
	s.logBuf.Reset()
	s.mu.Unlock()

	go s.runAll(modes)
	writeJSON(w, map[string]any{"status": "started", "modes": modes})
}

func (s *Server) logf(format string, args ...any) {
	s.mu.Lock()
	defer s.mu.Unlock()
	fmt.Fprintf(&s.logBuf, format+"\n", args...)
}

func (s *Server) runAll(modes []string) {
	rc := 0
	defer func() {
		if p := recover(); p != nil {
			s.logf("PANIC: %v", p)
			rc = 2
		}
		s.mu.Lock()
		s.status["running"] = false
		s.status["finished_at"] = now()
		s.status["returncode"] = rc
		s.mu.Unlock()
	}()

	res := s.runner.RunAll(modes)
	for _, row := range res.Results {
		if row.Error != "" {
			rc = 1
		}
	}
	s.mu.Lock()
	s.results = &res
	s.mu.Unlock()
	if err := faultlab.Save(s.dir, res); err != nil {
		s.logf("could not save results to %s (kept in memory): %v", s.dir, err)
	}
}

// push commits the form's files (and optionally the latest fault results) to
// GitHub, then pushes the image if a target was given. Nothing touches disk.
func (s *Server) push(w http.ResponseWriter, r *http.Request) {
	var body struct {
		gitpush.Request
		IncludeResults bool `json:"include_results"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 2<<20)).Decode(&body); err != nil {
		writeErr(w, http.StatusBadRequest, "bad JSON: "+err.Error())
		return
	}
	if !s.pushMu.TryLock() {
		writeErr(w, http.StatusConflict, "another push is running")
		return
	}
	defer s.pushMu.Unlock()

	req := body.Request
	if body.IncludeResults {
		s.mu.Lock()
		res := s.results
		s.mu.Unlock()
		if res == nil {
			writeErr(w, http.StatusBadRequest, "no fault results yet: run the suite first")
			return
		}
		b, _ := json.MarshalIndent(res, "", "  ")
		req.Extra = append(req.Extra, gitpush.File{Path: "results/" + faultlab.ResultsFile, Content: string(b) + "\n"})
	}
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Minute)
	defer cancel()
	out, err := s.git.Push(ctx, req)
	if err != nil {
		code := http.StatusBadGateway
		if errors.Is(err, gitpush.ErrForbidden) {
			code = http.StatusForbidden
		} else if errors.Is(err, gitpush.ErrInvalid) {
			code = http.StatusBadRequest
		}
		s.log.Warnf("[gitpush] %s@%s failed: %v", req.Repo, req.Branch, err)
		writeErr(w, code, err.Error())
		return
	}
	s.log.Infof("[gitpush] %s@%s commit %s files=%v image=%v", out.Commit.Repo, out.Commit.Branch,
		out.Commit.SHA, out.Commit.Files, out.Image != nil)
	writeJSON(w, out)
}

func writeErr(w http.ResponseWriter, code int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": msg})
}

func now() string { return time.Now().UTC().Format(time.RFC3339) }

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

const page = `<!doctype html><html><head><meta charset="utf-8"><title>Checkout agent faults</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font:14px system-ui;margin:16px;max-width:900px}pre{background:#f4f4f4;padding:8px;white-space:pre-wrap}
table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px;text-align:left}
fieldset{margin:16px 0;border:1px solid #ccc}#git label{display:block;margin:6px 0}#git input[type=text],#git input[type=password],#git textarea{width:100%;box-sizing:border-box}
.f{display:grid;grid-template-columns:1fr 2fr auto;gap:6px;margin:4px 0}.ok{color:#080}.err{color:#b00}.muted{color:#666}[hidden]{display:none!important}</style></head><body>
<h1>Checkout agent: fault injection</h1>
<div id="modes"></div><button id="run">Run selected</button> <span id="st"></span>
<pre id="log"></pre><div id="res"></div>
<fieldset id="git"><legend>Push to GitHub</legend>
<p id="gitinfo" class="muted">Loading…</p>
<label>Repository (owner/repo)<input type=text id="g_repo" placeholder="pauriccarr/ENGR"></label>
<label>Branch (created from the default branch if new)<input type=text id="g_branch"></label>
<label>Folder in the repo<input type=text id="g_path" placeholder="src/currencyservice"></label>
<div><b>Files</b> (name inside the folder, then content)</div><div id="g_files"></div>
<button type=button id="g_add">+ file</button>
<label><input type=checkbox id="g_results"> Also commit the latest fault results (results/…json)</label>
<label>Commit message<input type=text id="g_msg"></label>
<details><summary>Image (optional)</summary>
<label>Push image to<input type=text id="g_img" placeholder="ghcr.io/pauriccarr/engr-checkout-agent:latest"></label>
<label>From image<input type=text id="g_src" placeholder="this pod's image (SELF_IMAGE)"></label>
<label><input type=checkbox id="g_imgfiles"> Add the committed files to the image as a new layer</label>
<label>Then run workflow on the branch (file name, optional)<input type=text id="g_wf" placeholder="build.yml"></label>
</details>
<label id="g_keyrow" hidden>Push key<input type=password id="g_key" autocomplete="off"></label>
<button type=button id="g_push">Push to GitHub</button> <span id="g_st"></span>
<pre id="g_out" hidden></pre></fieldset>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
fetch("ui/modes").then(r=>r.json()).then(d=>{$("#modes").innerHTML=d.modes.map(m=>
 '<label><input type=checkbox value="'+m+'" checked> '+m+'</label> ').join("")});
$("#run").onclick=()=>fetch("ui/run",{method:"POST",headers:{"Content-Type":"application/json"},
 body:JSON.stringify({modes:[...document.querySelectorAll("#modes input:checked")].map(i=>i.value)})}).then(poll);
async function poll(){const s=await (await fetch("ui/status")).json();
 $("#st").textContent=s.running?"Running…":(s.finished_at?"Finished (exit "+s.returncode+")":"Idle");
 $("#log").textContent=s.log||"";const r=await (await fetch("ui/results")).json();
 $("#res").innerHTML="<p>Backend: "+esc(r.backend||"live")+"</p><table><tr><th>Mode</th><th>Last known well</th><th>Lost</th><th>Infection</th><th>Prop.</th><th>Caught</th><th>Outcome</th></tr>"+
 (r.results||[]).map(x=>"<tr><td>"+esc(x.fault_mode)+"</td><td>"+esc(x.last_known_well)+"</td><td>"+
 esc((x.steps_lost||[]).join(", "))+"</td><td title=\""+esc(x.infection_detail)+"\">"+esc(x.infection_point||"none")+"</td><td>"+
 esc(x.propagation_depth)+"</td><td>"+esc(x.detected_by||"-")+"</td><td>"+esc(x.error||x.outcome)+"</td></tr>").join("")+"</table>";
 if(s.running)setTimeout(poll,3000)}
poll();
function fileRow(n,c){const d=document.createElement("div");d.className="f";
 d.innerHTML='<input type=text class=fn placeholder="test"><textarea class=fc rows=2></textarea><button type=button>x</button>';
 d.querySelector(".fn").value=n||"";d.querySelector(".fc").value=c||"";d.querySelector("button").onclick=()=>d.remove();$("#g_files").append(d)}
$("#g_add").onclick=()=>fileRow();
fetch("ui/git").then(r=>r.json()).then(g=>{const d=g.defaults||{};
 $("#g_repo").value=d.repo||"";$("#g_branch").value=d.branch||"";$("#g_path").value=d.path||"";$("#g_msg").value=d.message||"";
 $("#g_img").value=d.image_target||"";$("#g_src").value=d.image_source||"";$("#g_wf").value=d.workflow||"";
 fileRow("test","Hello from the checkout agent UI\n");$("#g_keyrow").hidden=!g.key_required;
 $("#gitinfo").innerHTML=g.token_configured?'<span class=ok>GitHub token loaded from the github-push Secret.</span>'+
  (g.allowed_repos&&g.allowed_repos.length?' Allowed repos: '+esc(g.allowed_repos.join(", ")):''):
  '<span class=err>No GitHub token: create the github-push Secret and restart (see COMMANDS.md).</span>';
 $("#g_push").disabled=!g.token_configured});
$("#g_push").onclick=async()=>{const b=$("#g_push");b.disabled=true;$("#g_st").textContent="Pushing…";$("#g_out").hidden=true;
 const body={repo:$("#g_repo").value,branch:$("#g_branch").value,path:$("#g_path").value,message:$("#g_msg").value,
  files:[...document.querySelectorAll("#g_files .f")].map(d=>({name:d.querySelector(".fn").value,content:d.querySelector(".fc").value})),
  include_results:$("#g_results").checked,image_target:$("#g_img").value,image_source:$("#g_src").value,
  image_add_files:$("#g_imgfiles").checked,workflow:$("#g_wf").value,key:$("#g_key").value};
 try{const r=await fetch("ui/git/push",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  let h='<span class=ok>Committed</span> <a target=_blank href="'+esc(j.commit.url)+'">'+esc(j.commit.sha.slice(0,7))+'</a> to '+esc(j.commit.repo)+'@'+esc(j.commit.branch);
  if(j.image)h+='; <span class=ok>image pushed</span> '+esc(j.image.target)+' ('+esc(j.image.digest.slice(0,19))+')';
  if(j.image_error)h+='; <span class=err>image failed: '+esc(j.image_error)+'</span>';
  if(j.workflow)h+='; <a target=_blank href="'+esc(j.workflow)+'">workflow started</a>';
  if(j.workflow_error)h+='; <span class=err>workflow failed: '+esc(j.workflow_error)+'</span>';
  $("#g_st").innerHTML=h;$("#g_out").textContent=JSON.stringify(j,null,2);$("#g_out").hidden=false}
 catch(e){$("#g_st").innerHTML='<span class=err>'+esc(e.message)+'</span>'}
 b.disabled=false};
</script></body></html>`
