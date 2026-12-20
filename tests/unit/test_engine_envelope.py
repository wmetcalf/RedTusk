"""Engine→envelope contract guards for the blastbox.host UI port.

These lock the three things that broke (and were fixed) during the cutover:

  * the rmeta document is EMBEDDED in the envelope as the ``redtusk_rmeta`` field
    and ``rmeta/metadata.json`` is NOT declared as an artifact — so ``/result``
    carries a single ``metadata.json`` (the envelope), not two;
  * thumbnails the JVM writes under ``rmeta/embedded/thumbnails/`` are declared as
    artifacts (the host serves them by id; the UI resolves them via the manifest);
  * UI-forwarded params are read ONLY from the UPPERCASE ``REDTUSK_*`` env names
    (the dispatcher drops lowercase keys before any allowlist).
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any, cast

import pytest
from blastbox.limits import Limits

from redtusk.engine import RedTuskEngine, _env_param_overrides
from tests.engine_contract import conform


def _entry(path: str, parent: str | None, depth: int, ct: str, sha: str,
           **extra: Any) -> dict[str, Any]:
    """A schema-valid extraction entry (all required fields present)."""
    e: dict[str, Any] = {
        "path": path, "parent_path": parent, "depth": depth, "content_type": ct,
        "size_bytes": 10, "sha256": sha, "metadata": {}, "text": "", "language": None,
        "qr": {"codes": [], "skipped": None},
        "ocr": {"text": "", "language": None, "duration_ms": 0, "skipped": None},
        "error": None,
    }
    e.update(extra)
    return e


# A schema-conformant rmeta (detonate now validates it via the restored trust gate).
_RMETA_FIXTURE: dict[str, Any] = {
    "redtusk_version": "test",
    "input": {
        "filename_hint": "x.xlsx", "size_bytes": 10, "sha256": "ab" * 32,
        "submitted_at": "2026-01-01T00:00:00+00:00",
    },
    "extraction": {
        "root_content_type": "application/vnd.ms-excel",
        "root_language": "en",
        "duration_ms": 5,
        "entries": [
            _entry("/", None, 0, "application/vnd.ms-excel", "ab" * 32),
            _entry("/image3.jpeg", "/", 1, "image/jpeg", "cd" * 32, has_thumbnail=True),
        ],
    },
    "limits": {
        "max_recursion_depth": 10, "max_embedded_entries": 5000,
        "max_extracted_bytes": 524_288_000, "ocr_timeout_s": 30,
    },
    "truncated": None,
    "warnings": [],
    "sandbox": {
        "profile": "default", "runtime": "runc", "appcds": True, "ksm": False, "crac": False,
    },
}


def _write_fixture_rmeta(rmeta_dir: Path) -> None:
    """Mimic what the JVM worker writes into outdir/rmeta/ (no JVM needed)."""
    (rmeta_dir / "embedded" / "thumbnails").mkdir(parents=True, exist_ok=True)
    (rmeta_dir / "metadata.json").write_text(json.dumps(_RMETA_FIXTURE))
    (rmeta_dir / "embedded" / "image3.jpeg").write_bytes(b"\xff\xd8jpeg")
    (rmeta_dir / "embedded" / "thumbnails" / "image3.jpeg.jpg").write_bytes(b"\xff\xd8thumb")


def _detonate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        RedTuskEngine, "_produce_rmeta",
        lambda self, input, rmeta_dir, timeout: _write_fixture_rmeta(rmeta_dir),
    )
    inp = tmp_path / "x.xlsx"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    res = RedTuskEngine().detonate(inp, out, Limits(timeout_s=10))
    conform(res, out)
    return res


def test_detonate_embeds_rmeta_and_drops_metadata_json(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    res = _detonate(tmp_path, monkeypatch)
    paths = [a.path for a in res.artifacts]
    # The wart: rmeta/metadata.json must NOT be a declared artifact (no second
    # metadata.json in the sealed /result zip).
    assert "rmeta/metadata.json" not in paths
    # Its content is embedded in the envelope instead.
    fields = res.payload.metadata.fields
    assert "redtusk_rmeta" in fields, "rmeta not embedded in the envelope"
    embedded = json.loads(fields["redtusk_rmeta"])
    assert embedded["extraction"]["entries"][1]["path"] == "/image3.jpeg"


def test_ok_result_always_carries_redtusk_rmeta(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Contract invariant (blastbox-engine.toml required_root_fields): every ok result's root
    metadata carries ``redtusk_rmeta``. Drive the serialization-failure branch (unreachable
    from json.loads output today, so forced here): the field must stay present (empty string,
    which the UI already treats as "fall back to /rmeta") and a warning must say why, rather
    than the field being silently dropped from an ok result."""
    import redtusk.engine as eng

    real_json = json

    def _boom(obj: Any, *a: Any, **k: Any) -> str:
        # Only the rmeta document fails; other dumps (e.g. embedded_paths) behave normally.
        if isinstance(obj, dict) and "extraction" in obj:
            raise TypeError("not serializable")
        return real_json.dumps(obj, *a, **k)

    monkeypatch.setattr(eng, "json", types.SimpleNamespace(loads=real_json.loads, dumps=_boom))
    res = _detonate(tmp_path, monkeypatch)
    assert res.status == "ok"
    fields = res.payload.metadata.fields
    assert "redtusk_rmeta" in fields, "ok result silently dropped redtusk_rmeta"
    assert fields["redtusk_rmeta"] == ""
    codes = [w.code for w in res.warnings]
    assert "rmeta_embed_failed" in codes
    # The rest of the evidence (tree, artifacts) is kept, not dropped with the field.
    assert "rmeta/embedded/image3.jpeg" in [a.path for a in res.artifacts]


def test_detonate_declares_thumbnail_artifacts_servable_by_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = _detonate(tmp_path, monkeypatch)
    paths = [a.path for a in res.artifacts]
    assert "rmeta/embedded/image3.jpeg" in paths                      # the embedded image
    assert "rmeta/embedded/thumbnails/image3.jpeg.jpg" in paths       # its thumbnail
    ids = [a.id for a in res.artifacts]
    assert len(ids) == len(set(ids)), "artifact ids must be unique (host serves by id)"


def test_env_param_overrides_uppercase_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDTUSK_ENABLE_THUMBNAILS", "true")
    monkeypatch.setenv("REDTUSK_ENABLE_QR", "false")
    monkeypatch.setenv("REDTUSK_MAX_RECURSION_DEPTH", "20")
    monkeypatch.setenv("enable_thumbnails", "true")  # lowercase — read path must ignore it
    out = _env_param_overrides()
    assert out["enable_thumbnails"] is True
    assert out["enable_qr"] is False
    assert out["limits"]["max_recursion_depth"] == 20


def test_detonate_fails_closed_on_malformed_rmeta(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust gate: a worker rmeta that violates the schema fails the job (raises),
    not flows unvalidated to the UI."""
    from redtusk.schema import SchemaValidationError

    bad = {"redtusk_version": "x"}  # missing required input/extraction/...

    def fake_produce(self: Any, input: Path, rmeta_dir: Path, timeout: float) -> None:
        (rmeta_dir / "embedded").mkdir(parents=True, exist_ok=True)
        (rmeta_dir / "metadata.json").write_text(json.dumps(bad))

    monkeypatch.setattr(RedTuskEngine, "_produce_rmeta", fake_produce)
    inp = tmp_path / "x"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SchemaValidationError):
        RedTuskEngine().detonate(inp, out, Limits(timeout_s=10))


def test_thumbnails_default_on_when_no_param() -> None:
    """ON is the default when a job sends no REDTUSK_ENABLE_THUMBNAILS — sensible for
    direct API callers and warm guests dispatched without the param. This is the
    DEFAULT, not a floor: an explicit per-job override still wins on every tier
    (see the cold + warm toggle-off tests below)."""
    from redtusk.engine import _DEFAULT_JOB

    assert _DEFAULT_JOB["enable_thumbnails"] is True


def test_qr_default_on_ocr_default_off() -> None:
    """QR defaults ON (forensic IOC — decoded QR payloads are commonly phishing URLs) and
    the zxing scan is cheap, so warm guests dispatched without a param still get it. OCR
    stays OFF by default (tesseract-per-image is heavier / image-bomb-sensitive). Both are
    DEFAULTS, not floors: explicit REDTUSK_ENABLE_QR=0 / REDTUSK_ENABLE_OCR=1 still win."""
    from redtusk.engine import _DEFAULT_JOB

    assert _DEFAULT_JOB["enable_qr"] is True
    assert _DEFAULT_JOB["enable_ocr"] is False


def test_env_param_overrides_can_disable_thumbnails_on_cold(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold honors an explicit per-job off (the override beats the default)."""
    monkeypatch.setenv("REDTUSK_ENABLE_THUMBNAILS", "false")
    assert _env_param_overrides()["enable_thumbnails"] is False


class _FakeWarmProc:
    """A warm-JVM Popen double: alive (poll None) until communicate(), then exited.

    poll()/wait() report self.returncode (not a hardcoded 0) so a test can simulate a
    non-zero warm exit if needed, conforming to the subprocess.Popen contract.
    """

    def __init__(self, returncode: int = 0) -> None:
        self._done = False
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode if self._done else None

    def communicate(self, timeout: float | None = None) -> tuple[bytes | None, bytes | None]:
        self._done = True
        return (b"", b"")

    def kill(self) -> None:
        self._done = True

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


def _warm_engine_with_fake_slot(tmp_path: Path) -> tuple[RedTuskEngine, Path, Path]:
    """A RedTuskEngine wired to a fake warm slot (real control dir + fake JVM proc) and a
    staged input. Returns (engine, control_dir, input_path) for the warm _produce_rmeta path."""
    eng = RedTuskEngine()
    slot = tmp_path / "slot"
    in_dir, ctrl = slot / "in", slot / "control"
    for d in (slot, in_dir, ctrl):
        d.mkdir(parents=True)
    # cast: a hand-built stand-in for the warm slot. The point of this test is the warm
    # _produce_rmeta path, not constructing a real _WarmWorker around a real JVM.
    eng._warm = cast(Any, types.SimpleNamespace(
        proc=_FakeWarmProc(), scratch=slot, in_dir=in_dir, control_dir=ctrl,
        tmp=types.SimpleNamespace(cleanup=lambda: None),
    ))
    inp = tmp_path / "input.docx"
    inp.write_bytes(b"warm doc bytes")
    return eng, ctrl, inp


def test_warm_detonate_threads_per_job_thumbnail_toggle_into_jobjson(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warm JVM reads enable_thumbnails per job from the job.json the engine writes
    to control/. blastbox's warm worker injects the allowlisted REDTUSK_ENABLE_THUMBNAILS
    into os.environ BEFORE detonate, so an explicit per-job OFF disables thumbnails on the
    WARM tier too — not just cold. This guards that the warm path threads the override into
    job.json (the regression that would silently revert warm to default-only)."""
    monkeypatch.setenv("REDTUSK_ENABLE_THUMBNAILS", "false")  # as the warm injector would set it

    eng, ctrl, inp = _warm_engine_with_fake_slot(tmp_path)
    eng._produce_rmeta(inp, tmp_path / "out" / "rmeta", timeout=5.0)

    assert (ctrl / "control.go").exists(), "warm path was not taken"
    job = json.loads((ctrl / "job.json").read_text())
    assert job["enable_thumbnails"] is False  # per-job OFF reached the warm JVM descriptor


def test_warm_detonate_defaults_thumbnails_on_when_no_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Converse of the toggle-off guard: with no param, the warm job.json keeps the ON default."""
    for v in ("REDTUSK_ENABLE_THUMBNAILS", "REDTUSK_ENABLE_QR", "REDTUSK_ENABLE_OCR"):
        monkeypatch.delenv(v, raising=False)

    eng, ctrl, inp = _warm_engine_with_fake_slot(tmp_path)
    eng._produce_rmeta(inp, tmp_path / "out" / "rmeta", timeout=5.0)

    job = json.loads((ctrl / "job.json").read_text())
    assert job["enable_thumbnails"] is True


def test_env_param_overrides_absent_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    for v in (
        "REDTUSK_ENABLE_QR", "REDTUSK_ENABLE_OCR", "REDTUSK_ENABLE_THUMBNAILS",
        "REDTUSK_MAX_RECURSION_DEPTH", "REDTUSK_MAX_EMBEDDED_ENTRIES",
    ):
        monkeypatch.delenv(v, raising=False)
    assert _env_param_overrides() == {}


def test_env_param_overrides_clamps_out_of_range_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Dispatcher-forwarded (potentially client-influenced) resource limits must be clamped to a
    # sane range: a negative value must not silently disable the recursion/embedded-entry DoS
    # guard, and an absurd value must not drive the worker toward unbounded recursion/allocation.
    for k in ("REDTUSK_ENABLE_QR", "REDTUSK_ENABLE_OCR", "REDTUSK_ENABLE_THUMBNAILS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("REDTUSK_MAX_RECURSION_DEPTH", "-1")
    monkeypatch.setenv("REDTUSK_MAX_EMBEDDED_ENTRIES", "999999999999")
    lim = _env_param_overrides()["limits"]
    assert 0 <= lim["max_recursion_depth"] <= 64
    # 2 artifacts per entry (bytes + thumbnail) must stay under blastbox's 16384 seal cap.
    assert 0 <= lim["max_embedded_entries"] <= 8_000
    # a legit in-range override is preserved unchanged
    monkeypatch.setenv("REDTUSK_MAX_RECURSION_DEPTH", "20")
    monkeypatch.setenv("REDTUSK_MAX_EMBEDDED_ENTRIES", "5000")
    lim2 = _env_param_overrides()["limits"]
    assert lim2["max_recursion_depth"] == 20
    assert lim2["max_embedded_entries"] == 5000


def test_detonate_clips_huge_truncated_warning(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    # truncated.observed is schema-valid but UNBOUNDED (integer, no max); the truncated-warning
    # f-string interpolated it into a max_length=2000 Warning.message -> pydantic ValidationError
    # crashed detonate. The message must be clipped like the sibling rmeta-warnings loop.
    hostile = {**_RMETA_FIXTURE, "truncated": {
        "reason": "max_embedded_entries", "limit": 5000, "observed": 10 ** 2000}}

    def _write(self: Any, input: Path, rmeta_dir: Path, timeout: float) -> None:
        (rmeta_dir / "embedded" / "thumbnails").mkdir(parents=True, exist_ok=True)
        (rmeta_dir / "metadata.json").write_text(json.dumps(hostile))
        (rmeta_dir / "embedded" / "image3.jpeg").write_bytes(b"\xff\xd8jpeg")
        (rmeta_dir / "embedded" / "thumbnails" / "image3.jpeg.jpg").write_bytes(b"\xff\xd8thumb")

    monkeypatch.setattr(RedTuskEngine, "_produce_rmeta", _write)
    inp = tmp_path / "x.xlsx"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    # must NOT raise
    res = RedTuskEngine().detonate(inp, out, Limits(timeout_s=10))
    conform(res, out)
    tw = [w for w in res.warnings if w.code == "truncated"]
    assert tw and len(tw[0].message) <= 2000


def test_detonate_clips_unbounded_rmeta_strings(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    # rmeta entry path/content_type and root_content_type are schema-valid at ANY length (no
    # maxLength) but the blastbox contract RAISES: EmbeddedResource.embedded_path (4096) /
    # content_type (255), Detection.mime (255). Passing them unclipped crashed detonate. Every
    # one must be clipped, matching the fleet's titanarum mapper (same class as the truncated fix).
    big_path = "/" + "a" * 5000                 # > embedded_path 4096
    big_ct = "application/" + "x" * 300         # > content_type / mime 255
    hostile = {**_RMETA_FIXTURE, "extraction": {
        **_RMETA_FIXTURE["extraction"],
        "root_content_type": big_ct,            # -> Detection.mime
        "entries": [
            _entry("/", None, 0, "application/vnd.ms-excel", "ab" * 32),
            _entry(big_path, "/", 1, big_ct, "cd" * 32),
        ],
    }}

    def _write(self: Any, input: Path, rmeta_dir: Path, timeout: float) -> None:
        (rmeta_dir / "embedded").mkdir(parents=True, exist_ok=True)
        (rmeta_dir / "metadata.json").write_text(json.dumps(hostile))

    monkeypatch.setattr(RedTuskEngine, "_produce_rmeta", _write)
    inp = tmp_path / "x.xlsx"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    # must NOT raise
    res = RedTuskEngine().detonate(inp, out, Limits(timeout_s=10))
    conform(res, out)
    assert len(res.detected.mime) <= 255


def test_detonate_bounds_record_key_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # rmeta entry `metadata` is schema-typed {"type":"object"} with NO maxProperties, but the
    # contract Record.fields is Field(max_length=4096) which RAISES (caps key COUNT). A document
    # with >4096 metadata properties (XMP/OOXML custom props) must not crash the mapping.
    huge_meta = {f"k{i}": "v" for i in range(5000)}
    hostile = {**_RMETA_FIXTURE, "extraction": {
        **_RMETA_FIXTURE["extraction"],
        "entries": [
            _entry("/", None, 0, "application/vnd.ms-excel", "ab" * 32, metadata=huge_meta)],
    }}

    def _write(self: Any, input: Path, rmeta_dir: Path, timeout: float) -> None:
        (rmeta_dir / "embedded").mkdir(parents=True, exist_ok=True)
        (rmeta_dir / "metadata.json").write_text(json.dumps(hostile))

    monkeypatch.setattr(RedTuskEngine, "_produce_rmeta", _write)
    inp = tmp_path / "x.xlsx"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    conform(RedTuskEngine().detonate(inp, out, Limits(timeout_s=10)), out)  # must NOT raise


def test_detonate_clamps_out_of_range_entry_depth(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    # EmbeddedResource.depth is Field(ge=0, le=64) which RAISES; the rmeta schema only enforces
    # depth minimum:0 (no maximum), so a tampered/version-drifted worker entry with depth>64
    # (the trust-gate threat model is a compromised worker) must be clamped, not crash.
    hostile = {**_RMETA_FIXTURE, "extraction": {
        **_RMETA_FIXTURE["extraction"],
        "entries": [
            _entry("/", None, 0, "application/vnd.ms-excel", "ab" * 32),
            _entry("/deep", "/", 65, "image/jpeg", "cd" * 32),  # depth 65 > le=64
        ],
    }}

    def _write(self: Any, input: Path, rmeta_dir: Path, timeout: float) -> None:
        (rmeta_dir / "embedded").mkdir(parents=True, exist_ok=True)
        (rmeta_dir / "metadata.json").write_text(json.dumps(hostile))

    monkeypatch.setattr(RedTuskEngine, "_produce_rmeta", _write)
    inp = tmp_path / "x.xlsx"
    inp.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    conform(RedTuskEngine().detonate(inp, out, Limits(timeout_s=10)), out)  # must NOT raise


def test_root_svg_render_is_distinct_from_thumbnail_and_embedded_files(tmp_path: Path) -> None:
    from redtusk.engine import _infer_artifact_kind, _reconstruct_rmeta_artifact_paths

    root = tmp_path / "rmeta"
    root.mkdir()
    entries = [{"path": "/", "has_thumbnail": True}]
    (root / "thumbnail.jpg").touch()
    assert _reconstruct_rmeta_artifact_paths(tmp_path, root, entries) == ["rmeta/thumbnail.jpg"]
    (root / "render.png").touch()
    paths = _reconstruct_rmeta_artifact_paths(tmp_path, root, entries)
    assert paths == ["rmeta/render.png", "rmeta/thumbnail.jpg"]
    assert [_infer_artifact_kind(p) for p in paths] == ["image", "thumbnail"]
    assert _infer_artifact_kind("rmeta/embedded/render.png") == "embedded_file"
