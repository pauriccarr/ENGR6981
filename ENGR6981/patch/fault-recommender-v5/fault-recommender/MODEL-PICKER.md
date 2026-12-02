# Pick the Ollama model at run time (recommender + FaultLab dashboard)

## What changed

- **Model dropdown** next to the Scan buttons, on both the recommender page (`app/ui.html`) and the
  dashboard's ★ recommendations tab (`dashboard/index.html`). It lists what Ollama has pulled
  (`GET /api/models`, which reads Ollama `/api/tags`). The `OLLAMA_MODEL` env value is marked "(default)"
  and is preselected. Your last choice is remembered in the browser.
- The chosen model is used by **Scan (rules + LLM)** and by **Run campaign** (both LLM steps:
  recommending and planning). "Scan (rules only)" and the `rules`/`all` strategies ignore it.
- `POST /api/scan` and `POST /api/campaign` take an optional `"model"`. If Ollama is up and the model
  isn't pulled, you get HTTP 400 with the list of pulled models (`llama3` matches `llama3:latest`).
- **Recorded for comparison:**
  - `recommendations.json`: `llm` (the model), `elapsed_s` (whole scan), `llm_seconds` (time Ollama spent).
  - Each campaign report: `llm` (the model) and `llm_usage.llm_seconds` next to the token counts.
  - `GET /api/campaigns`: each row now has `model` and `llm_seconds` as well as `llm_tokens`, so one
    call gives you the table for the report.
  - The campaign box shows `model … (LLM Ns, N tokens)` on its summary line.
- The default stays `OLLAMA_MODEL` (`llama3.2:1b` in the release yaml). No yaml change is needed.

Files changed: `app/llm.py`, `app/main.py`, `app/campaign.py`, `app/ui.html`, `dashboard/index.html`
(`dashboard/main.py` is unchanged because it already proxies `/api/recommender/*`). The full diff is
`model-picker.diff`. `tests/test_offline.py` passes (6/6).

## Rebuild, push, roll out

Both images use `:latest` with `imagePullPolicy: Always`, so the push is what makes the new code reach
the cluster. **Don't skip the `docker push` lines.**

```bash
# 1. recommender
cd fault-recommender
docker build -t ghcr.io/pauriccarr/engr-fault-recommender:latest .
docker push  ghcr.io/pauriccarr/engr-fault-recommender:latest

# 2. dashboard: copy dashboard/index.html over the one in your dashboard source folder, then from there
docker build -t ghcr.io/pauriccarr/engr-dashboard-agent:latest .
docker push  ghcr.io/pauriccarr/engr-dashboard-agent:latest

# 3. restart both so they pull the new images
kubectl rollout restart deploy/fault-recommender deploy/faultlab-dashboard
kubectl rollout status  deploy/fault-recommender
kubectl rollout status  deploy/faultlab-dashboard
```

If `docker push` says `denied`, log in first:
`echo $GHCR_TOKEN | docker login ghcr.io -u pauriccarr --password-stdin` (a token with `write:packages`).

## Check it

```bash
# models the dropdown will show
kubectl exec deploy/faultlab-dashboard -- python -c "import httpx;print(httpx.get('http://fault-recommender:8080/api/models').text)"
# make sure the models are pulled (the dropdown only lists what Ollama has)
kubectl exec deploy/ollama -- ollama list
kubectl exec deploy/ollama -- ollama pull qwen2.5:3b      # repeat for any that are missing
```

If the dropdown only shows the default, either Ollama hasn't pulled the others yet or the old image is
still running (check `kubectl get pod -l app=fault-recommender -o jsonpath='{..imageID}'` changed after
the restart).

## Comparing models for the report

For each model: pick it in the dropdown, run the same campaign (same service, strategy `llm`, budget, rounds),
then pull the table:

```bash
kubectl exec deploy/faultlab-dashboard -- python -c "import httpx,json;[print(json.dumps(r)) for r in httpx.get('http://fault-recommender:8080/api/campaigns').json()]"
```

Each row has `model`, `elapsed_s`, `llm_seconds`, `llm_tokens`, `caught`, `gaps`, and the prediction accuracies.
Only the last 20 campaigns are kept, so export after each batch.

## Claude (Anthropic API) in the same dropdown

The dropdown now has two groups: **Ollama (in cluster)** and **Claude (Anthropic API)**. Any model whose
name starts with `claude-` is sent to the Anthropic API; everything else goes to Ollama, exactly as before.
It is used for the same steps: **Scan (rules + LLM)** and both LLM steps of **Run campaign**.

- The Claude models offered come from `ANTHROPIC_MODELS` (default `claude-opus-5-5,claude-sonnet-5-5,claude-haiku-5-5`).
- They need `ANTHROPIC_API_KEY`, from the same `anthropic-api` Secret the fault builder already uses. Without it
  the Claude options are shown greyed out, and an API call naming one returns 400.
- Calls use the same code as the fault builder (`llm.claude_chat`, which `codegen.py` now calls too):
  `output_config.effort` from `ANTHROPIC_EFFORT` (default `medium`) and server-side refusal fallbacks on.
  The reply is parsed as one JSON object (code fences or a stray sentence around it are tolerated).
- Recorded the same way as Ollama runs, so the comparison table needs no changes: `llm` is the Claude model,
  `llm_seconds` is time spent waiting on the API, tokens come from the API's usage. Scans now also record
  `llm_tokens` in `recommendations.json`.
