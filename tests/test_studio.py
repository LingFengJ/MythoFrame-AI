from __future__ import annotations

import hashlib
import json
import threading
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, MagicMock
from contextlib import ExitStack
from urllib.error import HTTPError

from mythoframe.studio import create_episode, episode_snapshot, plan_digest, generate_episode, resume_episode, save_json, enqueue_storyboards
from mythoframe.jobs import JobStore
from mythoframe.local_studio import run_local_plan, _has_explicit_goal, _normalize_voice_lines
from mythoframe.pilot import init_pilot_project
from mythoframe.release_readiness import local_generation_permitted, source_rights_cleared
from mythoframe.storage import atomic_write_text, project_revision
from mythoframe.webapp import create_server
from mythoframe.codex_director import _strict_schema
from mythoframe.comfy_h3 import ComfyH3Provider

SOURCE = "Original diagnostic scene, not a novel adaptation. A keeper stands beside a brass bell at a mountain gate. An approaching stranger reaches for the bell. The keeper stops his hand, points to the cracked rope, and gives him a safe cord instead. He pulls it and the gate opens."


class StudioTests(TestCase):
    def setUp(self):
        guard = patch("mythoframe.codex_director.require_codex_ready")
        guard.start()
        self.addCleanup(guard.stop)

    def test_natural_chinese_goal_and_annotated_narrator(self):
        self.assertTrue(_has_explicit_goal("林舟要进山门，得先拉绳唤铃。"))
        self.assertFalse(_has_explicit_goal("清晨，山门前下着雨。"))
        lines = _normalize_voice_lines([{"shot_number":1,"speaker":"旁白（画外，对观众）","text":"他得先唤铃。"}],
            [{"shot_number":1,"dialogue":"","narration":"他得先唤铃。"}])
        self.assertEqual(lines[0]["speaker"],"旁白")

    def test_collected_prepared_keyframe_preserves_original_bytes(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);project=init_pilot_project(root,slug="studio-test")
            image=project / "inputs/frame.png";image.parent.mkdir(exist_ok=True)
            image.write_bytes(b"PNG fixture including its original workflow metadata")
            frame={"path":"inputs/frame.png","sha256":hashlib.sha256(image.read_bytes()).hexdigest()}
            provider=ComfyH3Provider(root)
            left=provider._frozen_frame_artifact({"project_slug":project.name,"prepared_frames":{"exit":frame}},"exit","left-prompt")
            right=provider._frozen_frame_artifact({"project_slug":project.name,"prepared_frames":{"entry":frame}},"entry","right-prompt")
            self.assertEqual(left.read_bytes(),right.read_bytes())
            self.assertEqual(hashlib.sha256(left.read_bytes()).hexdigest(),frame["sha256"])

    def test_preflight_reuses_shared_entry_and_cancellation_blocks_auto_animation(self):
        from mythoframe.studio import run_storyboards
        for planning_model in ("offline", "gpt-6-astra", "gpt-5.6-luna", "gpt-6-luna"):
            cancel_review = planning_model != "offline"
            with self.subTest(planning_model=planning_model), TemporaryDirectory() as tmp, ExitStack() as stack:
                root=Path(tmp); project=init_pilot_project(root,slug="studio-test")
                bible={"source":{"rights_basis":"private_study","use_scope":"local_private","rights_confirmed_utc":"today"},"generation_policy":{"generation_dimensions":[768,432],"planning_model":planning_model}}
                save_json(project / "project_bible.json",bible)
                save_json(project / "characters.json",{"characters":[{"id":"keeper","name":"Keeper","reference_prompt":"woman in green","consistency_prompt":"same woman"}]})
                save_json(project / "worlds.json",{"locations":[{"id":"gate","reference_prompt":"stone gate"}],"scenes":[{"id":"scene","location_id":"gate"}],"props":[]})
                boundaries=[{"boundary_id":f"b{i}","frame_prompt":f"woman pose {i}","character_ids":["keeper"]} for i in range(3)]
                shots=[{"shot_number":i+1,"scene_id":"scene","entry_boundary_id":f"b{i}","exit_boundary_id":f"b{i+1}","use_exit_keyframe":True,"continuity_mode":"match_action" if i==0 else "continuous"} for i in range(2)]
                save_json(project / "continuity_plan.json",{"shots":shots,"boundaries":boundaries})
                atomic_write_text(project / "shot_table.csv","shot_number,image_prompt,visual_description\n1,keeper reaches,keeper reaches\n2,keeper stops,keeper stops\n")
                store=JobStore(root);job=enqueue_storyboards(root,project.name,automatic=True);store.transition(job.id,"running");job=store.get_job(job.id)
                for name in ("require_flux_models","ensure_comfy_running"):
                    stack.enter_context(patch("mythoframe.local_runtime."+name))
                provider=MagicMock();stack.enter_context(patch("mythoframe.comfy_h3.ComfyH3Provider",return_value=provider))
                def graph(**kwargs):
                    ids=["291","292"]+(["290"] if kwargs["save_character_reference"] else [])
                    return {i:{"class_type":"SaveImage","inputs":{"filename_prefix":i}} for i in ids}
                stack.enter_context(patch("mythoframe.comfy_h3.flux_consistent_first_frame_nodes",side_effect=graph))
                network=stack.enter_context(patch("mythoframe.comfy_h3._json_request",return_value={"prompt_id":"remote"}))
                history=stack.enter_context(patch("mythoframe.comfy_h3._history",return_value={"status":{"completed":True}}))
                stack.enter_context(patch("mythoframe.comfy_h3._output_descriptor",side_effect=lambda h,n,e:n))
                image=project / "inputs/test.png";image.parent.mkdir(exist_ok=True);image.write_bytes(b"same pixels plus workflow metadata")
                provider._download_output.return_value=image
                def review(*args,**kwargs):
                    store.cancel_job(job.id)
                    return {"acceptable":True,"notes":"test","defects":[]}
                director=stack.enter_context(patch("mythoframe.codex_director.direct_json",side_effect=review))
                queue=stack.enter_context(patch("mythoframe.studio.generate_episode"))
                if cancel_review:
                    with self.assertRaisesRegex(RuntimeError,"cancelled; animation was not queued"):
                        run_storyboards(root,project,job)
                else:
                    run_storyboards(root,project,job);director.assert_not_called()
                queue.assert_not_called()
                frames=json.loads((project / "production/frames.json").read_text())["prepared_frames"]
                self.assertEqual(frames["1"]["exit"],frames["2"]["entry"])
                self.assertEqual(provider._download_output.call_count,4)
                if not cancel_review:
                    # A PC restart can erase Comfy history. Complete local
                    # checkpoints remain sufficient and require no new prompt.
                    history.reset_mock();network.reset_mock();history.return_value={}
                    run_storyboards(root,project,job)
                    history.assert_not_called();network.assert_not_called()
                    # Simulate an unfinished last shot from the previous run:
                    # explicit resume reconciles absence, reuses shot 1, and
                    # submits only shot 2 instead of polling its vanished ID.
                    checkpoint=project / "inputs/studio-frames" / job.id / "shot-002.json"
                    record=json.loads(checkpoint.read_text());record.pop("frames")
                    save_json(checkpoint,record)
                    store.cancel_job(job.id);store.retry_job(job.id)
                    resumed=store.lease_next("test-resumer")
                    provider._find_remote_for_workflow.return_value=""
                    network.return_value={"prompt_id":"fresh"}
                    history.side_effect=lambda remote:{"status":{"completed":True}} if remote=="fresh" else {}
                    run_storyboards(root,project,resumed)
                    self.assertEqual(network.call_count,1)
                    self.assertEqual(network.call_args.args[:2],("POST","/prompt"))
    def test_create_preserves_source_and_provider_without_starting_video(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = create_episode(root, {"book_title": "Source test", "source_text": SOURCE, "production_mode": "plan"})
            job = JobStore(root).get_job(result["job_id"])
            self.assertEqual(job.provider, "codex_director")
            self.assertEqual(job.model, "gpt-6-luna")
            self.assertEqual(job.settings["reasoning_effort"], "max")
            self.assertFalse(job.input["auto_queue_video"])
            self.assertEqual(job.input["source_text"], SOURCE)
            snapshot = episode_snapshot(root, result["slug"])
            self.assertEqual(snapshot["brief"]["book_title"], "Source test")
            self.assertEqual(len(snapshot["jobs"]), 1)

    def test_missing_source_and_offline_automatic_fail_before_creating_project(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "actual scene"):
                create_episode(root, {"book_title": "Known book"})
            with self.assertRaisesRegex(ValueError, "Offline"):
                create_episode(root, {"source_text": SOURCE, "planner_provider": "local_ollama", "production_mode": "automatic"})
            self.assertFalse((root / "projects").exists())

    def test_creative_digest_ignores_generated_selections_not_identity(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            save_json(project / "characters.json", {"characters": [{"name": "keeper", "hair": "black", "reference_assets": []}]})
            atomic_write_text(project / "shot_table.csv", "shot_number,visual_description,review_status\n1,bell,draft\n")
            before = plan_digest(project)
            save_json(project / "characters.json", {"characters": [{"name": "keeper", "hair": "black", "reference_assets": ["assets/cast.png"]}]})
            atomic_write_text(project / "video_prompts.csv", "shot_number,selected_clip\n1,assets/video.mp4\n")
            atomic_write_text(project / "shot_table.csv", "shot_number,visual_description,review_status\n1,bell,approved\n")
            self.assertEqual(before, plan_digest(project))
            save_json(project / "characters.json", {"characters": [{"name": "keeper", "hair": "white"}]})
            self.assertNotEqual(before, plan_digest(project))

    def test_generation_rejects_stale_and_unreviewed_frames_without_queueing(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); project=init_pilot_project(root, slug="studio-test")
            with patch("mythoframe.local_studio.enqueue_local_h3_shot_bundles") as queue:
                with self.assertRaisesRegex(ValueError, "Prepare current"):
                    generate_episode(root, project.name, project_revision(project), reviewed=True)
                save_json(project / "production/frames.json", {"plan_sha256": plan_digest(project), "prepared_frames": {}})
                with self.assertRaisesRegex(ValueError, "Review the storyboard"):
                    generate_episode(root, project.name, project_revision(project), reviewed=False)
                queue.assert_not_called()

    def test_resume_reuses_completed_jobs_and_rebinds_cancelled_dependencies(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); project=init_pilot_project(root, slug="studio-test"); store=JobStore(root)
            completed=store.create_job(project_slug=project.name,kind="external:shot_bundle",provider="local_minimax_h3",input={},idempotency_key="done")
            store.transition(completed.id,"running"); store.transition(completed.id,"succeeded")
            pending=store.create_job(project_slug=project.name,kind="external:shot_bundle",provider="local_minimax_h3",input={},idempotency_key="pending")
            export=store.create_job(project_slug=project.name,kind="local:assemble_preview",provider="local_minimax_h3",input={"depends_on_job_ids":[completed.id,pending.id]},idempotency_key="export")
            for job in (pending,export): store.cancel_job(job.id)
            save_json(project / "production/run.json", {"phase":"animation","plan_sha256":plan_digest(project),"job_ids":[completed.id,pending.id,export.id],"source_job_ids":[completed.id,pending.id],"preview_job_id":export.id})
            result=resume_episode(root,project.name); ids=result["job_ids"]
            self.assertEqual(ids[0],completed.id);self.assertNotEqual(ids[1],pending.id)
            self.assertEqual(store.get_job(ids[2]).input["depends_on_job_ids"],ids[:2])
            with self.assertRaisesRegex(ValueError,"active run"): resume_episode(root,project.name)

    def test_private_study_is_not_publication_clearance(self):
        with TemporaryDirectory() as tmp:
            project=Path(tmp)
            save_json(project / "project_bible.json", {"source":{"rights_basis":"private_study","use_scope":"local_private","rights_confirmed_utc":"2026-09-07","rights_status":"unverified"}})
            self.assertTrue(local_generation_permitted(project));self.assertFalse(source_rights_cleared(project))

    def test_schema_is_strict_at_every_object_level(self):
        schema=_strict_schema({"type":"object","properties":{"shots":{"type":"array","items":{"type":"object","properties":{"description":{"type":"string"}}}}}})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["shots"]["items"]["required"],["description"])

    def test_cancelled_director_never_launches_and_old_attempt_stays_cancelled(self):
        from mythoframe.codex_director import direct_json
        from mythoframe.worker import LocalWorker
        with TemporaryDirectory() as tmp, patch("mythoframe.codex_director.subprocess.Popen") as process:
            with self.assertRaisesRegex(RuntimeError,"cancelled before launch"):
                direct_json("test",{},evidence=Path(tmp),cancelled=lambda:True)
            process.assert_not_called()
            root=Path(tmp);store=JobStore(root)
            job=store.create_job(project_slug="p",kind="local:plan_and_queue",provider="codex_director",input={},idempotency_key="one")
            store.transition(job.id,"running");job=store.get_job(job.id)
            worker=LocalWorker(root,store=store)
            self.assertFalse(worker._attempt_cancelled(job))
            store.cancel_job(job.id);store.retry_job(job.id)
            self.assertTrue(worker._attempt_cancelled(job))

    def test_resume_prevalidates_unresolved_cancellation_before_any_mutation(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); project=init_pilot_project(root,slug="studio-test");store=JobStore(root)
            first=store.create_job(project_slug=project.name,kind="external:shot_bundle",provider="local_minimax_h3",input={},idempotency_key="first")
            second=store.create_job(project_slug=project.name,kind="external:shot_bundle",provider="local_minimax_h3",input={},idempotency_key="second")
            store.cancel_job(first.id);store.cancel_job(second.id)
            store.record_cancelled_remote(second.id,remote_id="remote-uncertain")
            store.record_provider_cancel_result(second.id,error="engine unavailable")
            save_json(project / "production/run.json",{"phase":"animation","plan_sha256":plan_digest(project),"job_ids":[first.id,second.id]})
            with patch.object(JobStore,"create_job") as create,patch.object(JobStore,"retry_job") as retry:
                with self.assertRaisesRegex(ValueError,"not confirmed cancellation"):resume_episode(root,project.name)
                create.assert_not_called();retry.assert_not_called()

    def test_partial_resume_retains_cumulative_dependency_map(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);project=init_pilot_project(root,slug="studio-test");store=JobStore(root)
            source=store.create_job(project_slug=project.name,kind="external:shot_bundle",provider="local_minimax_h3",input={},idempotency_key="source")
            export=store.create_job(project_slug=project.name,kind="local:assemble_preview",provider="local_minimax_h3",input={"depends_on_job_ids":[source.id]},idempotency_key="export")
            store.cancel_job(source.id);store.cancel_job(export.id)
            save_json(project / "production/run.json",{"phase":"animation","plan_sha256":plan_digest(project),"job_ids":[source.id,export.id]})
            real_create=JobStore.create_job
            calls=[]
            def fail_second(instance,**kwargs):
                calls.append(kwargs)
                if len(calls)==2:raise OSError("injected storage failure")
                return real_create(instance,**kwargs)
            with patch.object(JobStore,"create_job",new=fail_second):
                with self.assertRaisesRegex(OSError,"injected"):resume_episode(root,project.name)
            partial=json.loads((project / "production/run.json").read_text())
            new_source=partial["job_ids"][0]
            self.assertEqual(partial["replacement_map"][source.id],new_source)
            store.cancel_job(new_source)
            final=resume_episode(root,project.name)
            final_source,final_export=final["job_ids"]
            self.assertEqual(store.get_job(final_export).input["depends_on_job_ids"],[final_source])
            self.assertNotIn(source.id,store.get_job(final_export).input["depends_on_job_ids"])

    def test_http_new_default_legacy_and_scoped_files(self):
        with TemporaryDirectory() as tmp, patch("mythoframe.worker.LocalWorker.start"):
            root=Path(tmp); project=init_pilot_project(root,slug="studio-test")
            atomic_write_text(project / "inputs/studio-frames/one/entry.png", "test bytes")
            atomic_write_text(project / "inputs/reviewed/entry.png", "reviewed bytes")
            atomic_write_text(project / "inputs/source_material/private.png", "private input")
            atomic_write_text(project / "production/frames.json", json.dumps({"prepared_frames":{"1":{"entry":{"path":"inputs/reviewed/entry.png"}}}}))
            server=create_server(root,port=0);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            origin=f"http://127.0.0.1:{server.server_address[1]}"
            def get(path):
                with urllib.request.urlopen(origin+path) as response:return response.read().decode()
            try:
                self.assertIn('id="brief-form"',get("/"));self.assertIn('id="create-demo-button"',get("/advanced"))
                self.assertIn("studio-test",get("/api/studio/studio-test"))
                self.assertEqual(get("/api/studio/studio-test/files/inputs/studio-frames/one/entry.png"),"test bytes")
                self.assertEqual(get("/api/studio/studio-test/files/inputs/reviewed/entry.png"),"reviewed bytes")
                with self.assertRaises(HTTPError):get("/api/studio/studio-test/files/inputs/source_material/private.png")
                with self.assertRaises(HTTPError):get("/api/studio/studio-test/files/project_bible.json")
                with self.assertRaises(HTTPError):get("/api/studio/studio-test/files/inputs/studio-frames/../../project_bible.json")
                token=json.loads(get("/api/session"))["mutation_token"]
                data=json.dumps({"book_title":"API scene","source_text":SOURCE,"production_mode":"plan"}).encode()
                request=urllib.request.Request(origin+"/api/studio/episodes",data=data,headers={"Content-Type":"application/json","Origin":origin,"X-MythoFrame-Token":token})
                with urllib.request.urlopen(request) as response: result=json.load(response)
                self.assertTrue(result["job_id"])
            finally:server.shutdown();server.server_close();thread.join(3)
