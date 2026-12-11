"""Hash-bound editorial ranges for reviewed, non-speaking action takes.

Original media remain untouched. Picture and native sound use the same source
in-point; this is an edit, not frame generation, slow motion or freeze padding.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from mythoframe.anchor_finishing import rebase_anchor_timing
from mythoframe.media import load_asset_manifest
from mythoframe.renderer import find_ffmpeg, find_ffprobe, _probe_media
from mythoframe.storage import atomic_write_text
from mythoframe.timeline import _read_csv


def apply_reviewed_cuts(project: Path) -> None:
    review_path = project / "production/reviewed-cuts.json"
    if not review_path.is_file():
        return
    raw = review_path.read_bytes()
    review = json.loads(raw)
    if review.get("version") != 1 or not isinstance(review.get("cuts"), list):
        raise ValueError("Invalid reviewed action-cut specification.")
    plan_path = project / "edit_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    result = deepcopy(plan)
    clips = {int(c["shot_number"]): c for c in result["clips"]}
    candidates = load_asset_manifest(project).get("candidates", [])
    voices = {int(v["shot_number"]) for v in _read_csv(project / "voice_lines.csv") if v.get("text")}
    ffmpeg = find_ffmpeg(project)
    ffprobe = find_ffprobe(ffmpeg) if ffmpeg else None
    if not ffprobe:
        raise ValueError("FFprobe is required to verify reviewed cut ranges.")
    seen = set()
    for cut in review["cuts"]:
        number, first, end = (cut.get(k) for k in ("shot_number", "in_frame", "out_frame"))
        if any(type(v) is not int for v in (number, first, end)) or number not in clips or number in seen:
            raise ValueError("Reviewed cuts require unique canonical shots and integer frame numbers.")
        seen.add(number)
        if first < 0 or end - first < 12 or cut.get("fps") != 24 or not cut.get("reason"):
            raise ValueError("Reviewed cuts require at least twelve frames at24fps and a reason.")
        # Avoid silently amputating speech or moving authored SFX. Those need
        # their own speech/cue-aware review, not this bounded action-trim path.
        attached = [*result.get("subtitles", [])]
        for items in result.get("audio", {}).values():
            attached.extend(items)
        if number in voices or any(int(c.get("shot_number") or 0) == number for c in attached):
            raise ValueError("Cannot action-trim a shot with dialogue, captions or separate audio cues.")
        clip = clips[number]
        relative = str(clip["video_asset"])
        path = (project / relative).resolve()
        if not path.is_relative_to(project.resolve()) or not path.is_file():
            raise ValueError("Reviewed clip must exist inside the project.")
        matches = [c for c in candidates if c.get("asset_type") == "video_clip" and c.get("path") == relative and c.get("status") != "rejected"]
        if len(matches) != 1:
            raise ValueError("Reviewed cut needs one non-rejected collected candidate.")
        settings = matches[0].get("provenance", {}).get("settings", {})
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        original = settings.get("source_sha256") if settings.get("operation") == "upscale" else digest
        if digest != settings.get("collected_sha256") or original != cut.get("source_raw_sha256"):
            raise ValueError("Reviewed cut's movie/source hash changed; review the new take first.")
        media = _probe_media(ffprobe, path)
        duration = media.get("video_duration_seconds")
        if not isinstance(duration, (float, int)) or end > round(duration * 24) or abs(float(media.get("frame_rate") or 0) - 24) > 0.01:
            raise ValueError("Reviewed cut exceeds measured24fps video.")
        clip.update(source_in_seconds=first / 24, duration=f"{(end-first)/24:.9f}s",
                    reviewed_source_range={**cut, "delivery_sha256": digest},
                    endpoint_policy="reviewed_action_range_no_freeze")
    # Durations were validated against reviewed real media above. Rebase the
    # following shots/captions without relaxing raw endpoint validation.
    result = rebase_anchor_timing(result, {})
    result.setdefault("automation", {})["reviewed_cuts_sha256"] = hashlib.sha256(raw).hexdigest()
    atomic_write_text(plan_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
