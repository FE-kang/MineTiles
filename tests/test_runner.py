from __future__ import annotations

import sys
import time

import pytest

from minetiles.errors import CommandError
from minetiles.runner import SubprocessRunner
from minetiles.runs import create_run, load_run, read_stage_log


def test_subprocess_runner_streams_log_and_returns_result(tmp_path):
    log = tmp_path / "logs" / "command.log"
    result = SubprocessRunner(echo=False).run(
        [sys.executable, "-c", "import sys; print('hello'); print('oops', file=sys.stderr)"],
        log,
        timeout=5,
    )

    assert result.returncode == 0
    assert result.args[0] == sys.executable
    assert result.duration_seconds >= 0
    text = log.read_text(encoding="utf-8")
    assert "hello" in text and "oops" in text
    assert "[exit 0," in text


def test_subprocess_runner_nonzero_raises_with_log(tmp_path):
    log = tmp_path / "fail.log"
    with pytest.raises(CommandError, match="status 3") as error:
        SubprocessRunner(echo=False).run(
            [sys.executable, "-c", "print('before failure'); raise SystemExit(3)"],
            log,
        )
    assert error.value.returncode == 3
    assert error.value.log_path == log
    assert "before failure" in log.read_text(encoding="utf-8")


def test_subprocess_runner_start_failure_and_timeout(tmp_path):
    log = tmp_path / "missing.log"
    with pytest.raises(CommandError, match="Failed to start"):
        SubprocessRunner(echo=False).run([str(tmp_path / "does-not-exist")], log)
    assert "Failed to start" in log.read_text(encoding="utf-8")

    timeout_log = tmp_path / "timeout.log"
    started = time.monotonic()
    with pytest.raises(CommandError, match="timed out"):
        SubprocessRunner(echo=False).run(
            [sys.executable, "-c", "import time; print('sleeping', flush=True); time.sleep(5)"],
            timeout_log,
            timeout=0.2,
        )
    assert time.monotonic() - started < 3
    assert "sleeping" in timeout_log.read_text(encoding="utf-8")


def test_run_stages_and_logs_are_persisted(tmp_path):
    run = create_run(tmp_path, "build", {"label": None})
    assert run.record["status"] == "running"
    run.stage("prepare")
    run.stage_ok({"included_images": 2})
    run.stage("odm")
    (run.logs_dir / "odm.log").write_text("line 1\nline 2", encoding="utf-8")
    run.stage_ok({"returncode": 0})
    run.succeed({"release": None})

    record = load_run(tmp_path, run.run_id)
    assert record["status"] == "succeeded"
    assert record["current_stage"] is None
    assert record["result"] == {"release": None}
    assert [stage["status"] for stage in record["stages"]] == ["succeeded", "succeeded"]
    assert all("duration_seconds" in stage for stage in record["stages"])
    assert read_stage_log(tmp_path, run.run_id, "odm") == "line 1\nline 2"

    with pytest.raises(FileNotFoundError, match="available stages: odm"):
        read_stage_log(tmp_path, run.run_id, "publish")
    with pytest.raises(ValueError, match="Invalid run id"):
        read_stage_log(tmp_path, "../escape", "odm")
    with pytest.raises(ValueError, match="Invalid stage"):
        read_stage_log(tmp_path, run.run_id, "../odm")


def test_failed_run_records_running_stage_error(tmp_path):
    run = create_run(tmp_path, "build")
    run.stage("odm")
    run.fail(RuntimeError("boom"))

    record = load_run(tmp_path, run.run_id)
    assert record["status"] == "failed"
    assert record["error"] == "RuntimeError: boom"
    assert record["stages"][0]["status"] == "failed"
    assert record["finished_at"] is not None
