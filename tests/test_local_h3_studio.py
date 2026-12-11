from __future__ import annotations

import base64
import csv
import hashlib
import json
import subprocess
import threading
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from mythoframe.comfy_h3 import (
    _decoded_audio_sha256,
    _generation_tuple,
    _remux_source_audio,
    h3_api_workflow,
    h3_image_prompt,
    aligned_frame_count,
    flux_consistent_first_frame_nodes,
    local_h3_settings,
    upscale_api_workflow,
)
from mythoframe.application import accept_candidate_native_audio
from mythoframe.editing import edit_workspace_payload
from mythoframe.jobs import JobStore
from mythoframe.local_runtime import OLLAMA_MODEL, local_runtime_status
from mythoframe.local_studio import (
    _h3_prompt,
    _identity_prompt,
    _normalize_voice_lines,
    _normalize_sound_cues,
    _description_localization_task,
    _apply_description_localization,
    _ollama_plan,
    _rebind_automatic_preview_report,
    _rebind_automatic_preview_subtitle_manifest,
    _rebalance_shot_durations_for_speech,
    _required_recurring_character_names,
    _resolve_plan_id,
    _speech_seconds,
    _synthesized_location_from_scene,
    _explicit_location_terms,
    _structural_location_terms,
    _normalize_camera_instruction,
    _normalize_screen_direction,
    _validate_causal_action_contracts,
    _validate_boundary_motion_contracts,
    _rewrite_ambiguous_narration,
    _compact_narration_for_shot,
    _voice_lines_with_narration_rewrites,
    _reconcile_scene_location_conflicts,
    _storyboard_prompt,
    _validate_shared_cut_boundaries,
    _validate_story_timeline,
    create_local_production,
    enqueue_local_h3_shot_bundles,
    enqueue_local_h3_upscales,
    enqueue_local_preview,
)
from mythoframe.project import project_dir, validate_project
from mythoframe.pilot import init_pilot_project
from mythoframe.provider_runtime import ProviderRegistry
from mythoframe.release_readiness import release_readiness_payload, source_rights_cleared
from mythoframe.renderer import find_ffmpeg
from mythoframe.storage import project_revision
from mythoframe.webapp import create_server
from mythoframe.worker import LocalWorker
from tests.real_local_h3_acceptance import (
    EXPECTED_TITLE,
    ORIGINAL_SOURCE,
    _validate_lineage,
    _validate_outputs,
    _retry_interrupted,
)


class LocalH3StudioTests(TestCase):
    def test_spatial_conflict_splits_scene_into_a_new_locked_location(self) -> None:
        bridge = {
            "id": "bridge",
            "name": "石桥",
            "description": "古老石桥",
            "reference_prompt": "ancient stone bridge",
        }
        scene = {
            "id": "payoff",
            "name": "祠堂种子",
            "description": "山顶祠堂石盆与银叶树",
            "location_id": "bridge",
            "story_purpose": "visible payoff",
            "time_of_day": "storm dusk",
            "weather": "rain easing",
            "lighting": "silver glow",
            "continuity_notes": "keep shrine basin and valley fixed",
            "reference_prompt": "mountaintop shrine basin above a village",
            "negative_prompt": "bridge, gate",
        }
        worlds = {"locations": [bridge], "scenes": [scene]}
        _reconcile_scene_location_conflicts(
            worlds,
            {"payoff": scene},
            [
                {
                    "scene_id": "payoff",
                    "visual_description": "岚在祠堂种下种子",
                    "image_prompt": "mountaintop shrine",
                    "video_prompt": "the shrine tree blooms",
                    "entry_state": "inside the shrine",
                    "exit_state": "village lights glow",
                }
            ],
        )
        self.assertEqual(len(worlds["locations"]), 2)
        self.assertEqual(scene["location_id"], "payoff-location")
        self.assertIn(worlds["locations"][1]["name"], {"祠堂", "shrine"})

    def test_spatial_conflict_prefers_one_existing_matching_location(self) -> None:
        bridge = {"id": "bridge", "name": "石桥", "description": "stone bridge", "reference_prompt": "bridge"}
        shrine = {"id": "shrine", "name": "山顶祠堂", "description": "mountaintop shrine", "reference_prompt": "temple shrine"}
        scene = {"id": "payoff", "name": "payoff", "location_id": "bridge"}
        worlds = {"locations": [bridge, shrine], "scenes": [scene]}
        _reconcile_scene_location_conflicts(
            worlds,
            {"payoff": scene},
            [{"scene_id": "payoff", "visual_description": "山顶祠堂的银叶树绽放"}],
        )
        self.assertEqual(scene["location_id"], "shrine")
        self.assertEqual(len(worlds["locations"]), 2)

    def test_broad_mountain_anchor_cannot_merge_bridge_and_shrine(self) -> None:
        bridge = {
            "id": "stone-bridge",
            "name": "山顶石桥",
            "description": "连接山顶的青黑石桥",
            "reference_prompt": "mountain summit stone bridge",
        }
        scene = {
            "id": "payoff",
            "name": "山顶祠堂归位",
            "description": "山顶祠堂内的青铜莲花座",
            "location_id": "stone-bridge",
            "story_purpose": "visible payoff",
            "time_of_day": "黎明前",
            "weather": "雨停",
            "lighting": "晨光",
            "continuity_notes": "固定祠堂与莲花座",
            "reference_prompt": "mountain summit shrine interior and bronze lotus",
            "negative_prompt": "bridge",
        }
        worlds = {"locations": [bridge], "scenes": [scene]}
        _reconcile_scene_location_conflicts(
            worlds,
            {"payoff": scene},
            [{"scene_id": "payoff", "visual_description": "沈遥在山顶祠堂插入火种"}],
        )
        self.assertEqual(scene["location_id"], "payoff-location")
        self.assertEqual(_structural_location_terms("山顶青黑石桥"), {"石桥"})

    def test_motion_direction_and_exact_boundary_contracts_fail_closed(self) -> None:
        _validate_causal_action_contracts([
            {"shot_number": 1, "image_prompt": "insert the vessel; never remove it"},
            {"shot_number": 2, "image_prompt": "玻璃匣插入莲花座，不要拔出"},
        ])
        self.assertEqual(
            _normalize_screen_direction("正面", "沈遥从画面左向右奔跑"),
            "left-to-right",
        )
        with self.assertRaisesRegex(ValueError, "mutually cancelling"):
            _validate_causal_action_contracts(
                [{
                    "shot_number": 4,
                    "visual_description": "她将火种插进莲花座",
                    "image_prompt": "将玻璃匣插入并拔出",
                    "video_prompt": "gold light expands",
                    "entry_state": "手持火种",
                    "exit_state": "火种归位",
                }]
            )
        shots = [
            {
                "shot_number": 1,
                "continuity_mode": "match_action",
                "exit_state": "她抓住玻璃匣",
                "video_prompt": "locked close-up of her face",
            },
            {"shot_number": 2, "continuity_mode": "continuous", "entry_state": "她开始摆荡", "exit_state": "安全落地", "video_prompt": "she lands safely"},
        ]
        boundaries = [
            {"action_state": "起跑"},
            {"action_state": "玻璃匣已经抓回"},
            {"action_state": "安全落地"},
        ]
        with self.assertRaisesRegex(ValueError, "exact boundary states disagree"):
            _validate_boundary_motion_contracts(shots, boundaries)

    def test_compacted_pronoun_narration_rebinds_original_voice_row(self) -> None:
        rows = _voice_lines_with_narration_rewrites(
            [
                {
                    "shot_number": 3,
                    "speaker": "旁白",
                    "text": "烁尾点亮雷印，她跃过断石割断根须。",
                    "voice_style": "natural",
                }
            ],
            {3: ("烁尾点亮雷印，她跃过断石割断根须。", "烁尾点亮雷印，岚割断根须。")},
        )
        self.assertEqual(rows[0]["text"], "烁尾点亮雷印，岚割断根须。")

    def test_narration_compactor_uses_complete_semantic_sentence(self) -> None:
        shot = {
            "shot_number": 4,
            "story_beat": "payoff",
            "duration": "5s",
            "dialogue": "",
            "narration": "岚将失而复得的治愈种子种进山顶祠堂的石盆，银叶树绽放并点亮村庄。",
            "visual_description": "岚种下种子，银叶树绽放点亮村庄。",
        }
        story_arc = {"payoff": "岚在祠堂种下种子，银叶树绽放并点亮村庄。"}
        compacted = _compact_narration_for_shot(shot, story_arc, "zh-CN")
        self.assertIn(compacted, {shot["visual_description"], story_arc["payoff"]})
        self.assertIn("银叶树", compacted)
        self.assertIn("村庄", compacted)
        self.assertLessEqual(_speech_seconds(compacted), 5.25)
        self.assertTrue(compacted.endswith("。"))

    def test_mechanical_shot_repairs_preserve_identity_and_physical_motion(self) -> None:
        camera, prompt = _normalize_camera_instruction(
            "quick cut",
            "The camera cuts sharply to reveal vines. The vines keep moving.",
        )
        self.assertEqual(camera, "static locked camera; action supplies the visual reveal")
        self.assertNotIn("cuts sharply", prompt)
        self.assertIn("physically continuous", prompt)
        narration = _rewrite_ambiguous_narration(
            "烁尾点亮雷印，她跃过断石。",
            ["lan", "shuowei"],
            {
                "lan": {"id": "lan", "name": "岚", "role": "见习驭灵师", "body_type": "human"},
                "shuowei": {"id": "shuowei", "name": "烁尾", "role": "电尾狐", "body_type": "small fox"},
            },
        )
        self.assertEqual(narration, "烁尾点亮雷印，岚跃过断石。")
        self.assertEqual(_explicit_location_terms("山门石桥"), {"山门", "石桥", "桥"})
        self.assertIn("shrine", _explicit_location_terms("temple shrine above the village"))

    def test_missing_scene_location_card_is_synthesized_from_locked_facts(self) -> None:
        location = _synthesized_location_from_scene(
            {
                "name": "Temple payoff",
                "description": "A stone shrine basin above the village.",
                "story_purpose": "visible payoff",
                "time_of_day": "storm dusk",
                "weather": "rain easing",
                "lighting": "silver tree glow",
                "continuity_notes": "Keep basin, stairs, and valley fixed.",
                "reference_prompt": "stone shrine basin overlooking a village",
                "negative_prompt": "bridge, gate, new geometry",
            },
            "temple",
        )
        self.assertEqual(location["id"], "temple")
        self.assertIn("stone shrine basin", location["reference_prompt"])
        self.assertIn("basin, stairs", location["continuity_notes"])

    def test_named_companion_requires_its_own_character_lock(self) -> None:
        source = '她的伙伴是电尾狐“烁尾”，手里拿着道具“雷石”。'
        self.assertEqual(_required_recurring_character_names(source), ["烁尾"])

    def test_story_semantics_and_scene_anchor_are_fail_closed(self) -> None:
        shots = [
            {
                "shot_number": index,
                "story_beat": stage,
                "scene_id": "gate",
                "prop_ids": ["seed"],
                "character_ids": ["lead"],
                "duration": "5s",
                "dialogue": "",
                "narration": text,
                "visual_description": "山门下" if index == 1 else text,
                "image_prompt": text,
                "video_prompt": text,
                "entry_state": text,
                "exit_state": text,
            }
            for index, (stage, text) in enumerate(
                (
                    ("setup", "岚必须带种子抵达山门"),
                    ("obstacle", "荆藤卷走种子封住石桥"),
                    ("action", "烁尾点亮雷印割断荆藤"),
                    ("payoff", "岚只夺回种子"),
                ),
                start=1,
            )
        ]
        story_arc = {
            "setup": "岚必须带种子抵达山门",
            "obstacle": "荆藤卷走种子封住石桥",
            "action": "烁尾点亮雷印割断荆藤",
            "payoff": "种子在祠堂长成银叶树并点亮村庄",
        }
        with self.assertRaisesRegex(ValueError, "payoff shots"):
            _validate_story_timeline(
                shots,
                character_ids={"lead"},
                story_arc=story_arc,
                scenes={"gate": {"id": "gate", "name": "山门", "location_id": "gate-location"}},
                locations={"gate-location": {"id": "gate-location", "name": "山门"}},
            )

    def test_bilingual_plan_translates_descriptions_without_weakening_validation(self) -> None:
        shots = [
            {
                "shot_number": 1,
                "story_beat": "setup",
                "duration": "5s",
                "character_ids": ["lin_che", "han_yin"],
                "prop_ids": ["bronze_bell", "long_spear", "short_staff"],
                "visual_description": "Lin Che stands before the bronze bell; Han Yin approaches.",
                "image_prompt": "Lin Che, Han Yin, bronze bell, long spear, short staff.",
                "video_prompt": "Lin Che protects the bell while Han Yin approaches.",
                "dialogue": "",
                "narration": "",
                "entry_state": "",
                "exit_state": "",
            },
            {
                "shot_number": 2,
                "story_beat": "obstacle",
                "duration": "5s",
                "character_ids": ["lin_che", "han_yin"],
                "prop_ids": ["bronze_bell", "long_spear", "short_staff"],
                "visual_description": "Han Yin steps from the right and speaks.",
                "image_prompt": "Han Yin threatens the bronze bell with the long spear.",
                "video_prompt": "Han Yin steps closer with the long spear and threatens the bell.",
                "dialogue": "让开。",
                "narration": "",
                "entry_state": "",
                "exit_state": "",
            },
            {
                "shot_number": 3,
                "story_beat": "action",
                "duration": "5s",
                "character_ids": ["lin_che", "han_yin"],
                "prop_ids": ["bronze_bell", "long_spear", "short_staff"],
                "visual_description": "Han Yin thrusts the long spear; Lin Che deflects it upward with the short staff.",
                "image_prompt": "Han Yin attacks the bronze bell; Lin Che raises the short staff.",
                "video_prompt": "The spear thrusts right to left; Lin Che deflects the spearhead above the bell.",
                "dialogue": "",
                "narration": "",
                "entry_state": "",
                "exit_state": "",
            },
            {
                "shot_number": 4,
                "story_beat": "payoff",
                "duration": "5s",
                "character_ids": ["lin_che", "han_yin"],
                "prop_ids": ["bronze_bell", "long_spear", "short_staff"],
                "visual_description": "The bronze bell is intact; Lin Che stands before it.",
                "image_prompt": "The intact bronze bell between Lin Che and Han Yin.",
                "video_prompt": "Han Yin recovers and Lin Che blocks the bell, which remains intact.",
                "dialogue": "你过不去。",
                "narration": "",
                "entry_state": "",
                "exit_state": "",
            },
        ]
        contract = dict(
            character_ids={"lin_che", "han_yin"}, story_arc={
                "setup": "林澈必须守住铜铃，韩魇从右侧逼近。",
                "obstacle": "韩魇说让开并持长矛直刺铜铃。",
                "action": "林澈用短木杖拨开长矛，铜铃没有被碰到。",
                "payoff": "铜铃完整无损，林澈挡在铜铃前。",
            },
        )
        with self.assertRaisesRegex(ValueError, "action shots") as error:
            _validate_story_timeline(shots, **contract)
        plan = {"shots": shots, "story_arc": contract["story_arc"], "characters": []}
        prompt, schema = _description_localization_task(plan, {"language": "zh-CN"}, str(error.exception))
        self.assertNotIn(contract["story_arc"]["action"], prompt)
        self.assertEqual(schema["properties"]["shots"]["minItems"], 4)
        translated = _apply_description_localization(plan, {"shots": [
            {"shot_number": index, "visual_description": text}
            for index, text in enumerate([
                "林澈站在铜铃前，韩魇逼近。",
                "韩魇右侧向左踏近，向林澈说话，长矛威胁铜铃。",
                "韩魇长矛刺向铜铃，林澈右手短木杖向上拨开矛尖，矛尖掠过铜铃上方。",
                "韩魇收势，铜铃完整无损，林澈挡在铜铃前说话。",
            ], 1)
        ]})
        _validate_story_timeline(translated["shots"], **contract)
        for before, after in zip(shots, translated["shots"]):
            self.assertEqual({k: v for k, v in before.items() if k != "visual_description"},
                             {k: v for k, v in after.items() if k != "visual_description"})
        # Cast and props alone must never prove that the declared action occurs.
        static = {**shots[2], **{key: "Everyone stands still." for key in (
            "visual_description", "video_prompt", "image_prompt", "entry_state", "exit_state")}}
        with self.assertRaisesRegex(ValueError, "action shots"):
            _validate_story_timeline([translated["shots"][0], translated["shots"][1], static,
                                      translated["shots"][3]], **contract)
        with self.assertRaisesRegex(ValueError, "only change"):
            _apply_description_localization(plan, {"shots": [{"shot_number": 1, "visual_description": "林澈站立。", "dialogue": "改写"}]})
        with self.assertRaisesRegex(ValueError, "omitted"):
            _apply_description_localization(plan, {"shots": []})

    def test_shot_durations_rebalance_for_natural_speech(self) -> None:
        shots = [
            {"duration": duration, "dialogue": "", "narration": narration}
            for duration, narration in (
                ("5s", "雷雨中岚必须将治愈种子送上山顶祠堂"),
                ("4s", "黑色荆藤卷走种子并封住石桥"),
                ("5s", "烁尾点亮雷印，岚跃过断石割断根须"),
                ("6s", "银叶树绽放，村灯全亮"),
            )
        ]
        _rebalance_shot_durations_for_speech(shots, 20)
        durations = [float(shot["duration"].removesuffix("s")) for shot in shots]
        self.assertEqual(sum(durations), 20.0)
        for shot, duration in zip(shots, durations):
            self.assertLessEqual(_speech_seconds(shot["narration"]), duration + 0.25)

    def test_planner_id_recovery_is_unique_and_prefix_bounded(self) -> None:
        aliases = {
            "shuowei": "character-fox",
            "烁尾": "character-fox",
            "lan": "character-lead",
            "岚": "character-lead",
        }
        self.assertEqual(
            _resolve_plan_id("shuow极", aliases, "Shot character ID"),
            "character-fox",
        )
        with self.assertRaisesRegex(ValueError, "unknown identifier"):
            _resolve_plan_id("fox", aliases, "Shot character ID")
        with self.assertRaisesRegex(ValueError, "unknown identifier"):
            _resolve_plan_id(
                "shared",
                {"shared-a": "a", "shared-b": "b"},
                "Shot character ID",
            )

    def test_interrupted_local_planning_is_the_only_automatic_replay(self) -> None:
        replay_safe = SimpleNamespace(
            id="local-plan",
            state="interrupted",
            provider="local_ollama",
            kind="local:plan_and_queue",
            remote_id="",
            submission_uncertain=False,
        )
        expensive_h3 = SimpleNamespace(
            id="h3-shot",
            state="interrupted",
            provider="local_minimax_h3",
            kind="external:shot_bundle",
            remote_id="",
            submission_uncertain=False,
        )
        store = MagicMock()
        store.recover_interrupted.return_value = [replay_safe, expensive_h3]
        worker = LocalWorker(Path("workspace"), store=store)
        worker._recover_replay_safe_local_work()
        store.retry_job.assert_called_once_with("local-plan")

    def test_single_character_lock_and_environment_shot_forbid_clones(self) -> None:
        character = {
            "id": "lin-cheng",
            "name": "Lin Cheng",
            "reference_prompt": "young station attendant in a blue shirt",
            "consistency_prompt": "same oval face, black bob, blue shirt",
        }
        identity = _identity_prompt([character])
        self.assertIn("Exactly one person", identity)
        self.assertIn("no clones", identity)
        environment = _storyboard_prompt(
            {"image_prompt": "a glowing paper crane over an empty platform"},
            [],
            {"lin-cheng": character},
        )
        self.assertIn("exactly zero visible people", environment)
        self.assertIn("Do not show a human", environment)
        character_shot = _storyboard_prompt(
            {"image_prompt": "the attendant watches the crane"},
            ["lin-cheng"],
            {"lin-cheng": character},
        )
        self.assertIn("Show exactly 1 visible recurring character: Lin Cheng", character_shot)
        self.assertIn("exactly once", character_shot)

    def test_hardware_acceptance_retries_interrupted_and_disposable_enhancement_only(self) -> None:
        interrupted = SimpleNamespace(
            id="interrupted-job",
            state="interrupted",
            provider="local_minimax_h3",
            kind="external:shot_bundle",
            input={},
        )
        failed_upscale = SimpleNamespace(
            id="enhancement-job",
            state="failed",
            provider="local_minimax_h3",
            kind="external:video",
            input={"operation": "upscale"},
        )
        failed_raw = SimpleNamespace(
            id="raw-job",
            state="failed",
            provider="local_minimax_h3",
            kind="external:shot_bundle",
            input={"operation": "generate"},
        )
        retried_interrupted = SimpleNamespace(id="interrupted-job", state="queued")
        retried_upscale = SimpleNamespace(id="enhancement-job", state="queued")
        store = MagicMock()
        store.list_jobs.return_value = [interrupted, failed_upscale, failed_raw]
        store.retry_job.side_effect = [retried_interrupted, retried_upscale]
        counts: dict[str, int] = {}
        self.assertEqual(
            _retry_interrupted(store, "hardware-smoke", counts),
            [retried_interrupted, retried_upscale],
        )
        store.list_jobs.assert_called_once_with(
            project_slug="hardware-smoke",
            limit=1000,
        )
        self.assertEqual(
            [call.args[0] for call in store.retry_job.call_args_list],
            ["interrupted-job", "enhancement-job"],
        )
        self.assertEqual(counts, {"interrupted-job": 1, "enhancement-job": 1})

    def test_hardware_worker_leases_only_its_acceptance_project(self) -> None:
        store = MagicMock()
        store.lease_next_external.return_value = None
        store.lease_next.return_value = None
        worker = LocalWorker(
            Path("workspace"),
            store=store,
            project_slug="hardware-smoke",
        )
        worker.run_once()
        store.lease_next_external.assert_called_once_with(
            worker.worker_id,
            lease_seconds=worker.lease_seconds,
            project_slug="hardware-smoke",
        )
        store.lease_next.assert_called_once_with(
            worker.worker_id,
            lease_seconds=worker.lease_seconds,
            project_slug="hardware-smoke",
        )

    def test_ollama_qwen_structured_output_can_arrive_in_thinking_field(self) -> None:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "thinking": json.dumps({"shots": [1, 2, 3, 4]}),
                }
            }
        ).encode("utf-8")
        opener = MagicMock()
        opener.open.return_value = response
        with patch("mythoframe.local_studio.urllib.request.build_opener", return_value=opener):
            result = _ollama_plan("plan this", {"type": "object"})
        self.assertEqual(result, {"shots": [1, 2, 3, 4]})

    def test_automatic_preview_report_rebinds_video_and_subtitle_paths(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "projects" / "portable"
            export = project / "assets" / "exports" / "portable_preview_v001.mp4"
            export.parent.mkdir(parents=True)
            export.write_bytes(b"preview-bytes")
            source = Path(tmp) / "temporary.render.json"
            source.write_text(
                json.dumps(
                    {
                        "output": ".mythoframe/local-preview/temp.mp4",
                        "output_sha256": "stale",
                        "subtitles": {"sidecar": ".mythoframe/local-preview/temp.srt"},
                    }
                ),
                encoding="utf-8",
            )
            destination = export.with_suffix(".render.json")
            _rebind_automatic_preview_report(source, destination, export, project, "job-1")
            exported_srt = export.with_suffix(".srt")
            exported_srt.write_text("portable subtitle\n", encoding="utf-8")
            subtitle_manifest = project / "assets" / "exports" / "subtitles.manifest.json"
            subtitle_manifest.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "outputs": {
                            "srt": {
                                "path": str(Path(tmp) / "temporary.srt"),
                                "sha256": "stale",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            _rebind_automatic_preview_subtitle_manifest(project, exported_srt)
            report = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(report["output"], "assets/exports/portable_preview_v001.mp4")
            self.assertEqual(report["subtitles"]["sidecar"], "assets/exports/portable_preview_v001.srt")
            self.assertEqual(report["output_sha256"], hashlib.sha256(export.read_bytes()).hexdigest())
            manifest = json.loads(subtitle_manifest.read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["outputs"]["srt"]["path"],
                "assets/exports/portable_preview_v001.srt",
            )
            self.assertEqual(
                manifest["outputs"]["srt"]["sha256"],
                hashlib.sha256(exported_srt.read_bytes()).hexdigest(),
            )
    def test_h3_speech_tags_follow_project_language(self) -> None:
        shot = {
            "video_prompt": "A restrained close-up.",
            "camera_movement": "static",
            "framing": "close-up",
            "dialogue": "Hello.",
            "narration": "",
            "sound_effects": "room tone",
            "music": "none",
        }
        english = _h3_prompt(
            shot,
            [{"speaker": "Lead", "text": "Hello.", "voice_style": "calm"}],
            language="en-US",
        )
        chinese = _h3_prompt(
            shot,
            [{"speaker": "旁白", "text": "你好。", "voice_style": "沉稳"}],
            language="zh-CN",
        )
        self.assertTrue(
            english.startswith(
                "For the target video, at 0.00 seconds into the target video, "
                "<Picture 1> (from [Shot 1]) is fully referenced."
            )
        )
        self.assertLess(
            english.index("integrated_multimodal_description:"),
            english.index("overall_soundscape:"),
        )
        self.assertLess(
            english.index("overall_soundscape:"),
            english.index("non_diegetic_music:"),
        )
        self.assertIn("(S1), says:", english)
        self.assertIn("<d>[English] Hello.</d>", english)
        self.assertNotIn("[Chinese]", english)
        self.assertIn("<d>[Chinese] 你好。</d>", chinese)
        self.assertIn("(S1) says in an off-screen voiceover", chinese)
        self.assertIn("lips remain completely closed", chinese)

        first_last = _h3_prompt(
            {
                **shot,
                "duration_seconds": 6,
                "use_exit_keyframe": True,
            },
            [{"speaker": "旁白", "text": "你好。", "voice_style": "calm"}],
            language="zh-CN",
        )
        self.assertTrue(
            first_last.startswith(
                "How the reference pictures align with the target video — "
                "Picture 1 (from Shot 1) aligns with the 0.00-second mark"
            )
        )
        self.assertIn(
            "Picture 2 (from Shot 1) aligns with the 6.58-second mark",
            first_last,
        )

    def test_omitted_planner_voice_row_is_reconciled_with_stable_narrator_id(self) -> None:
        shots = [
            {
                "shot_number": 1,
                "dialogue": "",
                "narration": "第一句。",
                "video_prompt": "A woman enters a station.",
                "camera_movement": "pushes in slowly",
                "framing": "medium-wide framing",
                "sound_effects": "rain and footsteps",
                "music": "sparse piano at a slow tempo",
            },
            {
                "shot_number": 2,
                "dialogue": "",
                "narration": "第二句。",
                "video_prompt": "She looks up at an old clock.",
                "camera_movement": "tilts up slowly",
                "framing": "medium framing",
                "sound_effects": "clock mechanism and room tone",
                "music": "sustained low strings",
            },
        ]
        rows = _normalize_voice_lines(
            [
                {
                    "shot_number": 2,
                    "speaker": "旁白",
                    "text": "第二句。",
                    "voice_style": "warm low female voice",
                }
            ],
            shots,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["speaker"] for row in rows], ["旁白", "旁白"])
        self.assertEqual(
            [row["voice_style"] for row in rows],
            ["warm low female voice", "warm low female voice"],
        )
        first = _h3_prompt(shots[0], rows, language="zh-CN")
        second = _h3_prompt(shots[1], rows, language="zh-CN")
        self.assertIn("(S1) says in an off-screen voiceover", first)
        self.assertIn("(S1) says in an off-screen voiceover", second)
        self.assertIn("<d>[Chinese] 第二句。</d>", second)

    def test_sequence_narrator_voice_bible_overrides_per_shot_drift(self) -> None:
        rows = _normalize_voice_lines(
            [
                {
                    "shot_number": 1,
                    "speaker": "旁白",
                    "text": "第一句。",
                    "voice_style": "thin bright voice",
                }
            ],
            [{"shot_number": 1, "dialogue": "", "narration": "第一句。"}],
            narrator_voice_style="warm restrained low female voice with slight Chinese accent",
            language="zh-CN",
        )
        self.assertEqual(
            rows[0]["voice_style"],
            "warm restrained low female voice with natural native Mandarin diction",
        )

    def test_story_timeline_requires_visible_payoff_and_natural_speech_budget(self) -> None:
        shots = [
            {
                "shot_number": index,
                "story_beat": stage,
                "scene_id": "scene",
                "prop_ids": ["seed"],
                "character_ids": ["lead"],
                "duration": "5s",
                "dialogue": "",
                "narration": "短句。",
            }
            for index, stage in enumerate(("setup", "obstacle", "action", "action"), start=1)
        ]
        contract = {
            "character_ids": {"lead"},
        }
        with self.assertRaisesRegex(ValueError, "setup -> obstacle -> action -> payoff"):
            _validate_story_timeline(shots, **contract)
        shots[-1]["story_beat"] = "payoff"
        shots[-1]["narration"] = "这是一段明显长到无法在五秒内自然说完并且必然会听起来像机器人加速播放的旁白。"
        with self.assertRaisesRegex(ValueError, "robotic rushing"):
            _validate_story_timeline(shots, **contract)

    def test_missing_ambience_uses_sequence_bed_not_shot_effects(self) -> None:
        cues = _normalize_sound_cues(
            [{"shot_number": 1, "cue_type": "sfx", "description": "vine snap"}],
            [{"shot_number": 1, "sound_effects": "vine snap"}],
            ambience_bed="continuous natural rain",
        )
        ambience = next(row for row in cues if row["cue_type"] == "ambience")
        self.assertEqual(ambience["description"], "continuous natural rain")

    def test_shared_cut_boundary_requires_exact_contract_and_pixels(self) -> None:
        with TemporaryDirectory() as temp:
            project = Path(temp)
            left = project / "left.png"
            right = project / "right.png"
            left.write_bytes(b"same deterministic image")
            right.write_bytes(left.read_bytes())
            common = {
                "world_prompt_sha256": "world",
                "world_seed": 31,
            }
            candidates = [
                {
                    "asset_type": "storyboard",
                    "shot_number": 1,
                    "label": "exit_keyframe",
                    "path": left.name,
                    "provenance": {
                        "settings": {
                            **common,
                            "exit_boundary_id": "boundary-001",
                            "last_frame_prompt_sha256": "prompt",
                            "last_frame_seed": 17,
                        }
                    },
                },
                {
                    "asset_type": "storyboard",
                    "shot_number": 2,
                    "label": "entry_keyframe",
                    "path": right.name,
                    "provenance": {
                        "settings": {
                            **common,
                            "entry_boundary_id": "boundary-001",
                            "storyboard_prompt_sha256": "prompt",
                            "storyboard_seed": 17,
                        }
                    },
                },
            ]
            _validate_shared_cut_boundaries(project, candidates, [1, 2])
            # A deliberate in-shot environment reveal changes the world, but
            # must still arrive at the exact next frame (not a loose match).
            candidates[0]["provenance"]["settings"]["continuity_mode"] = "environment_reveal"
            candidates[1]["provenance"]["settings"].update(world_prompt_sha256="sea", world_seed=42)
            _validate_shared_cut_boundaries(project, candidates, [1, 2])
            candidates[1]["provenance"]["settings"]["storyboard_prompt_sha256"] = "different prompt"
            with self.assertRaises(RuntimeError):
                _validate_shared_cut_boundaries(project, candidates, [1, 2])
            candidates[1]["provenance"]["settings"]["storyboard_prompt_sha256"] = "prompt"
            right.write_bytes(b"different regenerated pixels")
            with self.assertRaisesRegex(RuntimeError, "regenerated different pixels"):
                _validate_shared_cut_boundaries(project, candidates, [1, 2])

    def test_dialogue_requires_speakers_and_preserves_multiple_turns(self) -> None:
        shot = {
            "shot_number": 1,
            "dialogue": "早上好。你好。",
            "narration": "",
        }
        with self.assertRaisesRegex(ValueError, "no speaker-attributed voice line"):
            _normalize_voice_lines([], [shot])
        rows = _normalize_voice_lines(
            [
                {
                    "shot_number": 1,
                    "speaker": "甲",
                    "text": "早上好。",
                    "voice_style": "clear young male voice",
                },
                {
                    "shot_number": 1,
                    "speaker": "乙",
                    "text": "你好。",
                    "voice_style": "warm young female voice",
                },
            ],
            [shot],
        )
        self.assertEqual([(row["speaker"], row["text"]) for row in rows], [("甲", "早上好。"), ("乙", "你好。")])
        mismatched = [{**row} for row in rows]
        mismatched[1]["text"] = "再见。"
        with self.assertRaisesRegex(ValueError, "dialogue does not exactly match"):
            _normalize_voice_lines(mismatched, [shot])
        narrator_shot = {"shot_number": 1, "dialogue": "", "narration": "原文旁白。"}
        with self.assertRaisesRegex(ValueError, "narration does not exactly match"):
            _normalize_voice_lines(
                [
                    {
                        "shot_number": 1,
                        "speaker": "旁白",
                        "text": "错误旁白。",
                        "voice_style": "calm",
                    }
                ],
                [narrator_shot],
            )
        with self.assertRaisesRegex(ValueError, "shot_number must be between 1 and 1"):
            _normalize_voice_lines(
                [
                    {
                        "shot_number": 2,
                        "speaker": "甲",
                        "text": "早上好。",
                        "voice_style": "calm",
                    }
                ],
                [shot],
            )

    def test_real_acceptance_requires_exact_h3_native_audio_and_encoded_fps(self) -> None:
        plan = SimpleNamespace(
            id="plan",
            kind="local:plan_and_queue",
            provider="local_ollama",
            model="qwen3-vl:8b",
            stage="local_plan",
            state="succeeded",
            shot_number=None,
            input={
                "title": EXPECTED_TITLE,
                "source_text": ORIGINAL_SOURCE,
                "target_seconds": 20,
                "aspect_ratio": "16:9",
                "language": "zh-CN",
                "rights_basis": "original",
                "generation_profile": "balanced",
                "studio_version": 2,
            },
            output={},
        )
        bundles = [
            SimpleNamespace(
                id=f"bundle-{shot}",
                kind="external:shot_bundle",
                provider="local_minimax_h3",
                model="MiniMax-H3-Base-FL2VA-INT8",
                stage="shot_bundle",
                state="succeeded",
                shot_number=shot,
                input={
                    "generation_profile": "balanced",
                    "width": 960,
                    "height": 544,
                    "character_ids": [] if shot == 1 else ["lin-cheng"],
                    "use_identity_reference": shot != 1,
                    "storyboard_prompt": (
                        "This shot contains exactly zero visible people."
                        if shot == 1
                        else "Show exactly 1 visible person: Lin Cheng. no twins, clones, duplicate views."
                    ),
                    "identity_prompt": "Exactly one person; no clones.",
                },
                output={},
            )
            for shot in range(1, 5)
        ]
        upscales = [
            SimpleNamespace(
                id=f"upscale-{shot}",
                kind="external:video",
                provider="local_minimax_h3",
                model="RealESRGAN_x2plus.pth",
                stage="video",
                state="succeeded",
                shot_number=shot,
                input={
                    "operation": "upscale",
                    "source_job_id": bundles[shot - 1].id,
                    "depends_on_job_ids": [bundles[shot - 1].id],
                    "source_width": 960,
                    "source_height": 544,
                    "output_width": 1920,
                    "output_height": 1080,
                    "upscale_model": "RealESRGAN_x2plus.pth",
                },
                output={},
            )
            for shot in range(1, 5)
        ]
        preview = SimpleNamespace(
            id="preview",
            kind="local:assemble_preview",
            provider="local_minimax_h3",
            model="ffmpeg-h3-upscaled-preview-v2",
            stage="automatic_preview",
            state="succeeded",
            shot_number=None,
            input={
                "media_job_ids": [job.id for job in [*bundles, *upscales]],
                "source_job_ids": [job.id for job in bundles],
                "delivery_job_ids": [job.id for job in upscales],
            },
            output={
                "preview_path": "assets/exports/automatic_preview.mp4",
                "subtitles": "assets/exports/automatic_preview.srt",
                "render_report": "assets/exports/automatic_preview.render.json",
            },
        )
        jobs = [plan, *bundles, *upscales, preview]
        _validate_lineage(jobs)
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            video = project / preview.output["preview_path"]
            subtitles = project / preview.output["subtitles"]
            report_path = project / preview.output["render_report"]
            video.parent.mkdir(parents=True)
            video.write_bytes(b"video")
            subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
            candidates = []
            for shot, (raw_job, enhanced_job) in enumerate(zip(bundles, upscales), start=1):
                raw_path = project / "assets" / "video" / f"shot-{shot}-raw.mp4"
                enhanced_path = project / "assets" / "video" / f"shot-{shot}-enhanced.mp4"
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                raw_path.write_bytes(f"raw-{shot}".encode())
                enhanced_path.write_bytes(f"enhanced-{shot}".encode())
                candidates.extend(
                    [
                        {
                            "candidate_id": f"raw-{shot}",
                            "asset_type": "video_clip",
                            "path": raw_path.relative_to(project).as_posix(),
                            "label": "raw_h3_master",
                            "provenance": {
                                "job_id": raw_job.id,
                                "settings": {
                                    "character_ids": raw_job.input["character_ids"],
                                    "use_identity_reference": raw_job.input["use_identity_reference"],
                                },
                            },
                        },
                        {
                            "candidate_id": f"enhanced-{shot}",
                            "asset_type": "video_clip",
                            "path": enhanced_path.relative_to(project).as_posix(),
                            "label": "ai_upscaled_delivery",
                            "provenance": {
                                "job_id": enhanced_job.id,
                                "settings": {
                                    "source_job_id": raw_job.id,
                                    "upscale_model": "RealESRGAN_x2plus.pth",
                                    "workflow_sha256": "frozen-workflow",
                                    "native_audio_passthrough": True,
                                    "character_ids": raw_job.input["character_ids"],
                                    "use_identity_reference": raw_job.input["use_identity_reference"],
                                },
                            },
                        },
                    ]
                )
            (project / "asset_manifest.json").write_text(
                json.dumps({"version": 2, "candidates": candidates}),
                encoding="utf-8",
            )
            digest = hashlib.sha256(video.read_bytes()).hexdigest()
            report = {
                "status": "complete",
                "output": video.relative_to(project).as_posix(),
                "output_sha256": digest,
                "settings": {
                    "width": 1920,
                    "height": 1080,
                    "frame_rate": 24,
                    "subtitle_mode": "sidecar",
                },
                "timeline": {"clip_count": 4, "planned_duration_seconds": 20.0},
                "clips": [
                    {"native_audio_mapped": True, "source": {"has_audio": True}}
                    for _ in range(4)
                ],
                "subtitles": {"sidecar": subtitles.relative_to(project).as_posix()},
                "automatic_preview": {"source_job_id": preview.id},
            }
            report_path.write_text(json.dumps(report), encoding="utf-8")
            subtitle_manifest_path = project / "assets" / "exports" / "subtitles.manifest.json"
            subtitle_manifest_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "outputs": {
                            "srt": {
                                "path": subtitles.relative_to(project).as_posix(),
                                "sha256": hashlib.sha256(subtitles.read_bytes()).hexdigest(),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            facts = {
                "sha256": digest,
                "duration_seconds": 20.0,
                "width": 1920,
                "height": 1080,
                "has_audio": True,
                "frame_rate": 24.0,
                "audio_sample_rate": 32000,
                "audio_channels": 2,
            }
            def inspect(path: Path, **_kwargs: object) -> dict[str, object]:
                return {
                    **facts,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "width": 960 if "-raw" in path.name else 1920,
                    "height": 544 if "-raw" in path.name else 1080,
                }
            with (
                patch("tests.real_local_h3_acceptance.inspect_media_file", side_effect=inspect),
                patch("tests.real_local_h3_acceptance._decoded_audio_sha256", return_value="same"),
            ):
                result = _validate_outputs(project, jobs)
            self.assertEqual(result["frame_rate"], 24.0)
            subtitle_manifest = json.loads(subtitle_manifest_path.read_text(encoding="utf-8"))
            subtitle_manifest["outputs"]["srt"]["path"] = ".mythoframe/local-preview/stale.srt"
            subtitle_manifest_path.write_text(json.dumps(subtitle_manifest), encoding="utf-8")
            with (
                patch("tests.real_local_h3_acceptance.inspect_media_file", side_effect=inspect),
                patch("tests.real_local_h3_acceptance._decoded_audio_sha256", return_value="same"),
            ):
                with self.assertRaisesRegex(RuntimeError, "Subtitle manifest"):
                    _validate_outputs(project, jobs)
            subtitle_manifest["outputs"]["srt"]["path"] = subtitles.relative_to(project).as_posix()
            subtitle_manifest_path.write_text(json.dumps(subtitle_manifest), encoding="utf-8")
            report["clips"][2]["source"]["has_audio"] = False
            report_path.write_text(json.dumps(report), encoding="utf-8")
            with patch("tests.real_local_h3_acceptance.inspect_media_file", return_value=facts):
                with self.assertRaisesRegex(RuntimeError, "Every H3 source clip"):
                    _validate_outputs(project, jobs)
            report["clips"][2]["source"]["has_audio"] = True
            report_path.write_text(json.dumps(report), encoding="utf-8")
            with patch(
                "tests.real_local_h3_acceptance.inspect_media_file",
                return_value={**facts, "frame_rate": 30.0},
            ):
                with self.assertRaisesRegex(RuntimeError, "not encoded 24 fps"):
                    _validate_outputs(project, jobs)
    def test_h3_workflow_uses_native_audio_and_h3_frame_grid(self) -> None:
        self.assertEqual(aligned_frame_count(5), 124)
        workflow = h3_api_workflow(
            prompt="camera moves",
            width=1344,
            height=768,
            length=124,
            seed=42,
            filename_prefix="mythoframe/pilot/shot_001/take",
        )
        self.assertEqual(workflow["104"]["class_type"], "MiniMaxH3ImageToVideo")
        self.assertEqual(workflow["104"]["inputs"]["length"], 124)
        self.assertEqual(workflow["23"]["class_type"], "VAEDecodeAudio")
        self.assertEqual(workflow["91"]["inputs"]["audio"], ["23", 0])
        self.assertEqual(workflow["91"]["inputs"]["fps"], 24.0)
        self.assertEqual(workflow["92"]["inputs"]["codec"], "auto")
        self.assertTrue(
            h3_image_prompt("rainy alley").startswith(
                "For the target video, at 0.00 seconds into the target video, <Picture 1>"
            )
        )
        fl2va_prompt = h3_image_prompt(
            "For the target video, at 0.00 seconds into the target video, "
            "<Picture 1> (from [Shot 1]) is fully referenced.\n\n"
            "integrated_multimodal_description: [Shot 1] insert the ember",
            has_last_frame=True,
            frame_count=158,
        )
        self.assertTrue(fl2va_prompt.startswith("How the reference pictures align"))
        self.assertIn("6.58-second mark", fl2va_prompt)
        self.assertNotIn("<Picture 1>", fl2va_prompt)
        self.assertEqual(fl2va_prompt.count("integrated_multimodal_description:"), 1)
        self.assertEqual(
            _generation_tuple("turbo", 960, 544, 1920, 1080),
            ("turbo", "16:9"),
        )
        turbo = h3_api_workflow(
            prompt="camera moves",
            width=960,
            height=544,
            length=124,
            seed=42,
            filename_prefix="mythoframe/pilot/shot_001/turbo",
            steps=8,
            sampler="euler",
            turbo_lora="minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
            sigma_shift_video=12.0,
            sigma_shift_audio=3.0,
        )
        self.assertEqual(turbo["122"]["class_type"], "LoraLoaderModelOnly")
        self.assertEqual(turbo["123"]["class_type"], "MiniMaxH3SigmaShift")
        self.assertEqual(turbo["16"]["inputs"]["model"], ["123", 0])
        self.assertEqual(turbo["9"]["inputs"]["steps"], 8)
        self.assertEqual(turbo["17"]["inputs"]["sampler_name"], "euler")

        boundary = flux_consistent_first_frame_nodes(
            identity_prompt="one locked hero",
            storyboard_prompt="entry frame",
            width=1344,
            height=768,
            h3_width=960,
            h3_height=544,
            identity_seed=1,
            shot_seed=2,
            filename_prefix="mythoframe/pilot/shot_001",
            save_character_reference=True,
            last_frame_prompt="exit frame",
            world_prompt="one locked world with no people",
            last_frame_seed=3,
            world_seed=4,
        )
        self.assertEqual(boundary["261"]["class_type"], "ReferenceLatent")
        self.assertEqual(boundary["254"]["inputs"]["width"], 960)
        self.assertEqual(boundary["292"]["class_type"], "SaveImage")

    def test_balanced_upscale_is_a_separate_strict_video_only_graph(self) -> None:
        self.assertEqual(
            _generation_tuple("balanced", 960, 544, 1920, 1080),
            ("balanced", "16:9"),
        )
        with self.assertRaises(ValueError):
            _generation_tuple("balanced", 960, 544, 1080, 1920)
        workflow = upscale_api_workflow(
            input_name="raw.mp4",
            upscale_model="RealESRGAN_x2plus.pth",
            output_width=1920,
            output_height=1080,
            filename_prefix="mythoframe/pilot/shot_001/enhanced",
        )
        self.assertEqual(workflow["80"]["class_type"], "LoadVideo")
        self.assertEqual(workflow["94"]["class_type"], "ImageUpscaleWithModel")
        self.assertEqual(workflow["95"]["inputs"]["width"], 1920)
        self.assertEqual(workflow["95"]["inputs"]["height"], 1080)
        self.assertNotIn("audio", workflow["91"]["inputs"])
        self.assertEqual(workflow["91"]["inputs"]["fps"], ["81", 2])

    def test_audio_remux_keeps_the_complete_native_stream_when_video_is_fractionally_shorter(self) -> None:
        ffmpeg = find_ffmpeg(Path.cwd() / "projects" / "ffmpeg-probe")
        if not ffmpeg:
            self.skipTest("FFmpeg is unavailable")
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            raw = project / "raw.mp4"
            enhanced = project / "enhanced.mp4"
            raw_command = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=96x54:rate=24:duration=5.166667",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=32000:duration=5.167",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(raw),
            ]
            video_command = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=192x108:rate=24:duration=5.166667",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(enhanced),
            ]
            subprocess.run(raw_command, check=True, timeout=30)
            subprocess.run(video_command, check=True, timeout=30)
            with patch("mythoframe.renderer.find_ffmpeg", return_value=ffmpeg):
                remuxed = _remux_source_audio(project, enhanced, raw)
                self.assertEqual(
                    _decoded_audio_sha256(project, raw),
                    _decoded_audio_sha256(project, remuxed),
                )

    def test_provider_is_local_free_serial_and_registered(self) -> None:
        with TemporaryDirectory() as tmp:
            settings = local_h3_settings()
            self.assertEqual(settings.mode, "local")
            self.assertFalse(settings.paid)
            self.assertEqual(settings.max_concurrency, 1)
            provider = ProviderRegistry(Path(tmp)).external("local_minimax_h3")
            self.assertEqual(provider.settings.model, "MiniMax-H3-Base-FL2VA-INT8")

    def test_local_h3_external_polling_uses_a_multi_second_backoff(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            job = store.create_job(
                project_slug="pilot",
                kind="external:shot_bundle",
                provider="local_minimax_h3",
                input={},
                idempotency_key="poll-backoff",
            )
            leased = store.lease_next("worker")
            waiting = store.transition(
                leased.id,
                "waiting_external",
                worker_id="worker",
                remote_id="abc-123",
                event_type="submitted",
            )
            worker = LocalWorker(root, poll_seconds=0.35)
            self.assertEqual(worker._next_loop_delay(waiting), 5.0)

    def test_automatic_preview_waits_for_every_frozen_media_job_even_after_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            media = [
                store.create_job(
                    project_slug="pilot",
                    kind="external:shot_bundle",
                    provider="local_minimax_h3",
                    input={"shot": shot},
                    idempotency_key=f"local-media-{shot}",
                    max_concurrency=1,
                )
                for shot in (1, 2)
            ]
            preview = enqueue_local_preview(root, "pilot", media)

            first = store.lease_next("worker")
            self.assertEqual(first.id, media[0].id)
            store.transition(first.id, "failed", worker_id="worker", event_type="test_failed")
            second = store.lease_next("worker")
            self.assertEqual(second.id, media[1].id)
            store.transition(second.id, "succeeded", worker_id="worker", event_type="test_succeeded")
            self.assertIsNone(store.lease_next("worker"))

            store.retry_job(first.id)
            retried = store.lease_next("worker")
            self.assertEqual(retried.id, first.id)
            store.transition(retried.id, "succeeded", worker_id="worker", event_type="test_succeeded")
            self.assertEqual(store.lease_next("worker").id, preview.id)

    def test_enhancement_job_cannot_lease_before_raw_h3_source_succeeds(self) -> None:
        with TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            raw = store.create_job(
                project_slug="pilot",
                kind="external:shot_bundle",
                provider="local_minimax_h3",
                input={"stage": "shot_bundle"},
                idempotency_key="raw-h3",
                max_concurrency=1,
            )
            enhanced = store.create_job(
                project_slug="pilot",
                kind="external:video",
                provider="local_minimax_h3",
                input={
                    "stage": "video",
                    "operation": "upscale",
                    "depends_on_job_ids": [raw.id],
                },
                idempotency_key="enhance-h3",
                max_concurrency=1,
            )
            leased = store.lease_next("worker")
            self.assertEqual(leased.id, raw.id)
            store.transition(raw.id, "failed", worker_id="worker", event_type="test_failed")
            self.assertIsNone(store.lease_next("worker"))
            store.retry_job(raw.id)
            leased = store.lease_next("worker")
            store.transition(leased.id, "succeeded", worker_id="worker", event_type="test_succeeded")
            self.assertEqual(store.lease_next("worker").id, enhanced.id)

    def test_explicit_retry_replaces_a_proven_missing_local_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create_job(
                project_slug="pilot",
                kind="external:shot_bundle",
                provider="local_minimax_h3",
                input={"stage": "shot_bundle"},
                idempotency_key="local-missing-prompt",
                max_concurrency=1,
            )
            leased = store.lease_next("worker")
            store.transition(
                leased.id,
                "waiting_external",
                worker_id="worker",
                event_type="test_submitted",
                remote_id="lost-prompt",
            )
            store.transition(
                leased.id,
                "failed",
                event_type="test_missing",
                error=(
                    "The H3 prompt is absent from complete history and the live queue. "
                    "Automatic replay is blocked to prevent duplicate compute."
                ),
            )
            prior = store.get_job(job.id)
            retried = store.retry_job(job.id)
            self.assertEqual(retried.state, "queued")
            self.assertEqual(retried.remote_id, "")
            self.assertNotEqual(retried.idempotency_key, prior.idempotency_key)
            self.assertIn(":explicit-retry:", retried.idempotency_key)

    def test_image_only_local_production_is_durable_and_plans_canonical_files(self) -> None:
        # Valid 1x1 RGBA PNG.
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAE/wJ/l4s6WQAAAABJRU5ErkJggg=="
        )
        beat_lines = (
            ("setup", "The traveler must find a safe passage home from Rain Station."),
            ("obstacle", "The last train vanishes into the Rain Station storm."),
            ("action", "A glowing paper crane leads her across Rain Station."),
            ("payoff", "The crane reveals a lit safe passage home from Rain Station."),
        )
        plan = {
            "logline": "A stranded traveler follows a paper crane to safety.",
            "story_arc": {
                "setup": "The traveler must find a safe passage home from an empty station.",
                "obstacle": "The last train has vanished into the storm.",
                "action": "A glowing paper crane leads her across the platform.",
                "payoff": "The crane reveals a lit safe passage home.",
            },
            "adaptation": "A compact adaptation.",
            "script": "Shot one. Shot two. Shot three. Shot four.",
            "characters": [
                {
                    "id": "洛尘",
                    "name": "洛尘",
                    "role": "lead",
                    "age_range": "young adult",
                    "body_type": "lean",
                    "face": "angular oval face, straight brows, dark eyes",
                    "hair": "long black hair tied high",
                    "costume": "black modern coat with muted bronze trim",
                    "personality": "calm",
                    "reference_prompt": "full body cast sheet, angular oval face, straight brows, dark eyes, long black hair tied high, black coat",
                    "consistency_prompt": "same angular oval face, straight brows, dark eyes, high tied black hair, black coat with bronze trim",
                }
            ],
            "locations": [
                {
                    "id": "rain-station", "name": "Rain Station", "description": "One rain-soaked station platform.",
                    "geography": "single straight platform", "architecture": "dark concrete canopy", "time_of_day": "night",
                    "weather": "steady rain", "lighting": "cool lamps", "atmosphere": "quiet tension", "scale": "human scale",
                    "palette": ["blue", "charcoal"], "set_dressing": ["platform", "rain"],
                    "continuity_notes": "Keep canopy, track side, rain, and lamps fixed.",
                    "reference_prompt": "empty rain station at night, fixed concrete canopy and cool lamps",
                    "negative_prompt": "daylight, new architecture, people, text",
                }
            ],
            "scenes": [
                {
                    "id": "platform", "name": "Platform", "description": "Four causal beats on one platform.",
                    "location_id": "rain-station", "story_purpose": "complete the compact test", "time_of_day": "night",
                    "weather": "steady rain", "lighting": "cool lamps", "cast_character_ids": ["character-1"],
                    "prop_ids": ["治愈之种"], "shot_numbers": [1, 4],
                    "continuity_notes": "Keep track side and travel direction stable.", "reference_prompt": "",
                    "negative_prompt": "new location, reversed platform, crowd",
                },
                {
                    "id": "passage", "name": "Safe Passage", "description": "The revealed route beyond the platform.",
                    "location_id": "rain-station", "story_purpose": "show the causal action and payoff", "time_of_day": "night",
                    "weather": "steady rain", "lighting": "cool lamps", "cast_character_ids": ["character-1"],
                    "prop_ids": ["治愈之种"], "shot_numbers": [2],
                    "continuity_notes": "Keep the passage direction and rain stable.", "reference_prompt": "",
                    "negative_prompt": "new architecture, reversed route, crowd",
                }
            ],
            "props": [
                {
                    "id": "治愈之种", "name": "治愈之种", "description": "A small luminous healing seed.",
                    "appearance": "silver seed with a blue inner glow", "scale": "held between two fingers",
                    "condition": "intact", "handling_notes": "carried carefully in one hand",
                    "materials": ["silver shell", "blue light"], "palette": ["silver", "blue"],
                    "owner_character_ids": [], "continuity_notes": "Keep the same shape, size, and glow.",
                    "reference_prompt": "one small silver healing seed with a blue inner glow",
                    "negative_prompt": "different seed, changed color, duplicate seed",
                }
            ],
            "boundaries": [
                {
                    "boundary_number": str(index + 1), "scene_id": ("platform" if index == 0 else "passage"), "frame_prompt": f"rain platform boundary {index}",
                    "action_state": f"boundary state {index}",
                    "characters_present": (["character-1"] if index == 1 else []),
                    "prop_ids": ["治愈之种"], "screen_direction": "left to right",
                }
                for index in range(5)
            ],
            "narrator_voice_style": "natural calm male",
            "global_ambience_bed": "continuous steady station rain",
            "global_music_motif": "one restrained low-string motif",
            "shots": [
                {
                    "camera_movement": "slow dolly",
                    "framing": "medium",
                    "visual_description": beat_text,
                    "image_prompt": f"cinematic {beat_text}",
                    "video_prompt": f"subject walks while rain moves; {beat_text}; reaches boundary state {index}",
                    "dialogue": "",
                    "narration": f"第{index}幕。",
                    "music": "low restrained strings",
                    "sound_effects": "natural rain and footsteps",
                    "story_beat": stage,
                    "scene_id": "platform" if index == 1 else "passage",
                    "duration_seconds": 5,
                    "continuity_mode": "match_action" if index == 3 else "continuous",
                    "transition_out": ("fade" if index == 2 else "cut"),
                    "screen_direction": "left to right",
                    "camera_axis": "track side",
                    "entry_state": f"boundary state {index - 1}",
                    "exit_state": f"boundary state {index}",
                    "prop_ids": ["治愈之种"],
                    "characters_present": ["character-1"] if index == 2 else [],
                }
                for index, (stage, beat_text) in enumerate(beat_lines, start=1)
            ],
            "voice_lines": [
                {"shot_number": index, "speaker": "旁白", "text": f"第{index}幕。", "voice_style": "natural calm male"}
                for index in range(1, 5)
            ],
            "sound_cues": [
                {"shot_number": index, "cue_type": "ambience", "description": "natural rain", "timing": "full shot"}
                for index in range(1, 5)
            ],
        }
        plan["props"].append(
            {
                "id": "decorative-ticket",
                "name": "Decorative ticket",
                "description": "An unused decorative ticket invented by the planner.",
                "appearance": "small paper ticket",
                "scale": "palm sized",
                "condition": "unused",
                "handling_notes": "background inventory only",
                "materials": ["paper"],
                "palette": ["gray"],
                "owner_character_ids": [],
                "continuity_notes": "not part of the causal action",
                "reference_prompt": "one gray paper ticket",
                "negative_prompt": "text, logo",
            }
        )
        invalid_plan = json.loads(json.dumps(plan))
        invalid_plan["shots"][0]["scene_id"] = "missing-scene"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            created = create_local_production(
                root,
                title="Image pilot",
                slug="image-pilot",
                source_text="",
                source_images=[
                    {
                        "name": "reference.png",
                        "content_type": "image/png",
                        "data_base64": base64.b64encode(png).decode("ascii"),
                    }
                ],
                target_seconds=20,
                aspect_ratio="1:1",
                rights_basis="authorized_user_material",
                auto_queue_video=True,
            )
            stored = created["project_path"] / "inputs" / "source_material" / "material-01.png"
            self.assertEqual(stored.read_bytes(), png)
            job = JobStore(root).get_job(created["job"].id)
            self.assertEqual(job.model, OLLAMA_MODEL)
            self.assertNotIn("data_base64", json.dumps(job.input))
            self.assertEqual(job.input["source_images"][0]["path"], "inputs/source_material/material-01.png")
            from mythoframe.local_studio import _normalize_plan
            for transition in ("cut", "fade"):
                with self.subTest(scene_change_transition=transition):
                    crossing = json.loads(json.dumps(plan))
                    crossing["scenes"][1]["time_of_day"] = "dawn"
                    crossing["shots"][0]["transition_out"] = transition
                    normalized = _normalize_plan(crossing, job.input, 4)
                    self.assertEqual(normalized["shots"][0]["continuity_mode"], "scene_change")
                    self.assertEqual(normalized["shots"][0]["transition_out"], transition)
            with self.assertRaises(PermissionError):
                enqueue_local_h3_shot_bundles(root, "image-pilot")

            with (
                patch("mythoframe.local_studio.require_ollama_model"),
                patch(
                    "mythoframe.local_studio._ollama_plan",
                    side_effect=[invalid_plan, plan],
                ) as planner,
            ):
                finished = LocalWorker(root, worker_id="local-test").run_once()
            self.assertEqual(finished.state, "succeeded", finished.error)
            self.assertEqual(finished.output["planner_repair_count"], 1)
            self.assertEqual(planner.call_count, 2)
            self.assertTrue(planner.call_args_list[0].kwargs["source_images"])
            self.assertIn("missing-scene", planner.call_args_list[1].args[0])
            project = project_dir(root, "image-pilot")
            self.assertEqual(validate_project(project), [])
            self.assertTrue(source_rights_cleared(project))
            self.assertTrue((project / "script.md").read_text(encoding="utf-8").strip())
            source_brief = (project / "source_brief.md").read_text(encoding="utf-8")
            self.assertIn("## Story clarity contract", source_brief)
            self.assertIn(plan["story_arc"]["payoff"], source_brief)
            characters = json.loads((project / "characters.json").read_text(encoding="utf-8"))
            self.assertEqual(characters["characters"][0]["id"], "character-1")
            queued = JobStore(root).list_jobs(project_slug="image-pilot")
            media_jobs = [job for job in queued if job.kind == "external:shot_bundle"]
            upscale_jobs = [
                job
                for job in queued
                if job.kind == "external:video" and job.input.get("operation") == "upscale"
            ]
            preview_jobs = [job for job in queued if job.kind == "local:assemble_preview"]
            self.assertEqual(len(media_jobs), 4)
            self.assertEqual(len(upscale_jobs), 4)
            self.assertEqual([job.shot_number for job in sorted(media_jobs, key=lambda item: item.shot_number or 0)], [1, 2, 3, 4])
            self.assertEqual(len(preview_jobs), 1)
            by_shot = {job.shot_number: job for job in media_jobs}
            self.assertFalse(by_shot[1].input["use_identity_reference"])
            self.assertEqual(by_shot[1].input["character_ids"], [])
            self.assertTrue(by_shot[2].input["use_identity_reference"])
            self.assertEqual(by_shot[2].input["character_ids"], ["character-1"])
            self.assertEqual(
                by_shot[3].input["exit_boundary_id"],
                by_shot[4].input["entry_boundary_id"],
            )
            self.assertEqual(
                by_shot[3].input["last_frame_seed"],
                by_shot[4].input["storyboard_seed"],
            )
            self.assertTrue(by_shot[2].input["world_prompt"])
            worlds = json.loads((project / "worlds.json").read_text(encoding="utf-8"))
            self.assertEqual(len(worlds["props"]), 1)
            self.assertEqual(worlds["props"][0]["id"], "prop-1")
            self.assertEqual(worlds["scenes"][0]["prop_ids"], ["prop-1"])
            self.assertEqual(worlds["scenes"][0]["shot_numbers"], [1])
            self.assertEqual(worlds["scenes"][1]["shot_numbers"], [2, 3, 4])
            continuity = json.loads((project / "continuity_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(continuity["shots"][0]["continuity_mode"], "continuous")
            self.assertEqual(continuity["shots"][0]["transition_out"], "cut")
            self.assertTrue((project / "continuity_plan.json").is_file())
            enhanced_by_shot = {job.shot_number: job for job in upscale_jobs}
            self.assertEqual(enhanced_by_shot[1].input["character_ids"], [])
            self.assertEqual(enhanced_by_shot[2].input["character_ids"], ["character-1"])
            bible = json.loads((project / "project_bible.json").read_text(encoding="utf-8"))
            self.assertEqual(bible["story_arc"]["logline"], plan["logline"])
            self.assertEqual(bible["story_arc"]["payoff"], plan["story_arc"]["payoff"])
            self.assertEqual(
                bible["generation_policy"]["shot_cast"][1],
                {"shot_number": 2, "character_ids": ["character-1"]},
            )
            self.assertEqual(
                set(preview_jobs[0].input["media_job_ids"]),
                {job.id for job in [*media_jobs, *upscale_jobs]},
            )
            self.assertEqual(
                set(preview_jobs[0].input["source_job_ids"]),
                {job.id for job in media_jobs},
            )
            self.assertEqual(
                set(preview_jobs[0].input["delivery_job_ids"]),
                {job.id for job in upscale_jobs},
            )
            self.assertTrue(preview_jobs[0].input["human_release_review_required"])
            self.assertEqual(preview_jobs[0].provider, "local_minimax_h3")
            self.assertTrue(all(job.input["character_id"] == "shared-cast-lock" for job in media_jobs))
            self.assertEqual(media_jobs[0].input["width"], 704)
            self.assertEqual(media_jobs[0].input["height"], 704)
            self.assertEqual(upscale_jobs[0].input["output_width"], 1080)
            self.assertEqual(upscale_jobs[0].input["output_height"], 1080)
            self.assertIn(
                "assets/references/shared-cast-lock_ref_v001.png",
                (project / "image_prompts.csv").read_text(encoding="utf-8"),
            )
            self.assertNotIn(
                ",draft,",
                (project / "voice_lines.csv").read_text(encoding="utf-8"),
            )
            self.assertNotIn(
                ",draft,",
                (project / "sound_plan.csv").read_text(encoding="utf-8"),
            )

            # Canonical fallback/workbench prompts must use the same selected
            # language as the automatic queue, not the helper's default.
            from mythoframe.local_studio import _normalize_plan, _write_plan
            english_payload = dict(job.input)
            english_payload["language"] = "en-US"
            english_plan = json.loads(json.dumps(plan))
            english_plan["voice_lines"][0]["text"] = "First scene."
            english_plan["shots"][0]["narration"] = "First scene."
            english_plan = _normalize_plan(english_plan, english_payload, 4)
            _write_plan(project, english_payload, english_plan)
            canonical_video_prompts = (project / "video_prompts.csv").read_text(encoding="utf-8")
            self.assertIn("[English] First scene.", canonical_video_prompts)
            self.assertNotIn("[Chinese] First scene.", canonical_video_prompts)
            bible = json.loads((project / "project_bible.json").read_text(encoding="utf-8"))
            self.assertEqual(bible["creative_direction"]["language"], "en-US")
            self.assertNotIn("language", bible["project"])
            queued_english = enqueue_local_h3_shot_bundles(root, project.name)
            shot_one = next(item for item in queued_english if item.shot_number == 1)
            self.assertIn("[English] First scene.", shot_one.input["prompt"])
            self.assertNotIn("[Chinese] First scene.", shot_one.input["prompt"])

            # Prove the local planner's committed rows pass through the exact
            # native-audio acceptance contract instead of becoming an
            # unrepairable release blocker.
            candidates = []
            clips = []
            for shot in range(1, 5):
                relative = f"assets/video_clips/shot_{shot:03d}_clip_v001.mp4"
                video = project / relative
                video.parent.mkdir(parents=True, exist_ok=True)
                video.write_bytes(f"local-h3-native-audio-shot-{shot}".encode())
                digest = hashlib.sha256(video.read_bytes()).hexdigest()
                candidates.append(
                    {
                        "candidate_id": f"local-video-{shot}",
                        "asset_type": "video_clip",
                        "path": relative,
                        "status": "selected",
                        "shot_number": shot,
                        "provider": "local_minimax_h3",
                        "provenance": {
                            "provider_id": "local_minimax_h3",
                            "model": "MiniMax-H3-Base-FL2VA-INT8",
                            "import_method": "local_provider",
                        },
                        "sound_disposition": "unreviewed",
                        "media": {
                            "mime_type": "video/mp4",
                            "has_audio": True,
                            "duration_seconds": 5.0,
                            "sha256": digest,
                        },
                    }
                )
                clips.append(
                    {
                        "shot_number": shot,
                        "video_asset": relative,
                        "duration": "5s",
                        "include_native_audio": False,
                        "sound_disposition": "unreviewed",
                    }
                )
            (project / "asset_manifest.json").write_text(
                json.dumps({"version": 2, "candidates": candidates}, indent=2) + "\n",
                encoding="utf-8",
            )
            (project / "edit_plan.json").write_text(
                json.dumps({"timeline": {"aspect_ratio": "1:1"}, "clips": clips}) + "\n",
                encoding="utf-8",
            )
            with (project / "voice_lines.csv").open(encoding="utf-8", newline="") as handle:
                voices = list(csv.DictReader(handle))
            with (project / "sound_plan.csv").open(encoding="utf-8", newline="") as handle:
                cues = list(csv.DictReader(handle))
            for shot in range(1, 5):
                candidate = candidates[shot - 1]
                accept_candidate_native_audio(
                    root,
                    project.name,
                    str(candidate["candidate_id"]),
                    line_ids=[int(row["line_id"]) for row in voices if int(row["shot_number"]) == shot],
                    cue_ids=[row["cue_id"] for row in cues if int(row["shot_number"]) == shot],
                    watched_entire_clip=True,
                    accepted=True,
                    expected_revision=project_revision(project),
                    playback_proof={
                        "proof_version": 1,
                        "candidate_id": candidate["candidate_id"],
                        "path": candidate["path"],
                        "sha256": candidate["media"]["sha256"],
                        "project_revision": project_revision(project),
                        "duration_seconds": 5.0,
                        "playback_seconds": 5.0,
                        "playback_rate": 1.0,
                        "muted": False,
                        "volume": 1.0,
                        "ended": True,
                        "seeking_detected": False,
                        "completed_utc": "2026-08-13T00:00:00.000Z",
                        "session_id": f"localplaybacksession{shot:02d}abcdefghij",
                    },
                )
            codes = {
                item["code"]
                for item in release_readiness_payload(
                    project, technical_checks_passed=True
                )["blockers"]
            }
            self.assertNotIn("selected_voice_missing", codes)
            self.assertNotIn("native_audio_unreviewed", codes)

    def test_runtime_status_rejects_unpinned_stopped_workspace_ollama_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / ".tools" / "ollama" / "models" / "manifests" / "registry.ollama.ai" / "library" / "qwen3-vl" / "8b"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("{}", encoding="utf-8")
            status = local_runtime_status(root)
            self.assertFalse(status["models"]["ollama"]["installed"])

    def test_local_production_route_requires_rights_and_ready_stack(self) -> None:
        with TemporaryDirectory() as tmp:
            server = create_server(Path(tmp), port=0)
            server.worker.stop()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                _, session = _request(origin, "/api/session")
                headers = {"Origin": origin, "X-MythoFrame-Token": str(session["mutation_token"])}
                payload = {
                    "title": "Local pilot",
                    "slug": "local-pilot",
                    "source_text": "An original rainy-night scene.",
                    "target_seconds": 20,
                    "rights_basis": "original",
                }
                status, denied = _request(origin, "/api/local-productions", method="POST", payload=payload, headers=headers)
                self.assertEqual(status, 400, denied)
                payload["rights_confirmed"] = True
                status, missing = _request(origin, "/api/local-productions", method="POST", payload=payload, headers=headers)
                self.assertEqual(status, 409, missing)

                ready = {
                    "ready": True,
                    "offline_planning_ready": True,
                    "image_ready": True,
                    "services": {"comfy": {"installed": True}, "ollama": {"installed": True}},
                }
                with patch("mythoframe.webapp.local_runtime_status", return_value=ready):
                    status, created = _request(origin, "/api/local-productions", method="POST", payload=payload, headers=headers)
                self.assertEqual(status, 201, created)
                self.assertEqual(created["project"]["slug"], "local-pilot")
                self.assertEqual(created["job"]["provider"], "local_ollama")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_plan_only_resume_route_queues_shots_and_preview_idempotently(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_pilot_project(root, slug="resume-pilot")
            server = create_server(root, port=0)
            server.worker.stop()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            ready = {
                "ready": True,
                "image_ready": True,
                "services": {"comfy": {"installed": True}, "ollama": {"installed": True}},
            }
            try:
                _, session = _request(origin, "/api/session")
                headers = {"Origin": origin, "X-MythoFrame-Token": str(session["mutation_token"])}
                with patch("mythoframe.webapp.local_runtime_status", return_value=ready):
                    status, first = _request(
                        origin,
                        "/api/projects/resume-pilot/local-h3/jobs",
                        method="POST",
                        payload={},
                        headers=headers,
                    )
                    again_status, second = _request(
                        origin,
                        "/api/projects/resume-pilot/local-h3/jobs",
                        method="POST",
                        payload={},
                        headers=headers,
                    )
                self.assertEqual(status, 201, first)
                self.assertEqual(again_status, 201, second)
                self.assertGreater(len(first["jobs"]), 0)
                self.assertEqual(
                    [job["id"] for job in first["jobs"]],
                    [job["id"] for job in second["jobs"]],
                )
                self.assertEqual(first["preview_job_id"], second["preview_job_id"])
                preview = JobStore(root).get_job(first["preview_job_id"])
                self.assertEqual(set(preview.input["media_job_ids"]), {job["id"] for job in first["jobs"]})

                stopped_status, stopped = _request(
                    origin,
                    "/api/local-ai/stop",
                    method="POST",
                    payload={},
                    headers=headers,
                )
                self.assertEqual(stopped_status, 409, stopped)
                self.assertIn("tasks are active", stopped["error"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_edit_payload_exposes_unselected_automatic_preview_and_sidecars(self) -> None:
        with TemporaryDirectory() as tmp:
            project = init_pilot_project(Path(tmp), slug="preview-payload")
            export = project / "assets" / "exports" / "preview-payload_automatic_preview_v001.mp4"
            export.parent.mkdir(parents=True, exist_ok=True)
            export.write_bytes(b"browser-preview-fixture")
            export.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nPreview\n", encoding="utf-8")
            export.with_suffix(".render.json").write_text('{"release_grade": false}\n', encoding="utf-8")
            relative = export.relative_to(project).as_posix()
            (project / "asset_manifest.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "candidates": [
                            {
                                "candidate_id": "local-auto-preview-test",
                                "asset_type": "export",
                                "path": relative,
                                "status": "generated",
                                "label": "automatic_preview",
                                "notes": "Automatic unreviewed preview.",
                                "provider": "local_minimax_h3",
                                "provenance": {
                                    "provider_id": "local_minimax_h3",
                                    "import_method": "local_automatic_preview",
                                    "settings": {"release_grade": False, "human_review_required": True},
                                },
                            }
                        ],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            payload = edit_workspace_payload(project)
            self.assertIsNone(payload["selected_export"])
            preview = payload["automatic_preview"]
            self.assertTrue(preview["automatic_preview"])
            self.assertFalse(preview["release_grade"])
            self.assertTrue(preview["human_review_required"])
            self.assertEqual(
                {item["label"] for item in preview["sidecars"]},
                {"Subtitles", "Render report"},
            )


def _request(origin: str, path: str, *, method: str = "GET", payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(origin + path, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


if __name__ == "__main__":
    import unittest

    unittest.main()
