"""Preserve actual FL2VA endpoint frames before building a final local edit."""
from copy import deepcopy
import json
import math
from pathlib import Path

from mythoframe.renderer import find_ffmpeg, find_ffprobe, _probe_media
from mythoframe.storage import atomic_write_text
from mythoframe.timeline import _duration_seconds, _timestamp, _timestamp_seconds


def rebase_anchor_timing(plan: dict, actual_durations: dict[int, float]) -> dict:
    """Rebase picture/captions/cues, retaining within-shot timing unchanged.

    Do not time-stretch speech. The renderer only bridges native audio tails
    where genuine spare samples remain after the chosen picture endpoint.
    """
    result=deepcopy(plan)
    shifts={}
    lengths={}
    cursor=0.0
    for clip in result["clips"]:
        number=int(clip["shot_number"])
        original=_duration_seconds(str(clip["duration"]))
        duration=actual_durations.get(number,original)
        if not math.isfinite(duration) or duration<=0 or duration<original-0.05 or duration>original+1.0:
            raise ValueError("Anchored media duration differs materially from the approved shot; review rather than pad or stretch.")
        shifts[number]=cursor-_timestamp_seconds(str(clip["start"]))
        lengths[number]=(original,duration,_timestamp_seconds(str(clip["start"])))
        clip["start"]=_timestamp(cursor)
        clip["duration"]=f"{duration:.9f}s"
        if number in actual_durations:
            clip["endpoint_policy"]="keep_actual_last_frame_no_freeze"
        cursor+=duration
    result.setdefault("timeline",{})["runtime"]=f"{cursor:.9f}s"
    groups=[result.get("subtitles",[]),*result.get("audio",{}).values()]
    for items in groups:
        for item in items:
            if not isinstance(item,dict): continue
            number=int(item.get("shot_number") or 0)
            delta=shifts.get(number,0)
            for field in ("start","end"):
                if field in item and delta:
                    item[field]=_timestamp(_timestamp_seconds(str(item[field]))+delta)
    for item in result.get("subtitles",[]):
        number=int(item.get("shot_number") or 0)
        if number not in lengths or "duration" not in item: continue
        original,duration,start=lengths[number]
        # Draft whole-shot captions cover the preserved tail too. Reviewed
        # speech-timed cues keep their own duration and are never stretched.
        within=_timestamp_seconds(str(item["start"]))-shifts[number]-start
        if abs(within)<0.002 and abs(_duration_seconds(str(item["duration"]))-original)<0.002:
            item["duration"]=f"{duration:.9f}s"
    return result


def preserve_anchor_endpoints(project: Path) -> None:
    plan_path=project/"edit_plan.json"
    plan=json.loads(plan_path.read_text(encoding="utf-8"))
    continuity=json.loads((project/"continuity_plan.json").read_text(encoding="utf-8"))
    anchored={int(s["shot_number"]) for s in continuity["shots"] if s.get("continuity_mode") in {"match_action","environment_reveal"}}
    # Native speech may legitimately finish after the nominal 5s prompt (H3
    # emits 124 frames). Never amputate its last syllable for a round duration.
    anchored.update(int(c["shot_number"]) for c in plan["clips"] if c.get("include_native_audio") is True)
    if plan.get("clips"): anchored.add(int(plan["clips"][-1]["shot_number"]))
    ffmpeg=find_ffmpeg(project)
    ffprobe=find_ffprobe(ffmpeg) if ffmpeg else None
    if not ffprobe: raise ValueError("FFprobe is required to preserve actual endpoint frames.")
    durations={}
    for clip in plan["clips"]:
        number=int(clip["shot_number"])
        if number not in anchored: continue
        path=(project/str(clip.get("video_asset") or "")).resolve()
        if not path.is_relative_to(project.resolve()) or not path.is_file():
            raise ValueError("Anchored clip must exist inside this project.")
        probe=_probe_media(ffprobe,path)
        duration=probe.get("video_duration_seconds")
        if not isinstance(duration,(int,float)) or not math.isfinite(duration) or duration<=0:
            raise ValueError("Anchored clip has no measurable video-stream duration.")
        # Local H3 and its delivery upscales are 24fps, so preserve whole frames
        # instead of treating a longer AAC/container duration as picture.
        durations[number]=round(duration*24)/24
    result=rebase_anchor_timing(plan,durations)
    atomic_write_text(plan_path,json.dumps(result,ensure_ascii=False,indent=2)+"\n")
