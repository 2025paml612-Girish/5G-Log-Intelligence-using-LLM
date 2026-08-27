"""Vector diagrams for the architecture document.

Drawn with reportlab's graphics primitives rather than embedded images, so the
figures are resolution-independent, searchable, diff-reviewable as code, and
require no image toolchain in the build.

Every diagram is a function returning a ``Drawing`` sized to the text column.
"""

from __future__ import annotations

from reportlab.graphics.shapes import Drawing, Group, Line, Polygon, Rect, String
from reportlab.lib import colors
from reportlab.lib.units import mm

# ---------------------------------------------------------------------------
# Palette — one place, so every figure reads as part of the same system.
# ---------------------------------------------------------------------------
INK = colors.HexColor("#1F2937")
MUTED = colors.HexColor("#6B7280")
LINE = colors.HexColor("#CBD5E1")
ACCENT = colors.HexColor("#0369A1")
ACCENT_BG = colors.HexColor("#E0F2FE")
GREEN = colors.HexColor("#047857")
GREEN_BG = colors.HexColor("#D1FAE5")
AMBER = colors.HexColor("#B45309")
AMBER_BG = colors.HexColor("#FEF3C7")
PURPLE = colors.HexColor("#6D28D9")
PURPLE_BG = colors.HexColor("#EDE9FE")
RED = colors.HexColor("#B91C1C")
RED_BG = colors.HexColor("#FEE2E2")
PAPER = colors.HexColor("#FFFFFF")

FONT = "Helvetica"
FONT_B = "Helvetica-Bold"


def _box(
    group: Group, x: float, y: float, w: float, h: float,
    title: str, subtitle: str = "",
    fill=PAPER, stroke=LINE, title_colour=INK, radius: float = 2,
    title_size: float = 8.0, sub_size: float = 6.4,
) -> None:
    group.add(Rect(x, y, w, h, rx=radius, ry=radius,
                   fillColor=fill, strokeColor=stroke, strokeWidth=0.7))
    if subtitle:
        group.add(String(x + w / 2, y + h / 2 + 1.2, title,
                         fontName=FONT_B, fontSize=title_size,
                         fillColor=title_colour, textAnchor="middle"))
        group.add(String(x + w / 2, y + h / 2 - sub_size - 0.4, subtitle,
                         fontName=FONT, fontSize=sub_size,
                         fillColor=MUTED, textAnchor="middle"))
    else:
        group.add(String(x + w / 2, y + h / 2 - title_size / 2 + 0.6, title,
                         fontName=FONT_B, fontSize=title_size,
                         fillColor=title_colour, textAnchor="middle"))


def _label(group: Group, x: float, y: float, text: str,
           size: float = 6.2, colour=MUTED, anchor: str = "middle",
           bold: bool = False) -> None:
    group.add(String(x, y, text, fontName=FONT_B if bold else FONT,
                     fontSize=size, fillColor=colour, textAnchor=anchor))


def _arrow(group: Group, x1: float, y1: float, x2: float, y2: float,
           colour=MUTED, width: float = 0.8, head: float = 2.0,
           dashed: bool = False) -> None:
    line = Line(x1, y1, x2, y2, strokeColor=colour, strokeWidth=width)
    if dashed:
        line.strokeDashArray = [2, 2]
    group.add(line)

    import math

    angle = math.atan2(y2 - y1, x2 - x1)
    for sign in (1, -1):
        theta = angle + sign * math.radians(150)
        group.add(Line(x2, y2, x2 + head * math.cos(theta),
                       y2 + head * math.sin(theta),
                       strokeColor=colour, strokeWidth=width))


def _chevron(group: Group, x: float, y: float, w: float, h: float,
             text: str, fill, stroke, text_colour) -> None:
    """A right-pointing chevron, for pipeline stages."""
    tip = 4.0
    group.add(Polygon(
        [x, y, x + w - tip, y, x + w, y + h / 2, x + w - tip, y + h,
         x, y + h, x + tip, y + h / 2],
        fillColor=fill, strokeColor=stroke, strokeWidth=0.7,
    ))
    group.add(String(x + w / 2 + tip / 2, y + h / 2 - 2.6, text,
                     fontName=FONT_B, fontSize=7.0,
                     fillColor=text_colour, textAnchor="middle"))


# ===========================================================================
# 1. System architecture
# ===========================================================================
def system_architecture(width: float = 165 * mm) -> Drawing:
    """The whole system, as layers of responsibility."""
    height = 128 * mm
    d = Drawing(width, height)
    g = Group()

    W = width
    pad = 3 * mm
    band_h = 15 * mm
    gap = 5.2 * mm
    y = height - 12 * mm

    def band(y: float, label: str, colour, bg, items: list[tuple[str, str]]) -> None:
        g.add(Rect(0, y - band_h, W, band_h, rx=2, ry=2,
                   fillColor=bg, strokeColor=colour, strokeWidth=0.5))
        _label(g, 2 * mm, y - 4.4 * mm, label, size=6.0,
               colour=colour, anchor="start", bold=True)
        n = len(items)
        inner_x = 26 * mm
        box_w = (W - inner_x - pad - (n - 1) * 2 * mm) / n
        for i, (title, sub) in enumerate(items):
            _box(g, inner_x + i * (box_w + 2 * mm), y - band_h + 2.4 * mm,
                 box_w, band_h - 4.8 * mm, title, sub,
                 fill=PAPER, stroke=colour, title_colour=colour,
                 title_size=7.2, sub_size=5.6)

    band(y, "INTERFACE", ACCENT, ACCENT_BG, [
        ("Single-page UI", "release icons · layer strip"),
        ("REST API", "FastAPI / stdlib fallback"),
        ("CLI", "ask · feature · spec"),
    ])
    y -= band_h + gap

    band(y, "REASONING", PURPLE, PURPLE_BG, [
        ("Orchestrator", "9-step pipeline"),
        ("Feature analyzer", "procedure conformance"),
        ("LLM layer", "narrate + verify grounding"),
    ])
    y -= band_h + gap

    band(y, "ANALYSIS", GREEN, GREEN_BG, [
        ("Rule engine", "27 telecom rules"),
        ("Correlation", "cross-layer origin"),
        ("ML models", "anomaly · RCA"),
        ("RAG", "release-aware retrieval"),
    ])
    y -= band_h + gap

    band(y, "DATA", AMBER, AMBER_BG, [
        ("Vendor parsers", "7 dialects → CEM"),
        ("Common Event Model", "the contract"),
        ("Features", "190 cross-layer"),
    ])
    y -= band_h + gap

    band(y, "SOURCES", MUTED, colors.HexColor("#F3F4F6"), [
        ("gNB / UE logs", "RRC · PDCP · RLC · MAC · PHY"),
        ("3GPP knowledge base", "11 specs, Rel-15…19"),
        ("Synthetic generator", "14 fault cascades"),
    ])

    # The spine: everything above feeds upward through the CEM.
    for i in range(4):
        top = height - 12 * mm - i * (band_h + gap) - band_h
        _arrow(g, W / 2, top - gap + 0.5 * mm, W / 2, top - 0.5 * mm,
               colour=MUTED, width=1.0, head=2.0)

    d.add(g)
    return d


# ===========================================================================
# 2. The nine-step reasoning pipeline
# ===========================================================================
def reasoning_pipeline(width: float = 165 * mm) -> Drawing:
    """The order in which the copilot thinks."""
    height = 96 * mm
    d = Drawing(width, height)
    g = Group()

    steps = [
        ("1  Resolve release", "selected › detected › default", ACCENT, ACCENT_BG),
        ("2  Select session", "session id › window › UE", ACCENT, ACCENT_BG),
        ("3  Rule engine", "27 deterministic telecom rules", GREEN, GREEN_BG),
        ("4  Correlate layers", "earliest anomaly, weighted by depth", GREEN, GREEN_BG),
        ("5  Score with models", "anomaly detector + RCA classifier", PURPLE, PURPLE_BG),
        ("6  Adjudicate", "rules lead; model corroborates", PURPLE, PURPLE_BG),
        ("7  Retrieve spec", "query built from the finding", AMBER, AMBER_BG),
        ("8  Assemble evidence", "numbered, ranked, citable", AMBER, AMBER_BG),
        ("9  Generate + verify", "narrate, then check grounding", RED, RED_BG),
    ]

    box_h = 8.0 * mm
    gap = 1.6 * mm
    box_w = width * 0.60
    x = 4 * mm
    y = height - box_h - 2 * mm

    for i, (title, sub, colour, bg) in enumerate(steps):
        _box(g, x, y, box_w, box_h, title, sub, fill=bg, stroke=colour,
             title_colour=colour, title_size=7.4, sub_size=5.8)
        if i < len(steps) - 1:
            _arrow(g, x + box_w / 2, y - 0.4 * mm,
                   x + box_w / 2, y - gap + 0.4 * mm, colour=LINE, width=1.0, head=1.6)
        y -= box_h + gap

    # Side annotations for the two decisions that define the design.
    note_x = x + box_w + 4 * mm
    note_w = width - note_x - 3 * mm

    y_rules = height - box_h - 2 * mm - 2 * (box_h + gap)
    _box(g, note_x, y_rules - box_h - gap, note_w, box_h * 2 + gap,
         "", "", fill=PAPER, stroke=GREEN)
    _label(g, note_x + note_w / 2, y_rules + box_h - 4.2 * mm,
           "Deterministic first", size=6.6, colour=GREEN, bold=True)
    for k, text in enumerate([
        "Rules and correlation reach",
        "~0.96 exact root cause on",
        "their own, before any model.",
    ]):
        _label(g, note_x + note_w / 2, y_rules + box_h - 7.4 * mm - k * 3.0 * mm,
               text, size=5.8, colour=MUTED)

    y_ret = height - box_h - 2 * mm - 6 * (box_h + gap)
    _box(g, note_x, y_ret - box_h - gap, note_w, box_h * 2 + gap,
         "", "", fill=PAPER, stroke=AMBER)
    _label(g, note_x + note_w / 2, y_ret + box_h - 4.2 * mm,
           "Diagnose, then retrieve", size=6.6, colour=AMBER, bold=True)
    for k, text in enumerate([
        "\"Why did registration fail?\"",
        "is a weak query. \"RACH failure,",
        "MAC, TS 38.321, Rel-17\" is not.",
    ]):
        _label(g, note_x + note_w / 2, y_ret + box_h - 7.4 * mm - k * 3.0 * mm,
               text, size=5.8, colour=MUTED)

    d.add(g)
    return d


# ===========================================================================
# 3. Cross-layer causation
# ===========================================================================
def cross_layer_causation(width: float = 165 * mm) -> Drawing:
    """Why the earliest anomaly at the lowest layer is the origin."""
    height = 78 * mm
    d = Drawing(width, height)
    g = Group()

    layers = [
        ("RRC", "RADIO_LINK_FAILURE", "symptom", RED, RED_BG),
        ("SDAP", "—", "quiet", MUTED, colors.HexColor("#F9FAFB")),
        ("PDCP", "reordering pressure", "consequence", AMBER, AMBER_BG),
        ("RLC", "retransmissions", "consequence", AMBER, AMBER_BG),
        ("MAC", "HARQ failures", "consequence", AMBER, AMBER_BG),
        ("PHY", "SINR collapse, RSRP −118 dBm", "ORIGIN", GREEN, GREEN_BG),
    ]

    box_h = 8.6 * mm
    gap = 2.0 * mm
    left = 24 * mm
    box_w = width - left - 30 * mm
    y = height - box_h - 8 * mm

    _label(g, left + box_w / 2, height - 4 * mm,
           "A single PHY fault, seen at every layer above it",
           size=7.0, colour=INK, bold=True)

    for name, observed, role, colour, bg in layers:
        _label(g, left - 2 * mm, y + box_h / 2 - 2.2, name,
               size=7.2, colour=colour, anchor="end", bold=True)
        _box(g, left, y, box_w, box_h, observed, "",
             fill=bg, stroke=colour, title_colour=colour, title_size=7.0)
        _label(g, left + box_w + 2 * mm, y + box_h / 2 - 2.0, role,
               size=6.2, colour=colour, anchor="start",
               bold=(role == "ORIGIN"))
        y -= box_h + gap

    # The causation arrow runs upward, from PHY to RRC.
    spine_x = left - 16 * mm
    bottom = y + gap + box_h / 2
    top = height - 8 * mm - box_h / 2
    _arrow(g, spine_x, bottom, spine_x, top, colour=GREEN, width=1.3, head=2.6)
    for k, text in enumerate(["trouble", "propagates", "upward"]):
        _label(g, spine_x - 3.4 * mm, (bottom + top) / 2 + (1 - k) * 3.2 * mm,
               text, size=5.8, colour=GREEN, anchor="end")

    _label(g, width / 2, 3.4 * mm,
           "RRC cannot cause a PHY fault. So the earliest anomaly at the "
           "lowest layer is the origin —",
           size=6.2, colour=MUTED)
    _label(g, width / 2, 0.8 * mm,
           "and reporting the RRC failure as the root cause is the most common "
           "diagnostic error.",
           size=6.2, colour=MUTED)

    d.add(g)
    return d


# ===========================================================================
# 4. Release-aware retrieval
# ===========================================================================
def release_aware_rag(width: float = 165 * mm) -> Drawing:
    """How the release selection changes what may be recommended."""
    height = 82 * mm
    d = Drawing(width, height)
    g = Group()

    col_w = (width - 8 * mm) / 3
    top = height - 10 * mm

    _label(g, width / 2, height - 4 * mm,
           "The same query, the same corpus, two releases", size=7.4,
           colour=INK, bold=True)

    # Shared query.
    _box(g, col_w * 0.5, top - 9 * mm, col_w * 2, 8 * mm,
         "\"Reduce random access latency\"", "", fill=PAPER, stroke=ACCENT,
         title_colour=ACCENT, title_size=7.4)

    y = top - 16 * mm
    _arrow(g, width / 2, y + 7 * mm, width * 0.26, y + 1 * mm, colour=LINE)
    _arrow(g, width / 2, y + 7 * mm, width * 0.74, y + 1 * mm, colour=LINE)

    panel_w = col_w * 1.28
    panel_h = 42 * mm
    for cx, release, colour, bg, verdict, lines in (
        (width * 0.26, "Rel-15", RED, RED_BG, "BLOCKED", [
            "Retrieval returns the same",
            "TS 38.321 §5.1 passage.",
            "",
            "Front matter says two-step",
            "RACH is Rel-16+.",
            "",
            "The passage is demoted,",
            "labelled NOT AVAILABLE,",
            "and the recommendation is",
            "removed from the answer.",
        ]),
        (width * 0.74, "Rel-16+", GREEN, GREEN_BG, "ALLOWED", [
            "Retrieval returns the same",
            "TS 38.321 §5.1 passage.",
            "",
            "The release supports the",
            "capability.",
            "",
            "The passage scores a match",
            "bonus and two-step RACH",
            "is offered as a concrete",
            "recommended action.",
        ]),
    ):
        x = cx - panel_w / 2
        g.add(Rect(x, y - panel_h, panel_w, panel_h, rx=2, ry=2,
                   fillColor=bg, strokeColor=colour, strokeWidth=0.7))
        _label(g, cx, y - 5 * mm, release, size=8.0, colour=colour, bold=True)
        _label(g, cx, y - 9 * mm, verdict, size=6.4, colour=colour, bold=True)
        for i, text in enumerate(lines):
            _label(g, cx, y - 13.5 * mm - i * 2.85 * mm, text,
                   size=5.7, colour=INK if text else MUTED)

    _label(g, width / 2, 3.0 * mm,
           "Release handling is a deterministic filter over front-matter "
           "metadata, not an embedding similarity guess.",
           size=6.2, colour=MUTED)

    d.add(g)
    return d


# ===========================================================================
# 5. Ingestion flow
# ===========================================================================
def ingestion_flow(width: float = 165 * mm) -> Drawing:
    """From vendor text to a session of normalised events."""
    height = 38 * mm
    d = Drawing(width, height)
    g = Group()

    y = height - 18 * mm
    stage_w = (width - 6 * mm) / 5
    stages = [
        ("Upload", "files or .zip", ACCENT, ACCENT_BG),
        ("Detect", "vendor + release", ACCENT, ACCENT_BG),
        ("Parse", "7 dialects", GREEN, GREEN_BG),
        ("Normalise", "→ CEM", GREEN, GREEN_BG),
        ("Sessionise", "gap-based", PURPLE, PURPLE_BG),
    ]
    for i, (title, sub, colour, bg) in enumerate(stages):
        _chevron(g, 1 * mm + i * stage_w, y, stage_w - 1.5 * mm, 11 * mm,
                 title, bg, colour, colour)
        _label(g, 1 * mm + i * stage_w + stage_w / 2, y - 4 * mm, sub,
               size=5.8, colour=MUTED)

    _label(g, width / 2, y - 12 * mm,
           "Vendor text enters at the left; every stage after Parse speaks only "
           "the Common Event Model.",
           size=6.2, colour=MUTED)

    d.add(g)
    return d


# ===========================================================================
# 6. Adjudication decision tree
# ===========================================================================
def adjudication_flowchart(width: float = 165 * mm) -> Drawing:
    """How the rule engine and the model are reconciled."""
    height = 100 * mm
    d = Drawing(width, height)
    g = Group()

    def diamond(cx: float, cy: float, w: float, h: float, text: str) -> None:
        g.add(Polygon([cx, cy + h / 2, cx + w / 2, cy, cx, cy - h / 2, cx - w / 2, cy],
                      fillColor=ACCENT_BG, strokeColor=ACCENT, strokeWidth=0.7))
        g.add(String(cx, cy - 2.2, text, fontName=FONT_B, fontSize=6.6,
                     fillColor=ACCENT, textAnchor="middle"))

    def outcome(cx: float, cy: float, title: str, detail: str, colour, bg) -> None:
        w, h = 44 * mm, 11 * mm
        _box(g, cx - w / 2, cy - h / 2, w, h, title, detail,
             fill=bg, stroke=colour, title_colour=colour,
             title_size=7.0, sub_size=5.6)

    cx = width / 2
    y = height - 8 * mm

    diamond(cx, y, 52 * mm, 11 * mm, "Did any rule fire?")

    # -- no rules ---------------------------------------------------------
    left = width * 0.26
    _arrow(g, cx - 26 * mm, y, left + 21 * mm, y - 13 * mm, colour=LINE)
    _label(g, cx - 32 * mm, y - 6 * mm, "no", size=6.2, colour=MUTED)

    diamond(left, y - 19 * mm, 44 * mm, 11 * mm, "Anomalous?")

    # no -> healthy
    _arrow(g, left - 22 * mm, y - 19 * mm, width * 0.15, y - 33 * mm, colour=LINE)
    _label(g, left - 26 * mm, y - 25 * mm, "no", size=6.2, colour=MUTED)
    outcome(width * 0.15, y - 39.5 * mm, "No fault found",
            "silence means healthy", GREEN, GREEN_BG)

    # yes -> model leads
    _arrow(g, left + 4 * mm, y - 24.5 * mm, left + 9 * mm, y - 54 * mm, colour=LINE)
    _label(g, left + 10 * mm, y - 38 * mm, "yes", size=6.2, colour=MUTED)
    outcome(left + 10 * mm, y - 60.5 * mm, "Model leads",
            "capped at 0.75 confidence", PURPLE, PURPLE_BG)

    # -- rules fired ------------------------------------------------------
    right = width * 0.74
    _arrow(g, cx + 26 * mm, y, right - 21 * mm, y - 13 * mm, colour=LINE)
    _label(g, cx + 32 * mm, y - 6 * mm, "yes", size=6.2, colour=MUTED)

    diamond(right, y - 19 * mm, 48 * mm, 11 * mm, "Model agrees?")

    # yes -> boosted
    _arrow(g, right + 24 * mm, y - 19 * mm, width * 0.86, y - 33 * mm, colour=LINE)
    _label(g, right + 28 * mm, y - 25 * mm, "yes", size=6.2, colour=MUTED)
    outcome(width * 0.85, y - 39.5 * mm, "Rules lead, boosted",
            "two methods, one answer", GREEN, GREEN_BG)

    # no -> reduced
    _arrow(g, right - 4 * mm, y - 24.5 * mm, right - 9 * mm, y - 54 * mm, colour=LINE)
    _label(g, right - 10 * mm, y - 38 * mm, "no", size=6.2, colour=MUTED)
    outcome(right - 10 * mm, y - 60.5 * mm, "Rules lead, reduced",
            "model reported as alternative", AMBER, AMBER_BG)

    _label(g, width / 2, 6.5 * mm,
           "Rules lead because they are explainable and, on clean logs, more "
           "accurate. The model corroborates,",
           size=6.2, colour=MUTED)
    _label(g, width / 2, 3.6 * mm,
           "and leads only where rules go silent on a session that is "
           "independently anomalous — the redacted-log case.",
           size=6.2, colour=MUTED)

    d.add(g)
    return d


# ===========================================================================
# 7. Module dependency map
# ===========================================================================
def module_map(width: float = 165 * mm) -> Drawing:
    """Which module imports which — the layering, made checkable."""
    height = 96 * mm
    d = Drawing(width, height)
    g = Group()

    nodes = {
        "cem":         (width * 0.50, 88, "cem", "events · releases"),
        "common":      (width * 0.16, 88, "common", "config · logging"),
        "ingestion":   (width * 0.50, 72, "ingestion", "7 vendor parsers"),
        "synth":       (width * 0.84, 72, "synth", "14 fault cascades"),
        "rules":       (width * 0.18, 55, "rules", "27 rules"),
        "correlation": (width * 0.50, 55, "correlation", "origin layer"),
        "features":    (width * 0.82, 55, "features", "190 features"),
        "rag":         (width * 0.18, 38, "rag", "release-aware"),
        "ml":          (width * 0.82, 38, "ml", "anomaly · RCA"),
        "llm":         (width * 0.50, 38, "llm", "narrate · verify"),
        "orchestrator": (width * 0.50, 21, "orchestrator", "9-step pipeline"),
        "api":         (width * 0.28, 7, "api", "service · transports"),
        "ui":          (width * 0.72, 7, "ui", "single page"),
    }
    edges = [
        ("ingestion", "cem"), ("synth", "cem"),
        ("rules", "cem"), ("correlation", "cem"), ("features", "cem"),
        ("rag", "cem"), ("ml", "features"), ("llm", "cem"),
        ("orchestrator", "rules"), ("orchestrator", "correlation"),
        ("orchestrator", "ml"), ("orchestrator", "rag"), ("orchestrator", "llm"),
        ("api", "orchestrator"), ("ui", "api"),
        ("ml", "synth"),
    ]

    bw, bh = 27 * mm, 8.4 * mm
    scale = height / 100.0

    for a, b in edges:
        ax, ay, *_ = nodes[a]
        bx, by, *_ = nodes[b]
        _arrow(g, ax, ay * scale + bh / 2, bx, by * scale - bh / 2 + 0.4,
               colour=LINE, width=0.6, head=1.4)

    for key, (x, y, title, sub) in nodes.items():
        colour = {
            "cem": PURPLE, "common": MUTED, "orchestrator": RED,
            "api": ACCENT, "ui": ACCENT,
        }.get(key, GREEN)
        bg = {
            "cem": PURPLE_BG, "common": colors.HexColor("#F3F4F6"),
            "orchestrator": RED_BG, "api": ACCENT_BG, "ui": ACCENT_BG,
        }.get(key, GREEN_BG)
        _box(g, x - bw / 2, y * scale - bh / 2, bw, bh, title, sub,
             fill=bg, stroke=colour, title_colour=colour,
             title_size=7.0, sub_size=5.4)

    d.add(g)
    return d


# ===========================================================================
# 8. Evidence and grounding
# ===========================================================================
def grounding_flow(width: float = 165 * mm) -> Drawing:
    """What happens to an answer that leaves its evidence behind."""
    height = 66 * mm
    d = Drawing(width, height)
    g = Group()

    y = height - 12 * mm
    bw, bh = 40 * mm, 10 * mm

    _box(g, 3 * mm, y, bw, bh, "Structured diagnosis",
         "cause · evidence · specs", fill=GREEN_BG, stroke=GREEN,
         title_colour=GREEN, title_size=7.0)
    _arrow(g, 3 * mm + bw, y + bh / 2, width * 0.36, y + bh / 2, colour=LINE)

    _box(g, width * 0.36, y, bw, bh, "LLM narrates",
         "any provider, or none", fill=PURPLE_BG, stroke=PURPLE,
         title_colour=PURPLE, title_size=7.0)
    _arrow(g, width * 0.36 + bw, y + bh / 2, width * 0.70, y + bh / 2, colour=LINE)

    _box(g, width * 0.70, y, bw, bh, "Verify grounding",
         "4 checks", fill=AMBER_BG, stroke=AMBER,
         title_colour=AMBER, title_size=7.0)

    checks = [
        "every [n] citation resolves to real evidence",
        "every TS reference was actually supplied",
        "every measurement appears in the evidence",
        "no recommendation the release cannot support",
    ]
    cy = y - 8 * mm
    _label(g, 3 * mm, cy, "The four checks", size=6.6, colour=INK,
           anchor="start", bold=True)
    for i, text in enumerate(checks):
        _label(g, 5 * mm, cy - 4.2 * mm - i * 3.6 * mm, "·  " + text,
               size=6.0, colour=MUTED, anchor="start")

    fail_y = cy - 22 * mm
    _box(g, width * 0.52, fail_y - 2 * mm, width * 0.44, 12 * mm,
         "On failure: fall back", "to the deterministic renderer,",
         fill=RED_BG, stroke=RED, title_colour=RED, title_size=7.0)
    _label(g, width * 0.52 + width * 0.22, fail_y - 0.2 * mm,
           "which cannot hallucinate", size=5.6, colour=MUTED)

    _label(g, width / 2, 3.0 * mm,
           "Measured grounding rate across every vendor and release: 1.000.",
           size=6.4, colour=INK, bold=True)

    d.add(g)
    return d
