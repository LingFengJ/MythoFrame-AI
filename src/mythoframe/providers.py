"""Opt-in, allowlisted command-provider hook with captured redacted logs."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from mythoframe.provider_runtime import redact_log_text
from mythoframe.storage import atomic_write_text


@dataclass(frozen=True)
class ApiCommandResult:
    output_path: Path
    log_path: Path
    returncode: int


class ApiCommandProvider:
    """Run one exact user-approved executable using a fixed argument contract."""

    env_var = "MYTHOFRAME_API_COMMAND"
    allowlist_env_var = "MYTHOFRAME_API_COMMAND_ALLOWLIST"
    timeout_env_var = "MYTHOFRAME_API_COMMAND_TIMEOUT"

    def generate(
        self,
        prompt_path: Path,
        output_path: Path,
        *,
        request_id: str = "request",
    ) -> ApiCommandResult:
        executable = self._validated_executable()
        prompt = prompt_path.resolve()
        output = output_path.resolve()
        if not prompt.is_file():
            raise FileNotFoundError(f"Prompt file does not exist: {prompt}")
        if not request_id or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in request_id):
            raise ValueError("request_id may contain only letters, numbers, dots, hyphens, or underscores.")
        timeout = self._timeout_seconds()
        output.parent.mkdir(parents=True, exist_ok=True)
        log_path = output.parent / ".provider-logs" / f"{request_id}.log"
        arguments = [
            str(executable),
            "--prompt",
            str(prompt),
            "--output",
            str(output),
            "--request-id",
            request_id,
        ]
        try:
            completed = subprocess.run(
                arguments,
                shell=False,
                cwd=str(executable.parent),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            log = self._write_log(
                log_path,
                stdout=str(exc.stdout or ""),
                stderr=str(exc.stderr or "") + f"\nTimed out after {timeout:.1f}s.",
                returncode=None,
            )
            raise TimeoutError(f"API wrapper timed out; redacted log: {log}") from exc

        log = self._write_log(
            log_path,
            stdout=completed.stdout,
            stderr=completed.stderr,
            returncode=completed.returncode,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"API wrapper exited with {completed.returncode}; redacted log: {log}"
            )
        if not output.exists() or not output.read_text(encoding="utf-8").strip():
            raise RuntimeError(f"API wrapper did not write output: {output}; redacted log: {log}")
        return ApiCommandResult(output_path=output, log_path=log, returncode=completed.returncode)

    def credential_present(self) -> bool:
        try:
            self._validated_executable()
        except (RuntimeError, ValueError, OSError):
            return False
        return True

    def _validated_executable(self) -> Path:
        raw = os.environ.get(self.env_var, "").strip()
        if not raw:
            raise RuntimeError(
                "API generation is opt-in. Configure MYTHOFRAME_API_COMMAND and its exact allowlist entry."
            )
        path = Path(raw)
        if not path.is_absolute():
            raise ValueError("MYTHOFRAME_API_COMMAND must be an absolute executable path.")
        executable = path.resolve()
        if not executable.is_file():
            raise FileNotFoundError(f"Configured API wrapper does not exist: {executable}")
        if os.name == "nt" and executable.suffix.lower() not in {".exe", ".com"}:
            raise ValueError("On Windows the API wrapper must be an .exe or .com executable.")
        allowlist = {
            Path(value.strip()).resolve()
            for value in os.environ.get(self.allowlist_env_var, "").split(os.pathsep)
            if value.strip()
        }
        if executable not in allowlist:
            raise PermissionError(
                "Configured API wrapper is not in MYTHOFRAME_API_COMMAND_ALLOWLIST."
            )
        return executable

    def _timeout_seconds(self) -> float:
        raw = os.environ.get(self.timeout_env_var, "120").strip()
        try:
            timeout = float(raw)
        except ValueError as exc:
            raise ValueError("MYTHOFRAME_API_COMMAND_TIMEOUT must be a number.") from exc
        if not 1 <= timeout <= 3600:
            raise ValueError("MYTHOFRAME_API_COMMAND_TIMEOUT must be between 1 and 3600 seconds.")
        return timeout

    @staticmethod
    def _write_log(
        path: Path,
        *,
        stdout: str,
        stderr: str,
        returncode: int | None,
    ) -> Path:
        content = (
            f"returncode={returncode if returncode is not None else 'timeout'}\n"
            "\n[stdout]\n"
            f"{redact_log_text(stdout)}\n"
            "\n[stderr]\n"
            f"{redact_log_text(stderr)}\n"
        )
        atomic_write_text(path, content)
        return path
