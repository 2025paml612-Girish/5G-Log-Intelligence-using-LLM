"""Archive intake.

The regression these cover: a ``.7z`` upload was neither unpacked nor reported
as unsupported, so it reached the end of ingestion as "No parsable log lines
were found" — a message that blames the log content for a container the loader
never opened.
"""

from __future__ import annotations

import gzip
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from nrcopilot.ingestion.loader import (
    IngestionError,
    archive_kind,
    expand_archives,
    ingest,
    skip_reason,
)

SAMPLE = Path(__file__).resolve().parents[2] / "data/samples/sample-8194fc64"


def _sample_logs() -> list[Path]:
    logs = sorted(SAMPLE.glob("*.log"))
    if not logs:
        pytest.skip("bundled sample logs are not present")
    return logs


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("gnb.log", None),
        ("capture.zip", "zip"),
        ("capture.7z", "sevenzip"),
        ("capture.tar", "tar"),
        ("capture.tgz", "tar"),
        ("capture.tar.gz", "tar"),      # suffix alone says ".gz" — the trap
        ("capture.tar.bz2", "tar"),
        ("gnb.log.gz", "compressed"),
    ],
)
def test_archive_kind_classifies_by_whole_name(name: str, kind: str | None) -> None:
    assert archive_kind(Path(name)) == kind


def test_zip_and_tar_uploads_parse(tmp_path: Path) -> None:
    logs = _sample_logs()

    zip_path = tmp_path / "logs.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for log in logs:
            zf.write(log, log.name)

    tgz_path = tmp_path / "logs.tgz"
    with tarfile.open(tgz_path, "w:gz") as tf:
        for log in logs:
            tf.add(log, log.name)

    for archive in (zip_path, tgz_path):
        result = ingest([archive], upload_id=f"test-{archive.suffix.lstrip('.')}")
        assert result.events, f"{archive.name} produced no events"
        assert result.report.files_processed == len(logs)


def test_seven_zip_upload_parses_or_says_why(tmp_path: Path) -> None:
    """Either py7zr/7z is available and it parses, or the error is actionable.

    What must never happen again is the third outcome: silently skipped, with
    an error blaming the log format.
    """
    py7zr = pytest.importorskip("py7zr", reason="needs py7zr or a 7z binary")
    logs = _sample_logs()
    archive = tmp_path / "logs.7z"
    with py7zr.SevenZipFile(archive, "w") as zf:
        for log in logs:
            zf.write(log, log.name)

    result = ingest([archive], upload_id="test-7z")
    assert result.events
    assert result.report.files_processed == len(logs)


def test_missing_7z_support_names_the_fix(tmp_path: Path, monkeypatch) -> None:
    archive = tmp_path / "logs.7z"
    archive.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64)

    import builtins

    real_import = builtins.__import__

    def no_py7zr(name, *args, **kwargs):
        if name == "py7zr":
            raise ImportError("blocked for this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_py7zr)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)

    with pytest.raises(IngestionError) as exc:
        ingest([archive], upload_id="test-no-7z")
    message = str(exc.value)
    assert "7-Zip" in message
    assert "py7zr" in message


def test_single_file_gzip_is_expanded(tmp_path: Path) -> None:
    logs = _sample_logs()
    packed = tmp_path / "trace.dat.gz"
    with logs[0].open("rb") as src, gzip.open(packed, "wb") as dst:
        shutil.copyfileobj(src, dst)

    result = ingest([packed], upload_id="test-gz")
    assert result.events


def test_zip_entries_cannot_escape_the_workdir(tmp_path: Path) -> None:
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../../pwned.log", "2026-04-14T00:00:00 escaped\n")

    workdir = tmp_path / "work"
    with pytest.raises(IngestionError) as exc:
        expand_archives([archive], workdir)
    assert "no usable files" in str(exc.value)
    assert not (tmp_path.parent / "pwned.log").exists()


def test_binary_and_sidecar_files_are_skipped_with_a_reason(tmp_path: Path) -> None:
    image = tmp_path / "screenshot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)
    assert skip_reason(image)
    assert skip_reason(tmp_path / "labels.json")

    with pytest.raises(IngestionError) as exc:
        ingest([image], upload_id="test-binary")
    assert "screenshot.png" in str(exc.value)


def test_unextensioned_text_log_is_still_parsed(tmp_path: Path) -> None:
    """An archive member named ``gnb_rrc`` or ``gnb.log.1`` is still a log."""
    logs = _sample_logs()
    odd = tmp_path / "gnb_rrc.log.1"
    odd.write_bytes(logs[-1].read_bytes())
    assert skip_reason(odd) is None

    result = ingest([odd], upload_id="test-odd-suffix")
    assert result.events
