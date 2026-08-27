# nr-copilot

**A 5G NR AI troubleshooting copilot.** Point it at multi-vendor gNB and UE
logs, ask *"why did UE registration fail?"*, and get back a root cause, the
layer it originated at, the log lines that prove it, and the 3GPP clause that
explains it — for the release you are actually running.

```
Root cause      RACH_FAILURE  ·  originated at MAC  ·  confidence 0.87
Layer health    RRC → SDAP → PDCP → RLC → MAC → PHY
                 ✗      ·      ·      ·      ✗     ✗
Evidence        [1] PRACH transmission received no response at 10:21:33.104
                [2] Random access reached 10 preamble transmissions against a
                    preambleTransMax of 6  (TS 38.321 §5.1.4)
                [3] RSRP fell to −116.0 dBm against a −110.0 dBm threshold
Why not X       PRACH is the first uplink transmission, so nothing above MAC can
                proceed until it succeeds. The RRC failure that follows is
                downstream of it, not a separate fault.
```

---

## Quick start

```bash
git clone <repo> && cd nr-copilot
pip install -r requirements.txt
make demo            # build the index, train the models, start the server
```

Open <http://localhost:8080/>, pick a 3GPP release, click **Load sample**, and
ask a question. No logs of your own required.

**No package index?** The core path needs only `pydantic`, `numpy` and `pyyaml`:

```bash
pip install pydantic numpy pyyaml
PYTHONPATH=src python -m nrcopilot.rag.index build
PYTHONPATH=src python -m nrcopilot.api.devserver     # stdlib-only server
```

---

## What it does

| | |
|---|---|
| **Parses** | 6 vendor dialects — Ericsson, Nokia, Samsung, Huawei, OpenAirInterface, srsRAN — into one Common Event Model |
| **Diagnoses** | 27 deterministic telecom rules + cross-layer correlation across RRC / SDAP / PDCP / RLC / MAC / PHY |
| **Grounds** | release-aware retrieval over 11 3GPP specifications, Rel-15 through Rel-19 |
| **Corroborates** | an anomaly detector and an RCA classifier over 190 cross-layer features |
| **Explains** | any LLM provider, or none — the deterministic renderer needs no model, no key and no network |
| **Verifies** | every generated answer is checked back against its own evidence |

### Measured, end to end

| Measure | Value |
|---|---|
| Exact root-cause accuracy | **0.960** (4 vendors × 4 releases, 248 held-out failures) |
| Grounding rate | **1.000** |
| False positives on healthy traffic | **1.8 %** |
| Latency, p50 / p95 | **311 / 348 ms** |

All figures are measured on synthetic logs written as vendor text and parsed
back through the real ingestion path. See §16 of the architecture PDF for what
that does and does not demonstrate.

---

## The three ideas that make it work

**1 · Trouble propagates upward, so the loudest event is rarely the cause.**
A PHY fault surfaces as HARQ failures at MAC, retransmissions at RLC, and
finally a radio link failure at RRC. The RRC failure is last to happen and
first to be noticed. The correlation engine scores every layer on how early its
first anomaly occurred, weighted by stack depth, and reports the *origin* —
because sending an engineer to RRC for a PHY problem is the most common
diagnostic error in the field.

**2 · A rule that cannot discriminate must decline to attribute.**
BLER, CQI and SINR all degrade under both weak coverage and strong
interference. Only RSRP separates them. So those rules report their observation
and defer the *cause* to a rule that can actually tell the two apart. Removing
that one confident guess moved isolated rule accuracy from 0.86 to 0.99.

**3 · The release is a filter, not a similarity score.**
Two-step RACH does not exist before Rel-16. A Rel-18 clause is a *semantically
excellent* match for a Rel-15 question about access latency — and recommending
it would be nonsense. Applicability is decided on front-matter metadata before
scoring, so the copilot cannot suggest a feature your network cannot have.

---

## Usage

### UI

The release selector is the first control on the page — ① Rel-15 through
⑤ Rel-19 — because everything below it is interpreted differently depending on
the selection. The result view shows the layer-health strip with the origin
badged, the numbered evidence panel (clicking a `[n]` citation jumps to its
evidence), the event timeline, and the per-step pipeline trace.

### Command line

```bash
nr-copilot ask "Why did registration fail?" --logs ./capture --release Rel-17
nr-copilot ask "..." --logs ./capture --trace          # per-step timings
nr-copilot feature HANDOVER --logs ./capture           # procedure conformance
nr-copilot spec "T310 radio link failure" --release Rel-18
nr-copilot generate --out data/samples --vendor nokia  # synthetic logs
nr-copilot health
```

`ask` exits `2` when a fault is found, so CI can gate on it.

### API

```bash
curl -X POST localhost:8080/api/v1/analyze -H 'Content-Type: application/json' \
  -d '{"question":"Why did UE registration fail?","release":"Rel-17"}'
```

| Endpoint | Purpose |
|---|---|
| `GET  /health` | per-component status — degraded, not merely up/down |
| `GET  /api/v1/releases` | the release-selector payload |
| `GET  /api/v1/capabilities` | everything the UI needs, one round trip |
| `POST /api/v1/upload` | log files or archives |
| `POST /api/v1/sample` | generate and ingest a sample capture |
| `GET  /api/v1/sessions` | sessions, ranked so failures surface first |
| `POST /api/v1/analyze` | the diagnosis |
| `POST /api/v1/feature` | procedure conformance |
| `POST /api/v1/timeline` | events for one scope |
| `POST /api/v1/search` | release-aware 3GPP search |
| `GET  /api/v1/metrics` | training and robustness metrics |

Set `NRC__SERVER__API_KEY` to require `X-API-Key` on every route.

---

## Repository layout

```
src/nrcopilot/
  cem/            Common Event Model + the 3GPP release model   ← the contract
  common/         config, logging, shared utilities
  ingestion/      vendor detection, 6 parsers, sessionisation
  synth/          14 fault scenarios as cross-layer cascades
  rules/          27 deterministic telecom rules
  correlation/    cross-layer origin inference
  features/       190-feature extractor — training and serving
  ml/             anomaly detection, RCA classifier, training, robustness
  rag/            chunking, embeddings, store, release-aware retriever
  llm/            provider abstraction, prompts, grounding verification
  orchestrator/   the 9-step pipeline + the Feature Analyzer
  api/            transport-agnostic service + FastAPI + stdlib fallback
  ui/             the single-page app
knowledge_base/   11 3GPP specifications as curated articles
docs/             the architecture PDF (generated)
```

Each module has a single responsibility and the import graph is acyclic. A CI
job installs *only* `pydantic`, `numpy` and `pyyaml`, then diagnoses a real
failure — if that job ever needs FastAPI or scikit-learn, the layering has
regressed.

---

## How it thinks

```
1 Resolve release      selected › detected › configured default
2 Select session       session id › time window › UE › most severe
3 Rule engine          27 deterministic rules, release-gated
4 Correlate layers     earliest anomaly, weighted by stack depth
5 Score with models    anomaly detector + RCA classifier
6 Adjudicate           rules lead; the model corroborates
7 Retrieve spec        query built from the finding, not the question
8 Assemble evidence    numbered, ranked, citable
9 Generate and verify  narrate, then check it stayed grounded
```

**Rules lead, the model follows.** The rule engine is explainable and, on clean
logs, more accurate. When the two agree, confidence rises. When they disagree,
rules win and the model's answer is surfaced as an alternative to rule out. The
model leads only where rules go silent *on a session something else says is
anomalous* — the redacted-log case. Otherwise silence means healthy, and *"no
fault found"* is the answer.

**Retrieval comes after diagnosis.** *"Why did registration fail?"* is a weak
query. *"RACH failure at MAC, TS 38.321 §5.1.4, Rel-17"* is a strong one.

---

## Development

```bash
make install-dev     # runtime + dev dependencies
make check           # lint, typecheck, full test suite
make test-fast       # unit tests only
make pipeline        # index → train → robustness evaluation
make docs            # rebuild the architecture PDF
make docker-run      # build and run the container
make compose         # full stack, with MLflow
```

### Reproducibility

Generation, splitting, embedding and training all run from fixed seeds, so the
index built in CI is byte-identical to the one built on a laptop. `dvc repro`
rebuilds only what changed: editing a knowledge-base article re-indexes without
retraining; changing a hyper-parameter retrains without re-indexing.

MLflow is used when reachable and falls back to a local JSON run log otherwise —
observability should never be the reason a pipeline fails.

### Quality gates

Training **raises** when macro F1 falls below `ml.min_macro_f1`, and CI checks
the robustness floor separately. A gate that only warns gets ignored.

---

## Configuration

`configs/config.yaml`, with every value overridable from the environment:

```bash
NRC__LLM__PROVIDER=anthropic
NRC__SERVER__PORT=9000
NRC__RULES__SINR_LOW_DB=5.0
NRC__DEFAULT_RELEASE=Rel-19
```

Thresholds an operator tunes per estate — SINR, RSRP, BLER, HARQ and RLC
retransmission rates, `preambleTransMax`, timer values — live in config, not in
code.

### LLM providers

| Provider | Setup |
|---|---|
| `deterministic` *(default)* | none — no key, no network, no model |
| `openai` | `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY` |
| `huggingface` | `pip install transformers torch` — runs locally, for operators who cannot send logs off-site |

The provider changes the prose, never the diagnosis. An unreachable provider
falls back to the deterministic renderer, which cannot hallucinate because it
only reformats structured data.

---

## Documentation

**[`docs/nr-copilot-architecture.pdf`](docs/nr-copilot-architecture.pdf)** — 21
pages covering the architecture, every module, the reasoning pipeline, the
design decisions and their consequences, the measured results, and the
limitations. It is *generated from the codebase*, so its figures cannot drift
from the system they describe.

Rebuild it with `make docs`.

---

## Limitations

Every number here is measured on **synthetic logs**. The generator models 14
fault scenarios as cross-layer cascades with realistic onset delays, cause
redaction and line loss, and the vendor writers and parsers round-trip
identically — but a synthetic corpus cannot contain the fault nobody thought to
model. Read the accuracy figures as evidence the reasoning is sound, not as a
prediction of field performance.

Known limits: parsers are modelled from published formats rather than validated
against live vendor output; analysis is per-session, so cell-wide faults are
diagnosed once per affected UE rather than once; and the knowledge base is
curated diagnostic commentary over 11 specifications, not a reproduction of
3GPP text.

## Licence

MIT.
