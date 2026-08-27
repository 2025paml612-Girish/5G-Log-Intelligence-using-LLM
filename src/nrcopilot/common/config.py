"""Configuration.

One YAML file plus environment overrides using the ``NRC__SECTION__KEY``
convention, which is what the Docker images and CI workflows use. Validated
through Pydantic so a typo fails at start-up rather than three modules later.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

_MARKERS = ("pyproject.toml", ".git", "configs")


def find_root(start: Path | None = None) -> Path:
    env = os.getenv("NRC_ROOT")
    if env:
        return Path(env).resolve()
    here = (start or Path(__file__)).resolve()
    for candidate in [here, *here.parents]:
        if candidate.is_dir() and all((candidate / m).exists() for m in ("configs", "src")):
            return candidate
    for candidate in [here, *here.parents]:
        if candidate.is_dir() and any((candidate / m).exists() for m in _MARKERS):
            return candidate
    return Path.cwd().resolve()


ROOT = find_root()


class PathsConfig(BaseModel):
    uploads: str = "data/uploads"
    samples: str = "data/samples"
    artifacts: str = "data/artifacts"
    knowledge_base: str = "knowledge_base"
    models: str = "data/artifacts/models"
    index: str = "data/artifacts/index"
    reports: str = "data/artifacts/reports"

    def resolve(self, key: str) -> Path:
        value = getattr(self, key)
        p = Path(value)
        return p if p.is_absolute() else (ROOT / p)


class IngestionConfig(BaseModel):
    max_upload_mb: int = 200
    max_lines_per_file: int = 2_000_000
    session_gap_seconds: float = 5.0
    strict: bool = False
    max_bad_line_ratio: float = 0.25


class RulesConfig(BaseModel):
    """Thresholds for the deterministic rule engine (design brief §7 layer 2)."""

    harq_retx_rate_high: float = 0.25
    harq_retx_rate_critical: float = 0.45
    rlc_retx_rate_high: float = 0.10
    rlc_retx_rate_critical: float = 0.25
    rlc_max_retx_threshold: int = 8
    bler_high: float = 0.10
    bler_critical: float = 0.20
    sinr_low_db: float = 3.0
    sinr_critical_db: float = 0.0
    rsrp_low_dbm: float = -110.0
    rsrp_critical_dbm: float = -120.0
    cqi_low: int = 6
    cqi_critical: int = 3
    mcs_low: int = 6
    prb_util_high_pct: float = 85.0
    pdcp_reorder_timeout_ms: float = 100.0
    rach_max_attempts: int = 6
    t310_ms: float = 1000.0
    t311_ms: float = 1000.0


class RagConfig(BaseModel):
    chunk_size: int = 1100
    chunk_overlap: int = 150
    embedding_dim: int = 512
    top_k: int = 6
    min_score: float = 0.03
    hybrid_alpha: float = 0.5
    #: How strongly a clause matching the requested release is preferred.
    release_match_bonus: float = 0.45
    release_adjacent_bonus: float = 0.12


class MLConfig(BaseModel):
    test_size: float = 0.2
    n_estimators: int = 200
    max_depth: int = 8
    contamination: float = 0.10
    min_macro_f1: float = 0.65
    seed: int = 42


class LLMConfig(BaseModel):
    provider: Literal["deterministic", "openai", "anthropic", "huggingface"] = "deterministic"
    model: str = "deterministic-rca-v1"
    temperature: float = 0.1
    max_tokens: int = 1400
    timeout_seconds: int = 60
    openai_model: str = "gpt-4o-mini"
    anthropic_model: str = "claude-sonnet-4-20250514"
    huggingface_model: str = "Qwen/Qwen2.5-1.5B-Instruct"


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    api_key: str | None = None


class SynthConfig(BaseModel):
    n_sessions: int = 2400
    n_ues: int = 300
    n_cells: int = 12
    n_gnbs: int = 3
    duration_minutes: int = 120
    success_rate: float = 0.55
    seed: int = 42


class LoggingConfig(BaseModel):
    level: str = "INFO"
    json_format: bool = Field(False, alias="json")

    model_config = {"populate_by_name": True}


class AppConfig(BaseModel):
    project_name: str = "nr-copilot"
    env: str = "local"
    default_release: str = "Rel-18"
    paths: PathsConfig = Field(default_factory=PathsConfig)
    ingestion: IngestionConfig = Field(default_factory=IngestionConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    rag: RagConfig = Field(default_factory=RagConfig)
    ml: MLConfig = Field(default_factory=MLConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    synth: SynthConfig = Field(default_factory=SynthConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @property
    def root(self) -> Path:
        return ROOT


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _coerce(raw: str) -> Any:
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw


def _apply_env(data: dict[str, Any], prefix: str = "NRC__") -> dict[str, Any]:
    for key, value in os.environ.items():
        if not key.startswith(prefix):
            continue
        path = [p.lower() for p in key[len(prefix):].split("__") if p]
        if not path:
            continue
        cursor: dict[str, Any] = data
        for part in path[:-1]:
            nxt = cursor.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[path[-1]] = _coerce(value)
    return data


@lru_cache(maxsize=4)
def get_config(path: str | Path | None = None) -> AppConfig:
    p = Path(path) if path else ROOT / "configs" / "config.yaml"
    return AppConfig(**_apply_env(_read_yaml(p)))


def clear_cache() -> None:
    get_config.cache_clear()


def ensure_dirs(cfg: AppConfig | None = None) -> None:
    cfg = cfg or get_config()
    for key in ("uploads", "samples", "artifacts", "models", "index", "reports"):
        cfg.paths.resolve(key).mkdir(parents=True, exist_ok=True)
