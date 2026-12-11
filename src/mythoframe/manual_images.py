"""Browser-made artwork handoff. No cloud calls and no automatic GPU work.

Canonical frame roles, shared cut boundaries and SHA-256 inputs are the same
ones consumed by H3. Uploads never overwrite originals or completed videos.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

from mythoframe.project import project_dir
from mythoframe.storage import atomic_copy_file, project_lock, assert_project_revision
from mythoframe.studio import read_json, save_json, rows, plan_digest, assert_no_active_run


def _card_details(card: dict[str, Any], fields: tuple[str, ...]) -> str:
    """Only named descriptive fields; never import standalone rendering prompts."""
    parts = []
    for field in fields:
        value = card.get(field)
        if isinstance(value, list):
            value = ", ".join(str(item) for item in value)
        if value:
            parts.append(f"{field}: {value}")
    return "; ".join(parts)


def _shot_world_context(worlds: dict[str, Any], scene_id: str, prop_ids: list[str],
                        characters: dict[str, dict[str, Any]]) -> str:
    # Location/prop reference_prompt and negative_prompt target OTHER images.
    # Copying them (even as negatives) can erase this shot's cast or weapons.
    scene = next((s for s in worlds.get("scenes", []) if s.get("id") == scene_id), None)
    if scene is None:
        raise ValueError(f"Unknown canonical scene for local world lock: {scene_id or '<blank>'}.")
    location = next((loc for loc in worlds.get("locations", []) if loc.get("id") == scene.get("location_id")), None)
    if location is None:
        raise ValueError(f"Scene {scene_id} has no canonical location lock.")
    environment = {**location}
    for key in ("time_of_day", "weather", "lighting"):
        if scene.get(key):
            environment[key] = scene[key]
    # Old sparse cards fall back to name/ID plus the authored boundary, NOT a
    # guessed regex rewrite of a standalone prompt that might delete story facts.
    details = _card_details(environment, ("name", "description", "geography", "architecture",
        "scale", "time_of_day", "weather", "lighting", "atmosphere", "palette", "set_dressing"))
    parts = [f"场景外观资料（不是另画空景的指令）：{details or location['id']}"]
    for prop in worlds.get("props", []):
        if prop.get("id") not in prop_ids:
            continue
        appearance = _card_details(prop, ("name", "appearance" if prop.get("appearance") else "description",
                                          "scale", "materials", "palette"))
        owners = ", ".join(str(characters.get(cid, {}).get("name") or cid)
                           for cid in prop.get("owner_character_ids", []))
        parts.append(f"道具外观资料 [{prop['id']}]：{appearance or prop['id']}"
                     + (f"；原属人物：{owners}（如本帧明确交接则按本帧）" if owners else ""))
    return "\n".join(parts)


def image_tasks(project: Path) -> list[dict[str, Any]]:
    """Build a deterministic, dependency-ordered set of unique image slots."""
    from mythoframe.local_studio import _identity_prompt, _storyboard_prompt
    bible = read_json(project / "project_bible.json")
    continuity = read_json(project / "continuity_plan.json")
    shots = rows(project / "shot_table.csv")
    characters = read_json(project / "characters.json").get("characters", [])
    if not shots or not characters or not continuity.get("shots"):
        return []
    boundaries = {b["boundary_id"]: b for b in continuity.get("boundaries", [])}
    by_shot = {int(s["shot_number"]): s for s in continuity["shots"]}
    by_char = {c["id"]: c for c in characters}
    worlds = read_json(project / "worlds.json")
    brief = read_json(project / "episode_brief.json")
    ratio = brief.get("aspect_ratio") or bible.get("project", {}).get("aspect_ratio") or "16:9"
    style = brief.get("visual_style") or bible.get("visual_style") or "cinematic Chinese fantasy drama"
    common = (f"请直接生成一张图片，不要只回复文字。画幅 {ratio}。"
              f"用户视觉方向：{style}。不要拼图、分格、字幕、文字或水印。\n")
    identity_cards = []
    for char in characters:
        traits = _card_details(char, ("age_range", "body_type", "face", "hair", "costume"))
        complete_traits = all(char.get(field) for field in ("face", "hair", "costume"))
        identity_cards.append({**char, "reference_prompt": traits if complete_traits else char.get("reference_prompt", "") or traits})
    first = int(shots[0]["shot_number"])
    tasks = [{"id": "cast", "label": "固定角色设计", "roles": [[first, "cast"]], "reference_ids": [],
              "prompt": common + "本图仅为角色定妆，不是剧情关键帧。沿用视觉方向中的画风和质感；"
              "其中的剧情地点、天气和动作不作为定妆背景或站姿。使用中性背景和清晰均匀光线，人物外观必须清楚可辨。\n"
              + _identity_prompt(identity_cards)}]
    prior_row: dict[str, Any] = {}
    prior_entry = prior_exit = ""
    for shot in shots:
        number = int(shot["shot_number"])
        row = by_shot[number]
        entry, end = boundaries[row["entry_boundary_id"]], boundaries[row["exit_boundary_id"]]
        shared = bool(prior_exit and prior_row.get("continuity_mode") in {"match_action", "environment_reveal"})
        entry_id = prior_exit if shared else f"shot-{number:03d}-entry"
        if shared:
            next(t for t in tasks if t["id"] == entry_id)["roles"].append([number, "entry"])
        for role in (["exit"] if shared else ["entry", "exit"]):
            if role == "exit" and not row.get("use_exit_keyframe"):
                continue
            terminal = row.get("continuity_mode") == "scene_change"
            boundary = entry if role == "entry" or terminal else end
            visual = entry["frame_prompt"] if role == "entry" else (row.get("terminal_frame_prompt", "") if terminal else end["frame_prompt"])
            if not visual:
                raise ValueError(f"镜头 {number} 缺少{role}画面描述，请先完善分镜。")
            refs = ["cast"] if boundary.get("character_ids") else []
            previous = entry_id if role == "exit" else (prior_entry if prior_row.get("scene_id") == row.get("scene_id") else "")
            if previous and previous not in refs:
                refs.append(previous)
            ref_text = ("附件1是固定角色参考，只取人物身份、服装和配饰，不要照搬背景、站姿或表情。\n" if "cast" in refs else "")
            if previous:
                ref_text += f"附件{len(refs)}是连续性参考：保留场景的几何关系、光线基调和人物身份；本帧明确发生的变化除外。不要强制复制构图、站姿或可见人数；按下方这一时刻的要求绘制。\n"
            task_id = entry_id if role == "entry" else f"shot-{number:03d}-exit"
            tasks.append({"id": task_id, "label": f"镜头 {number:02d} · {'起始' if role == 'entry' else '结束'}画面",
                          "roles": [[number, role]], "reference_ids": refs,
                          "prompt": common + ref_text
                          + _shot_world_context(worlds, row["scene_id"], row.get("prop_ids", []), by_char)
                          + "\n本帧指令（决定可见人物、景别、表情、姿势、持物手、道具数量及当前损伤；只画入镜的对象，不强行展示所有资料）：\n"
                          + _storyboard_prompt({**shot, "image_prompt": visual}, boundary.get("character_ids", []), by_char,
                                               frame_role="first" if role == "entry" else "final")
                          + "\n只画这一时刻，不要提前画出后续结果或把整段动作画成多格。"})
        prior_row, prior_entry = row, entry_id
        prior_exit = f"shot-{number:03d}-exit" if row.get("use_exit_keyframe") else ""
    return tasks


def manual_image_packet(project: Path) -> dict[str, Any]:
    tasks = image_tasks(project)
    manifest = read_json(project / "production/frames.json")
    digest = plan_digest(project)
    frames = manifest.get("prepared_frames", {}) if manifest.get("plan_sha256") == digest else {}
    by_id = {}
    for task in tasks:
        shot, role = task["roles"][0]
        task["image"] = frames.get(str(shot), {}).get(role, {})
        # Match-action aliases must be backed by the very same input bytes.
        if any(frames.get(str(n), {}).get(r, {}).get("sha256") != task["image"].get("sha256") for n, r in task["roles"]):
            task["image"] = {}
        task["references"] = [{"id": ref, "label": by_id[ref]["label"], **by_id[ref]["image"]} for ref in task["reference_ids"]]
        task["ready_for_upload"] = all(ref.get("sha256") for ref in task["references"])
        task["input_sha256"] = hashlib.sha256(json.dumps({"plan": digest, "prompt": task["prompt"],
            "refs": [ref.get("sha256") for ref in task["references"]]}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        by_id[task["id"]] = task
    return {"tasks": tasks, "plan_sha256": digest, "complete": bool(tasks) and all(t["image"] for t in tasks),
            "done": sum(bool(t["image"]) for t in tasks), "total": len(tasks),
            "enabled": read_json(project / "episode_brief.json").get("image_mode") == "manual_gpt" or manifest.get("image_mode") == "manual_gpt"}


def prepare_manual_images(root: Path, slug: str, *, from_plan: bool = False) -> dict[str, Any]:
    from mythoframe.comfy_h3 import _prepared_frame_source
    project = project_dir(root, slug)
    with project_lock(project):
        if not from_plan:
            assert_no_active_run(root, slug)
        tasks = image_tasks(project)
        if not tasks:
            raise ValueError("请先生成完整剧本与分镜计划。")
        manifest = read_json(project / "production/frames.json")
        if manifest:
            save_json(project / "production/image-history" / f"{uuid.uuid4().hex}.json", manifest)
        if manifest.get("plan_sha256") != plan_digest(project):
            manifest = {"plan_sha256": plan_digest(project), "prepared_frames": {}}
        # Existing uploaded character reference can be reused without another drawing.
        first = str(tasks[0]["roles"][0][0])
        source = read_json(project / "project_bible.json").get("source", {}).get("source_images", [])
        if source and not manifest["prepared_frames"].get(first, {}).get("cast"):
            _prepared_frame_source(root, slug, source[0])
            manifest["prepared_frames"].setdefault(first, {})["cast"] = source[0]
        manifest.update(image_mode="manual_gpt", curated_inputs=True, approved=False, review={}, preparing_shot=None)
        brief = read_json(project / "episode_brief.json")
        brief["image_mode"] = "manual_gpt"
        save_json(project / "episode_brief.json", brief)
        save_json(project / "production/frames.json", manifest)
        save_json(project / "production/run.json", {"phase": "manual_images", "job_ids": []})
        return manual_image_packet(project)


def upload_manual_image(root: Path, slug: str, body: dict[str, Any], *, provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    from mythoframe.local_runtime import confined_workspace_path
    from mythoframe.uploads import stage_upload
    from mythoframe.media import inspect_media_file
    from mythoframe.renderer import find_ffmpeg
    import subprocess
    project = project_dir(root, slug)
    with project_lock(project):
        assert_project_revision(project, str(body.get("expected_revision") or ""))
        assert_no_active_run(root, slug)
        packet = manual_image_packet(project)
        if not packet["enabled"]:
            raise ValueError("请先选择网页出图模式。")
        task = next((t for t in packet["tasks"] if t["id"] == body.get("task_id")), None)
        if not task or task["input_sha256"] != body.get("input_sha256"):
            raise ValueError("提示词或参考图已改变，请刷新并使用当前任务。")
        if not task["ready_for_upload"]:
            raise ValueError("请先上传本任务所需的角色或前一张参考图。")
        image = body.get("image")
        if not isinstance(image, dict):
            raise ValueError("缺少上传图片。")
        encoded = str(image.get("data_base64") or "")
        if len(encoded) > 14 * 1024 * 1024:
            raise ValueError("图片不能超过 10 MB。")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("图片数据损坏，请重新选择文件。") from exc
        if len(data) > 10 * 1024 * 1024:
            raise ValueError("图片不能超过 10 MB。")
        staged = stage_upload(root, asset_type="storyboard", filename=str(image.get("name") or ""),
                              content_type=str(image.get("content_type") or ""), declared_length=len(data), stream=BytesIO(data))
        try:
            facts = inspect_media_file(staged.path)
            w, h = facts.get("width") or 0, facts.get("height") or 0
            if min(w, h) < 256 or max(w, h) > 8192:
                raise ValueError("无法读取图片尺寸，或尺寸不在 256–8192 像素范围内。请上传原始 PNG/JPG/WebP。")
            ffmpeg = find_ffmpeg(project)
            if not ffmpeg:
                raise ValueError("缺少 FFmpeg 图片校验工具，请完成本机工具安装后上传。")
            decoded = subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(staged.path),
                                      "-frames:v", "1", "-f", "null", "-"], capture_output=True, timeout=20)
            if decoded.returncode or decoded.stderr:
                raise ValueError("图片无法完整解码，请上传下载的原图，不要上传损坏文件。")
            dims = read_json(project / "project_bible.json").get("generation_policy", {}).get("generation_dimensions")
            if task["id"] != "cast" and dims and abs((w / h) / (dims[0] / dims[1]) - 1) > 0.04:
                raise ValueError(f"画幅不匹配：上传为 {w}×{h}，需要接近 {dims[0]}:{dims[1]}。请在 GPT 按提示词画幅重新导出，避免裁掉人物。")
            manifest = read_json(project / "production/frames.json")
            if manifest.get("plan_sha256") != packet["plan_sha256"]:
                raise ValueError("计划已变化，请重新打开网页出图任务。")
            sha = hashlib.sha256(data).hexdigest()
            destination = confined_workspace_path(root, "projects", slug, "inputs", "manual-images", f"{task['id']}-{uuid.uuid4().hex}{staged.path.suffix}")
            atomic_copy_file(staged.path, destination)
            save_json(project / "production/image-history" / f"{uuid.uuid4().hex}.json", manifest)
            frames = manifest["prepared_frames"]
            invalidated = []
            changed = {task["id"]} if sha != task["image"].get("sha256") else set()
            for later in packet["tasks"]:
                if set(later["reference_ids"]) & changed:
                    changed.add(later["id"])
                    for n, role in later["roles"]:
                        if frames.get(str(n), {}).pop(role, None):
                            invalidated.append(later["label"])
            item = {"path": destination.relative_to(project).as_posix(), "sha256": sha,
                    "origin": "manual_web_upload", "prompt_sha256": task["input_sha256"], "width": w, "height": h}
            if provenance is not None:
                item["origin"] = "local_image_tool"
                item["generation"] = provenance
            for n, role in task["roles"]:
                frames.setdefault(str(n), {})[role] = item
            manifest.update(approved=False, review={})
            save_json(project / "production/frames.json", manifest)
            return {"saved": item, "invalidated": sorted(set(invalidated)), "packet": manual_image_packet(project)}
        finally:
            staged.path.unlink(missing_ok=True)
