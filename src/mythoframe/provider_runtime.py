"""Typed provider contracts and a deterministic restart-safe external simulator."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from io import BytesIO
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from mythoframe.storage import atomic_copy_stream, atomic_write_text, project_lock


POLL_STATES = ("pending", "ready", "failed")


@dataclass(frozen=True)
class ProviderSettings:
    provider_id: str
    model: str
    mode: str = "external"
    max_concurrency: int = 1
    candidate_limit: int = 2
    timeout_seconds: float = 120.0
    credential_env: str = ""
    paid: bool = False
    unit_cost: float = 0.0
    currency: str = "USD"
    idempotent_submit: bool = False
    supports_submission_reconciliation: bool = False

    def __post_init__(self) -> None:
        if not self.provider_id or not self.model:
            raise ValueError("Provider settings require provider_id and model.")
        if self.mode not in {"local", "operator", "external", "command"}:
            raise ValueError(f"Unsupported provider mode: {self.mode}")
        if not 1 <= self.max_concurrency <= 32:
            raise ValueError("max_concurrency must be between 1 and 32.")
        if not 1 <= self.candidate_limit <= 20:
            raise ValueError("candidate_limit must be between 1 and 20.")
        if not 1 <= self.timeout_seconds <= 3600:
            raise ValueError("timeout_seconds must be between 1 and 3600.")
        if self.unit_cost < 0:
            raise ValueError("unit_cost cannot be negative.")

    @property
    def credential_present(self) -> bool:
        return not self.credential_env or bool(os.environ.get(self.credential_env, "").strip())

    @property
    def uncertain_submission_retry_safe(self) -> bool:
        """Whether an unknown submit result can be resolved without duplicate work."""

        return self.idempotent_submit or self.supports_submission_reconciliation

    def public_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["credential_present"] = self.credential_present
        return payload


@dataclass(frozen=True)
class ProviderSubmission:
    remote_id: str
    replayed: bool = False
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProviderPoll:
    state: str
    progress: float = 0.0
    message: str = ""
    metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.state not in POLL_STATES:
            raise ValueError(f"Unknown provider poll state: {self.state}")


@dataclass(frozen=True)
class CollectedArtifact:
    """One provider-produced local file waiting at the canonical import boundary."""

    source_path: Path
    asset_type: str
    filename: str
    content_type: str
    candidate_id: str
    shot_number: int | None = None
    entity: str = ""
    line_id: int | None = None
    cue_id: str = ""
    label: str = "rough_cut"
    version: int = 1
    request_id: str = ""
    notes: str = ""
    generated_utc: str = ""
    sound_disposition: str = "unreviewed"
    provenance_settings: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProviderCollection:
    output: dict[str, Any]
    actual_cost_amount: float = 0.0
    artifacts: tuple[CollectedArtifact, ...] = ()


class ExternalProvider(Protocol):
    settings: ProviderSettings

    def submit(self, *, idempotency_key: str, input: dict[str, Any]) -> ProviderSubmission: ...

    def reconcile_submission(
        self,
        *,
        idempotency_key: str,
    ) -> ProviderSubmission | None: ...

    def poll(self, remote_id: str) -> ProviderPoll: ...

    def collect(self, remote_id: str) -> ProviderCollection: ...

    def cancel(self, remote_id: str) -> None: ...


class SimulatedExternalProvider:
    """A file-persisted fake provider used for failure and restart acceptance."""

    def __init__(self, workspace_root: Path, settings: ProviderSettings | None = None) -> None:
        self.workspace_root = workspace_root.resolve()
        self.settings = settings or ProviderSettings(
            provider_id="simulated_external",
            model="sim-v1",
            max_concurrency=2,
            candidate_limit=3,
            paid=True,
            unit_cost=0.25,
            idempotent_submit=True,
            supports_submission_reconciliation=True,
        )
        self.root = self.workspace_root / ".mythoframe" / "simulated-provider"

    def submit(self, *, idempotency_key: str, input: dict[str, Any]) -> ProviderSubmission:
        remote_id = "sim-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        path = self._path(remote_id)
        with project_lock(self.root):
            existing = self._read(path)
            if existing:
                return ProviderSubmission(remote_id, replayed=True, metadata={"submit_count": existing["submit_count"]})
            simulation = input.get("simulation", {})
            if not isinstance(simulation, dict):
                raise ValueError("simulation must be an object.")
            record = {
                "remote_id": remote_id,
                "idempotency_key": idempotency_key,
                "input": redact_value(input),
                "simulation": simulation,
                "submit_count": 1,
                "poll_count": 0,
                "collect_count": 0,
                "cancelled": False,
                "submit_timeout_emitted": False,
                "poll_timeout_emitted": False,
            }
            self._write(path, record)
            if bool(simulation.get("submit_timeout_once")):
                record["submit_timeout_emitted"] = True
                self._write(path, record)
                raise TimeoutError("Simulated submit response timeout after provider acceptance.")
        return ProviderSubmission(remote_id, metadata={"submit_count": 1})

    def reconcile_submission(
        self,
        *,
        idempotency_key: str,
    ) -> ProviderSubmission | None:
        remote_id = "sim-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
        path = self._path(remote_id)
        with project_lock(self.root):
            existing = self._read(path)
        if not existing:
            return None
        return ProviderSubmission(
            remote_id,
            replayed=True,
            metadata={"submit_count": int(existing.get("submit_count", 0)), "reconciled": True},
        )

    def poll(self, remote_id: str) -> ProviderPoll:
        path = self._path(remote_id)
        with project_lock(self.root):
            record = self._required(path, remote_id)
            if record.get("cancelled"):
                return ProviderPoll("failed", message="Provider job was cancelled.")
            simulation = record.get("simulation", {})
            record["poll_count"] = int(record.get("poll_count", 0)) + 1
            self._write(path, record)
            if bool(simulation.get("poll_timeout_once")) and not record.get("poll_timeout_emitted"):
                record["poll_timeout_emitted"] = True
                self._write(path, record)
                raise TimeoutError("Simulated intermittent provider poll timeout.")
            if bool(simulation.get("provider_failure")):
                return ProviderPoll("failed", message="Simulated provider terminal failure.")
            required = max(0, min(int(simulation.get("polls_before_ready", 1)), 100))
            count = int(record["poll_count"])
            if count <= required:
                denominator = max(1, required + 1)
                return ProviderPoll("pending", progress=min(0.95, count / denominator), message="Rendering")
            return ProviderPoll("ready", progress=1.0, message="Ready")

    def collect(self, remote_id: str) -> ProviderCollection:
        path = self._path(remote_id)
        with project_lock(self.root):
            record = self._required(path, remote_id)
            simulation = record.get("simulation", {})
            if bool(simulation.get("missing_download")):
                raise FileNotFoundError("Simulated provider result has no download.")
            if bool(simulation.get("collect_timeout_once")) and not record.get("collect_timeout_emitted"):
                record["collect_timeout_emitted"] = True
                self._write(path, record)
                raise TimeoutError("Simulated intermittent collect timeout.")
            record["collect_request_count"] = int(record.get("collect_request_count", 0)) + 1
            output = record.get("collected_output")
            if not isinstance(output, dict):
                record["collect_count"] = 1
                output = {
                    "remote_id": remote_id,
                    "provider": self.settings.provider_id,
                    "model": self.settings.model,
                    "result": "simulated candidate",
                    "collect_count": 1,
                }
                if bool(simulation.get("malformed_output")):
                    output = {"remote_id": remote_id, "malformed": True}
                record["collected_output"] = output
            artifacts = self._collected_artifacts(record)
            self._write(path, record)
            candidates = max(1, min(int(record.get("input", {}).get("candidate_count", 1)), self.settings.candidate_limit))
            return ProviderCollection(
                output,
                self.settings.unit_cost * candidates,
                tuple(artifacts),
            )

    def cancel(self, remote_id: str) -> None:
        path = self._path(remote_id)
        with project_lock(self.root):
            record = self._required(path, remote_id)
            record["cancelled"] = True
            self._write(path, record)

    def inspection(self, remote_id: str) -> dict[str, Any]:
        return self._required(self._path(remote_id), remote_id)

    def _path(self, remote_id: str) -> Path:
        if not remote_id.startswith("sim-") or not remote_id[4:].isalnum():
            raise ValueError("Invalid simulated provider remote id.")
        return self.root / f"{remote_id}.json"

    def _collected_artifacts(self, record: dict[str, Any]) -> list[CollectedArtifact]:
        simulation = record.get("simulation", {})
        if not bool(simulation.get("emit_tiny_image")):
            return []
        remote_id = str(record["remote_id"])
        raw_input = record.get("input", {})
        candidate_count = max(
            1,
            min(int(raw_input.get("candidate_count", 1)), self.settings.candidate_limit),
        )
        shot_number = int(raw_input.get("shot_number", 1))
        artifact_root = self.root / "artifacts" / remote_id
        artifacts: list[CollectedArtifact] = []
        for index in range(1, candidate_count + 1):
            filename = f"candidate_{index:03d}.png"
            source_path = artifact_root / filename
            if bool(simulation.get("missing_artifact")):
                source_path.unlink(missing_ok=True)
            elif not source_path.exists():
                payload = (
                    b"not-a-png"
                    if bool(simulation.get("malformed_artifact"))
                    else _TINY_PNG
                )
                atomic_copy_stream(BytesIO(payload), source_path)
            artifacts.append(
                CollectedArtifact(
                    source_path=source_path,
                    asset_type="storyboard",
                    filename=filename,
                    content_type="image/png",
                    candidate_id=f"{remote_id}-image-{index:03d}",
                    shot_number=shot_number,
                    version=index,
                    request_id=str(raw_input.get("request_id") or ""),
                    notes="Deterministic simulated provider image.",
                )
            )
        record["collected_artifact_count"] = len(artifacts)
        return artifacts

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}

    def _required(self, path: Path, remote_id: str) -> dict[str, Any]:
        value = self._read(path)
        if not value:
            raise KeyError(f"Unknown simulated remote job: {remote_id}")
        return value

    @staticmethod
    def _write(path: Path, value: dict[str, Any]) -> None:
        atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class ProviderRegistry:
    def __init__(self, workspace_root: Path) -> None:
        from mythoframe.comfy_h3 import ComfyH3Provider
        from mythoframe.openrouter_seedance import OpenRouterSeedanceProvider

        self.workspace_root = workspace_root.resolve()
        self._settings = default_provider_settings()
        self._external: dict[str, ExternalProvider] = {
            "simulated_external": SimulatedExternalProvider(
                self.workspace_root,
                self._settings["simulated_external"],
            ),
            "openrouter_seedance": OpenRouterSeedanceProvider(
                self.workspace_root,
                self._settings["openrouter_seedance"],
            ),
            "local_minimax_h3": ComfyH3Provider(
                self.workspace_root,
                self._settings["local_minimax_h3"],
            ),
        }

    def settings(self, provider_id: str) -> ProviderSettings:
        try:
            return self._settings[provider_id]
        except KeyError as exc:
            raise KeyError(f"Unknown provider: {provider_id}") from exc

    def external(self, provider_id: str) -> ExternalProvider:
        try:
            return self._external[provider_id]
        except KeyError as exc:
            raise KeyError(f"Provider {provider_id!r} has no external adapter.") from exc

    def public_payload(self) -> list[dict[str, Any]]:
        payloads = [settings.public_payload() for settings in self._settings.values()]
        for payload in payloads:
            if payload["provider_id"] == "api_command":
                from mythoframe.providers import ApiCommandProvider

                payload["credential_present"] = ApiCommandProvider().credential_present()
        return payloads


def default_provider_settings() -> dict[str, ProviderSettings]:
    from mythoframe.comfy_h3 import local_h3_settings
    from mythoframe.openrouter_seedance import openrouter_seedance_settings

    values = (
        ProviderSettings("manual_file", "operator", mode="operator", max_concurrency=8, candidate_limit=1),
        ProviderSettings("codex_web", "operator", mode="operator", max_concurrency=8, candidate_limit=1),
        ProviderSettings("demo_fixture", "fixture-v1", mode="local", max_concurrency=2, candidate_limit=3),
        ProviderSettings(
            "simulated_external", "sim-v1", max_concurrency=2, candidate_limit=3,
            paid=True, unit_cost=0.25, idempotent_submit=True,
            supports_submission_reconciliation=True,
        ),
        ProviderSettings(
            "api_command", "user-wrapper", mode="command", max_concurrency=1,
            credential_env="MYTHOFRAME_API_COMMAND", paid=True,
        ),
        openrouter_seedance_settings(),
        local_h3_settings(),
    )
    return {item.provider_id: item for item in values}


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): ("[redacted]" if _secret_key(str(key)) else redact_value(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    return value


def redact_log_text(value: str) -> str:
    redacted = value
    for name, secret in os.environ.items():
        if _secret_key(name) and secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted


def _secret_key(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"))


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
