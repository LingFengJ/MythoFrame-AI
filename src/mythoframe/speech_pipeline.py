"""Fixed voices as native H3 AV guides, not a second mixed speech track.

The policy is explicit and separate from picture planning. Existing films are
never redubbed in place; each new raw take freezes its speech job and WAV hashes.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import wave

from mythoframe.local_runtime import COMFY_RELAY_PROFILES, confined_workspace_path, comfy_profile, comfy_root
from mythoframe.storage import atomic_write_text, atomic_copy_file, project_lock

MODES = {"native", "fixed_narration", "fixed_all"}


def narrator(name):
    return str(name).strip().casefold() in {"旁白", "narrator", "narration", "voiceover"}


def policy_digest(policy):
    return hashlib.sha256(json.dumps(policy, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_policy(project: Path):
    path = project / "production/audio-policy.json"
    if not path.is_file():
        return {"version": 1, "mode": "native", "cast": {}, "instruct": "自然、清晰，情绪克制，只说台词。"}
    if path.stat().st_size > 64*1024:
        raise ValueError("配音设置文件过大。")
    policy = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(policy, dict) or policy.get("version") != 1 or policy.get("mode") not in MODES
        or not isinstance(policy.get("cast"), dict) or len(policy["cast"]) > 30
        or not isinstance(policy.get("instruct"), str) or not 1 <= len(policy["instruct"].strip()) <= 200):
        raise ValueError("配音设置损坏；不会悄悄改用另一种声线。")
    return policy


def configure(root: Path, project: Path, body: dict):
    from mythoframe.storage import assert_project_revision
    from mythoframe.studio import assert_no_active_run, rows
    from mythoframe.voice_tools import VOICES, status
    with project_lock(project):
        assert_project_revision(project, str(body.get("expected_revision") or ""))
        assert_no_active_run(root, project.name)
        previous = load_policy(project)
        if body.get("expected_policy_sha256") != policy_digest(previous):
            raise ValueError("配音设置已在另一处修改，请刷新后再保存。")
        mode = body.get("mode")
        if mode not in MODES:
            raise ValueError("请选择原生音画、固定旁白或固定全部声线。")
        cast = body.get("cast", {})
        if not isinstance(cast, dict) or len(cast) > 30:
            raise ValueError("声线表无效。")
        speakers = {line["speaker"] for line in rows(project / "voice_lines.csv")}
        if mode != "native":
            if not status(root)["ready"]:
                raise ValueError("固定声线模型未就绪；不会自动下载。")
            if set(cast) != speakers or any(v not in VOICES for v in cast.values()):
                raise ValueError("请为每位说话人指定固定声线。")
        instruct = str(body.get("instruct") or "自然、清晰，情绪克制，只说台词。").strip()
        if not 1 <= len(instruct) <= 200:
            raise ValueError("语气说明限 1–200 字。")
        policy = dict(version=1, mode=mode, cast=cast, instruct=instruct)
        atomic_write_text(project / "production/audio-policy.json", json.dumps(policy, ensure_ascii=False, indent=2)+"\n")
        if cast:
            atomic_write_text(project / "production/voice-cast.json", json.dumps(cast, ensure_ascii=False, indent=2)+"\n")
        return {"policy": policy, "sha256": policy_digest(policy), "message": "配音设置已保存，只影响接下来生成的动画；已有视频不变。"}


def automatic_cast(lines):
    """Explicitly editable preset casting, never a claim about book canon."""
    cast = {}
    male, female = ("Dylan", "Uncle_Fu", "Eric"), ("Vivian", "Serena")
    for line in lines:
        speaker = str(line["speaker"])
        if speaker in cast:
            continue
        style = str(line.get("voice_style") or "").casefold()
        if narrator(speaker):
            cast[speaker] = "Serena"
        elif re.search(r"\bfemale\b|女声|女性|女子", style):
            cast[speaker] = female[sum(v in female for v in cast.values()) % len(female)]
        else:
            cast[speaker] = male[sum(v in male for v in cast.values()) % len(male)]
    return cast


def enqueue_speech(root: Path, project: Path):
    from mythoframe.studio import rows
    from mythoframe.voice_tools import enqueue
    from mythoframe.storage import project_revision
    policy = load_policy(project)
    if policy["mode"] == "native":
        return None, policy
    lines = rows(project / "voice_lines.csv")
    chosen = [int(line["line_id"]) for line in lines if policy["mode"] == "fixed_all" or narrator(line["speaker"])]
    if not chosen:
        return None, policy
    if len(chosen) > 30:
        raise ValueError("固定声线单批最多30句，请先拆分剧集。")
    result = enqueue(root, project.name, dict(expected_revision=project_revision(project), cast=policy["cast"],
        instruct=policy["instruct"], line_ids=chosen), internal_generation=True)
    return result["job_id"], policy


def planned_start(value: str):
    # Read only an explicit speech-start target, never unrelated action times.
    match = re.search(r"\b(?:speak|begin|start)\s+(?:speaking\s+)?(?:at|from)\s+(\d+(?:\.\d+)?)", str(value), re.IGNORECASE)
    return float(match.group(1)) if match else None


def resolve_guides(root: Path, project: Path, input: dict, duration: float):
    from mythoframe.jobs import JobStore
    from mythoframe.voice_tools import KIND, MODEL
    job_id = input.get("fixed_voice_job_id")
    if not job_id:
        return []
    if comfy_profile(root) not in COMFY_RELAY_PROFILES:
        raise ValueError("固定声线驱动需要已验收的 ComfyUI 0.47 或更新版本。")
    policy = load_policy(project)
    if policy_digest(policy) != input.get("audio_policy_sha256") or policy["mode"] != input.get("speech_mode"):
        raise ValueError("声线设置改变；请重新创建动画任务，不能借用旧声音。")
    job = JobStore(root).get_job(str(job_id))
    if job.kind != KIND or job.project_slug != project.name or job.state != "succeeded" or job.output.get("model") != MODEL:
        raise ValueError("固定声线前置任务没有完成或不属于本集。")
    if hashlib.sha256((project / "voice_lines.csv").read_bytes()).hexdigest() != job.input.get("source_sha256"):
        raise ValueError("剧本台词已改变；先重新生成对应声音。")
    lines = [line for line in job.input["lines"] if line["shot_number"] == input.get("shot_number")]
    outputs = {clip["line_id"]: clip for clip in job.output.get("clips", [])}
    from mythoframe.studio import rows
    canonical = {int(r["line_id"]): r for r in rows(project / "voice_lines.csv")}
    guides, frame = [], 12
    for line in lines:
        target = planned_start(canonical[line["line_id"]].get("voice_style", ""))
        if target is not None:
            requested = round(target*24)
            if guides and requested < frame:
                raise ValueError("同一镜头的固定台词时间重叠，请修改计划；不会覆盖前一句声音。")
            frame = requested
        clip = outputs.get(line["line_id"], {})
        if clip.get("text") != line["text"] or clip.get("voice") != line["voice"] or clip.get("speaker") != line["speaker"]:
            raise ValueError("固定声线输出与冻结台词不匹配。")
        source = confined_workspace_path(root, "projects", project.name, *Path(str(clip.get("path") or "")).parts)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if clip.get("sha256") != digest:
            raise ValueError("固定声线音频发生改变，未提交视频生成。")
        with wave.open(str(source), "rb") as wav:
            seconds = wav.getnframes() / wav.getframerate()
            if wav.getsampwidth() != 2 or wav.getnchannels() not in {1, 2} or not 0 < seconds <= 30:
                raise ValueError("固定声线要求30秒以内的PCM16 WAV。")
        end = frame/24 + seconds
        if end > duration - .12:
            raise ValueError(f"镜头{input['shot_number']}的固定声音长于可用时间；需要更长镜头或更短台词，不会自动加速或截字。")
        guides.append(dict(line_id=line["line_id"], speaker=line["speaker"], voice=line["voice"], text=line["text"],
                           path=clip["path"], sha256=digest, frame_idx=frame, duration_seconds=seconds,
                           start_seconds=frame/24, end_seconds=end, narrator=narrator(line["speaker"])))
        frame = math.ceil((end + .16)*24)
    return guides


def bind_guides(workflow: dict, guides: list[dict], names: list[str]):
    if len(guides) != len(names):
        raise ValueError("Every audio guide requires one staged filename")
    output = deepcopy(workflow)
    positive = output["16"]["inputs"]["conditioning"]
    for index, (guide, name) in enumerate(zip(guides, names)):
        if Path(name).name != name or not name.endswith(".wav") or type(guide["frame_idx"]) is not int or guide["frame_idx"] < 0:
            raise ValueError("Invalid staged audio guide")
        load, anchor = str(8000+index*2), str(8001+index*2)
        if load in output or anchor in output:
            raise ValueError("Audio guide node collision")
        output[load] = {"class_type": "LoadAudio", "inputs": {"audio": name}}
        output[anchor] = {"class_type": "MiniMaxH3AddGuide", "inputs": {
            "positive": positive, "latent": ["104", 1], "audio_vae": ["24", 0],
            "audio": [load, 0], "frame_idx": guide["frame_idx"]}}
        positive = [anchor, 0]
    output["16"]["inputs"]["conditioning"] = positive
    if guides:
        prompt = output["104"]["inputs"]["prompt"]
        instructions = " ".join(f"{g['speaker']} {'is an unseen narrator; all visible lips remain closed' if g['narrator'] else 'articulates the supplied performance with natural visible lip motion'} from {g['start_seconds']:.3f}s to {g['end_seconds']:.3f}s." for g in guides)
        output["104"]["inputs"]["prompt"] = prompt + "\nThe anchored audio is the exact spoken performance, not background music. Its measured time windows take precedence over legacy spoken timing targets, while non-speech physical action timings remain unchanged. Do not repeat, translate, replace or add spoken words outside its window. " + instructions
    return output


def stage_audio(root: Path, project: Path, guide: dict, key: str):
    from mythoframe.renderer import find_ffmpeg
    from mythoframe.comfy_h3 import _file_sha256
    source = confined_workspace_path(root, "projects", project.name, *Path(guide["path"]).parts)
    if _file_sha256(source) != guide["sha256"]:
        raise ValueError("Audio guide changed while staging")
    portable = comfy_root(root)
    folder = confined_workspace_path(root, *portable.relative_to(root.resolve()).parts, "ComfyUI", "input")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"mythoframe-voice-{hashlib.sha256(key.encode()).hexdigest()[:20]}-{guide['line_id']}.wav"
    destination = confined_workspace_path(root, *folder.relative_to(root.resolve()).parts, name)
    ffmpeg = find_ffmpeg(project)
    if not ffmpeg:
        raise ValueError("固定声线标准化需要FFmpeg。")
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".wav", delete=False) as temporary:
        temp = Path(temporary.name)
    try:
        completed = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source),
            "-ar", "32000", "-ac", "2", "-c:a", "pcm_s16le", str(temp)], capture_output=True, timeout=60)
        if completed.returncode:
            raise RuntimeError("固定声线音频标准化失败。")
        digest = _file_sha256(temp)
        if destination.exists() and _file_sha256(destination) != digest:
            raise ValueError("同名暂存音频已改变，不会覆盖。")
        if not destination.exists():
            atomic_copy_file(temp, destination)
        return name, digest
    finally:
        temp.unlink(missing_ok=True)


def apply_caption_anchors(project: Path, raw_candidates: list[dict]):
    """Use measured WAV windows, not invented word timing or lip-sync approval."""
    from mythoframe.timeline import _timestamp, _duration_seconds
    path = project / "edit_plan.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    clips = {int(c["shot_number"]): c for c in plan["clips"]}
    starts, cursor = {}, 0.0
    for clip in plan["clips"]:
        starts[int(clip["shot_number"])] = cursor
        cursor += _duration_seconds(str(clip["duration"]))
    anchored = []
    for candidate in raw_candidates:
        number = int(candidate.get("shot_number") or 0)
        settings = candidate.get("provenance", {}).get("settings", {})
        guides = settings.get("fixed_voice_guides", [])
        if not guides:
            continue
        raw = (project / candidate["path"]).resolve()
        if not raw.is_relative_to(project.resolve()) or hashlib.sha256(raw.read_bytes()).hexdigest() != settings.get("collected_sha256"):
            raise ValueError("固定声线视频来源已改变，不能借用旧时间锚点。")
        clip = clips[number]
        duration = _duration_seconds(str(clip["duration"]))
        source_in = float(clip.get("source_in_seconds", 0))
        for guide in guides:
            first, end = guide["start_seconds"]-source_in, guide["end_seconds"]-source_in
            if first < 0 or end > duration+.001:
                raise ValueError("剪辑会截断固定声线的实际音频，请调整镜头范围。")
            anchored.append({"shot_number": number, "line_id": guide["line_id"], "speaker": guide["speaker"],
                "text": guide["text"], "start": _timestamp(starts[number]+first), "duration": f"{end-first:.9f}s",
                "timing_source": "fixed_tts_audio_anchor_not_word_alignment", "source_wav_sha256": guide["sha256"],
                "source_raw_sha256": settings["collected_sha256"]})
    if not anchored:
        return set()
    keys = {(int(c["shot_number"]), c["text"]) for c in anchored}
    plan["subtitles"] = [c for c in plan.get("subtitles", []) if (int(c.get("shot_number") or 0), c.get("text")) not in keys] + anchored
    plan["subtitles"].sort(key=lambda c:c["start"])
    # The WAV is already inside H3's decoded native track. Never mix it again.
    for group in ("dialogue", "narration"):
        plan.setdefault("audio", {})[group] = [c for c in plan.get("audio", {}).get(group, [])
            if (int(c.get("shot_number") or 0), c.get("text")) not in keys]
    plan.setdefault("automation", {}).update(fixed_speech_anchors=anchored, human_listening_verified=False,
        lip_sync_verified=False, fixed_voice_no_double_mix=True)
    atomic_write_text(path, json.dumps(plan, ensure_ascii=False, indent=2)+"\n")
    return {int(c["shot_number"]) for c in anchored}
