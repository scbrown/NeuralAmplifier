"""Real S3 protocol behavior against moto, with deliberately corrupt read-backs."""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

from neural_amplifier.cli import main
from neural_amplifier.run_sink import OffloadError, offload, run_lock


@pytest.fixture
def run(tmp_path: Path) -> Path:
    root = tmp_path / "run"
    (root / "orch" / "worldviews").mkdir(parents=True)
    (root / "orch" / "decisions.jsonl").write_text(
        json.dumps({"world_view_hash": "sha256:latest"}) + "\n"
    )
    (root / "orch" / "worldviews" / "sha256-latest.json").write_text('{"turn": 2}')
    (root / "orch" / "worldviews" / "sha256-old.json").write_text('{"turn": 1}')
    (root / "plan.json").write_text("{}")
    (root / "na-game-state.json").write_text("{}")
    (root / "large.log").write_bytes(b"log\0" * 1024)
    (root / "seat-1").mkdir()
    (root / "seat-1" / "token").write_text("secret")
    return root


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="run-artifacts")
        yield client


def test_unset_is_noop_even_for_nonexistent_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("NA_RUN_SINK", raising=False)
    assert offload(tmp_path / "absent") == {"status": "disabled"}
    assert not list(tmp_path.iterdir())


def test_verified_manifest_and_dashboard_subset(run, s3):
    original = {
        p.relative_to(run).as_posix(): p.read_bytes() for p in run.rglob("*") if p.is_file()
    }
    result = offload(run, "s3://run-artifacts/games", client=s3)
    key = result["manifest"].removeprefix("s3://run-artifacts/")
    manifest = s3.get_object(Bucket="run-artifacts", Key=key)["Body"].read()
    assert hashlib.sha256(manifest).hexdigest() == result["sha256"]
    for entry in json.loads(manifest)["files"]:
        body = s3.get_object(
            Bucket="run-artifacts", Key=key.removesuffix("manifest.json") + "files/" + entry["path"]
        )["Body"].read()
        assert body == original[entry["path"]]
        assert len(body) == entry["size"]
        assert hashlib.sha256(body).hexdigest() == entry["sha256"]
    assert "seat-1/token" not in {e["path"] for e in json.loads(manifest)["files"]}
    assert not (run / "large.log").exists()
    assert not (run / "orch/worldviews/sha256-old.json").exists()
    for name in [
        "orch/decisions.jsonl",
        "orch/worldviews/sha256-latest.json",
        "plan.json",
        "na-game-state.json",
        "seat-1/token",
    ]:
        assert (run / name).read_bytes() == original[name]
    assert json.loads((run / "run-offload.json").read_text())["manifest"] == result["manifest"]
    assert offload(run, "s3://run-artifacts/games", client=s3)["status"] == "already-offloaded"


@pytest.mark.parametrize("corrupt_manifest", [False, True])
def test_remote_corruption_never_prunes(run, s3, corrupt_manifest):
    real_get = s3.get_object

    def corrupt(**kwargs):
        if kwargs["Key"].endswith("manifest.json") == corrupt_manifest:
            return {"Body": io.BytesIO(b"corrupt")}
        return real_get(**kwargs)

    with (
        patch.object(s3, "get_object", side_effect=corrupt),
        pytest.raises(OffloadError, match="verification failed"),
    ):
        offload(run, "s3://run-artifacts", client=s3)
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()


def test_upload_failure_never_prunes(run, s3):
    with patch.object(s3, "upload_file", side_effect=OSError("offline")), pytest.raises(OSError):
        offload(run, "s3://run-artifacts", client=s3)
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()


def test_changed_local_source_never_prunes(run, s3):
    real_upload = s3.upload_file

    def mutate(*args):
        real_upload(*args)
        (run / "large.log").write_text("changed")

    with patch.object(s3, "upload_file", side_effect=mutate), pytest.raises(OffloadError):
        offload(run, "s3://run-artifacts", client=s3)
    assert (run / "large.log").read_text() == "changed"
    assert not (run / "run-offload.json").exists()


def test_active_run_refused(run, s3):
    with run_lock(run), pytest.raises(OffloadError, match="active"):
        offload(run, "s3://run-artifacts", client=s3)
    assert (run / "large.log").exists()


def test_symlink_refused(run, tmp_path, s3):
    (run / "linked").symlink_to(tmp_path)
    with pytest.raises(OffloadError, match="symlink"):
        offload(run, "s3://run-artifacts", client=s3)
    assert (run / "large.log").exists()


def test_age_uses_newest_member_and_dry_run_needs_no_s3(run):
    assert offload(run, "s3://run-artifacts", older_than=14)["status"] == "too-recent"
    old = time.time() - 15 * 86400
    for path in run.rglob("*"):
        os.utime(path, (old, old))
    result = offload(run, "s3://run-artifacts", older_than=14, dry_run=True)
    assert result["status"] == "dry-run"
    assert result["remove_bytes"] > 4096
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()


def test_cli_offloads_existing_collection(run, s3, monkeypatch, capsys):
    monkeypatch.setenv("NA_RUN_SINK", "s3://run-artifacts")
    with patch("neural_amplifier.run_sink._client", return_value=s3):
        assert main(["runs", "offload", str(run.parent), "--older-than", "0"]) == 0
    assert '"status": "verified"' in capsys.readouterr().out
    assert not (run / "large.log").exists()


def test_serve_hook_after_shutdown(run, s3, monkeypatch):
    monkeypatch.setenv("NA_RUN_SINK", "s3://run-artifacts")
    monkeypatch.setenv("NA_RUN_DIR", str(run))

    def serve(*args, **kwargs):
        with pytest.raises(OffloadError, match="active"):
            offload(run, client=s3)
        assert (run / "large.log").exists()

    with (
        patch("uvicorn.run", side_effect=serve),
        patch("neural_amplifier.run_sink._client", return_value=s3),
    ):
        assert main(["serve"]) == 0
    assert not (run / "large.log").exists()


def test_invalid_sink_and_unrecorded_directory(tmp_path):
    with pytest.raises(OffloadError, match="s3://"):
        offload(tmp_path, "https://storage.example")
    with pytest.raises(OffloadError, match="no decisions"):
        offload(tmp_path, "s3://run-artifacts")


def test_dashboard_still_serves_recent_input_after_offload(tmp_path, s3, monkeypatch):
    from fastapi.testclient import TestClient

    from neural_amplifier.brain import ScriptedBrain
    from neural_amplifier.decisions import DecisionLog
    from neural_amplifier.service import create_app

    run = tmp_path / "recorded"
    run.mkdir()
    monkeypatch.setenv("NA_WORLD_VIEW_STORE", str(run / "worldviews"))
    client = TestClient(create_app(brain=ScriptedBrain(), log=DecisionLog(run / "decisions.jsonl")))
    fixture = Path(__file__).parent / "fixtures" / "thinker_base_production.json"
    world = json.loads(fixture.read_text())
    assert client.post("/decide", json=world).status_code == 200
    (run / "bulky.log").write_bytes(b"log" * 1024)
    before = client.get("/dashboard/api/live").json()
    decisions = client.get("/dashboard/api/decisions").json()
    offload(run, "s3://run-artifacts", client=s3)
    assert not (run / "bulky.log").exists()
    assert client.get("/dashboard").status_code == 200
    after = client.get("/dashboard/api/live").json()
    assert after["turn"] == before["turn"]
    assert after["decisions"] == before["decisions"]
    assert client.get(f"/dashboard/api/decisions/{decisions[0]['id']}").json()["action_space"]


def test_serve_failure_keeps_local_artifacts(run, s3, monkeypatch):
    monkeypatch.setenv("NA_RUN_DIR", str(run))
    monkeypatch.setenv("NA_RUN_SINK", "s3://run-artifacts")
    with (
        patch("uvicorn.run"),
        patch("neural_amplifier.run_sink._client", side_effect=OSError("offline")),
    ):
        assert main(["serve"]) == 1
    assert (run / "large.log").exists()


@pytest.mark.parametrize("age", [float("nan"), float("inf"), -1])
def test_invalid_age_refused(run, age):
    with pytest.raises(OffloadError, match="finite nonnegative"):
        offload(run, "s3://run-artifacts", older_than=age)


def test_serve_without_sink_preserves_existing_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv("NA_RUN_DIR", str(tmp_path / "absent"))
    monkeypatch.delenv("NA_RUN_SINK", raising=False)
    with patch("uvicorn.run") as serve:
        assert main(["serve"]) == 0
    serve.assert_called_once()
    assert not (tmp_path / "absent").exists()


def test_filesystem_verified_manifest_and_dashboard_subset(run, tmp_path):
    from urllib.parse import unquote, urlsplit

    target = tmp_path / "cold storage"
    original = {
        p.relative_to(run).as_posix(): p.read_bytes() for p in run.rglob("*") if p.is_file()
    }
    with patch("neural_amplifier.run_sink._client", side_effect=AssertionError("S3 unused")):
        result = offload(run, target.as_uri())
    manifest_path = Path(unquote(urlsplit(result["manifest"]).path))
    manifest = manifest_path.read_bytes()
    assert hashlib.sha256(manifest).hexdigest() == result["sha256"]
    for entry in json.loads(manifest)["files"]:
        data = (manifest_path.parent / "files" / entry["path"]).read_bytes()
        assert data == original[entry["path"]]
        assert (len(data), hashlib.sha256(data).hexdigest()) == (entry["size"], entry["sha256"])
    assert not (manifest_path.parent / "files/seat-1/token").exists()
    assert not (run / "large.log").exists()
    assert not (run / "orch/worldviews/sha256-old.json").exists()
    for name in [
        "orch/decisions.jsonl",
        "orch/worldviews/sha256-latest.json",
        "plan.json",
        "na-game-state.json",
        "seat-1/token",
    ]:
        assert (run / name).read_bytes() == original[name]
    assert json.loads((run / "run-offload.json").read_text())["manifest"] == result["manifest"]


@pytest.mark.parametrize("manifest", [False, True])
def test_filesystem_corruption_never_prunes(run, tmp_path, manifest):
    from neural_amplifier.run_sink import _FileClient

    real_get = _FileClient.get_object

    def corrupt(self, **kwargs):
        if kwargs["Key"].endswith("manifest.json") == manifest:
            # Corrupt the stored bytes, then let the production reader read them back.
            self._path(kwargs["Key"]).write_bytes(b"corrupt")
        return real_get(self, **kwargs)

    with (
        patch.object(_FileClient, "get_object", corrupt),
        pytest.raises(OffloadError, match="verification failed"),
    ):
        offload(run, (tmp_path / "cold").as_uri())
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()


@pytest.mark.parametrize("sink", ["file:relative", "file://relative/path", "file:///tmp/x?q=1"])
def test_filesystem_invalid_uri_refused(run, sink):
    with pytest.raises(OffloadError):
        offload(run, sink)
    assert (run / "large.log").exists()


@pytest.mark.parametrize("where", ["root", "child", "parent", "alias"])
def test_filesystem_overlapping_target_refused(run, tmp_path, where):
    target = {"root": run, "child": run / "cold", "parent": run.parent}.get(where)
    if where == "alias":
        target = tmp_path / "alias"
        target.symlink_to(run, target_is_directory=True)
    with pytest.raises(OffloadError, match="outside the run root"):
        offload(run, target.as_uri())
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()


def test_filesystem_dry_run_does_not_create_target(run, tmp_path):
    target = tmp_path / "absent"
    assert offload(run, target.as_uri(), dry_run=True)["status"] == "dry-run"
    assert not target.exists()
    assert (run / "large.log").exists()


def test_filesystem_write_failure_keeps_source(run, tmp_path):
    with (
        patch("neural_amplifier.run_sink.shutil.copyfileobj", side_effect=OSError("offline")),
        pytest.raises(OSError, match="offline"),
    ):
        offload(run, (tmp_path / "cold").as_uri())
    assert (run / "large.log").exists()
    assert not (run / "run-offload.json").exists()
    assert not list((tmp_path / "cold").rglob(".upload-*"))


def test_filesystem_archive_symlink_refused(run, tmp_path):
    target = tmp_path / "cold"
    target.mkdir()
    (target / run.name).symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(OffloadError, match="symlink"):
        offload(run, target.as_uri())
    assert (run / "large.log").exists()
