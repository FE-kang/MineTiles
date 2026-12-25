"""External command runner used by the reconstruction pipeline."""

from __future__ import annotations

import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from .errors import CommandError


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    log_path: Path
    duration_seconds: float


class SubprocessRunner:
    """Runs a command, streams combined output to a log file, and raises on failure."""

    def __init__(self, echo: bool = True, output: TextIO | None = None):
        self.echo = echo
        self.output = output

    def run(self, args: list[str], log_path: Path, timeout: float = 0) -> CommandResult:
        args = [str(item) for item in args]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"$ {shlex.join(args)}\n")
            log.flush()
            try:
                process = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    bufsize=1,
                )
            except OSError as exc:
                message = f"Failed to start {args[0]}: {exc}"
                log.write(message + "\n")
                raise CommandError(message, log_path=log_path) from exc

            def pump() -> None:
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    if self.echo:
                        print(line, end="", file=self.output or None, flush=True)

            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            timed_out = False
            try:
                returncode = process.wait(timeout=timeout if timeout and timeout > 0 else None)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                returncode = process.wait()
            finally:
                reader.join()

            duration = time.monotonic() - started
            log.write(f"[exit {returncode}, {duration:.1f}s]\n")
            if timed_out:
                message = f"Command timed out after {timeout:g}s; see {log_path}"
                raise CommandError(message, returncode=returncode, log_path=log_path)
            if returncode != 0:
                raise CommandError(
                    f"Command exited with status {returncode}; see {log_path}",
                    returncode=returncode,
                    log_path=log_path,
                )
        return CommandResult(tuple(args), returncode, log_path, duration)


Runner = Callable[[list[str], Path, float], CommandResult]
