import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from mythoframe import image_tools as tools
from mythoframe import local_runtime as runtime
from mythoframe.jobs import JobStore
from mythoframe.storage import project_revision
from mythoframe.studio import plan_digest, save_json
from tests.test_manual_images import fixture, body_for, png


class ImageGraphTests(TestCase):
    def test_v3_autogrow_preflight_accepts_flattened_image_sockets(self):
        from mythoframe.comfy_h3 import ComfyH3Provider
        with TemporaryDirectory() as tmp:
            provider=ComfyH3Provider(Path(tmp))
            provider._verified_node_types.add("TextEncodeFibo2")
            provider._node_schemas["TextEncodeFibo2"]={"input":{"required":{
                "clip":["CLIP",{}],"images":["COMFY_AUTOGROW_V3",{"template":{"min":0}}]}}}
            provider._preflight_node_types({"5":{"class_type":"TextEncodeFibo2","inputs":{"clip":["1",0],"images.image_1":["2",0]}}})
            provider._node_schemas["TextEncodeFibo2"]["input"]["required"]["images"][1]["template"]["min"]=2
            with self.assertRaisesRegex(RuntimeError,"images"):
                provider._preflight_node_types({"5":{"class_type":"TextEncodeFibo2","inputs":{"clip":["1",0],"images.image_1":["2",0]}}})

    def test_sdxl_uses_its_own_embedded_clip_vae_and_recipe(self):
        graph = tools.sdxl_graph("1boy, white robe", width=1024, height=1024, seed=12, prefix="test")
        self.assertEqual(graph["1"]["inputs"]["ckpt_name"], tools.SDXL)
        self.assertEqual(graph["5"]["inputs"]["steps"], 28)
        self.assertEqual(graph["5"]["inputs"]["denoise"], 1)
        self.assertEqual(graph["6"]["inputs"]["vae"], ["1", 2])
        self.assertNotIn("flux", json.dumps(graph).lower())

    def test_sdxl_style_really_encodes_the_original_image(self):
        graph = tools.sdxl_graph("1boy", width=1920, height=1080, seed=2, prefix="style", image="original.png", denoise=.25)
        self.assertEqual(graph["4"]["class_type"], "VAEEncode")
        self.assertEqual(graph["10"]["inputs"]["image"], "original.png")
        self.assertEqual(graph["5"]["inputs"]["denoise"], .25)
        self.assertLess(graph["11"]["inputs"]["width"] * graph["11"]["inputs"]["height"], 1_200_000)

    def test_fibo_is_edit_only_and_reuses_exact_shared_encoder(self):
        with self.assertRaisesRegex(ValueError, "原图"):
            tools.fibo_graph("fix", image="", width=1024, height=1024, seed=1, prefix="x")
        graph = tools.fibo_graph("fix", image="in.png", width=1024, height=1024, seed=1, prefix="x")
        self.assertEqual(graph["6"]["inputs"]["steps"], 4)
        self.assertEqual(graph["6"]["inputs"]["cfg"], 1)
        self.assertEqual(graph["3"]["inputs"]["type"], "fibo2")
        self.assertEqual(graph["5"]["inputs"]["images.image_1"], ["1", 0])

    def test_mask_uses_grayscale_not_inverted_alpha_and_original_resolution(self):
        graph = tools.fibo_graph("fix", image="in.png", width=2095, height=1203, seed=1, prefix="x", mask="mask.png")
        self.assertEqual(graph["10"]["inputs"]["channel"], "red")
        self.assertEqual(graph["11"]["inputs"]["destination"], ["1", 0])
        self.assertFalse(graph["11"]["inputs"]["resize_source"])
        self.assertEqual(graph["8"]["inputs"]["width"], 2095)
        self.assertEqual(graph["9"]["inputs"]["images"], ["11", 0])

    def test_birefnet_uses_native_foreground_mask_without_inversion(self):
        graph = tools.birefnet_graph(image="in.png", prefix="test")
        self.assertEqual(graph["2"]["inputs"]["bg_removal_name"], tools.BIREFNET)
        self.assertEqual(graph["3"]["inputs"]["image"], ["1", 0])
        self.assertEqual(graph["4"]["inputs"]["mask"], ["3", 0])
        self.assertEqual(graph["9"]["inputs"]["images"], ["4", 0])
        with self.assertRaisesRegex(ValueError, "原图"):
            tools.birefnet_graph(image="", prefix="test")

    def test_dimensions_and_strength_fail_closed(self):
        for args in ((0,1024),(True,1024),(8200,1024),(256,8192)):
            with self.assertRaises(ValueError):
                tools.image_size(*args)
        with self.assertRaises(ValueError):
            tools.sdxl_graph("x", width=1024, height=1024, seed=0, prefix="x", denoise=.99)


class ImageJobTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.project = fixture(self.root)
        self.status = patch.object(tools, "tool_status", return_value={"sdxl_ready":True,"fibo_ready":True,"birefnet_ready":True,"runtime_ready":True})
        self.status.start(); self.addCleanup(self.status.stop)
        self.require = patch.object(tools, "require_model")
        self.require.start(); self.addCleanup(self.require.stop)

    def enqueue(self, **kw):
        return tools.enqueue_image_tool(self.root, self.project.name,
            {"expected_revision":project_revision(self.project),"mode":"sdxl_draft","prompt":"1boy, white robe",**kw})

    def test_enqueue_is_durable_and_no_source_frame_is_replaced(self):
        original = (self.project / "production/frames.json").read_bytes()
        result = self.enqueue()
        job = JobStore(self.root).get_job(result["job_id"])
        self.assertEqual(job.provider,"local_minimax_h3")
        self.assertEqual(job.kind,tools.KIND)
        self.assertEqual(job.input["plan_sha256"],plan_digest(self.project))
        self.assertEqual((self.project / "production/frames.json").read_bytes(),original)
        current=json.loads((self.project/"production/run.json").read_text(encoding="utf-8"))
        self.assertEqual(current["phase"],"image_tools")
        self.assertEqual(current["job_ids"],[job.id])
        self.assertEqual(len(list((self.project/"production/run-history").glob("*.json"))),1)
        with self.assertRaisesRegex(ValueError,"active run"):
            self.enqueue()

    def test_stale_revision_rejected_before_staging(self):
        with patch.object(tools, "_stage") as stage:
            with self.assertRaises(Exception):
                self.enqueue(expected_revision="stale", image={})
            stage.assert_not_called()

    def test_invalid_mode_and_empty_instruction(self):
        for value in ({"mode":"cloud"},{"prompt":""},{"seed":-1},{"denoise":"nan"},{"mode":"fibo_edit"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.enqueue(**value)

    def test_mask_size_must_match_original(self):
        with patch.object(tools,"_stage", side_effect=[{"width":1024,"height":1024},{"width":512,"height":512}]):
            with self.assertRaisesRegex(ValueError,"尺寸完全一致"):
                self.enqueue(mode="fibo_edit",image={"data_base64":"x"},mask={"data_base64":"y"})

    def test_foreground_mask_queues_without_prompt_and_cannot_be_adopted(self):
        with patch.object(tools, "_stage", return_value={"width":1024,"height":1024,"path":"original.png"}):
            job = JobStore(self.root).get_job(self.enqueue(mode="birefnet_mask", prompt="", image={"data_base64":"x"})["job_id"])
        self.assertEqual(job.input["prompt"], "")
        with patch.object(JobStore,"get_job",return_value=replace(job,state="succeeded")):
            with self.assertRaisesRegex(ValueError,"不能作为分镜"):
                tools.adopt_image_tool(self.root,self.project.name,{"job_id":job.id})

    def test_retired_h3_image_mode_cannot_queue_new_jobs(self):
        with patch.object(tools, "_stage") as stage:
            with self.assertRaisesRegex(ValueError, "本机图像工具"):
                self.enqueue(mode="h3_image", image={"data_base64":"x"})
            stage.assert_not_called()

    def test_draft_cannot_silently_ignore_uploaded_source(self):
        with patch.object(tools,"_stage",return_value={"width":1024,"height":1024}):
            with self.assertRaisesRegex(ValueError,"不会悄悄忽略"):
                self.enqueue(image={"data_base64":"x"})

    def test_cancelled_job_does_not_start_runtime(self):
        job=JobStore(self.root).get_job(self.enqueue()["job_id"])
        with patch.object(runtime,"ensure_comfy_running") as start:
            with self.assertRaises(InterruptedError):
                tools.run_image_tool(self.root,self.project,job,cancelled=lambda:True)
            start.assert_not_called()

    def test_completed_real_output_is_not_auto_adopted(self):
        job=JobStore(self.root).get_job(self.enqueue()["job_id"])
        output=self.root/"fake-comfy.png";output.write_bytes(png())
        provider=Mock();provider._download_output.return_value=output
        responses=[{"queue_running":[],"queue_pending":[]},{"prompt_id":"saved-id"}]
        history={"status":{"completed":True},"outputs":{"9":{"images":[{"filename":"output.png","type":"output"}]}}}
        with patch.object(runtime,"ensure_comfy_running"),patch("mythoframe.comfy_h3.ComfyH3Provider",return_value=provider),patch("mythoframe.comfy_h3._json_request",side_effect=responses) as api,patch("mythoframe.comfy_h3._history",return_value=history):
            result=tools.run_image_tool(self.root,self.project,job)
            self.assertFalse(result["approved"])
            self.assertTrue((self.project/result["image"]["path"]).is_file())
            record=json.loads((self.project/f"production/image-tools/{job.id}.json").read_text(encoding="utf-8"))
            self.assertEqual(record["remote_id"],"saved-id")
            self.assertEqual(api.call_count,2)
        self.assertEqual(json.loads((self.project/"production/frames.json").read_text(encoding="utf-8"))["prepared_frames"],{})

    def test_uncertain_submission_is_not_repeated(self):
        job=JobStore(self.root).get_job(self.enqueue()["job_id"])
        graph=tools.sdxl_graph(job.input["prompt"],width=1024,height=1024,seed=20261107,prefix=f"mythoframe/{self.project.name}/image-tools/{job.id}/attempt-{job.attempt_count}")
        save_json(self.project/f"production/image-tools/{job.id}.json",{"workflow":graph,"submission_started":True})
        provider=Mock();provider._find_remote_for_workflow.return_value=""
        with patch.object(runtime,"ensure_comfy_running"),patch("mythoframe.comfy_h3.ComfyH3Provider",return_value=provider),patch("mythoframe.comfy_h3._json_request") as api:
            with self.assertRaisesRegex(RuntimeError,"不确定"):
                tools.run_image_tool(self.root,self.project,job)
            api.assert_not_called()

    def test_cross_project_candidate_is_never_adopted(self):
        job=JobStore(self.root).get_job(self.enqueue()["job_id"])
        with self.assertRaisesRegex(ValueError,"当前作品"):
            tools.adopt_image_tool(self.root,self.project.name,{"job_id":job.id})

    def test_internal_adoption_preserves_generator_provenance(self):
        store=JobStore(self.root);job=store.get_job(self.enqueue()["job_id"])
        source=self.project/"inputs/studio-frames/final.png";source.parent.mkdir(parents=True,exist_ok=True);source.write_bytes(png())
        job=replace(job,state="succeeded",output={"image":{"path":"inputs/studio-frames/final.png","sha256":hashlib.sha256(source.read_bytes()).hexdigest()},"model":tools.SDXL})
        body={**body_for(self.project,"cast"),"job_id":job.id}
        with patch.object(JobStore,"get_job",return_value=job),patch("mythoframe.manual_images.upload_manual_image",return_value={"saved":True}) as upload:
            tools.adopt_image_tool(self.root,self.project.name,body)
            self.assertEqual(upload.call_args.kwargs["provenance"]["origin"],"local_image_tool")
            self.assertEqual(upload.call_args.kwargs["provenance"]["model"],tools.SDXL)


class Runtime044Tests(TestCase):
    def test_fibo_shared_prerequisites_do_not_require_unused_flux_unet(self):
        with TemporaryDirectory() as tmp,patch.object(runtime,"_require_verified_models") as verify:
            runtime.require_shared_image_encoder_vae(Path(tmp))
            self.assertEqual(set(verify.call_args.args[0]),{"text_encoder","vae"})

    def test_runtime_selection_and_shared_model_config(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);marker=root/".mythoframe/runtime-profile.json";marker.parent.mkdir()
            marker.write_text('{"schema_version":1,"profile":"comfy044_local"}')
            self.assertIn("community-upgrade-20261107",str(runtime.comfy_root(root)))
            command=runtime._service_command(root,"comfy")
            self.assertIn("--disable-all-custom-nodes",command)
            self.assertIn("--offline",command)
            self.assertEqual(command[command.index("--listen")+1],"127.0.0.1")
            _,config=runtime._comfy_model_config(root)
            self.assertIn("community-upgrade-20261017/models",config)
            self.assertIn("community-upgrade-20261107/models",config)
            self.assertIn("checkpoints: checkpoints",config)
            self.assertFalse(tools.tool_status(root)["sdxl_ready"])

    def test_048_sees_sidecar_models_and_keeps_relay_config(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            marker=root/".mythoframe/runtime-profile.json"; marker.parent.mkdir()
            marker.write_text('{"schema_version":1,"profile":"comfy048_local"}')
            self.assertIn("platform-upgrade-20261210",str(runtime.comfy_root(root)))
            path,config=runtime._comfy_model_config(root)
            self.assertEqual(path.name,"comfy048-model-paths.yaml")
            self.assertIn("community-upgrade-20261115/models",config)
            self.assertIn("background_removal: background_removal",config)
            self.assertEqual(runtime._runtime_spec(root,"comfy")["file_count"],65002)
            self.assertFalse(tools.tool_status(root)["birefnet_ready"])
