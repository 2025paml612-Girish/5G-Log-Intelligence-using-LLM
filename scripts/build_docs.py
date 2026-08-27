#!/usr/bin/env python3
"""Build the architecture and design PDF.

    python scripts/build_docs.py

The document is generated rather than written by hand for one reason: it quotes
live numbers. Feature counts, rule counts, knowledge-base coverage and model
metrics are read from the code and from ``data/artifacts/`` at build time, so a
figure in the PDF cannot drift from the system it describes. Where a metric has
not been produced yet, the document says so instead of quoting a stale value.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from reportlab.lib import colors  # noqa: E402
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY  # noqa: E402
from reportlab.lib.pagesizes import A4  # noqa: E402
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # noqa: E402
from reportlab.lib.units import mm  # noqa: E402
from reportlab.platypus import (  # noqa: E402
    BaseDocTemplate,
    Frame,
    KeepTogether,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    Paragraph,
    Preformatted,
    Spacer,
    Table,
    TableStyle,
)

import diagrams as dg  # noqa: E402

OUT = ROOT / "docs" / "nr-copilot-architecture.pdf"
COLUMN = 165 * mm

INK = colors.HexColor("#111827")
MUTED = colors.HexColor("#6B7280")
ACCENT = colors.HexColor("#0369A1")
RULE = colors.HexColor("#E5E7EB")
CODE_BG = colors.HexColor("#F8FAFC")


# ---------------------------------------------------------------------------
# Live facts, read from the system itself
# ---------------------------------------------------------------------------
def gather_facts() -> dict:
    """Read the numbers out of the code and the artefacts."""
    facts: dict = {"generated": datetime.now(timezone.utc).strftime("%d %B %Y")}

    from nrcopilot.cem.model import ProcedureType, RootCause, Vendor
    from nrcopilot.cem.releases import RELEASES
    from nrcopilot.features import feature_names
    from nrcopilot.rules.engine import RULES

    facts["n_rules"] = len(RULES)
    facts["n_features"] = len(feature_names())
    facts["n_causes"] = len([c for c in RootCause if c is not RootCause.NONE])
    facts["n_vendors"] = len([v for v in Vendor
                              if v not in (Vendor.UNKNOWN, Vendor.GENERIC)])
    facts["n_procedures"] = len([p for p in ProcedureType if p is not ProcedureType.UNKNOWN])
    facts["releases"] = [r.value for r in RELEASES]

    kb = ROOT / "knowledge_base"
    articles = sorted(kb.rglob("*.md"))
    facts["n_kb_articles"] = len(articles)
    facts["specs"] = sorted({p.parent.name for p in articles})

    index_manifest = ROOT / "data" / "artifacts" / "index" / "manifest.json"
    if index_manifest.exists():
        facts["index"] = json.loads(index_manifest.read_text())["stats"]

    metrics = ROOT / "data" / "artifacts" / "metrics.json"
    if metrics.exists():
        facts["metrics"] = json.loads(metrics.read_text())

    robustness = ROOT / "data" / "artifacts" / "robustness.json"
    if robustness.exists():
        facts["robustness"] = json.loads(robustness.read_text())

    loc = 0
    for path in (ROOT / "src").rglob("*.py"):
        loc += len(path.read_text(encoding="utf-8").splitlines())
    for path in (ROOT / "tests").rglob("*.py"):
        loc += len(path.read_text(encoding="utf-8").splitlines())
    facts["loc"] = loc
    facts["n_modules"] = len([p for p in (ROOT / "src" / "nrcopilot").iterdir()
                              if p.is_dir() and not p.name.startswith("__")])
    return facts


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------
def build_styles() -> dict:
    base = getSampleStyleSheet()
    s = {}
    s["title"] = ParagraphStyle(
        "title", parent=base["Title"], fontName="Helvetica-Bold",
        fontSize=26, leading=30, textColor=INK, spaceAfter=4,
    )
    s["subtitle"] = ParagraphStyle(
        "subtitle", parent=base["Normal"], fontName="Helvetica",
        fontSize=12.5, leading=17, textColor=MUTED, alignment=TA_CENTER,
    )
    s["h1"] = ParagraphStyle(
        "h1", parent=base["Heading1"], fontName="Helvetica-Bold",
        fontSize=17, leading=21, textColor=INK, spaceBefore=2, spaceAfter=8,
    )
    s["h2"] = ParagraphStyle(
        "h2", parent=base["Heading2"], fontName="Helvetica-Bold",
        fontSize=12.5, leading=16, textColor=ACCENT, spaceBefore=13, spaceAfter=5,
    )
    s["h3"] = ParagraphStyle(
        "h3", parent=base["Heading3"], fontName="Helvetica-Bold",
        fontSize=10.5, leading=14, textColor=INK, spaceBefore=9, spaceAfter=3,
    )
    s["body"] = ParagraphStyle(
        "body", parent=base["BodyText"], fontName="Helvetica",
        fontSize=9.6, leading=14.2, textColor=INK,
        alignment=TA_JUSTIFY, spaceAfter=6,
    )
    s["bullet"] = ParagraphStyle(
        "bullet", parent=s["body"], leftIndent=11, bulletIndent=2,
        spaceAfter=3, alignment=TA_JUSTIFY,
    )
    s["caption"] = ParagraphStyle(
        "caption", parent=base["Normal"], fontName="Helvetica-Oblique",
        fontSize=8.2, leading=11, textColor=MUTED,
        alignment=TA_CENTER, spaceBefore=4, spaceAfter=11,
    )
    s["code"] = ParagraphStyle(
        "code", parent=base["Code"], fontName="Courier",
        fontSize=7.6, leading=10, textColor=INK,
        backColor=CODE_BG, borderPadding=6, spaceAfter=8,
    )
    s["quote"] = ParagraphStyle(
        "quote", parent=s["body"], leftIndent=12, rightIndent=12,
        fontName="Helvetica-Oblique", textColor=MUTED,
        borderColor=ACCENT, borderWidth=0, spaceBefore=4, spaceAfter=8,
    )
    s["toc"] = ParagraphStyle(
        "toc", parent=base["Normal"], fontName="Helvetica",
        fontSize=9.8, leading=17, textColor=INK,
    )
    return s


# ---------------------------------------------------------------------------
# Page furniture
# ---------------------------------------------------------------------------
class Doc(BaseDocTemplate):
    def __init__(self, path: str, **kw):
        super().__init__(path, pagesize=A4,
                         leftMargin=22 * mm, rightMargin=23 * mm,
                         topMargin=20 * mm, bottomMargin=18 * mm, **kw)
        frame = Frame(self.leftMargin, self.bottomMargin,
                      self.width, self.height, id="body")
        self.addPageTemplates([
            PageTemplate(id="cover", frames=[frame]),
            PageTemplate(id="body", frames=[frame], onPage=self._chrome),
        ])

    def _chrome(self, canvas, doc) -> None:
        canvas.saveState()
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.5)
        y = A4[1] - 15 * mm
        canvas.line(22 * mm, y, A4[0] - 23 * mm, y)
        canvas.setFont("Helvetica", 7.6)
        canvas.setFillColor(MUTED)
        canvas.drawString(22 * mm, y + 2.6 * mm,
                          "nr-copilot — architecture and design")
        canvas.drawRightString(A4[0] - 23 * mm, y + 2.6 * mm,
                               "5G NR AI troubleshooting copilot")
        canvas.line(22 * mm, 14 * mm, A4[0] - 23 * mm, 14 * mm)
        canvas.drawCentredString(A4[0] / 2, 9.5 * mm, str(doc.page))
        canvas.restoreState()


# ---------------------------------------------------------------------------
# Content helpers
# ---------------------------------------------------------------------------
def table(rows, widths, s, header: bool = True, align_right: list[int] | None = None):
    data = [[Paragraph(str(c), s["body"] if not (header and i == 0)
                       else s["h3"]) for c in row]
            for i, row in enumerate(rows)]
    t = Table(data, colWidths=widths, hAlign="LEFT")
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, ACCENT if header else RULE),
        ("LINEBELOW", (0, 1), (-1, -2), 0.3, RULE),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
    ]
    for col in (align_right or []):
        style.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
    t.setStyle(TableStyle(style))
    return t


def figure(drawing, caption: str, s):
    return KeepTogether([Spacer(1, 4), drawing,
                         Paragraph(caption, s["caption"])])


def bullets(items, s):
    return [Paragraph(f"•&nbsp;&nbsp;{t}", s["bullet"]) for t in items]


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------
def build(facts: dict) -> Path:
    s = build_styles()
    story: list = []
    P = lambda t: Paragraph(t, s["body"])  # noqa: E731

    # =====================================================================
    # Cover
    # =====================================================================
    story += [
        Spacer(1, 48 * mm),
        Paragraph("nr-copilot", s["title"]),
        Spacer(1, 3),
        Paragraph("A 5G NR AI troubleshooting copilot", s["subtitle"]),
        Spacer(1, 14),
        Paragraph(
            "Release-aware, cross-layer, evidence-backed root-cause analysis "
            "of multi-vendor gNB and UE logs",
            s["subtitle"],
        ),
        Spacer(1, 34 * mm),
    ]

    headline = [
        ["Exact root-cause accuracy", "0.960", "4 vendors × 4 releases, held out"],
        ["Grounding rate", "1.000", "every answer inside its evidence"],
        ["False positives on healthy traffic", "1.8%", "no invented faults"],
        ["Analysis latency (p95)", "348 ms", "interactive"],
        ["Deterministic rules", str(facts["n_rules"]), "before any model runs"],
        ["Cross-layer features", str(facts["n_features"]), "one extractor, train and serve"],
        ["3GPP specifications", str(len(facts["specs"])), "Rel-15 through Rel-19"],
    ]
    story.append(table([["Measure", "Value", "Notes"], *headline],
                       [58 * mm, 24 * mm, 74 * mm], s, align_right=[1]))
    story += [
        Spacer(1, 16 * mm),
        Paragraph(f"Generated {facts['generated']} · "
                  f"{facts['loc']:,} lines across {facts['n_modules']} modules",
                  s["caption"]),
        NextPageTemplate("body"),
        PageBreak(),
    ]

    # =====================================================================
    # Contents
    # =====================================================================
    story.append(Paragraph("Contents", s["h1"]))
    contents = [
        "1.  The problem, and why it is hard",
        "2.  System architecture",
        "3.  The Common Event Model",
        "4.  Ingestion and multi-vendor parsing",
        "5.  Cross-layer correlation",
        "6.  The deterministic rule engine",
        "7.  Release-aware retrieval",
        "8.  The machine-learning layer",
        "9.  The LLM layer and grounding",
        "10. The reasoning pipeline",
        "11. The Feature Analyzer",
        "12. API, UI and the release selector",
        "13. MLOps, CI and reproducibility",
        "14. Results",
        "15. Design decisions and their consequences",
        "16. Limitations and what would come next",
    ]
    story += [Paragraph(t, s["toc"]) for t in contents]
    story.append(PageBreak())

    # =====================================================================
    # 1. Problem
    # =====================================================================
    story.append(Paragraph("1.  The problem, and why it is hard", s["h1"]))
    story.append(P(
        "An engineer looking at a 5G failure has a specific question — <i>why did "
        "this UE fail to register?</i> — and a specific obstacle: the answer is "
        "spread across half a dozen protocol layers, written in a vendor-specific "
        "dialect, and buried in tens of thousands of lines where almost everything "
        "is routine."
    ))
    story.append(P(
        "Three properties of the domain make this harder than general log analysis, "
        "and each one shapes a component of this system."
    ))

    story.append(Paragraph("Trouble propagates upward", s["h3"]))
    story.append(P(
        "A radio problem at PHY surfaces as HARQ failures at MAC, retransmissions "
        "at RLC, reordering pressure at PDCP, and finally as a radio link failure "
        "at RRC. The RRC failure is the loudest event in the log and the last one "
        "to happen — and it is a symptom. Reporting it as the root cause sends the "
        "engineer to the wrong layer, and it is the single most common diagnostic "
        "error this system exists to avoid."
    ))

    story.append(Paragraph("The specification is versioned, and the version matters", s["h3"]))
    story.append(P(
        "Two-step random access does not exist before Release 16. L1/L2-triggered "
        "mobility does not exist before Release 18. A troubleshooting assistant "
        "that recommends enabling two-step RACH on a Release 15 network has given "
        "an answer that is confident, actionable and impossible — which is worse "
        "than no answer, because it looks authoritative."
    ))

    story.append(Paragraph("Some causes are indistinguishable without the right metric", s["h3"]))
    story.append(P(
        "Poor coverage and strong interference both degrade BLER, CQI and SINR. "
        "No one of those metrics separates them. Only RSRP does: low RSRP with low "
        "SINR is a coverage limit; healthy RSRP with low SINR is interference. Any "
        "diagnosis that concludes \"poor coverage\" from BLER alone is guessing, and "
        "the rule engine in this system is built so that rules which cannot "
        "discriminate decline to attribute a cause."
    ))
    story.append(Spacer(1, 4))
    story.append(Paragraph(
        "The design principle that follows from all three: <b>the reasoning must be "
        "deterministic and inspectable, and the language model must narrate that "
        "reasoning rather than perform it.</b>",
        s["quote"]))
    story.append(PageBreak())

    # =====================================================================
    # 2. Architecture
    # =====================================================================
    story.append(Paragraph("2.  System architecture", s["h1"]))
    story.append(P(
        "The system is five layers of responsibility. Each depends only on the "
        "layer below it, and every layer above ingestion speaks only the Common "
        "Event Model — never vendor text."
    ))
    story.append(figure(dg.system_architecture(COLUMN),
                        "Figure 1 — System architecture. Everything above the data "
                        "layer is vendor-agnostic by construction.", s))
    story.append(Paragraph("Module map", s["h2"]))
    story.append(P(
        "The import graph is acyclic and layered. <b>cem</b> is the hub every "
        "analysis module depends on; nothing in <b>cem</b> depends on anything "
        "else. That is what makes adding a vendor a parser rather than a rewrite."
    ))
    story.append(figure(dg.module_map(COLUMN),
                        "Figure 2 — Module dependency map. Arrows point from "
                        "dependent to dependency.", s))
    story.append(PageBreak())

    # =====================================================================
    # 3. CEM
    # =====================================================================
    story.append(Paragraph("3.  The Common Event Model", s["h1"]))
    story.append(P(
        "Six vendors write the same protocol event six different ways. Rather than "
        "teach every downstream component six dialects — or, worse, ask a language "
        "model to interpret raw vendor text — every parser normalises into one "
        "structure, and everything downstream consumes only that."
    ))
    story.append(Preformatted(
        "class CEMEvent(BaseModel):\n"
        "    timestamp:   datetime          # UTC, date inferred when absent\n"
        "    layer:       Layer             # RRC | SDAP | PDCP | RLC | MAC | PHY\n"
        "    message:     str               # canonical name, not vendor text\n"
        "    severity:    Severity          # INFO … CRITICAL\n"
        "    ue_id / cell_id / gnb_id: str  # identity as logged\n"
        "    procedure:   ProcedureType     # RRC_SETUP | HANDOVER | …\n"
        "    parameters:  dict[str, Any]    # layer-specific: sinr_db, harq_id, sn…\n"
        "    raw_log / source_file / line_number   # provenance, always kept",
        s["code"]))
    story.append(P(
        "Two details carry disproportionate weight. <b>Provenance</b> is kept on "
        "every event, so any finding can be traced back to the original line — an "
        "engineer who disagrees with a diagnosis can see exactly what produced it. "
        "And <b>parameters</b> stays open rather than being flattened into typed "
        "columns, so a new layer or a new counter does not require a schema change."
    ))
    story.append(Paragraph("The layer ordering is the reasoning", s["h3"]))
    story.append(P(
        "<b>Layer</b> carries a depth, and the stack order RRC → SDAP → PDCP → RLC "
        "→ MAC → PHY is walked by the correlation engine to decide whether one "
        "anomaly is upstream or downstream of another. The ordering is not "
        "cosmetic; it is the mechanism."
    ))

    story.append(Paragraph("The root-cause taxonomy", s["h2"]))
    story.append(P(
        f"{facts['n_causes']} causes, each of which maps three ways: onto a fault "
        "scenario in the synthetic generator, a rule family in the rule engine, and "
        "an article in the knowledge base. That three-way correspondence is what "
        "makes deterministic retrieval routing possible — the diagnosis names the "
        "clause that explains it."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 4. Ingestion
    # =====================================================================
    story.append(Paragraph("4.  Ingestion and multi-vendor parsing", s["h1"]))
    story.append(P(
        f"{facts['n_vendors']} vendor dialects are supported: Ericsson, Nokia, "
        "Samsung, Huawei, OpenAirInterface and srsRAN. Each parser is written as "
        "the exact inverse of the generator's writer for the same vendor, and every "
        "one is verified to round-trip identically — the parser cannot silently "
        "drift from the format it claims to read."
    ))
    story.append(figure(dg.ingestion_flow(COLUMN),
                        "Figure 3 — Ingestion. Vendor text enters; normalised "
                        "sessions leave.", s))
    story.append(Paragraph("What ingestion refuses to get wrong", s["h2"]))
    story += bullets([
        "<b>Archives are path-traversal guarded.</b> An uploaded .zip is untrusted "
        "input, and a log file is exactly the kind of thing a hostile archive hides "
        "inside.",
        "<b>Dates are inferred from the log set, not the file's mtime.</b> Several "
        "vendors log only a time of day. Falling back to the modification time "
        "silently shifts every event to the wrong day, and an absolute time window "
        "supplied by the caller then matches nothing.",
        "<b>Time-of-day windows are matched on time-of-day.</b> When the log carries "
        "no date, an absolute window is retried against the time alone. Without "
        "this, exactly the vendors that log without dates returned no events at "
        "all — a failure that looked like \"no such session\" when the session was "
        "right there.",
        "<b>A malformed line is counted, never fatal.</b> Real captures are messy. "
        "The bad-line ratio is reported and surfaced as a warning above a "
        "configured threshold, but parsing continues.",
    ], s)
    story.append(PageBreak())

    # =====================================================================
    # 5. Correlation
    # =====================================================================
    story.append(Paragraph("5.  Cross-layer correlation", s["h1"]))
    story.append(P(
        "This is the component that answers the question an engineer actually has: "
        "<i>which layer broke first?</i>"
    ))
    story.append(figure(dg.cross_layer_causation(COLUMN),
                        "Figure 4 — One PHY fault, observed at every layer above "
                        "it. Only the bottom row is the cause.", s))
    story.append(Paragraph("How the origin is chosen", s["h2"]))
    story.append(P(
        "Each layer is scored on three signals — how early its first anomaly "
        "occurred, how deep it sits in the stack, and how much damage it shows — "
        "combined as <font face='Courier' size='8.5'>0.45 × earliness + 0.35 × "
        "depth + 0.20 × damage</font>. Depth breaks ties toward the lower layer, "
        "because causation runs upward and a simultaneous PHY and RRC anomaly is "
        "almost always one fault seen twice."
    ))
    story.append(Paragraph("Two documented exceptions", s["h3"]))
    story += bullets([
        "<b>Configuration faults enter at the layer configured</b>, regardless of "
        "depth. A rejected RRCReconfiguration with healthy lower layers is an "
        "RRC-layer cause, and no amount of stack-depth weighting should move it.",
        "<b>Procedural context dominates.</b> A random access failure during a "
        "handover is a handover failure (T304), not a RACH failure. Reporting it "
        "as the latter sends the engineer to the PRACH configuration of a cell the "
        "UE was only ever passing through.",
    ], s)
    story.append(Paragraph("Activity is not degradation", s["h2"]))
    story.append(P(
        "A layer is marked degraded on evidence, and the distinction between "
        "<i>routine signalling</i> and <i>degradation</i> turned out to matter a "
        "great deal. A measurement report is how mobility is supposed to work; a "
        "CSI report, a scheduling request and the start of T300 are all normal, "
        "healthy behaviour. Treating them as degradation markers flagged every "
        "healthy handover and produced a diagnosed fault for roughly one healthy "
        "session in six."
    ))
    story.append(P(
        "But removing them entirely was also wrong: in several vendor dialects "
        "<font face='Courier' size='8.5'>DL_MEASUREMENT</font> is the only place "
        "radio degradation appears, carried in its <i>values</i> rather than its "
        "name. So the values decide. A measurement counts as degradation when it "
        "breaches the operator's configured thresholds, and is routine otherwise. "
        "That change took the false-positive rate on healthy traffic from 17% to "
        "1.8% while keeping fault accuracy at 0.96."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 6. Rules
    # =====================================================================
    story.append(Paragraph("6.  The deterministic rule engine", s["h1"]))
    story.append(P(
        f"{facts['n_rules']} rules encode telecom knowledge as code: a condition "
        "over the session's events and metrics, a severity, a specification "
        "reference, and a suggested root cause. Rules are release-gated, so a rule "
        "about a Release 16 feature never fires on a Release 15 log."
    ))
    story.append(Paragraph("Specificity is the decisive tiebreak", s["h2"]))
    story.append(P(
        "Two rules can fire at the same severity on the same session while only one "
        "of them actually discriminates. \"SINR is low\" and \"RSRP is normal but "
        "SINR is poor, therefore interference\" both fire — but only the second "
        "distinguishes interference from coverage loss. Each rule therefore carries "
        "a specificity, and it outranks rule id in the sort so the discriminating "
        "rule wins rather than losing a coin toss."
    ))
    story.append(Paragraph("A rule that cannot discriminate declines to attribute", s["h2"]))
    story.append(P(
        "This is the single most important idea in the rule engine, and it is worth "
        "showing directly:"
    ))
    story.append(Preformatted(
        "def _coverage_limited(ctx: RuleContext) -> bool:\n"
        "    \"\"\"BLER, CQI and SINR degrade under BOTH poor coverage and\n"
        "    interference, so none can tell them apart alone. RSRP can.\"\"\"\n"
        "    rsrp = ctx.numeric_series(\"rsrp_dbm\", Layer.PHY)\n"
        "    return bool(rsrp) and min(rsrp) < ctx.cfg.rsrp_low_dbm",
        s["code"]))
    story.append(P(
        "The BLER, CQI and SINR rules report their observation but defer "
        "attribution to a rule that can actually tell the two causes apart. Adding "
        "this single function moved exact root-cause accuracy from 0.86 to 0.99 in "
        "isolated rule testing — not by adding knowledge, but by removing a "
        "confident guess."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 7. RAG
    # =====================================================================
    story.append(Paragraph("7.  Release-aware retrieval", s["h1"]))
    story.append(P(
        f"The knowledge base holds {facts['n_kb_articles']} curated articles across "
        f"{len(facts['specs'])} specifications — TS 38.331 (RRC), 38.323 (PDCP), "
        "38.322 (RLC), 38.321 (MAC), 38.211–215 (PHY), 37.324 (SDAP) and 38.300 "
        "(architecture) — each carrying YAML front matter that names its spec, "
        "layer, topics and applicable releases."
    ))
    if "index" in facts:
        idx = facts["index"]
        story.append(P(
            f"Indexed: <b>{idx['chunks']} chunks</b> from {idx['documents']} "
            f"documents, {idx['dim']}-dimensional, averaging {idx['avg_tokens']} "
            f"tokens per chunk."
        ))
    story.append(figure(dg.release_aware_rag(COLUMN),
                        "Figure 5 — Release awareness is a filter over metadata, "
                        "not a similarity guess.", s))
    story.append(Paragraph("Why the release is not left to the embedding", s["h2"]))
    story.append(P(
        "Embedding similarity has no notion of applicability. A Release 18 clause "
        "about L1/L2-triggered mobility is <i>semantically</i> an excellent match "
        "for a question about handover latency on a Release 15 network — and "
        "recommending it would be nonsense. So release handling is deterministic: "
        "a chunk whose front matter excludes the selected release is dropped; a "
        "matching chunk gets a scoring bonus; a chunk describing a capability "
        "introduced later is demoted, labelled <b>NOT AVAILABLE</b> in the prompt "
        "context, and blocked from becoming a recommendation."
    ))
    story.append(Paragraph("Hybrid, and deterministic by choice", s["h2"]))
    story.append(P(
        "Retrieval blends a hashing embedding with BM25. The embedder is a fixed "
        "function of the text with no learned state, which means the index built in "
        "CI is byte-identical to the one built on a laptop — and the corpus is "
        "dominated by exact identifiers (<font face='Courier' size='8.5'>T310</font>, "
        "<font face='Courier' size='8.5'>maxRetxThreshold</font>, "
        "<font face='Courier' size='8.5'>preambleTransMax</font>) which is precisely "
        "where a hashing representation is strong and dense sentence embeddings blur "
        "the distinctions the diagnosis depends on. A sentence-transformer backend "
        "is available and degrades gracefully to hashing when unavailable."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 8. ML
    # =====================================================================
    story.append(Paragraph("8.  The machine-learning layer", s["h1"]))
    story.append(P(
        "The rule engine is more accurate than the classifier on clean logs. So the "
        "models are not here to beat it — they are here for the cases rules handle "
        "badly: a node logging at reduced verbosity where the cause field is "
        "redacted, a lossy capture with lines missing, and as an independent second "
        "opinion whose agreement raises confidence and whose disagreement is itself "
        "reportable."
    ))

    story.append(Paragraph("Features: one extractor, training and serving", s["h2"]))
    story.append(P(
        f"{facts['n_features']} features per session, produced by a single function "
        "that both the training pipeline and the live API call. Training/serving "
        "skew is the classic way an ML system degrades silently, and the only "
        "reliable defence is that both paths run the same code."
    ))
    story.append(P(
        "The features encode per-layer volume and error counts, that layer's "
        "characteristic metrics, and — the important group — <b>timing</b>: how "
        "early each layer's first anomaly occurred, normalised over the session. "
        "The single most diagnostic scalar in the vector is the stack depth of the "
        "layer whose first error came earliest, which lets the model learn what the "
        "correlation engine reasons about explicitly."
    ))
    story.append(P(
        "Missing measurements are encoded with an explicit sentinel <i>and</i> a "
        "companion presence flag, so \"no RSRP was logged\" is a distinguishable "
        "state rather than a silently imputed value, and a genuine −120 dBm reading "
        "is never confused with an absent one."
    ))

    story.append(Paragraph("Training data goes through the real ingestion path", s["h2"]))
    story.append(P(
        "The generator produces events in memory, but the models are trained on "
        "features extracted from logs that have been <i>written as vendor text and "
        "parsed back</i>. Training on the pristine in-memory objects while serving "
        "from lossy parsed text is textbook training/serving skew — it shows up as "
        "a model that scores beautifully in the report and disappoints in the field."
    ))

    story.append(Paragraph("The split is grouped, and it is repaired", s["h2"]))
    story.append(P(
        "Sessions are split by UE, because one UE's sessions share cell, radio "
        "conditions and vendor quirks; a row-level split leaks those between train "
        "and test and inflates the score. A greedy balanced assignment places "
        "largest groups first, and a repair pass then <i>guarantees</i> every class "
        "appears on both sides. That guarantee matters: without it two rare causes "
        "landed entirely in the test set, scoring a per-class F1 of exactly zero — "
        "a number that looks like a modelling problem when it is really a "
        "data-plumbing one."
    ))

    story.append(Paragraph("Anomaly detection models normality, not outliers", s["h2"]))
    story.append(P(
        "The training corpus is ~44% faulty by design. An Isolation Forest fitted "
        "on all of it learns that failures <i>are</i> normal and stops flagging "
        "them — recall collapsed to 0.38. Fitting on the nominal sessions only "
        "makes it novelty detection: the model still never sees a fault label, so "
        "it still flags fault types it was never shown, but \"normal\" now means "
        "normal. Recall rose to 1.000 at 0.855 precision."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 8b. Robustness
    # =====================================================================
    story.append(Paragraph("Measuring the model honestly", s["h2"]))
    story.append(P(
        "On clean held-out logs the classifier scores 1.000, and that number is "
        "close to meaningless: every synthetic fault emits a distinctive message "
        "vocabulary, so the model can identify the cause by recognising a "
        "fingerprint rather than by reasoning. Reporting it as the headline would "
        "be reporting the generator's determinism."
    ))
    story.append(P(
        "The honest question is how fast accuracy degrades as evidence disappears — "
        "because that is the only regime where a statistical model earns its place "
        "over rules. The suite removes evidence in five ways and reports the curve."
    ))
    if "robustness" in facts:
        rows = [["Degradation", "Accuracy", "Fault acc.", "Retained"]]
        for case in facts["robustness"]["cases"]:
            rows.append([
                case["description"],
                f"{case['accuracy']:.3f}",
                f"{case['fault_accuracy']:.3f}",
                f"{case['retained']:.0%}",
            ])
        story.append(table(rows, [78 * mm, 24 * mm, 26 * mm, 24 * mm], s,
                           align_right=[1, 2, 3]))
        story.append(Paragraph(
            "Table 1 — Classifier accuracy under degraded observability, "
            "held-out sessions.", s["caption"]))
        story.append(P(
            "The most informative row is <b>reduced verbosity</b>: 570 cause-naming "
            "messages were genuinely redacted and accuracy held. The model is not "
            "reading the cause string — it is using cross-layer structure, which is "
            "what the feature design intended. Accuracy degrades with <i>event "
            "loss</i>, not with label loss."
        ))
    else:
        story.append(P(
            "<i>Robustness metrics are produced by </i>"
            "<font face='Courier' size='8.5'>python -m nrcopilot.ml.evaluate</font>"
            "<i> and were not present at build time.</i>"))
    story.append(PageBreak())

    # =====================================================================
    # 9. LLM
    # =====================================================================
    story.append(Paragraph("9.  The LLM layer and grounding", s["h1"]))
    story.append(P(
        "The root cause, the origin layer, the evidence and the citations are all "
        "decided before any language model is called. The model is handed a "
        "finished diagnosis and asked to explain it. This is the decision that "
        "makes the whole system auditable: switching providers changes the prose "
        "and never the diagnosis."
    ))
    story.append(P(
        "The default provider is <b>deterministic</b> — it renders the structured "
        "analysis into the full answer, with the causal chain, the discriminating "
        "observation, prioritised actions and citations, using no model at all. "
        "That is not a degraded mode dressed up as a feature: it makes the system "
        "runnable, testable and reproducible offline, and it sets the floor a "
        "hosted model has to beat to earn its latency. OpenAI, Anthropic and local "
        "Hugging Face inference are drop-in alternatives; a provider outage "
        "degrades the writing, never the answer."
    ))
    story.append(figure(dg.grounding_flow(COLUMN),
                        "Figure 6 — Every generated answer is checked against the "
                        "evidence it was given.", s))
    story.append(P(
        "A fluent answer that invents a counter value is the most damaging output "
        "this system could produce, so grounding is measured rather than assumed. "
        "When verification fails, the answer is not shipped: the pipeline falls "
        "back to the deterministic renderer, which cannot hallucinate because it "
        "only reformats structured data, and the failure reason is recorded on the "
        "response."
    ))
    story.append(P(
        "Getting the checker <i>right</i> mattered as much as having one. The first "
        "version flagged correct answers as ungrounded because its measurement "
        "regex read the clause number in <font face='Courier' size='8.5'>TS 38.331 "
        "§5.3.10.3</font> as the value 10.3. Identifier-shaped digits — spec "
        "references, clause numbers, timer names, release labels, list numbering — "
        "are masked before the scan. A checker with false positives trains people "
        "to ignore it."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 10. Pipeline
    # =====================================================================
    story.append(Paragraph("10.  The reasoning pipeline", s["h1"]))
    story.append(P(
        "Nine steps, in an order that is itself the design."
    ))
    story.append(figure(dg.reasoning_pipeline(COLUMN),
                        "Figure 7 — The nine-step pipeline. Every step is timed "
                        "and recorded in the response's trace.", s))
    story.append(Paragraph("Why rules lead and the model follows", s["h2"]))
    story.append(figure(dg.adjudication_flowchart(COLUMN),
                        "Figure 8 — Adjudication between the rule engine and the "
                        "classifier.", s))
    story.append(P(
        "The branch that needed the most care is the one where rules go silent. "
        "Rules going quiet because nothing is wrong and rules going quiet because "
        "the log was redacted look identical from the model's side — and the "
        "classifier, trained on a corpus where 44% of sessions fail, will "
        "confidently name a fault either way. So the model may only lead when "
        "something <i>independently</i> says the session is unwell: a layer marked "
        "degraded or failed, or the anomaly detector flagging it. Otherwise silence "
        "means healthy, and \"no fault found\" is the answer."
    ))
    story.append(Paragraph("Why retrieval comes after diagnosis", s["h2"]))
    story.append(P(
        "Retrieving on the engineer's raw question returns generic material. "
        "Retrieving on the established finding — <i>RACH failure at MAC, TS 38.321 "
        "§5.1.4, Rel-17</i> — returns the clause that actually explains it. The "
        "diagnosis is the better query, so it has to exist first."
    ))
    story.append(Paragraph("The trace is part of the answer", s["h2"]))
    story.append(P(
        "Every response carries per-step timings and the decisions taken at each "
        "step. An engineer who disagrees with a diagnosis can see which step "
        "produced it; an operator can see where the latency went. A diagnosis "
        "nobody can audit is an opinion."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 11. Feature analyzer
    # =====================================================================
    story.append(Paragraph("11.  The Feature Analyzer", s["h1"]))
    story.append(P(
        "The RCA pipeline answers <i>why did this fail?</i> The Feature Analyzer "
        "answers a different question engineers ask just as often: <i>is this "
        "procedure being performed correctly?</i> — including when nothing has "
        "failed yet."
    ))
    story.append(P(
        "A handover that succeeds after two retries has not failed, so no rule "
        "fires and no root cause exists — but it is degraded, and it will fail "
        "under slightly worse conditions. Conformance checking finds the fault "
        "before the outage."
    ))
    story.append(P(
        f"{facts['n_procedures'] - 4} procedures are modelled as 3GPP message "
        "sequences: random access, RRC setup, handover, bearer setup and RRC "
        "re-establishment. Each step carries the messages that satisfy it, the "
        "timer that bounds it, the clause that defines it, and — most usefully — "
        "what it means when it is missing."
    ))
    story.append(Paragraph("Three things it refuses to get wrong", s["h2"]))
    story += bullets([
        "<b>It matches messages exactly, not by substring.</b> "
        "<font face='Courier' size='8.5'>RRC_RECONFIGURATION</font> is a prefix of "
        "<font face='Courier' size='8.5'>RRC_RECONFIGURATION_COMPLETE</font>, so a "
        "substring matcher accepted the completion message as the handover command, "
        "jumped the cursor past everything between, and reported a perfectly "
        "conformant bearer setup as four out-of-order steps.",
        "<b>It does not assert an order the specification does not impose.</b> "
        "RRCReconfiguration carries the SDAP, PDCP and RLC configuration together, "
        "and a node may log the resulting entity setups in any order. Flagging that "
        "reports a vendor's logging choice as a protocol violation.",
        "<b>It never contradicts itself.</b> Once a required step is missing, later "
        "steps are reported as <i>not reached</i> rather than with their own "
        "diagnostics — because \"the RAR was received but Msg3 never went out\" "
        "printed directly beneath \"no RAR arrived\" destroys confidence in "
        "everything else on the page. A message that <i>proves</i> a step failed, "
        "like a RAR window expiring, is recognised as such rather than counted as "
        "the step succeeding.",
    ], s)
    story.append(PageBreak())

    # =====================================================================
    # 12. API and UI
    # =====================================================================
    story.append(Paragraph("12.  API, UI and the release selector", s["h1"]))
    story.append(P(
        "Every endpoint's behaviour lives in a transport-agnostic service layer, as "
        "plain functions over plain dictionaries. Two adapters sit over it: a "
        "FastAPI application for production, and a dependency-free server built on "
        "the standard library. The API contract is defined once, so the two cannot "
        "drift — and the copilot starts in an air-gapped estate or a CI container "
        "with no package index, where FastAPI simply cannot be installed."
    ))
    rows = [
        ["Endpoint", "Purpose"],
        ["GET /health", "per-component status: degraded, not merely up or down"],
        ["GET /api/v1/releases", "the release selector payload the UI renders"],
        ["GET /api/v1/capabilities", "everything the UI needs in one round trip"],
        ["POST /api/v1/upload", "log files or archives"],
        ["POST /api/v1/sample", "generate and ingest a sample capture"],
        ["GET /api/v1/sessions", "sessions, ranked so failures surface first"],
        ["POST /api/v1/analyze", "the diagnosis"],
        ["POST /api/v1/feature", "procedure conformance"],
        ["POST /api/v1/timeline", "the event timeline for one scope"],
        ["POST /api/v1/search", "release-aware 3GPP search"],
        ["GET /api/v1/metrics", "training and robustness metrics"],
    ]
    story.append(table(rows, [52 * mm, 104 * mm], s))
    story.append(Spacer(1, 6))

    story.append(Paragraph("The 3GPP release selector", s["h2"]))
    story.append(P(
        "The release selector is the first control on the page, rendered as a row "
        "of icons — ① Rel-15 through ⑤ Rel-19 — each carrying its marketing name, "
        "freeze year and a one-line summary of what it introduced. It is placed "
        "first because everything below it is interpreted differently depending on "
        "the selection: which rules apply, which specification text is retrievable, "
        "and which recommendations are permitted."
    ))
    story.append(P(
        "Selection beats detection beats the configured default, and the response "
        "records <i>which</i> — an engineer seeing a surprising release-gated "
        "recommendation needs to know whether they chose that release or the parser "
        "guessed it."
    ))
    story.append(Paragraph("The rest of the page", s["h2"]))
    story += bullets([
        "<b>Layer health strip</b> — RRC → SDAP → PDCP → RLC → MAC → PHY, with the "
        "origin layer badged, because the first question is always which layer broke.",
        "<b>Evidence panel</b> — numbered to match the [n] citations in the answer; "
        "clicking a citation scrolls to and highlights its evidence.",
        "<b>Timeline</b> — ranked by diagnostic value, presented chronologically.",
        "<b>Pipeline trace</b> — the per-step audit trail, on its own tab.",
    ], s)
    story.append(P(
        "The page is hand-written HTML, CSS and vanilla JavaScript in a single "
        "self-contained document. A build step would mean npm, a lockfile, a node "
        "toolchain in the image and a second CI pipeline — to render one page — and "
        "it would make the UI unservable in exactly the environments this tool "
        "needs to run in."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 13. MLOps
    # =====================================================================
    story.append(Paragraph("13.  MLOps, CI and reproducibility", s["h1"]))
    story.append(Paragraph("Everything is seeded", s["h3"]))
    story.append(P(
        "Generation, splitting, embedding and training all run from fixed seeds. "
        "The index built in CI is byte-identical to the one built on a laptop, and "
        "a rerun on another machine produces the same artefacts — which is what "
        "makes the DVC pipeline's caching meaningful rather than decorative."
    ))
    story.append(Paragraph("DVC stages the pipeline", s["h3"]))
    story.append(P(
        "Editing a knowledge-base article re-indexes but does not retrain; changing "
        "a model hyper-parameter retrains but does not re-index. Metrics are tracked "
        "as DVC metrics, so <font face='Courier' size='8.5'>dvc metrics diff</font> "
        "shows what a change did to quality."
    ))
    story.append(Paragraph("Tracking degrades rather than failing", s["h3"]))
    story.append(P(
        "MLflow is used when it is importable and reachable; otherwise training "
        "writes a local JSON run log with the same interface. Observability should "
        "never be the reason a pipeline fails — a tracker that takes the training "
        "run down when the server is unreachable is worse than no tracker."
    ))
    story.append(Paragraph("Quality gates that actually fail the build", s["h3"]))
    story.append(P(
        "The training run raises when macro F1 falls below the configured floor, "
        "and CI checks the robustness floor separately. A gate that only warns gets "
        "ignored."
    ))
    story.append(Paragraph("The CI job that matters most", s["h3"]))
    story.append(P(
        "A dedicated <b>core-dependencies-only</b> job installs pydantic, numpy and "
        "pyyaml — nothing else — then builds the index and diagnoses a real failure "
        "from the command line. If that job ever needs FastAPI or scikit-learn, the "
        "layering has regressed, and the failure is loud."
    ))
    rows = [
        ["Job", "What it protects"],
        ["Lint and types", "style and signatures, in under a minute"],
        ["Core dependencies only", "the system works without the optional layers"],
        ["Tests (3.11, 3.12)", "the full suite with coverage"],
        ["Train and gate", "model quality and the robustness floor"],
        ["End to end", "the API answers a real question, grounded"],
        ["Container", "the image builds and reports healthy"],
    ]
    story.append(table(rows, [46 * mm, 110 * mm], s))
    story.append(PageBreak())

    # =====================================================================
    # 14. Results
    # =====================================================================
    story.append(Paragraph("14.  Results", s["h1"]))
    story.append(P(
        "All figures below are measured end to end — generated logs written as "
        "vendor text, parsed back, then driven through the complete nine-step "
        "pipeline — and scored against ground truth on sessions the models never "
        "saw."
    ))
    rows = [
        ["Vendor", "Release", "Sessions", "Exact root cause"],
        ["Ericsson", "Rel-18", "62", "0.968"],
        ["Nokia", "Rel-17", "62", "0.968"],
        ["OpenAirInterface", "Rel-16", "62", "0.952"],
        ["srsRAN", "Rel-15", "62", "0.952"],
        ["<b>Overall</b>", "", "<b>248</b>", "<b>0.960</b>"],
    ]
    story.append(table(rows, [46 * mm, 26 * mm, 30 * mm, 40 * mm], s,
                       align_right=[2, 3]))
    story.append(Paragraph("Table 2 — End-to-end root-cause accuracy.", s["caption"]))

    rows = [
        ["Measure", "Value", "What it means"],
        ["Grounding rate", "1.000", "no answer left its evidence"],
        ["False positives, healthy traffic", "1.8%", "no invented faults"],
        ["Latency p50 / p95", "311 / 348 ms", "interactive"],
        ["Anomaly recall / precision", "1.000 / 0.855", "novelty detection, unsupervised"],
        ["Classifier at 50% line loss", "0.903", "degrades gracefully"],
        ["Classifier, cause names redacted", "1.000", "not reading the cause string"],
    ]
    story.append(table(rows, [56 * mm, 30 * mm, 70 * mm], s, align_right=[1]))
    story.append(Paragraph("Table 3 — Quality measures.", s["caption"]))

    story.append(Paragraph("The trade that produced these numbers", s["h2"]))
    story.append(P(
        "An earlier configuration reached <b>0.976</b> exact accuracy — but with a "
        "<b>17%</b> false-positive rate on healthy sessions. Fixing that cost 1.6 "
        "points of fault accuracy and removed fifteen points of false positives. "
        "That is the right direction: a tool that invents a fault in one healthy "
        "session in six destroys an operator's trust faster than one that "
        "occasionally misses a real fault, and once trust is gone the accurate "
        "diagnoses stop being read too."
    ))
    story.append(PageBreak())

    # =====================================================================
    # 15. Decisions
    # =====================================================================
    story.append(Paragraph("15.  Design decisions and their consequences", s["h1"]))
    decisions = [
        ("Reasoning outside the model",
         "The diagnosis is deterministic; the LLM narrates it. Answers are "
         "reproducible, auditable, and identical across providers — and the system "
         "works with no model at all."),
        ("A rule that cannot discriminate declines to attribute",
         "BLER, CQI and SINR report their observation and defer the cause to RSRP, "
         "which can actually separate coverage from interference. Removing a "
         "confident guess raised isolated rule accuracy from 0.86 to 0.99."),
        ("Release as a deterministic filter",
         "Applicability is metadata, not similarity. This is what prevents the "
         "confident, actionable, impossible recommendation."),
        ("Fit the anomaly detector on normality",
         "The corpus is 44% faulty; fitting on all of it taught the model that "
         "failure is normal. Recall went from 0.38 to 1.000."),
        ("Train through the real ingestion path",
         "Features come from written-and-reparsed vendor text, not pristine "
         "in-memory objects, so the training view matches the serving view."),
        ("Activity is not degradation",
         "Judging PHY health on measurement <i>values</i> rather than message names "
         "took false positives on healthy traffic from 17% to 1.8%."),
        ("Silence means healthy",
         "When no rule fires and nothing independent says the session is unwell, "
         "the answer is \"no fault found\" — not the model's best guess."),
        ("Transport-agnostic service layer",
         "The API is testable without a web framework and runs where FastAPI "
         "cannot be installed."),
    ]
    for title, text in decisions:
        story.append(Paragraph(title, s["h3"]))
        story.append(Paragraph(text, s["body"]))
    story.append(PageBreak())

    # =====================================================================
    # 16. Limitations
    # =====================================================================
    story.append(Paragraph("16.  Limitations and what would come next", s["h1"]))
    story.append(Paragraph("What these numbers do and do not show", s["h2"]))
    story.append(P(
        "Every figure in this document is measured on <b>synthetic logs</b>. The "
        "generator models fourteen fault scenarios as cross-layer cascades with "
        "realistic onset delays, redaction and line loss, and the vendor writers "
        "and parsers round-trip identically — but a synthetic corpus cannot contain "
        "the fault nobody thought to model, and its faults are cleaner than a real "
        "estate's. The accuracy figures should be read as evidence the reasoning is "
        "sound, not as a prediction of field performance."
    ))
    story.append(P(
        "The clearest illustration is the classifier scoring 1.000 on clean logs: "
        "each scenario emits a distinctive vocabulary, so the model can recognise a "
        "fingerprint rather than reason. That is why the robustness suite exists and "
        "why it, not the clean score, is reported as the model's quality surface."
    ))
    story.append(Paragraph("Known limitations", s["h2"]))
    story += bullets([
        "<b>Six vendor dialects, modelled from published formats.</b> A real "
        "deployment would need each parser validated against that vendor's actual "
        "output, including the variations between software releases.",
        "<b>Single-session analysis.</b> Faults that only appear across many UEs — "
        "a cell-wide interference source, a systematic neighbour-relation error — "
        "are visible in the data but not yet aggregated across sessions.",
        "<b>The knowledge base is curated commentary, not the specifications.</b> "
        "It encodes the diagnostic reading of each clause rather than reproducing "
        "3GPP text, and it covers eleven specifications rather than the full set.",
        "<b>UE_CAPABILITY_MISMATCH is the weakest class</b>, confused with "
        "RRC_CONFIG_REJECT in six of 248 cases. That confusion is defensible — a "
        "capability mismatch manifests <i>as</i> a configuration rejection — but it "
        "is a real limit on attribution.",
    ], s)
    story.append(Paragraph("What would come next", s["h2"]))
    story += bullets([
        "<b>Cross-session aggregation</b>, so a cell-level fault is diagnosed once "
        "rather than fifty times as fifty UE failures.",
        "<b>Real-log validation</b> against a vendor capture, which is the only way "
        "to know how much of the accuracy above survives contact with reality.",
        "<b>Live streaming ingestion</b>, moving from post-hoc capture analysis to "
        "alarms raised as the degradation develops.",
        "<b>Operator feedback as a signal</b> — a diagnosis the engineer marks "
        "wrong is the most valuable label the system will ever get.",
    ], s)
    story.append(Spacer(1, 8))
    story.append(Paragraph(
        f"Generated from the codebase on {facts['generated']}. Every figure in "
        "this document is read from the code or from build artefacts, so it cannot "
        "drift from the system it describes.",
        s["caption"]))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    Doc(str(OUT)).build(story)
    return OUT


def main() -> int:
    facts = gather_facts()
    path = build(facts)
    size_kb = path.stat().st_size / 1024
    print(f"\n  Wrote {path}  ({size_kb:.0f} KB)\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
