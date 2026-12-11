"""Revision-protected structured planning editors and local history."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any

from mythoframe.project import validate_project
from mythoframe.schemas import ARTIFACT_STATUSES, CSV_REQUIRED_HEADERS, SOUND_CUE_STATUSES
from mythoframe.storage import (
    assert_project_revision,
    atomic_copy_file,
    atomic_write_text,
    project_lock,
    project_revision,
)


STORY_FILES = ("source_brief.md", "adaptation.md", "project_bible.json", "script.md")
CHARACTER_FILE = "characters.json"
SHOT_FILE = "shot_table.csv"
VOICE_FILE = "voice_lines.csv"
SOUND_FILE = "sound_plan.csv"


@dataclass(frozen=True)
class PlanningEditResult:
    written_files: tuple[Path, ...]
    backup_dir: Path
    revision: str


@dataclass(frozen=True)
class HistoryRecord:
    history_id: str
    label: str
    path: Path
    files: tuple[str, ...]


class PlanningValidationError(ValueError):
    """An editor failure with machine-readable UI locations."""

    def __init__(self, message: str, issues: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.issues = tuple(issues)


def planning_payload(project_path: Path) -> dict[str, Any]:
    bible = _read_json(project_path / "project_bible.json")
    characters = _read_json(project_path / CHARACTER_FILE)
    return {
        "source_brief": _read_text(project_path / "source_brief.md"),
        "adaptation": _read_text(project_path / "adaptation.md"),
        "script": _read_text(project_path / "script.md"),
        "project_bible": bible,
        "characters": characters.get("characters", []),
        "consistency_rules": characters.get("consistency_rules", []),
        "shots": _read_csv(project_path / SHOT_FILE),
        "voice_lines": _read_csv(project_path / VOICE_FILE),
        "sound_cues": _read_csv(project_path / SOUND_FILE),
        "history": [history_payload(item) for item in list_history(project_path)],
    }


def save_story(
    project_path: Path,
    payload: dict[str, Any],
    *,
    expected_revision: str | None,
) -> PlanningEditResult:
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        bible = _read_json(project_path / "project_bible.json")
        project = bible.setdefault("project", {})
        creative = bible.setdefault("creative_direction", {})
        source = bible.setdefault("source", {})
        if not isinstance(project, dict) or not isinstance(creative, dict) or not isinstance(source, dict):
            raise ValueError("project_bible.json has an unsupported shape.")

        project_fields = ("title", "aspect_ratio", "runtime", "source_type", "status")
        creative_fields = ("visual_style", "tone", "language", "rights_status")
        source_fields = (
            "title", "creator", "rights_status", "license", "reference_url", "notes"
        )
        for field in project_fields:
            if field in payload:
                project[field] = _short_text(payload[field], field)
        for field in creative_fields:
            if field in payload:
                creative[field] = _short_text(payload[field], field)
        source_payload = payload.get("source")
        if source_payload is not None:
            if not isinstance(source_payload, dict):
                raise ValueError("source must be an object.")
            for field in source_fields:
                if field in source_payload:
                    source[field] = _short_text(source_payload[field], f"source.{field}", 2000)

        changes = {
            "source_brief.md": _document(payload.get("source_brief", ""), "source_brief"),
            "adaptation.md": _document(payload.get("adaptation", ""), "adaptation"),
            "script.md": _document(payload.get("script", ""), "script"),
            "project_bible.json": json.dumps(bible, ensure_ascii=False, indent=2) + "\n",
        }
        return _commit(project_path, changes, "story-edit")


def save_characters(
    project_path: Path,
    characters: list[dict[str, Any]],
    *,
    consistency_rules: list[str] | None = None,
    expected_revision: str | None,
) -> PlanningEditResult:
    if not isinstance(characters, list) or len(characters) > 100:
        raise ValueError("characters must be a list with at most 100 entries.")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    text_fields = (
        "id",
        "name",
        "role",
        "age_range",
        "body_type",
        "face",
        "hair",
        "costume",
        "personality",
        # Backward-compatible summary fields remain useful in the compact UI
        # and in projects created before the richer character prompt schema.
        "visual_identity",
        "wardrobe",
        "continuity_notes",
        "reference_prompt",
        "consistency_prompt",
    )
    for index, item in enumerate(characters, start=1):
        if not isinstance(item, dict):
            _raise_editor_error(f"Character {index} must be an object.", "characters", index - 1)
        try:
            character = {
                field: _short_text(item.get(field, ""), f"character {index}.{field}", 5000)
                for field in text_fields
            }
        except ValueError as exc:
            field = _field_from_message(str(exc), text_fields)
            _raise_editor_error(str(exc), "characters", index - 1, field)
        if not character["id"] or not re.fullmatch(r"[A-Za-z0-9_-]+", character["id"]):
            _raise_editor_error(
                f"Character {index} id must use letters, numbers, hyphens, or underscores.",
                "characters",
                index - 1,
                "id",
            )
        if character["id"] in seen:
            _raise_editor_error(
                f"Duplicate character id: {character['id']}",
                "characters",
                index - 1,
                "id",
            )
        seen.add(character["id"])
        references = item.get("reference_assets", [])
        if not isinstance(references, list) or any(not isinstance(value, str) for value in references):
            _raise_editor_error(
                f"Character {index}.reference_assets must be a string list.",
                "characters",
                index - 1,
                "reference_assets",
            )
        character["reference_assets"] = references
        negative_drift = item.get("negative_drift", [])
        if not isinstance(negative_drift, list) or any(
            not isinstance(value, str) for value in negative_drift
        ):
            _raise_editor_error(
                f"Character {index}.negative_drift must be a string list.",
                "characters",
                index - 1,
                "negative_drift",
            )
        character["negative_drift"] = [
            _short_text(value, f"character {index}.negative_drift", 1000)
            for value in negative_drift
            if value.strip()
        ]
        normalized.append(character)
    rules = consistency_rules if consistency_rules is not None else []
    if not isinstance(rules, list) or any(not isinstance(value, str) for value in rules):
        raise ValueError("consistency_rules must be a string list.")

    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        return _commit(
            project_path,
            {
                CHARACTER_FILE: json.dumps(
                    {"characters": normalized, "consistency_rules": rules},
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            },
            "characters-edit",
        )


def save_shots(
    project_path: Path,
    shots: list[dict[str, Any]],
    *,
    expected_revision: str | None,
) -> PlanningEditResult:
    if not isinstance(shots, list) or len(shots) > 200:
        raise ValueError("shots must be a list with at most 200 entries.")
    headers = list(CSV_REQUIRED_HEADERS[SHOT_FILE])
    rows: list[dict[str, str]] = []
    seen: set[int] = set()
    for index, item in enumerate(shots, start=1):
        if not isinstance(item, dict):
            _raise_editor_error(f"Shot {index} must be an object.", "shots", index - 1)
        try:
            shot_number = int(item.get("shot_number"))
        except (TypeError, ValueError) as exc:
            raise PlanningValidationError(
                f"Shot {index} needs an integer shot_number.",
                [_editor_issue("shots", index - 1, "shot_number", f"Shot {index} needs an integer shot_number.")],
            ) from exc
        if shot_number < 1 or shot_number > 999 or shot_number in seen:
            _raise_editor_error(
                f"Shot numbers must be unique and between 1 and 999: {shot_number}",
                "shots",
                index - 1,
                "shot_number",
            )
        seen.add(shot_number)
        try:
            row = {
                field: _short_text(item.get(field, ""), f"shot {shot_number}.{field}", 10_000)
                for field in headers
            }
        except ValueError as exc:
            field = _field_from_message(str(exc), headers)
            _raise_editor_error(str(exc), "shots", index - 1, field)
        row["shot_number"] = str(shot_number)
        rows.append(row)
    rows.sort(key=lambda row: int(row["shot_number"]))

    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=headers, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        return _commit(project_path, {SHOT_FILE: buffer.getvalue()}, "shots-edit")


def save_sound_plan(
    project_path: Path,
    voice_lines: list[dict[str, Any]],
    sound_cues: list[dict[str, Any]],
    *,
    expected_revision: str | None,
) -> PlanningEditResult:
    """Save canonical line and cue rows as one revision-protected edit.

    Voice and sound rows form one production decision: committing both files
    together prevents the browser from exposing a half-updated audio plan.
    Selected local media remains canonical in the existing ``audio_asset``
    columns and is never copied into browser-only state.
    """

    voice_rows = _normalize_sound_rows(VOICE_FILE, voice_lines, editor="voice_lines")
    cue_rows = _normalize_sound_rows(SOUND_FILE, sound_cues, editor="sound_cues")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        return _commit(
            project_path,
            {
                VOICE_FILE: _csv_content(VOICE_FILE, voice_rows),
                SOUND_FILE: _csv_content(SOUND_FILE, cue_rows),
            },
            "sound-plan-edit",
        )


def list_history(project_path: Path) -> list[HistoryRecord]:
    root = project_path / "outputs" / "editor_backups"
    if not root.exists():
        return []
    records: list[HistoryRecord] = []
    for path in sorted((item for item in root.iterdir() if item.is_dir()), reverse=True):
        metadata = _read_json(path / "history.json")
        files = tuple(
            str(value) for value in metadata.get("files", []) if isinstance(value, str)
        )
        records.append(
            HistoryRecord(
                history_id=path.name,
                label=str(metadata.get("label") or "edit"),
                path=path,
                files=files,
            )
        )
    return records


def restore_history(
    project_path: Path,
    history_id: str,
    *,
    expected_revision: str | None,
) -> PlanningEditResult:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", history_id):
        raise ValueError("Invalid history id.")
    with project_lock(project_path):
        assert_project_revision(project_path, expected_revision)
        source_dir = project_path / "outputs" / "editor_backups" / history_id
        record = next((item for item in list_history(project_path) if item.history_id == history_id), None)
        if record is None:
            raise FileNotFoundError(f"Unknown history record: {history_id}")
        checkpoint = _checkpoint(project_path, record.files, f"before-restore-{history_id}")
        written: list[Path] = []
        for filename in record.files:
            source = source_dir / filename
            if not source.is_file():
                raise FileNotFoundError(f"History file is missing: {filename}")
            target = project_path / filename
            atomic_copy_file(source, target)
            written.append(target)
        problems = validate_project(project_path)
        if problems:
            _restore_files(project_path, checkpoint, record.files)
            raise ValueError("History restore failed validation and was rolled back: " + "; ".join(problems))
        return PlanningEditResult(tuple(written), checkpoint, project_revision(project_path))


def history_payload(record: HistoryRecord) -> dict[str, Any]:
    return {
        "history_id": record.history_id,
        "label": record.label,
        "files": list(record.files),
    }


def _commit(project_path: Path, changes: dict[str, str], label: str) -> PlanningEditResult:
    backup = _checkpoint(project_path, changes.keys(), label)
    written = tuple(project_path / filename for filename in changes)
    try:
        for filename, content in changes.items():
            atomic_write_text(project_path / filename, content, newline="" if filename.endswith(".csv") else None)
        problems = validate_project(project_path)
        if problems:
            raise PlanningValidationError(
                "Edit failed validation: " + "; ".join(problems),
                [_issue_from_project_problem(project_path, problem) for problem in problems],
            )
    except Exception:
        _restore_files(project_path, backup, changes.keys())
        raise
    return PlanningEditResult(written, backup, project_revision(project_path))


def _checkpoint(project_path: Path, filenames: Any, label: str) -> Path:
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-") or "edit"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = project_path / "outputs" / "editor_backups" / f"{stamp}_{safe_label}"
    copied: list[str] = []
    for filename in filenames:
        source = project_path / str(filename)
        if not source.is_file():
            continue
        destination = path / str(filename)
        atomic_copy_file(source, destination)
        copied.append(str(filename))
    atomic_write_text(
        path / "history.json",
        json.dumps({"label": label, "files": copied}, ensure_ascii=False, indent=2) + "\n",
    )
    return path


def _restore_files(project_path: Path, backup: Path, filenames: Any) -> None:
    for filename in filenames:
        source = backup / str(filename)
        if source.is_file():
            atomic_copy_file(source, project_path / str(filename))


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as file:
        return [
            {key: (value or "").strip() for key, value in row.items()}
            for row in csv.DictReader(file)
            if any((value or "").strip() for value in row.values())
        ]


def _normalize_sound_rows(
    filename: str,
    rows: list[dict[str, Any]],
    *,
    editor: str,
) -> list[dict[str, str]]:
    if not isinstance(rows, list) or len(rows) > 500:
        raise ValueError(f"{editor} must be a list with at most 500 entries.")
    headers = list(CSV_REQUIRED_HEADERS[filename])
    id_field = "line_id" if filename == VOICE_FILE else "cue_id"
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            _raise_editor_error(
                f"{editor} row {index + 1} must be an object.", editor, index
            )
        try:
            row = {
                field: _short_text(item.get(field, ""), f"{editor} row {index + 1}.{field}", 10_000)
                for field in headers
            }
        except ValueError as exc:
            _raise_editor_error(str(exc), editor, index, _field_from_message(str(exc), headers))
        identifier = row[id_field]
        if filename == VOICE_FILE:
            if not identifier.isdigit() or int(identifier) < 1:
                _raise_editor_error(
                    f"Voice line {index + 1} needs a positive integer line_id.",
                    editor,
                    index,
                    id_field,
                )
            identifier = str(int(identifier))
            row[id_field] = identifier
        elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", identifier):
            _raise_editor_error(
                f"Sound cue {index + 1} needs a safe cue_id.", editor, index, id_field
            )
        if identifier in seen:
            _raise_editor_error(
                f"Duplicate {id_field}: {identifier}", editor, index, id_field
            )
        seen.add(identifier)
        shot = row["shot_number"]
        if not shot.isdigit() or int(shot) < 1:
            _raise_editor_error(
                f"{editor} row {index + 1} needs a positive shot_number.",
                editor,
                index,
                "shot_number",
            )
        row["shot_number"] = str(int(shot))
        status = row["status"]
        valid_statuses = ARTIFACT_STATUSES if filename == VOICE_FILE else SOUND_CUE_STATUSES
        if status not in valid_statuses:
            _raise_editor_error(
                f"{editor} row {index + 1} has invalid status: {status}",
                editor,
                index,
                "status",
            )
        if filename == VOICE_FILE:
            if not row["speaker"] or not row["text"]:
                field = "speaker" if not row["speaker"] else "text"
                _raise_editor_error(
                    f"Voice line {index + 1} needs {field}.", editor, index, field
                )
        else:
            if row["cue_type"] not in {"ambience", "music", "sfx"}:
                _raise_editor_error(
                    f"Sound cue {index + 1} cue_type must be ambience, music, or sfx.",
                    editor,
                    index,
                    "cue_type",
                )
            if not row["description"]:
                _raise_editor_error(
                    f"Sound cue {index + 1} needs a description.",
                    editor,
                    index,
                    "description",
                )
        asset = row["audio_asset"].replace("\\", "/")
        if asset and (
            not asset.startswith("assets/audio/")
            or asset.startswith("/")
            or ".." in Path(asset).parts
        ):
            _raise_editor_error(
                f"{editor} row {index + 1}.audio_asset must be a safe assets/audio path.",
                editor,
                index,
                "audio_asset",
            )
        row["audio_asset"] = asset
        normalized.append(row)
    normalized.sort(
        key=lambda row: (
            int(row["shot_number"]),
            int(row[id_field]) if filename == VOICE_FILE else row[id_field],
        )
    )
    return normalized


def _csv_content(filename: str, rows: list[dict[str, str]]) -> str:
    buffer = StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=list(CSV_REQUIRED_HEADERS[filename]),
        lineterminator="\n",
    )
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _document(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    if len(value.encode("utf-8")) > 500_000:
        raise ValueError(f"{field} is too large.")
    return value.rstrip() + "\n"


def _short_text(value: Any, field: str, limit: int = 500) -> str:
    if not isinstance(value, (str, int, float)):
        raise ValueError(f"{field} must be text.")
    text = str(value).strip()
    if len(text) > limit:
        raise ValueError(f"{field} exceeds {limit} characters.")
    return text


def _raise_editor_error(
    message: str,
    editor: str,
    row: int | None = None,
    field: str | None = None,
) -> None:
    raise PlanningValidationError(message, [_editor_issue(editor, row, field, message)])


def _editor_issue(
    editor: str,
    row: int | None,
    field: str | None,
    message: str,
    *,
    file: str | None = None,
) -> dict[str, Any]:
    issue: dict[str, Any] = {"editor": editor, "message": message}
    if row is not None:
        issue["row"] = row
    if field:
        issue["field"] = field
    if file:
        issue["file"] = file
    return issue


def _field_from_message(message: str, fields: Any) -> str | None:
    return next((field for field in fields if f".{field}" in message), None)


def _issue_from_project_problem(project_path: Path, problem: str) -> dict[str, Any]:
    normalized = problem.replace(str(project_path) + "\\", "").replace(
        str(project_path) + "/", ""
    )
    file_match = re.search(r"([A-Za-z0-9_-]+\.(?:csv|json))", normalized)
    filename = file_match.group(1) if file_match else None
    row_match = re.search(r"\brow (\d+)\b", normalized)
    character_match = re.search(r"\bcharacter (\d+)\b", normalized, re.IGNORECASE)
    field_match = re.search(r"(?:Missing|Expected integer|Invalid) `([^`]+)`", normalized)
    field = field_match.group(1) if field_match else None
    if "Expected duration like" in normalized:
        field = "duration"
    editor = "story"
    if filename == CHARACTER_FILE:
        editor = "characters"
    elif filename == SHOT_FILE:
        editor = "shots"
    elif filename == VOICE_FILE:
        editor = "voice_lines"
    elif filename == SOUND_FILE:
        editor = "sound_cues"
    row = max(0, int(row_match.group(1)) - 2) if row_match else None
    if editor == "characters" and character_match:
        row = max(0, int(character_match.group(1)) - 1)
    return _editor_issue(
        editor,
        row,
        field,
        normalized,
        file=filename,
    )
