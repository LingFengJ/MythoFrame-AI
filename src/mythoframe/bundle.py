"""Project bundle import/export helpers."""

from __future__ import annotations

import json
import shutil
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from mythoframe.jobs import JobStore
from mythoframe.media import load_asset_manifest, write_asset_manifest
from mythoframe.project import project_dir, slugify, validate_project
from mythoframe.schemas import PROJECT_DIRS
from mythoframe.storage import atomic_copy_stream
from mythoframe.storage import atomic_write_text


BUNDLE_VERSION = 2
SUPPORTED_BUNDLE_VERSIONS = (1, BUNDLE_VERSION)
LEDGER_PATH = "ledger/project.json"


@dataclass(frozen=True)
class BundleResult:
    path: Path
    files: int
    jobs: int = 0
    events: int = 0
    attempts: int = 0


def pack_project(root: Path, slug: str, output_path: Path | None = None) -> BundleResult:
    source = project_dir(root, slug)
    if not source.exists():
        raise FileNotFoundError(f"Project does not exist: {source}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = output_path or (root / "bundles" / f"{slugify(slug)}_{stamp}.mythoframe.zip")
    output.parent.mkdir(parents=True, exist_ok=True)

    manifest = {
        "bundle_version": BUNDLE_VERSION,
        "project_slug": slugify(slug),
        "created_utc": stamp,
        "contains_archived_execution_ledger": True,
    }
    ledger = JobStore(root).export_project_ledger(slugify(slug))

    count = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        count += 1
        archive.writestr(
            LEDGER_PATH,
            json.dumps(ledger, ensure_ascii=False, indent=2) + "\n",
        )
        count += 1
        for file_path in sorted(source.rglob("*")):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(source)
            if relative.as_posix() == ".mythoframe.lock":
                continue
            archive.write(file_path, f"project/{relative.as_posix()}")
            count += 1

    return BundleResult(
        path=output,
        files=count,
        jobs=len(ledger["jobs"]),
        events=len(ledger["events"]),
        attempts=len(ledger["attempts"]),
    )


def unpack_project(
    root: Path,
    bundle_path: Path,
    *,
    slug: str | None = None,
    force: bool = False,
) -> BundleResult:
    if not bundle_path.exists():
        raise FileNotFoundError(f"Bundle does not exist: {bundle_path}")

    ledger: dict[str, object] | None = None
    with zipfile.ZipFile(bundle_path, "r") as archive:
        manifest = _read_manifest(archive)
        bundle_version = int(manifest["bundle_version"])
        if bundle_version >= 2:
            try:
                loaded_ledger = json.loads(archive.read(LEDGER_PATH).decode("utf-8"))
            except KeyError as exc:
                raise ValueError(f"Bundle is missing {LEDGER_PATH}") from exc
            if not isinstance(loaded_ledger, dict):
                raise ValueError("Bundle execution ledger must be a JSON object.")
            ledger = loaded_ledger
        target_slug = slugify(slug or str(manifest["project_slug"]))
        target = project_dir(root, target_slug)
        if target.exists():
            if not force:
                raise FileExistsError(f"Project already exists: {target}")
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)

        count = 0
        for member in archive.infolist():
            if member.is_dir() or member.filename == "manifest.json":
                continue
            if not member.filename.startswith("project/"):
                continue
            relative = Path(member.filename.removeprefix("project/"))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Unsafe bundle path: {member.filename}")
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member, "r") as src:
                atomic_copy_stream(src, destination)
            count += 1

    for relative in PROJECT_DIRS:
        (target / relative).mkdir(parents=True, exist_ok=True)

    problems = validate_project(target)
    if problems:
        details = "\n".join(f"- {problem}" for problem in problems)
        raise ValueError(f"Unpacked project failed validation:\n{details}")
    imported: dict[str, object] = {"jobs": 0, "events": 0, "attempts": 0, "id_map": {}}
    if ledger is not None:
        imported = JobStore(root).import_project_ledger(ledger, target_slug=target_slug)
        _remap_project_job_references(target, imported.get("id_map", {}))
    return BundleResult(
        path=target,
        files=count,
        jobs=int(imported["jobs"]),
        events=int(imported["events"]),
        attempts=int(imported["attempts"]),
    )


def _read_manifest(archive: zipfile.ZipFile) -> dict[str, object]:
    try:
        raw = archive.read("manifest.json")
    except KeyError as exc:
        raise ValueError("Bundle is missing manifest.json") from exc
    manifest = json.loads(raw.decode("utf-8"))
    if manifest.get("bundle_version") not in SUPPORTED_BUNDLE_VERSIONS:
        raise ValueError(f"Unsupported bundle version: {manifest.get('bundle_version')}")
    if not manifest.get("project_slug"):
        raise ValueError("Bundle manifest is missing project_slug")
    return manifest


def _remap_project_job_references(project_path: Path, raw_id_map: object) -> None:
    if not isinstance(raw_id_map, dict) or not raw_id_map:
        return
    id_map = {str(source): str(target) for source, target in raw_id_map.items()}
    manifest = load_asset_manifest(project_path)
    changed = False
    for candidate in manifest.get("candidates", []):
        if not isinstance(candidate, dict) or not isinstance(candidate.get("provenance"), dict):
            continue
        provenance = candidate["provenance"]
        source_job_id = str(provenance.get("job_id") or "")
        if source_job_id in id_map:
            provenance["source_job_id"] = source_job_id
            provenance["job_id"] = id_map[source_job_id]
            changed = True
    if changed:
        write_asset_manifest(project_path, manifest)

    for metadata_path in project_path.rglob("*.handoff.json"):
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        remapped = _remap_json_job_ids(payload, id_map)
        if remapped != payload:
            atomic_write_text(
                metadata_path,
                json.dumps(remapped, ensure_ascii=False, indent=2) + "\n",
            )
    for markdown_path in project_path.rglob("*.handoff.md"):
        try:
            text = markdown_path.read_text(encoding="utf-8")
        except OSError:
            continue
        remapped_text = text
        for source, target in id_map.items():
            remapped_text = remapped_text.replace(source, target)
        if remapped_text != text:
            atomic_write_text(markdown_path, remapped_text)


def _remap_json_job_ids(value: object, id_map: dict[str, str]) -> object:
    if isinstance(value, dict):
        return {
            str(key): (
                id_map.get(str(item), item)
                if key in {"job_id", "link_imports_to_job_id"}
                else _remap_json_job_ids(item, id_map)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_remap_json_job_ids(item, id_map) for item in value]
    return value
