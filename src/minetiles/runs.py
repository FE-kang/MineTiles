"""Persistent run records for pipeline and publishing audit trails."""

from __future__ import annotations

import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fsutil import read_json, utc_now_iso, utc_timestamp_compact, write_json_atomic

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"Invalid run id: {run_id!r}")
    return run_id


def validate_stage_name(stage: str) -> str:
    if not isinstance(stage, str) or not _STAGE_NAME_RE.fullmatch(stage):
        raise ValueError(f"Invalid stage name: {stage!r}")
    return stage


@dataclass
class Run:
    run_id: str
    kind: str
    directory: Path
    record: dict[str, Any]
    _stage_started: dict[str, float] = field(default_factory=dict, repr=False)

    @property
    def logs_dir(self) -> Path:
        return self.directory / "logs"

    def stage(self, name: str) -> None:
        self._stage_started[name] = time.monotonic()
        self.record["current_stage"] = name
        self.record["stages"].append(
            {"name": name, "status": "running", "started_at": utc_now_iso()}
        )
        self.save()

    def stage_ok(self, result: dict[str, Any] | None = None) -> None:
        item = self._current_item()
        started = self._stage_started.get(item["name"])
        item["status"] = "succeeded"
        item["finished_at"] = utc_now_iso()
        if started is not None:
            item["duration_seconds"] = round(time.monotonic() - started, 3)
        if result:
            item["result"] = result
        self.record["current_stage"] = None
        self.save()

    def succeed(self, result: dict[str, Any] | None = None) -> None:
        self.record["status"] = "succeeded"
        self.record["finished_at"] = utc_now_iso()
        self.record["current_stage"] = None
        if result:
            self.record["result"] = result
        self.save()

    def fail(self, exc: BaseException) -> None:
        item = self._current_item()
        now = utc_now_iso()
        if item is not None and item.get("status") == "running":
            item["status"] = "failed"
            item["finished_at"] = now
            started = self._stage_started.get(item["name"])
            if started is not None:
                item["duration_seconds"] = round(time.monotonic() - started, 3)
        self.record["status"] = "failed"
        self.record["finished_at"] = now
        self.record["current_stage"] = None
        self.record["error"] = f"{type(exc).__name__}: {exc}"
        self.save()

    def _current_item(self) -> dict[str, Any] | None:
        stages = self.record["stages"]
        if stages and stages[-1].get("status") == "running":
            return stages[-1]
        return None

    def save(self) -> None:
        write_json_atomic(self.directory / "run.json", self.record)


def create_run(runs_dir: Path, kind: str, options: dict[str, Any] | None = None) -> Run:
    runs_dir = Path(runs_dir)
    run_id = f"{utc_timestamp_compact()}-{secrets.token_hex(3)}"
    directory = runs_dir / run_id
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "logs").mkdir()
    run = Run(
        run_id=run_id,
        kind=kind,
        directory=directory,
        record={
            "run_id": run_id,
            "kind": kind,
            "status": "running",
            "pid": os.getpid(),
            "started_at": utc_now_iso(),
            "finished_at": None,
            "current_stage": None,
            "stages": [],
            "options": options or {},
            "error": None,
            "result": None,
        },
    )
    run.save()
    return run


def load_run(runs_dir: Path, run_id: str) -> dict[str, Any]:
    validate_run_id(run_id)
    path = Path(runs_dir) / run_id / "run.json"
    if not path.is_file():
        raise FileNotFoundError(f"Run not found: {run_id}")
    return read_json(path)


def read_stage_log(runs_dir: Path, run_id: str, stage: str) -> str:
    """Read one known stage log for a run; only validated paths are opened."""
    validate_run_id(run_id)
    validate_stage_name(stage)
    log_path = Path(runs_dir) / run_id / "logs" / f"{stage}.log"
    if not log_path.is_file():
        available = sorted(
            path.stem
            for path in (Path(runs_dir) / run_id / "logs").glob("*.log")
            if path.is_file()
        )
        hint = f"; available stages: {', '.join(available)}" if available else ""
        raise FileNotFoundError(f"Log not found for stage {stage!r}{hint}")
    return log_path.read_text(encoding="utf-8", errors="replace")


def list_runs(runs_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    root = Path(runs_dir)
    if limit <= 0 or not root.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for directory in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        path = directory / "run.json"
        if path.is_file():
            try:
                runs.append(read_json(path))
            except (OSError, ValueError):
                continue
        if len(runs) >= limit:
            break
    return runs
