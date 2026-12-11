"""Run an original, rights-clear 20-second production on the installed local stack.

This is intentionally excluded from unittest discovery. It downloads nothing and
requires the local runtimes and weights described in ``docs/local-studio.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from mythoframe.jobs import JobStore
from mythoframe.local_runtime import stop_managed_services
from mythoframe.local_studio import LOCAL_PLAN_KIND, create_local_production
from mythoframe.media import inspect_media_file, load_asset_manifest
from mythoframe.project import project_dir
from mythoframe.renderer import find_ffmpeg
from mythoframe.worker import LocalWorker


ORIGINAL_SOURCE = """
雨夜的旧火车站里，年轻的天文仪器修复师林澈发现一只发着微光的纸鹤。
纸鹤穿过废弃候车厅，引她来到停摆多年的老钟下。钟声忽然响起，墙上的
星图逐一点亮。林澈伸手接住落下的星光，轻声说：“原来你一直在等我。”
风掠过空站，纸鹤停在她肩头，远处的第一班晨车亮起温暖的灯。
""".strip()
EXPECTED_TITLE = "星鹤归站 — Local H3 Hardware Acceptance"


def _project_file(project: Path, relative: object) -> Path:
    value = str(relative or "").strip()
    if not value:
        raise RuntimeError("Acceptance output omitted a required project-relative path.")
    path = (project / value).resolve()
    path.relative_to(project.resolve())
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Acceptance output is missing or empty: {value}")
    return path


def _validate_lineage(jobs: list[object]) -> None:
    plans = [job for job in jobs if job.kind == LOCAL_PLAN_KIND]
    if len(plans) != 1:
        raise RuntimeError(
            "This slug is not a clean hardware-acceptance project. Use a fresh --slug."
        )
    plan = plans[0]
    expected_source_hash = hashlib.sha256(ORIGINAL_SOURCE.encode("utf-8")).hexdigest()
    actual_source_hash = hashlib.sha256(
        str(plan.input.get("source_text") or "").strip().encode("utf-8")
    ).hexdigest()
    if (
        plan.provider != "local_ollama"
        or plan.model != "qwen3-vl:8b"
        or plan.stage != "local_plan"
        or str(plan.input.get("title") or "") != EXPECTED_TITLE
        or int(plan.input.get("target_seconds") or 0) != 20
        or str(plan.input.get("aspect_ratio") or "") != "16:9"
        or str(plan.input.get("language") or "") != "zh-CN"
        or str(plan.input.get("rights_basis") or "") != "original"
        or str(plan.input.get("generation_profile") or "") != "balanced"
        or int(plan.input.get("studio_version") or 0) != 2
        or actual_source_hash != expected_source_hash
    ):
        raise RuntimeError(
            "Existing project input does not match this exact original 20-second acceptance. "
            "Use a fresh --slug."
        )
    terminal_failures = [job for job in jobs if job.state in {"failed", "cancelled"}]
    if terminal_failures:
        raise RuntimeError(
            "Existing acceptance contains failed/cancelled work; inspect its log and rerun "
            "with a fresh --slug instead of treating historical state as a pass."
        )
    allowed_kinds = {
        LOCAL_PLAN_KIND,
        "external:shot_bundle",
        "external:video",
        "local:assemble_preview",
    }
    if any(job.kind not in allowed_kinds for job in jobs):
        raise RuntimeError("Acceptance project has unexpected job lineage; use a fresh --slug.")
    bundles = [job for job in jobs if job.kind == "external:shot_bundle"]
    upscales = [
        job
        for job in jobs
        if job.kind == "external:video" and job.input.get("operation") == "upscale"
    ]
    previews = [job for job in jobs if job.kind == "local:assemble_preview"]
    if plan.state == "succeeded":
        if len(bundles) != 4 or sorted(job.shot_number for job in bundles) != [1, 2, 3, 4]:
            raise RuntimeError("Acceptance must contain exactly four H3 shot-bundle jobs.")
        if any(
            job.provider != "local_minimax_h3"
            or job.model != "MiniMax-H3-Base-FL2VA-INT8"
            or job.stage != "shot_bundle"
            or job.input.get("generation_profile") != "balanced"
            or (job.input.get("width"), job.input.get("height")) != (960, 544)
            for job in bundles
        ):
            raise RuntimeError("Shot jobs are not exact local MiniMax H3 bundle work.")
        for job in bundles:
            character_ids = job.input.get("character_ids")
            if (
                not isinstance(character_ids, list)
                or any(not isinstance(value, str) or not value for value in character_ids)
                or len(character_ids) != len(set(character_ids))
                or job.input.get("use_identity_reference") is not bool(character_ids)
            ):
                raise RuntimeError("Every H3 shot must bind an exact, duplicate-free cast membership list.")
            storyboard_prompt = str(job.input.get("storyboard_prompt") or "")
            if not character_ids and "exactly zero visible people" not in storyboard_prompt:
                raise RuntimeError("Environment shots must explicitly exclude all visible people.")
            if character_ids and (
                f"Show exactly {len(character_ids)} visible" not in storyboard_prompt
                or "no twins, clones, duplicate views" not in storyboard_prompt
            ):
                raise RuntimeError("Cast-bearing shots must enforce exact character cardinality.")
            identity_prompt = str(job.input.get("identity_prompt") or "")
            if "Exactly one person" not in identity_prompt or "no clones" not in identity_prompt:
                raise RuntimeError("This one-character pilot must use a single-person identity lock.")
        if len(upscales) != 4 or sorted(job.shot_number for job in upscales) != [1, 2, 3, 4]:
            raise RuntimeError("Acceptance must contain exactly four RealESRGAN delivery jobs.")
        if any(
            job.provider != "local_minimax_h3"
            or job.model != "RealESRGAN_x2plus.pth"
            or job.stage != "video"
            or (job.input.get("source_width"), job.input.get("source_height")) != (960, 544)
            or (job.input.get("output_width"), job.input.get("output_height")) != (1920, 1080)
            or job.input.get("upscale_model") != "RealESRGAN_x2plus.pth"
            or job.input.get("depends_on_job_ids") != [job.input.get("source_job_id")]
            for job in upscales
        ):
            raise RuntimeError("Delivery jobs are not the exact pinned balanced enhancement work.")
        source_ids = {job.id for job in bundles}
        if {str(job.input.get("source_job_id") or "") for job in upscales} != source_ids:
            raise RuntimeError("Each RealESRGAN job must bind exactly one raw H3 source job.")
        if len(previews) != 1:
            raise RuntimeError("Acceptance must contain exactly one automatic-preview job.")
        if (
            previews[0].provider != "local_minimax_h3"
            or previews[0].model != "ffmpeg-h3-upscaled-preview-v2"
            or previews[0].stage != "automatic_preview"
        ):
            raise RuntimeError("Preview job is not the exact local H3 FFmpeg assembly.")
        frozen = [str(value) for value in previews[0].input.get("media_job_ids", [])]
        if set(frozen) != {job.id for job in [*bundles, *upscales]} or len(frozen) != 8:
            raise RuntimeError("Preview job is not frozen to four raw and four enhanced jobs.")
        if set(previews[0].input.get("source_job_ids", [])) != source_ids:
            raise RuntimeError("Preview source lineage is not frozen to the four raw H3 jobs.")
        if set(previews[0].input.get("delivery_job_ids", [])) != {job.id for job in upscales}:
            raise RuntimeError("Preview delivery lineage is not frozen to the four enhanced jobs.")


def _decoded_audio_sha256(project: Path, video: Path) -> str:
    ffmpeg = find_ffmpeg(project)
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for exact decoded-audio acceptance.")
    completed = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(video),
            "-map",
            "0:a:0",
            "-f",
            "hash",
            "-hash",
            "sha256",
            "-c:a",
            "pcm_s16le",
            "-",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode != 0 or "SHA256=" not in completed.stdout:
        raise RuntimeError("Could not decode the clip audio for exact lineage acceptance.")
    return completed.stdout.strip().split("SHA256=", 1)[1].strip().lower()


def _provider_elapsed_seconds(project: Path, remote_id: str) -> float | None:
    if not remote_id or any(character not in "0123456789abcdefABCDEF-" for character in remote_id):
        return None
    record_path = project.parents[1] / ".mythoframe" / "comfy-h3" / "jobs" / f"{remote_id}.json"
    if not record_path.is_file():
        return None
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        started = datetime.fromisoformat(str(record["submitted_utc"]).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(record["collected_utc"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return round(max(0.0, (finished - started).total_seconds()), 3)


def _validate_outputs(project: Path, jobs: list[object]) -> dict[str, object]:
    _validate_lineage(jobs)
    if len(jobs) != 10 or not all(job.state == "succeeded" for job in jobs):
        raise RuntimeError("Acceptance requires exactly ten succeeded durable jobs.")
    preview_job = next(job for job in jobs if job.kind == "local:assemble_preview")
    preview = _project_file(project, preview_job.output.get("preview_path"))
    subtitles = _project_file(project, preview_job.output.get("subtitles"))
    report_path = _project_file(project, preview_job.output.get("render_report"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    facts = inspect_media_file(preview, declared_mime="video/mp4")
    duration = float(facts.get("duration_seconds") or 0.0)
    if not 19.5 <= duration <= 20.5:
        raise RuntimeError(f"Preview duration is {duration:.3f}s, not the expected 20s.")
    if (facts.get("width"), facts.get("height")) != (1920, 1080):
        raise RuntimeError(f"Preview resolution is not 1920x1080: {facts}")
    if facts.get("has_audio") is not True:
        raise RuntimeError("Preview has no probed H3-derived audio stream.")
    frame_rate = float(facts.get("frame_rate") or 0.0)
    if abs(frame_rate - 24.0) > 0.01:
        raise RuntimeError(f"Preview frame rate is {frame_rate:g}, not encoded 24 fps.")
    expected_relative = preview.relative_to(project).as_posix()
    expected_subtitles = subtitles.relative_to(project).as_posix()
    if report.get("status") != "complete" or report.get("output") != expected_relative:
        raise RuntimeError("Render report is not bound to the imported preview path.")
    if report.get("output_sha256") != facts.get("sha256"):
        raise RuntimeError("Render report hash does not bind the exact preview bytes.")
    settings = report.get("settings", {})
    timeline = report.get("timeline", {})
    clips = report.get("clips", [])
    if (
        settings.get("width") != 1920
        or settings.get("height") != 1080
        or settings.get("frame_rate") != 24
        or settings.get("subtitle_mode") != "sidecar"
        or timeline.get("clip_count") != 4
        or abs(float(timeline.get("planned_duration_seconds") or 0.0) - 20.0) > 0.01
    ):
        raise RuntimeError("Render report settings/timeline do not match the 20s H3 acceptance.")
    if (
        not isinstance(clips, list)
        or len(clips) != 4
        or any(
            not isinstance(clip, dict)
            or clip.get("native_audio_mapped") is not True
            or not isinstance(clip.get("source"), dict)
            or clip["source"].get("has_audio") is not True
            for clip in clips
        )
    ):
        raise RuntimeError("Every H3 source clip must prove native audio was present and mapped.")
    report_subtitles = report.get("subtitles", {})
    if report_subtitles.get("sidecar") != expected_subtitles:
        raise RuntimeError("Render report is not bound to the imported SRT sidecar.")
    subtitle_manifest_path = project / "assets" / "exports" / "subtitles.manifest.json"
    subtitle_manifest = json.loads(
        _project_file(project, subtitle_manifest_path.relative_to(project)).read_text(encoding="utf-8")
    )
    subtitle_output = subtitle_manifest.get("outputs", {}).get("srt", {})
    subtitle_sha256 = hashlib.sha256(subtitles.read_bytes()).hexdigest()
    if (
        subtitle_output.get("path") != expected_subtitles
        or subtitle_output.get("sha256") != subtitle_sha256
    ):
        raise RuntimeError("Subtitle manifest is not bound to the imported project SRT sidecar.")
    automatic = report.get("automatic_preview", {})
    if automatic.get("source_job_id") != preview_job.id:
        raise RuntimeError("Render report is not bound to the exact preview job.")
    manifest = load_asset_manifest(project)
    candidates = manifest.get("candidates", [])
    bundles = [job for job in jobs if job.kind == "external:shot_bundle"]
    upscales = [job for job in jobs if job.kind == "external:video"]
    renditions: list[dict[str, object]] = []
    for raw_job in bundles:
        enhanced_job = next(
            job for job in upscales if job.input.get("source_job_id") == raw_job.id
        )
        raw_candidates = [
            item for item in candidates
            if isinstance(item, dict)
            and item.get("asset_type") == "video_clip"
            and item.get("label") == "raw_h3_master"
            and item.get("provenance", {}).get("job_id") == raw_job.id
        ]
        enhanced_candidates = [
            item for item in candidates
            if isinstance(item, dict)
            and item.get("asset_type") == "video_clip"
            and item.get("label") == "ai_upscaled_delivery"
            and item.get("provenance", {}).get("job_id") == enhanced_job.id
        ]
        if len(raw_candidates) != 1 or len(enhanced_candidates) != 1:
            raise RuntimeError("Each shot must retain one raw H3 master and one enhanced delivery.")
        expected_characters = [
            str(value).strip() for value in raw_job.input.get("character_ids", [])
            if str(value).strip()
        ]
        expected_identity_reference = bool(raw_job.input.get("use_identity_reference"))
        for candidate in (raw_candidates[0], enhanced_candidates[0]):
            candidate_settings = candidate.get("provenance", {}).get("settings", {})
            if (
                candidate_settings.get("character_ids") != expected_characters
                or candidate_settings.get("use_identity_reference") is not expected_identity_reference
            ):
                raise RuntimeError("Candidate cast provenance does not match its frozen H3 source job.")
        raw_path = _project_file(project, raw_candidates[0].get("path"))
        enhanced_path = _project_file(project, enhanced_candidates[0].get("path"))
        raw_facts = inspect_media_file(raw_path, declared_mime="video/mp4")
        enhanced_facts = inspect_media_file(enhanced_path, declared_mime="video/mp4")
        if (raw_facts.get("width"), raw_facts.get("height")) != (960, 544):
            raise RuntimeError(f"Raw H3 shot is not 960x544: {raw_facts}")
        if (enhanced_facts.get("width"), enhanced_facts.get("height")) != (1920, 1080):
            raise RuntimeError(f"Enhanced H3 shot is not 1920x1080: {enhanced_facts}")
        for shot_facts in (raw_facts, enhanced_facts):
            if shot_facts.get("has_audio") is not True:
                raise RuntimeError("Every raw and enhanced shot must have native H3 audio.")
            if abs(float(shot_facts.get("frame_rate") or 0.0) - 24.0) > 0.01:
                raise RuntimeError("Every raw and enhanced shot must be encoded at 24 fps.")
        if (
            raw_facts.get("audio_sample_rate") != enhanced_facts.get("audio_sample_rate")
            or raw_facts.get("audio_channels") != enhanced_facts.get("audio_channels")
            or _decoded_audio_sha256(project, raw_path)
            != _decoded_audio_sha256(project, enhanced_path)
        ):
            raise RuntimeError("Enhanced delivery did not preserve the exact decoded H3 audio.")
        settings_payload = enhanced_candidates[0].get("provenance", {}).get("settings", {})
        if (
            settings_payload.get("source_job_id") != raw_job.id
            or settings_payload.get("upscale_model") != "RealESRGAN_x2plus.pth"
            or not settings_payload.get("workflow_sha256")
            or settings_payload.get("native_audio_passthrough") is not True
        ):
            raise RuntimeError("Enhanced candidate provenance is missing frozen upscale lineage.")
        renditions.append(
            {
                "shot_number": raw_job.shot_number,
                "raw": raw_path.relative_to(project).as_posix(),
                "enhanced": enhanced_path.relative_to(project).as_posix(),
                "raw_sha256": raw_facts["sha256"],
                "enhanced_sha256": enhanced_facts["sha256"],
                "audio_sample_rate": raw_facts.get("audio_sample_rate"),
                "audio_channels": raw_facts.get("audio_channels"),
                "raw_wall_seconds": _provider_elapsed_seconds(project, getattr(raw_job, "remote_id", "")),
                "enhancement_wall_seconds": _provider_elapsed_seconds(
                    project, getattr(enhanced_job, "remote_id", "")
                ),
            }
        )
    return {
        "preview": expected_relative,
        "sha256": facts["sha256"],
        "duration_seconds": duration,
        "width": facts["width"],
        "height": facts["height"],
        "has_audio": facts["has_audio"],
        "frame_rate": frame_rate,
        "subtitles": expected_subtitles,
        "render_report": report_path.relative_to(project).as_posix(),
        "renditions": renditions,
    }


def _retry_interrupted(
    store: JobStore,
    project_slug: str,
    retry_counts: dict[str, int] | None = None,
) -> list[object]:
    """Explicitly resume only replay-safe or disposable enhancement work.

    Invoking this real-hardware acceptance is the operator's explicit retry. Raw
    H3 generation is never automatically repeated here. A failed RealESRGAN
    delivery is safe to retry because its frozen raw H3 source remains durable,
    while the job store still requires a second explicit retry before it will
    replace a remote prompt proven absent after a runtime restart.
    """

    retried: list[object] = []
    counts = retry_counts if retry_counts is not None else {}
    for job in store.list_jobs(project_slug=project_slug, limit=1000):
        replay_safe_interruption = job.state == "interrupted"
        disposable_enhancement = (
            job.state == "failed"
            and job.provider == "local_minimax_h3"
            and job.kind == "external:video"
            and job.input.get("operation") == "upscale"
        )
        maximum = 2 if disposable_enhancement else 1
        if (
            replay_safe_interruption or disposable_enhancement
        ) and counts.get(job.id, 0) < maximum:
            retried.append(store.retry_job(job.id))
            counts[job.id] = counts.get(job.id, 0) + 1
    return retried


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--slug", default="local-h3-hardware-smoke")
    parser.add_argument("--timeout-hours", type=float, default=12.0)
    args = parser.parse_args()

    root = args.root.resolve()
    project = project_dir(root, args.slug)
    if not project.exists():
        created = create_local_production(
            root,
            title=EXPECTED_TITLE,
            slug=args.slug,
            source_text=ORIGINAL_SOURCE,
            target_seconds=20,
            aspect_ratio="16:9",
            visual_style=(
                "cinematic Chinese magical realism, grounded live-action texture, "
                "stable facial identity, restrained blue-and-amber night lighting"
            ),
            language="zh-CN",
            rights_basis="original",
            auto_queue_video=True,
        )
        print(
            json.dumps(
                {
                    "event": "created",
                    "project": str(created["project_path"]),
                    "planning_job": created["job"].id,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    else:
        print(
            json.dumps(
                {"event": "resuming", "project": str(project)},
                ensure_ascii=False,
            ),
            flush=True,
        )
    store = JobStore(root)
    retry_counts: dict[str, int] = {}
    for retried in _retry_interrupted(store, args.slug, retry_counts):
        print(
            json.dumps(
                {
                    "event": "retried_interrupted",
                    "job": retried.id,
                    "kind": retried.kind,
                    "shot": retried.shot_number,
                    "state": retried.state,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    worker = LocalWorker(
        root,
        store=store,
        poll_seconds=1.0,
        lease_seconds=90.0,
        project_slug=args.slug,
    )
    deadline = time.monotonic() + max(0.25, args.timeout_hours) * 3600
    previous = ""
    worker.start()
    try:
        while time.monotonic() < deadline:
            recovered = _retry_interrupted(store, args.slug, retry_counts)
            for retried in recovered:
                print(
                    json.dumps(
                        {
                            "event": "retried_recoverable",
                            "job": retried.id,
                            "kind": retried.kind,
                            "shot": retried.shot_number,
                            "state": retried.state,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            jobs = store.list_jobs(project_slug=args.slug, limit=1000)
            _validate_lineage(jobs)
            snapshot = "|".join(
                f"{job.id}:{job.state}:{job.attempt_count}" for job in reversed(jobs)
            )
            if snapshot != previous:
                previous = snapshot
                counts = Counter(job.state for job in jobs)
                print(
                    json.dumps(
                        {
                            "event": "progress",
                            "states": dict(sorted(counts.items())),
                            "jobs": [
                                {
                                    "id": job.id,
                                    "kind": job.kind,
                                    "shot": job.shot_number,
                                    "state": job.state,
                                    "error": job.error,
                                }
                                for job in reversed(jobs)
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            if jobs and all(job.state == "succeeded" for job in jobs):
                result = _validate_outputs(project, jobs)
                print(
                    json.dumps(
                        {
                            "event": "complete",
                            "project": str(project),
                            "jobs": len(jobs),
                            **result,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return 0
            time.sleep(5)
        raise TimeoutError(f"Local H3 acceptance exceeded {args.timeout_hours:g} hours.")
    finally:
        worker.stop(timeout=30.0)
        stop_managed_services(root)


if __name__ == "__main__":
    raise SystemExit(main())
