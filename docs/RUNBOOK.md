# Runbook

Operational notes for running nr-copilot. For the design, read
[`nr-copilot-architecture.pdf`](nr-copilot-architecture.pdf).

## First run

```bash
pip install -r requirements.txt
make pipeline        # index → train → robustness evaluation
make serve
```

`make pipeline` is idempotent and seeded; running it twice produces identical
artefacts.

## Health

`GET /health` reports each component separately:

```json
{
  "status": "degraded",
  "components": {
    "rules": true, "correlation": true, "knowledge_base": true,
    "rca_classifier": false, "anomaly_detector": false
  }
}
```

**`degraded` is not `down`.** The copilot answers questions with rules and
cross-layer correlation alone; a missing model reduces corroboration and removes
the anomaly score, but the diagnosis still works. Only `knowledge_base: false`
materially changes answers — without the index there are no specification
citations. Fix it with `python -m nrcopilot.rag.index build`.

## Common situations

| Symptom | Cause | Action |
|---|---|---|
| `409` on analyze | nothing uploaded yet | upload logs, or `POST /api/v1/sample` |
| `404` on a known upload id | the LRU evicted it (8 held) | re-upload |
| `422` on upload | no line parsed | check the vendor was detected; see `report.detections` |
| High `bad_line_ratio` warning | wrong vendor detected, or mixed formats | pass an explicit `vendor` on upload |
| `"No events matched that scope"` | UE/cell/window too narrow | widen the scope, or omit it and let the most severe failing session be chosen |
| Answers have no spec citations | index not built | `python -m nrcopilot.rag.index build` |
| `grounding.grounded == false` | the narrative left its evidence | the response already fell back to the deterministic renderer; `grounding.reasons` says what failed |
| Training fails on a quality gate | macro F1 below `ml.min_macro_f1` | intended — investigate before overriding with `--no-strict` |

## Deployment notes

**Authentication is off by default.** Logs contain topology and subscriber
identifiers. Anywhere shared, set `NRC__SERVER__API_KEY` and every route except
`/health` requires `X-API-Key`.

**Uploads are held in memory.** Eight log sets, LRU-evicted, with their
extracted files removed on eviction. Raise `MAX_UPLOADS` only with the memory
headroom to match — each entry holds every parsed event.

**Where logs may go.** The `deterministic` provider sends nothing anywhere. The
`huggingface` provider runs locally. `openai` and `anthropic` send the prompt —
which includes log-derived evidence — to a third party. For an operator estate
that usually decides the choice on its own.

**Sizing.** Analysis is ~350 ms p95 single-threaded on generated captures. Run
uvicorn with workers to scale; there is no shared mutable state between requests
other than the upload registry, which is lock-guarded.

## Scaling the analysis

Per-session analysis is the unit of work. For a whole capture, iterate the
session list from `GET /api/v1/sessions` — it is already ranked so failures come
first, which means a triage sweep can stop early and still have seen the worst.

## Retraining

Retrain when the feature schema changes (models refuse to load against a
changed schema — deliberately), when new fault scenarios are added, or when
thresholds in `configs/config.yaml` move enough to change what the rules report.

```bash
make train           # gates on macro F1
make evaluate        # robustness curve under degraded observability
```

Read `data/artifacts/robustness.json`, not the clean accuracy: the clean number
reflects the generator's determinism more than the model's skill.
