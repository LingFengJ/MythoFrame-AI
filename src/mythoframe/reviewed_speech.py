"""Use measured, hash-bound native speech timing, never prompt timing.

This is caption evidence only: it does not approve acting, voice identity or
episode quality. A partial review leaves other draft captions visibly unreviewed.
"""
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path

from mythoframe.media import load_asset_manifest
from mythoframe.storage import atomic_write_text
from mythoframe.timeline import _duration_seconds, _read_csv, _timestamp, _timestamp_seconds


def apply_reviewed_speech(project: Path, *, exclude_shots: set[int] | None = None) -> None:
    review_path = project / "production/reviewed-speech.json"
    if not review_path.is_file():
        return
    raw = review_path.read_bytes()
    review = json.loads(raw)
    if review.get("version") != 1 or not isinstance(review.get("cues"), list):
        raise ValueError("Invalid reviewed speech specification")
    plan_path = project / "edit_plan.json"
    result = deepcopy(json.loads(plan_path.read_text(encoding="utf-8")))
    clips = {int(c["shot_number"]): c for c in result["clips"]}
    # The renderer concatenates exact clip durations. Display timestamps are
    # rounded to milliseconds and must not become the timing source again.
    clip_starts = {}
    cursor = 0.0
    for clip in result["clips"]:
        clip_starts[int(clip["shot_number"])] = cursor
        cursor += _duration_seconds(str(clip["duration"]))
    candidates = load_asset_manifest(project).get("candidates", [])
    lines = _read_csv(project / "voice_lines.csv")
    voiced = {int(v["shot_number"]) for v in lines if v.get("text")}
    seen: set[int] = set()
    captions = []
    for cue in review["cues"]:
        number = cue.get("shot_number")
        if exclude_shots and number in exclude_shots:
            continue  # New fixed-voice takes cannot inherit an old native review.
        if type(number) is not int or number not in clips or number in seen:
            raise ValueError("Reviewed speech requires unique canonical shots")
        line = [v for v in lines if int(v["shot_number"]) == number and v.get("text")]
        if len(line) != 1 or cue.get("text") != line[0]["text"]:
            raise ValueError("Reviewed speech must match the unchanged single authored utterance")
        if cue.get("dialogue_matches") is not True or not cue.get("evidence"):
            raise ValueError("Reviewed speech needs explicit text-match evidence")
        clip = clips[number]
        if clip.get("include_native_audio") is not True:
            raise ValueError("Reviewed native speech needs native audio enabled")
        path = (project / str(clip["video_asset"])).resolve()
        if not path.is_relative_to(project.resolve()) or not path.is_file():
            raise ValueError("Reviewed speech movie must exist within the project")
        matches = [c for c in candidates if c.get("asset_type") == "video_clip"
                   and c.get("path") == clip["video_asset"] and c.get("status") != "rejected"]
        if len(matches) != 1:
            raise ValueError("Reviewed speech requires one non-rejected collected movie")
        settings = matches[0].get("provenance", {}).get("settings", {})
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        source = settings.get("source_sha256") if settings.get("operation") == "upscale" else digest
        if settings.get("collected_sha256") != digest or cue.get("source_raw_sha256") != source:
            raise ValueError("Speech review movie/source hash changed; review the new take")
        start, end = (cue.get(key) for key in ("speech_start_seconds", "speech_end_seconds"))
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end)):
            raise ValueError("Speech boundaries must be finite measured seconds")
        duration = _duration_seconds(str(clip["duration"]))
        source_in = float(clip.get("source_in_seconds", 0))
        if not source_in <= start < end <= source_in + duration + 0.001:
            raise ValueError("Measured speech would be truncated by the chosen picture range")
        # A small readable lead/tail; never extend past the real picture, or
        # move source sound/lips to match the aspirational prompt timing.
        within = max(0, start - source_in - 0.05)
        finish = min(duration, end - source_in + 0.08)
        start_stamp = _timestamp(clip_starts[number] + within)
        # Floor the exclusive end: rounding 10.333333 up to10.334 leaves the
        # outgoing caption visible on the first24fps frame of the next shot.
        end_seconds = math.floor((clip_starts[number] + finish) * 1000 + 1e-7) / 1000
        caption_duration = end_seconds - _timestamp_seconds(start_stamp)
        if caption_duration <= 0:
            raise ValueError("Measured speech caption is too short for millisecond timestamps")
        captions.append({"shot_number": number,
                         "start": start_stamp,
                         "duration": f"{caption_duration:.9f}s", "speaker": line[0].get("speaker", ""),
                         "text": line[0]["text"], "timing_source": "measured_native_speech",
                         "source_raw_sha256": source})
        seen.add(number)
    captions.extend(c for c in result.get("subtitles", []) if int(c.get("shot_number") or 0) not in seen)
    captions.sort(key=lambda c: _timestamp_seconds(str(c["start"])))
    result["subtitles"] = captions
    result.setdefault("automation", {}).update(
        reviewed_speech_sha256=hashlib.sha256(raw).hexdigest(),
        speech_timing_unreviewed_shots=sorted(voiced - seen),
        human_listening_verified=False,
    )
    atomic_write_text(plan_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
