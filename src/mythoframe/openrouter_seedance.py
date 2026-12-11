"""Paid, opt-in OpenRouter Seedance 2.0 video adapter.

The adapter deliberately does not claim provider-side idempotency.  If a POST
response is lost, the worker's existing uncertain-submission guard requires a
fresh approved job instead of risking a duplicate paid generation.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from mythoframe.provider_runtime import (
    CollectedArtifact,
    ProviderCollection,
    ProviderPoll,
    ProviderSettings,
    ProviderSubmission,
    redact_log_text,
)
from mythoframe.storage import atomic_copy_stream


OPENROUTER_SEEDANCE_PROVIDER_ID = "openrouter_seedance"
OPENROUTER_SEEDANCE_MODEL = "bytedance/seedance-2.0"
OPENROUTER_VIDEO_API_ROOT = "https://openrouter.ai/api/v1"
OPENROUTER_SEEDANCE_DURATION_SECONDS = 5
OPENROUTER_SEEDANCE_RESOLUTION = "1080p"
OPENROUTER_SEEDANCE_ASPECT_RATIO = "16:9"
OPENROUTER_SEEDANCE_WIDTH = 1920
OPENROUTER_SEEDANCE_HEIGHT = 1080
OPENROUTER_SEEDANCE_SUBMISSION_READY = False
OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER = (
    "Paid OpenRouter Seedance submission is disabled: the documented video API "
    "requires stable public HTTPS image URLs, while MythoFrame currently has only "
    "project-local images. Immutable HTTPS staging and submission-time exact-rights "
    "revalidation must be implemented before paid jobs can be created or submitted."
)
OPENROUTER_VIDEO_TOKEN_PRICE_USD = 0.000007
OPENROUTER_SEEDANCE_CLIP_COST_USD = (
    OPENROUTER_SEEDANCE_HEIGHT
    * OPENROUTER_SEEDANCE_WIDTH
    * OPENROUTER_SEEDANCE_DURATION_SECONDS
    * 24
    / 1024
    * OPENROUTER_VIDEO_TOKEN_PRICE_USD
)

_REMOTE_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_MAX_FIRST_FRAME_BYTES = 20 * 1024 * 1024
_MAX_JSON_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_VIDEO_BYTES = 500 * 1024 * 1024


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        max_bytes: int,
    ) -> HttpResponse: ...


class UrllibHttpTransport:
    """Small dependency-free HTTP transport with bounded response reads."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        max_bytes: int,
    ) -> HttpResponse:
        request = Request(url, data=body, headers=dict(headers), method=method)
        try:
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed HTTPS API root
                payload = _bounded_read(response, max_bytes)
                return HttpResponse(
                    status=int(response.status),
                    headers={str(key).lower(): str(value) for key, value in response.headers.items()},
                    body=payload,
                )
        except HTTPError as exc:
            payload = _bounded_read(exc, min(max_bytes, 64 * 1024))
            return HttpResponse(
                status=int(exc.code),
                headers={str(key).lower(): str(value) for key, value in exc.headers.items()},
                body=payload,
            )
        except URLError as exc:
            raise ConnectionError("OpenRouter request could not reach the API.") from exc


class OpenRouterSeedanceProvider:
    """OpenRouter's asynchronous Seedance 2.0 image-to-video flow."""

    def __init__(
        self,
        workspace_root: Path,
        settings: ProviderSettings | None = None,
        *,
        transport: HttpTransport | None = None,
        api_root: str = OPENROUTER_VIDEO_API_ROOT,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.settings = settings or openrouter_seedance_settings()
        if transport is None and api_root.rstrip("/") != OPENROUTER_VIDEO_API_ROOT:
            raise ValueError("The production OpenRouter adapter only permits the official API root.")
        self.transport = transport or UrllibHttpTransport()
        self.api_root = api_root.rstrip("/")
        if not self.api_root.startswith("https://"):
            raise ValueError("OpenRouter API root must use HTTPS.")
        self.download_root = (
            self.workspace_root
            / ".mythoframe"
            / "provider-downloads"
            / OPENROUTER_SEEDANCE_PROVIDER_ID
        )

    def submit(self, *, idempotency_key: str, input: dict[str, object]) -> ProviderSubmission:
        if not OPENROUTER_SEEDANCE_SUBMISSION_READY:
            raise RuntimeError(OPENROUTER_SEEDANCE_SUBMISSION_BLOCKER)
        del idempotency_key  # The API does not document provider-side idempotency.
        request_input = self.validate_input_binding(input)
        first_frame = self._bound_first_frame(request_input)
        mime_type = _image_mime(first_frame)
        data_url = (
            f"data:{mime_type};base64,"
            + base64.b64encode(first_frame.read_bytes()).decode("ascii")
        )
        body = {
            "model": OPENROUTER_SEEDANCE_MODEL,
            "prompt": request_input["prompt"],
            "duration": OPENROUTER_SEEDANCE_DURATION_SECONDS,
            "resolution": OPENROUTER_SEEDANCE_RESOLUTION,
            "aspect_ratio": OPENROUTER_SEEDANCE_ASPECT_RATIO,
            "generate_audio": True,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": data_url},
                    "frame_type": "first_frame",
                }
            ],
        }
        reference_images = request_input.get("reference_images", [])
        if reference_images:
            body["input_references"] = [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": (
                            f"data:{_image_mime(reference_path)};base64,"
                            + base64.b64encode(reference_path.read_bytes()).decode("ascii")
                        )
                    },
                }
                for reference_path in self._bound_reference_images(request_input)
            ]
        response = self._json_request("POST", "/videos", body=body, expected=(200, 202))
        remote_id = _validated_remote_id(response.get("id"))
        status = str(response.get("status") or "pending")
        if status not in {"pending", "in_progress", "completed"}:
            raise RuntimeError(f"OpenRouter returned an unexpected submit status: {status!r}.")
        return ProviderSubmission(
            remote_id,
            metadata={
                "status": status,
                "first_frame_path": request_input["first_frame_path"],
                "first_frame_sha256": request_input["first_frame_sha256"],
            },
        )

    def validate_input_binding(self, input: dict[str, object]) -> dict[str, object]:
        """Validate all project-local media and hashes without any network request."""

        validated = self._validated_input(input)
        self._bound_first_frame(validated)
        self._bound_reference_images(validated)
        return dict(validated)

    def reconcile_submission(self, *, idempotency_key: str) -> ProviderSubmission | None:
        del idempotency_key
        return None

    def poll(self, remote_id: str) -> ProviderPoll:
        remote_id = _validated_remote_id(remote_id)
        payload = self._json_request("GET", f"/videos/{remote_id}", expected=(200,))
        status = str(payload.get("status") or "").strip().lower()
        if status == "pending":
            return ProviderPoll("pending", progress=0.05, message="Queued by OpenRouter")
        if status == "in_progress":
            return ProviderPoll("pending", progress=0.5, message="Seedance is generating")
        if status == "completed":
            return ProviderPoll("ready", progress=1.0, message="Video ready")
        if status == "failed":
            error = _safe_error(payload.get("error"))
            return ProviderPoll("failed", message=error or "OpenRouter video generation failed.")
        raise RuntimeError(f"OpenRouter returned an unknown video status: {status!r}.")

    def collect(self, remote_id: str) -> ProviderCollection:
        remote_id = _validated_remote_id(remote_id)
        status = self._json_request("GET", f"/videos/{remote_id}", expected=(200,))
        if str(status.get("status") or "").lower() != "completed":
            raise RuntimeError("OpenRouter video is not completed and cannot be collected.")
        response = self._raw_request(
            "GET",
            f"/videos/{remote_id}/content?index=0",
            expected=(200,),
            max_bytes=_MAX_VIDEO_BYTES,
        )
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in {"video/mp4", "application/octet-stream"}:
            raise ValueError(
                "OpenRouter content endpoint returned an unexpected media type: "
                f"{content_type or 'missing'}"
            )
        if not response.body:
            raise ValueError("OpenRouter content endpoint returned an empty video.")
        output_path = self.download_root / f"{remote_id}.mp4"
        atomic_copy_stream(BytesIO(response.body), output_path)
        actual_cost = _usage_cost(status.get("usage"))
        return ProviderCollection(
            output={
                "remote_id": remote_id,
                "provider": self.settings.provider_id,
                "model": self.settings.model,
                "generation_id": str(status.get("generation_id") or ""),
                "content_bytes": len(response.body),
            },
            actual_cost_amount=actual_cost,
            artifacts=(
                CollectedArtifact(
                    source_path=output_path.resolve(),
                    asset_type="video_clip",
                    filename=f"{remote_id}.mp4",
                    content_type="video/mp4",
                    candidate_id=f"openrouter-{remote_id}-video-001",
                    notes="OpenRouter Seedance 2.0, first-frame image-to-video with native audio.",
                    sound_disposition="unreviewed",
                ),
            ),
        )

    def cancel(self, remote_id: str) -> None:
        _validated_remote_id(remote_id)
        raise RuntimeError("OpenRouter's documented video API does not expose job cancellation.")

    def _validated_input(self, input: dict[str, object]) -> dict[str, object]:
        if not isinstance(input, dict):
            raise TypeError("OpenRouter Seedance input must be an object.")
        expected = {
            "stage",
            "shot_number",
            "candidate_count",
            "project_slug",
            "prompt",
            "first_frame_path",
            "first_frame_sha256",
            "duration_seconds",
            "resolution",
            "aspect_ratio",
            "generate_audio",
            "reference_images",
        }
        unknown = set(input) - expected
        if unknown:
            raise ValueError("Unknown OpenRouter Seedance input fields: " + ", ".join(sorted(unknown)))
        if input.get("stage") != "video":
            raise ValueError("OpenRouter Seedance jobs must use stage='video'.")
        if input.get("candidate_count") != 1:
            raise ValueError("OpenRouter Seedance jobs support exactly one candidate per shot.")
        shot_number = input.get("shot_number")
        if not isinstance(shot_number, int) or isinstance(shot_number, bool) or not 1 <= shot_number <= 999:
            raise ValueError("shot_number must be an integer between 1 and 999.")
        prompt = input.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 20_000:
            raise ValueError("prompt must be a non-empty string no longer than 20,000 characters.")
        project_slug = input.get("project_slug")
        if not isinstance(project_slug, str) or not project_slug.strip():
            raise ValueError("project_slug is required.")
        if input.get("duration_seconds") != OPENROUTER_SEEDANCE_DURATION_SECONDS:
            raise ValueError("OpenRouter Seedance duration_seconds must be exactly 5.")
        if input.get("resolution") != OPENROUTER_SEEDANCE_RESOLUTION:
            raise ValueError("OpenRouter Seedance resolution must be exactly 1080p.")
        if input.get("aspect_ratio") != OPENROUTER_SEEDANCE_ASPECT_RATIO:
            raise ValueError("OpenRouter Seedance aspect_ratio must be exactly 16:9.")
        if input.get("generate_audio") is not True:
            raise ValueError("OpenRouter Seedance generate_audio must be true.")
        frame_path = input.get("first_frame_path")
        if not isinstance(frame_path, str) or not frame_path.strip():
            raise ValueError("first_frame_path is required.")
        digest = input.get("first_frame_sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("first_frame_sha256 must be a lowercase SHA-256 digest.")
        references = input.get("reference_images", [])
        if not isinstance(references, list) or len(references) > 4:
            raise ValueError("reference_images must be a list with at most four entries.")
        for index, reference in enumerate(references):
            if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
                raise ValueError(
                    f"reference_images[{index}] must contain exactly path and sha256."
                )
            if not isinstance(reference["path"], str) or not reference["path"].strip():
                raise ValueError(f"reference_images[{index}].path is required.")
            if not isinstance(reference["sha256"], str) or not _SHA256.fullmatch(reference["sha256"]):
                raise ValueError(
                    f"reference_images[{index}].sha256 must be a lowercase SHA-256 digest."
                )
        return input

    def _bound_first_frame(self, input: dict[str, object]) -> Path:
        return self._bound_project_image(
            self.workspace_root,
            str(input["project_slug"]),
            str(input["first_frame_path"]),
            str(input["first_frame_sha256"]),
            label="First-frame",
        )

    def _bound_reference_images(self, input: dict[str, object]) -> tuple[Path, ...]:
        references = input.get("reference_images", [])
        assert isinstance(references, list)
        return tuple(
            self._bound_project_image(
                self.workspace_root,
                str(input["project_slug"]),
                str(reference["path"]),
                str(reference["sha256"]),
                label=f"Reference image {index}",
            )
            for index, reference in enumerate(references, start=1)
            if isinstance(reference, dict)
        )


    @staticmethod
    def _bound_project_image(
        workspace_root: Path,
        project_slug: str,
        relative_value: str,
        expected_digest: str,
        *,
        label: str,
    ) -> Path:
        relative_text = relative_value.replace("\\", "/")
        relative = PurePosixPath(relative_text)
        if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError(f"{label} path must be a normalized project-relative path.")
        slug_path = PurePosixPath(project_slug.replace("\\", "/"))
        if slug_path.is_absolute() or len(slug_path.parts) != 1 or slug_path.parts[0] in {"", ".", ".."}:
            raise ValueError("project_slug must identify one project directory.")
        projects_root = (workspace_root.resolve() / "projects").resolve()
        project_root = (projects_root / slug_path.parts[0]).resolve()
        try:
            project_root.relative_to(projects_root)
        except ValueError as exc:
            raise ValueError("project_slug escapes the workspace projects directory.") from exc
        if not project_root.is_dir():
            raise FileNotFoundError(f"Project does not exist: {project_root}")
        candidate = project_root.joinpath(*relative.parts).resolve()
        try:
            candidate.relative_to(project_root)
        except ValueError as exc:
            raise ValueError(f"{label} path escapes the project directory.") from exc
        if not candidate.is_file():
            raise FileNotFoundError(f"{label} image does not exist: {relative.as_posix()}")
        if candidate.suffix.lower() not in _ALLOWED_IMAGE_SUFFIXES:
            raise ValueError(f"{label} image must be PNG, JPEG, or WebP.")
        size = candidate.stat().st_size
        if size < 1 or size > _MAX_FIRST_FRAME_BYTES:
            raise ValueError(f"{label} image must be between 1 byte and 20 MiB.")
        _validate_image_signature(candidate, label=label)
        actual_digest = _sha256_file(candidate)
        if actual_digest != expected_digest:
            raise ValueError(
                f"{label} SHA-256 no longer matches the approved job input; create a fresh batch."
            )
        return candidate

    def _json_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        expected: tuple[int, ...],
    ) -> dict[str, object]:
        encoded = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        response = self._request(
            method,
            path,
            body=encoded,
            expected=expected,
            max_bytes=_MAX_JSON_RESPONSE_BYTES,
        )
        try:
            parsed = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("OpenRouter returned malformed JSON.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("OpenRouter JSON response must be an object.")
        return parsed

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        expected: tuple[int, ...],
        max_bytes: int,
    ) -> HttpResponse:
        return self._request(method, path, body=None, expected=expected, max_bytes=max_bytes)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None,
        expected: tuple[int, ...],
        max_bytes: int,
    ) -> HttpResponse:
        api_key = os.environ.get(self.settings.credential_env, "").strip()
        if not api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not configured.")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json" if "/content" not in path else "video/mp4",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        response = self.transport.request(
            method,
            self.api_root + path,
            headers=headers,
            body=body,
            timeout=self.settings.timeout_seconds,
            max_bytes=max_bytes,
        )
        if response.status not in expected:
            excerpt = _safe_error(response.body.decode("utf-8", errors="replace"))
            suffix = f": {excerpt}" if excerpt else ""
            raise RuntimeError(f"OpenRouter request failed with HTTP {response.status}{suffix}")
        return response


def openrouter_seedance_settings() -> ProviderSettings:
    return ProviderSettings(
        provider_id=OPENROUTER_SEEDANCE_PROVIDER_ID,
        model=OPENROUTER_SEEDANCE_MODEL,
        max_concurrency=1,
        candidate_limit=1,
        timeout_seconds=120.0,
        credential_env="OPENROUTER_API_KEY",
        paid=True,
        unit_cost=OPENROUTER_SEEDANCE_CLIP_COST_USD,
        currency="USD",
        idempotent_submit=False,
        supports_submission_reconciliation=False,
    )


def _bounded_read(stream: object, max_bytes: int) -> bytes:
    read = getattr(stream, "read", None)
    if read is None:
        raise TypeError("HTTP response is not readable.")
    payload = read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError("OpenRouter response exceeded the configured size limit.")
    return payload


def _validated_remote_id(value: object) -> str:
    if not isinstance(value, str) or not _REMOTE_ID.fullmatch(value):
        raise ValueError("OpenRouter returned an invalid video job id.")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _image_mime(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0]
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("First-frame image has an unsupported media type.")
    return mime


def _validate_image_signature(path: Path, *, label: str) -> None:
    with path.open("rb") as source:
        header = source.read(12)
    suffix = path.suffix.lower()
    valid = (
        (suffix == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
        or (suffix in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff"))
        or (suffix == ".webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP")
    )
    if not valid:
        raise ValueError(f"{label} content does not match its image filename extension.")


def _safe_error(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("message") or value.get("error") or ""
    text = redact_log_text(str(value or "")).replace("\r", " ").replace("\n", " ").strip()
    return text[:500]


def _usage_cost(value: object) -> float:
    if not isinstance(value, dict):
        return 0.0
    cost = value.get("cost", 0.0)
    if isinstance(cost, bool):
        return 0.0
    try:
        parsed = float(cost)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed >= 0 else 0.0
