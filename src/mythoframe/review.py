"""Browser-safe request response and collected-output review services."""

from __future__ import annotations

import difflib
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mythoframe.artifacts import (
    _extract_stage_artifacts,
    apply_stage_output,
    latest_output,
    list_applied_backups,
    restore_applied_backup,
)
from mythoframe.manual_queue import (
    collect_response,
    is_ready,
    list_completed,
    list_pending,
    response_body,
)
from mythoframe.output_tools import inspect_stage_output, repair_stage_output
from mythoframe.prompts import render_stage_prompt
from mythoframe.schemas import OUTPUT_MARKER, STAGE_NAMES
from mythoframe.storage import (
    assert_project_revision,
    atomic_write_text,
    project_lock,
    project_revision,
)


def review_payload(root: Path, project_path: Path) -> dict[str, Any]:
    outputs: list[dict[str, Any]] = []
    for stage in STAGE_NAMES:
        stage_dir = project_path / "outputs" / stage
        if not stage_dir.exists():
            continue
        for path in sorted(stage_dir.glob("*.md"), reverse=True):
            outputs.append(output_payload(project_path, stage, path))
    pending = list_pending(project_path)
    completed = list_completed(project_path)
    return {
        "requests": {
            "pending": [
                {
                    "request_id": record.request_id,
                    "stage": record.stage,
                    "mode": record.mode,
                    "target_site": record.target_site,
                    "target_model": record.target_model,
                    "ready": is_ready(record.response_path),
                    "response": response_body(record.response_path),
                }
                for record in pending
            ],
            "completed": [
                {
                    "request_id": record.request_id,
                    "stage": record.stage,
                    "mode": record.mode,
                    "target_site": record.target_site,
                    "target_model": record.target_model,
                }
                for record in completed[-30:]
            ],
        },
        "outputs": outputs[:100],
        "applied_backups": list_applied_backups(project_path),
        "prompt_stages": list(STAGE_NAMES),
    }


def prompt_payload(root: Path, project_path: Path, stage: str) -> dict[str, str]:
    if stage not in STAGE_NAMES:
        raise ValueError(f"Unknown stage: {stage}")
    prompt = render_stage_prompt(root, project_path, stage)
    return {"stage": stage, "prompt": prompt}


def save_response(
    project_path: Path,
    request_id: str,
    response: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    if len(response.encode("utf-8")) > 1_000_000:
        raise ValueError("Response is too large.")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        record = _pending_record(project_path, request_id)
        existing = record.response_path.read_text(encoding="utf-8")
        header = existing.split(OUTPUT_MARKER, 1)[0].rstrip()
        atomic_write_text(
            record.response_path,
            f"{header}\n\n{OUTPUT_MARKER}\n{response.strip()}\n",
        )
        return {
            "request_id": request_id,
            "ready": is_ready(record.response_path),
            "revision": project_revision(project_path),
        }


def collect_request(
    project_path: Path,
    request_id: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        record = _pending_record(project_path, request_id)
        output = collect_response(project_path, request_id)
        inspection = inspect_stage_output(project_path, record.stage, output)
        return {
            "output": output_payload(project_path, record.stage, output),
            "inspection": inspection_payload(project_path, inspection),
            "revision": project_revision(project_path),
        }


def inspect_output(
    project_path: Path,
    stage: str,
    output_id: str | None = None,
) -> dict[str, Any]:
    path = _output_path(project_path, stage, output_id)
    inspection = inspect_stage_output(project_path, stage, path)
    return inspection_payload(project_path, inspection)


def repair_output(
    project_path: Path,
    stage: str,
    output_id: str | None,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        source = _output_path(project_path, stage, output_id)
        repaired = repair_stage_output(project_path, stage, source)
        return {
            "output": output_payload(project_path, stage, repaired),
            "inspection": inspection_payload(
                project_path, inspect_stage_output(project_path, stage, repaired)
            ),
            "revision": project_revision(project_path),
        }


def apply_output(
    project_path: Path,
    stage: str,
    output_id: str | None,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        source = _output_path(project_path, stage, output_id)
        inspection = inspect_stage_output(project_path, stage, source)
        if not inspection.parse_ok:
            raise ValueError("Output cannot be applied: " + "; ".join(inspection.messages))
        result = apply_stage_output(project_path, stage, source)
        return {
            "stage": stage,
            "output_id": source.name,
            "written_files": [path.relative_to(project_path).as_posix() for path in result.written_files],
            "backup_id": result.backup_dir.name if result.backup_dir else "",
            "revision": project_revision(project_path),
        }


def restore_output_backup(
    project_path: Path,
    backup_id: str,
    *,
    expected_revision: str | None,
) -> dict[str, Any]:
    result = restore_applied_backup(
        project_path,
        backup_id,
        expected_revision=expected_revision,
    )
    return {
        "backup_id": result.backup_id,
        "written_files": [path.relative_to(project_path).as_posix() for path in result.written_files],
        "revision": result.revision,
    }


def output_payload(project_path: Path, stage: str, path: Path) -> dict[str, Any]:
    return {
        "stage": stage,
        "output_id": path.name,
        "repaired": path.name.endswith(".repaired.md"),
        "content": path.read_text(encoding="utf-8"),
        "inspection": inspection_payload(project_path, inspect_stage_output(project_path, stage, path)),
    }


def inspection_payload(project_path: Path, inspection: Any) -> dict[str, Any]:
    payload = asdict(inspection)
    payload["output_path"] = inspection.output_path.relative_to(project_path).as_posix()
    payload["diff"] = _output_diff(project_path, inspection.stage, inspection.output_path)
    return payload


def _output_diff(project_path: Path, stage: str, output_path: Path) -> str:
    try:
        artifacts = _extract_stage_artifacts(stage, output_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    chunks: list[str] = []
    for filename, candidate in artifacts.items():
        target = project_path / filename
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        chunks.extend(
            difflib.unified_diff(
                current.splitlines(),
                candidate.splitlines(),
                fromfile=f"current/{filename}",
                tofile=f"proposed/{filename}",
                lineterm="",
            )
        )
    return "\n".join(chunks)


def _pending_record(project_path: Path, request_id: str):
    _safe_id(request_id, "request")
    record = next(
        (item for item in list_pending(project_path) if item.request_id == request_id),
        None,
    )
    if record is None:
        raise FileNotFoundError(f"Unknown pending request: {request_id}")
    return record


def _output_path(project_path: Path, stage: str, output_id: str | None) -> Path:
    if stage not in STAGE_NAMES:
        raise ValueError(f"Unknown stage: {stage}")
    if output_id is None or not output_id.strip():
        return latest_output(project_path, stage)
    _safe_id(output_id, "output")
    path = project_path / "outputs" / stage / output_id
    if not path.is_file():
        raise FileNotFoundError(f"Unknown {stage} output: {output_id}")
    return path


def _safe_id(value: str, label: str) -> None:
    if not value or not re.fullmatch(r"[A-Za-z0-9._-]+", value):
        raise ValueError(f"Invalid {label} id.")
