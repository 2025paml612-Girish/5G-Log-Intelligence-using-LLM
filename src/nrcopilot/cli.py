"""Command-line interface.

    nr-copilot ask "why did registration fail?" --logs data/samples --release Rel-17
    nr-copilot feature HANDOVER --logs data/samples
    nr-copilot spec "T310 radio link failure" --release Rel-18
    nr-copilot generate --out data/samples --vendor nokia
    nr-copilot serve

The CLI exists because troubleshooting is often scripted rather than clicked: a
CI job that analyses a regression capture, a cron that triages overnight alarms,
an engineer piping one file through on an SSH session with no browser. It runs
the same pipeline as the API, so a scripted answer and a clicked answer cannot
differ.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from nrcopilot.common.config import get_config
from nrcopilot.common.logging import get_logger, setup_logging
from nrcopilot.common.utils import json_default

log = get_logger(__name__)

# Kept in step with nrcopilot.ingestion.loader: whatever the loader can unpack
# or read, `nr-copilot ingest <dir>` should pick up too.
_LOG_SUFFIXES = {".log", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".ndjson",
                 ".trace", ".out", ".evt", ".bin", ".dat", ".raw", ".dump",
                 ".gz", ".bz2", ".xz", ".zip", ".7z", ".tar", ".tgz",
                 ".tbz2", ".txz"}
_SIDECARS = {"labels.json", "manifest.json", "events.jsonl", "test_split.json"}


def _ingest(paths: list[str], release: str | None, vendor: str | None):
    from nrcopilot.cem.model import Vendor  # noqa: PLC0415
    from nrcopilot.cem.releases import Release, parse_release  # noqa: PLC0415
    from nrcopilot.ingestion.loader import ingest  # noqa: PLC0415

    resolved: list[Path] = []
    for entry in paths:
        path = Path(entry)
        if path.is_dir():
            # A generated log directory also holds sidecars — labels.json,
            # events.jsonl, manifest.json. Feeding those to the parsers produces
            # a bad-line ratio in the high tens of percent and a spurious
            # warning about unrecognised formats, so they are excluded by name
            # rather than by extension.
            resolved.extend(
                p for p in sorted(path.rglob("*"))
                if p.suffix.lower() in _LOG_SUFFIXES
                and p.name not in _SIDECARS
                and not p.name.endswith(".jsonl")
            )
        elif path.exists():
            resolved.append(path)
        else:
            raise SystemExit(f"error: no such file or directory: {entry}")

    if not resolved:
        raise SystemExit(f"error: no log files found under {', '.join(paths)}")

    return ingest(
        resolved,
        vendor_hint=Vendor(vendor) if vendor else None,
        release_hint=parse_release(release) if release else Release.AUTO,
        upload_id="cli",
    )


def cmd_ask(args: argparse.Namespace) -> int:
    from nrcopilot.orchestrator import AnalysisPipeline  # noqa: PLC0415

    cfg = get_config(args.config)
    logs = _ingest(args.logs, args.release, args.vendor)
    result = AnalysisPipeline(cfg).analyse(
        logs, args.question,
        release=args.release, ue_id=args.ue, cell_id=args.cell,
        session_id=args.session,
    )

    if args.json:
        print(json.dumps(result.model_dump(mode="json"), indent=2, default=json_default))
        return 0

    print()
    print(result.to_markdown())
    print()
    if args.trace and result.trace:
        print("Pipeline trace")
        for step in result.trace["steps"]:
            extra = {k: v for k, v in step.items() if k not in ("step", "elapsed_ms")}
            print(f"  {step['step']:<18} {step['elapsed_ms']:>8.1f} ms  {extra or ''}")
        print(f"  {'total':<18} {result.trace['total_ms']:>8.1f} ms\n")
    # Non-zero when a real fault was found, so a CI job can gate on it.
    return 0 if str(result.root_cause) == "NONE" else 2


def cmd_feature(args: argparse.Namespace) -> int:
    from nrcopilot.orchestrator import AnalysisPipeline  # noqa: PLC0415
    from nrcopilot.orchestrator.feature_analyzer import FeatureAnalyzer  # noqa: PLC0415

    cfg = get_config(args.config)
    logs = _ingest(args.logs, args.release, args.vendor)
    pipeline = AnalysisPipeline(cfg)
    events, session = pipeline._select_session(
        logs, "", args.ue, args.cell, session_id=args.session
    )
    if not events:
        raise SystemExit("error: no events matched that scope")

    analysis = FeatureAnalyzer(cfg).analyse(events, args.procedure, release=args.release)
    if args.json:
        print(json.dumps(analysis.to_dict(), indent=2, default=json_default))
        return 0

    print(f"\n  {analysis.procedure} — {analysis.release}")
    print(f"  {'conformant' if analysis.conformant else 'NOT conformant'} · "
          f"{analysis.completion:.0%} of required steps · {analysis.severity}\n")
    for step in analysis.steps:
        print(f"    {step.icon}  {step.name:<30} {step.spec_ref}")
        if step.detail and step.status != "ok":
            print(f"       {step.detail}")
    if analysis.issues:
        print("\n  Issues")
        for issue in analysis.issues:
            print(f"    · {issue}")
    if analysis.observations:
        print("\n  Observations")
        for note in analysis.observations:
            print(f"    · {note}")
    print()
    return 0 if analysis.conformant else 2


def cmd_spec(args: argparse.Namespace) -> int:
    from nrcopilot.rag.index import ensure_index  # noqa: PLC0415
    from nrcopilot.rag.retriever import ReleaseAwareRetriever  # noqa: PLC0415

    cfg = get_config(args.config)
    retriever = ReleaseAwareRetriever(ensure_index(cfg), cfg=cfg)
    result = retriever.retrieve(
        args.query, release=args.release, layer=args.layer, top_k=args.top_k
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=json_default))
        return 0

    print(f"\n  {result.query}   [{result.release.value}]\n")
    for warning in result.release_warnings:
        print(f"  ⚠ {warning}")
    if result.release_warnings:
        print()
    for i, passage in enumerate(result.passages, start=1):
        flag = "" if passage.release_status == "applicable" else f"  [{passage.release_status}]"
        print(f"  [{i}] {passage.citation}   score {passage.score:.3f}{flag}")
        print(f"      {' '.join(passage.chunk.text.split())[:220]}…\n")
    return 0


def cmd_generate(args: argparse.Namespace) -> int:
    from nrcopilot.cem.model import Vendor  # noqa: PLC0415
    from nrcopilot.cem.releases import parse_release  # noqa: PLC0415
    from nrcopilot.synth.generator import LogGenerator  # noqa: PLC0415

    cfg = get_config(args.config)
    synth = cfg.synth.model_copy(update={
        k: v for k, v in
        {"n_sessions": args.sessions, "n_ues": args.ues, "seed": args.seed}.items()
        if v is not None
    })
    generator = LogGenerator(
        synth,
        release=parse_release(args.release) if args.release else parse_release(cfg.default_release),
        vendor=Vendor(args.vendor),
    )
    result = generator.generate()
    files = generator.write(result, args.out, compress=args.gzip)

    summary = result.summary()
    print(f"\n  Generated {summary['n_sessions']} sessions, "
          f"{summary['n_events']} events "
          f"({summary['failure_rate']:.0%} failing) "
          f"as {result.vendor.value} / {result.release.value}\n")
    for name in sorted(files):
        print(f"    {files[name]}")
    print()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = get_config(args.config)
    port = args.port or cfg.server.port

    if not args.dev:
        try:
            import uvicorn  # noqa: PLC0415

            from nrcopilot.api.app import create_app  # noqa: PLC0415

            uvicorn.run(create_app(cfg), host=args.host or cfg.server.host, port=port)
            return 0
        except ImportError:
            print("  FastAPI/uvicorn not installed — starting the "
                  "dependency-free server instead.\n")

    from nrcopilot.api.devserver import serve  # noqa: PLC0415

    serve(cfg, host=args.host, port=port)
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    from nrcopilot.api.service import CopilotService  # noqa: PLC0415

    health = CopilotService(get_config(args.config)).health()
    print(json.dumps(health, indent=2, default=json_default))
    return 0 if health["status"] == "ok" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nr-copilot",
        description="5G NR AI troubleshooting copilot.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_scope(p: argparse.ArgumentParser) -> None:
        p.add_argument("--logs", nargs="+", required=True,
                       help="log files or directories to analyse")
        p.add_argument("--release", default=None, help="Rel-15 … Rel-19, or auto")
        p.add_argument("--vendor", default=None,
                       help="ericsson | nokia | samsung | huawei | oai | srsran")
        p.add_argument("--ue", default=None)
        p.add_argument("--cell", default=None)
        p.add_argument("--session", default=None, help="exact session id")
        p.add_argument("--json", action="store_true", help="emit JSON")

    p_ask = sub.add_parser("ask", help="diagnose a failure")
    p_ask.add_argument("question")
    p_ask.add_argument("--trace", action="store_true", help="show per-step timings")
    add_scope(p_ask)
    p_ask.set_defaults(func=cmd_ask)

    p_feature = sub.add_parser("feature", help="check procedure conformance")
    p_feature.add_argument("procedure",
                           help="RANDOM_ACCESS | RRC_SETUP | HANDOVER | BEARER_SETUP | "
                                "RRC_REESTABLISHMENT")
    add_scope(p_feature)
    p_feature.set_defaults(func=cmd_feature)

    p_spec = sub.add_parser("spec", help="search the 3GPP knowledge base")
    p_spec.add_argument("query")
    p_spec.add_argument("--release", default=None)
    p_spec.add_argument("--layer", default=None)
    p_spec.add_argument("-k", "--top-k", type=int, default=None)
    p_spec.add_argument("--json", action="store_true")
    p_spec.set_defaults(func=cmd_spec)

    p_gen = sub.add_parser("generate", help="generate a synthetic log estate")
    p_gen.add_argument("--out", default="data/samples")
    p_gen.add_argument("--vendor", default="ericsson")
    p_gen.add_argument("--release", default=None)
    p_gen.add_argument("--sessions", type=int, default=None)
    p_gen.add_argument("--ues", type=int, default=None)
    p_gen.add_argument("--seed", type=int, default=None)
    p_gen.add_argument("--gzip", action="store_true")
    p_gen.set_defaults(func=cmd_generate)

    p_serve = sub.add_parser("serve", help="run the API and UI")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--dev", action="store_true",
                         help="use the dependency-free server")
    p_serve.set_defaults(func=cmd_serve)

    p_health = sub.add_parser("health", help="report component status")
    p_health.set_defaults(func=cmd_health)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(level="DEBUG" if args.verbose else "INFO")
    try:
        return int(args.func(args))
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        if args.verbose:
            raise
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
