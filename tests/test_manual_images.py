from __future__ import annotations
import base64
import json
import struct
import zlib
import threading
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from mythoframe.manual_images import image_tasks, manual_image_packet, prepare_manual_images, upload_manual_image
from mythoframe.studio import save_json, read_json, episode_snapshot, create_episode, generate_episode, enqueue_storyboards, revise_episode
from mythoframe.storage import atomic_write_text, project_revision, RevisionConflict
from mythoframe.pilot import init_pilot_project
from mythoframe.jobs import JobStore
from mythoframe.renderer import find_ffmpeg
from mythoframe.webapp import create_server


def png(width=512, height=288, color=b'\x40\x70\x90'):
    def chunk(kind, data):
        return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>2I5B',width,height,8,2,0,0,0))+chunk(b'IDAT',zlib.compress((b'\0'+color*width)*height))+chunk(b'IEND',b'')


def fixture(root):
    project=init_pilot_project(root,slug='manual-images-test')
    save_json(project/'project_bible.json',{'source':{'rights_basis':'private_study','use_scope':'local_private','rights_confirmed_utc':'today'},'generation_policy':{'generation_dimensions':[768,432]}})
    save_json(project/'episode_brief.json',{'aspect_ratio':'16:9','visual_style':'live action','image_mode':'manual_gpt',
        'source_text':'A bell keeper notices a broken cord and stops a traveller from pulling it. '*4,'planner_provider':'codex_director'})
    save_json(project/'characters.json',{'characters':[{'id':'keeper','name':'守门人','reference_prompt':'young woman in green','consistency_prompt':'same green coat'}]})
    save_json(project/'worlds.json',{'locations':[{'id':'gate','reference_prompt':'stone gate'}],'scenes':[{'id':'one','location_id':'gate'}],'props':[]})
    save_json(project/'continuity_plan.json',{'boundaries':[{'boundary_id':f'b{i}','frame_prompt':f'keeper pose {i}','character_ids':['keeper']} for i in range(3)],'shots':[
        {'shot_number':1,'scene_id':'one','entry_boundary_id':'b0','exit_boundary_id':'b1','use_exit_keyframe':True,'continuity_mode':'match_action'},
        {'shot_number':2,'scene_id':'one','entry_boundary_id':'b1','exit_boundary_id':'b2','use_exit_keyframe':False,'continuity_mode':'continuous'}]})
    atomic_write_text(project/'shot_table.csv','shot_number,image_prompt\n1,keeper reaching\n2,keeper stopping\n')
    atomic_write_text(project/'script.md','A keeper protects a traveller.')
    prepare_manual_images(root,project.name)
    return project


def body_for(project, task_id, data=None):
    task=next(t for t in manual_image_packet(project)['tasks'] if t['id']==task_id)
    return {'expected_revision':project_revision(project),'task_id':task_id,'input_sha256':task['input_sha256'],
            'image':{'name':'web.png','content_type':'image/png','data_base64':base64.b64encode(png() if data is None else data).decode()}}


class ManualImageTests(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.project=fixture(self.root)
        exe=find_ffmpeg(Path(__file__).resolve().parents[1]/'projects/manual-images-test')
        if not exe:self.skipTest('FFmpeg needed for real image decoding')
        self.patch=patch('mythoframe.renderer.find_ffmpeg',return_value=exe);self.patch.start();self.addCleanup(self.patch.stop)

    def upload(self,task,data=None):
        return upload_manual_image(self.root,self.project.name,body_for(self.project,task,data))

    def test_unique_slots_ordered_references_shared_boundary_and_resume(self):
        tasks=image_tasks(self.project)
        self.assertEqual([t['id'] for t in tasks],['cast','shot-001-entry','shot-001-exit'])
        self.assertEqual(tasks[-1]['roles'],[[1,'exit'],[2,'entry']])
        self.assertEqual(tasks[-1]['reference_ids'],['cast','shot-001-entry'])
        with self.assertRaisesRegex(ValueError,'先上传'):self.upload('shot-001-entry')
        for task in tasks:self.upload(task['id'])
        packet=manual_image_packet(self.project);self.assertTrue(packet['complete'])
        frames=read_json(self.project/'production/frames.json')['prepared_frames']
        self.assertEqual(frames['1']['exit'],frames['2']['entry'])
        self.assertEqual((self.project/frames['1']['entry']['path']).read_bytes(),png())
        self.assertTrue(episode_snapshot(self.root,self.project.name)['frames']['complete'])
        prepare_manual_images(self.root,self.project.name)
        self.assertTrue(manual_image_packet(self.project)['complete'])
        self.assertFalse(JobStore(self.root).list_jobs(project_slug=self.project.name))

    def test_replacing_reference_invalidates_downstream_but_preserves_files(self):
        for task in image_tasks(self.project):self.upload(task['id'])
        old=read_json(self.project/'production/frames.json')
        result=self.upload('cast',png(color=b'\x90\x40\x20'))
        self.assertEqual(len(result['invalidated']),2)
        self.assertFalse(episode_snapshot(self.root,self.project.name)['frames']['complete'])
        for role in old['prepared_frames']['1'].values():self.assertTrue((self.project/role['path']).is_file())
        with self.assertRaisesRegex(ValueError,'补齐'):
            generate_episode(self.root,self.project.name,project_revision(self.project),reviewed=True)

    def test_prompt_formatter_update_preserves_uploads_but_rejects_stale_pending_input(self):
        self.upload('cast')
        old_body=body_for(self.project,'shot-001-entry')
        original=manual_image_packet(self.project)
        manifest=(self.project/'production/frames.json').read_bytes()
        tasks=image_tasks(self.project)
        for task in tasks:task['prompt'] += '\nUpdated role-specific instructions.'
        with patch('mythoframe.manual_images.image_tasks',return_value=tasks):
            current=manual_image_packet(self.project)
            self.assertEqual(current['tasks'][0]['image'],original['tasks'][0]['image'])
            self.assertNotEqual(current['tasks'][1]['input_sha256'],old_body['input_sha256'])
            with self.assertRaisesRegex(ValueError,'提示词'):
                upload_manual_image(self.root,self.project.name,old_body)
        self.assertEqual((self.project/'production/frames.json').read_bytes(),manifest)
        self.assertFalse(JobStore(self.root).list_jobs(project_slug=self.project.name))

    def test_bad_uploads_stale_inputs_and_active_jobs_fail_without_selection(self):
        initial=project_revision(self.project)
        with self.assertRaises(ValueError):self.upload('cast',b'not an image')
        self.assertEqual(project_revision(self.project),initial)
        with self.assertRaisesRegex(ValueError,'解码'):self.upload('cast',png()[:40])
        self.upload('cast')
        with self.assertRaisesRegex(ValueError,'画幅'):self.upload('shot-001-entry',png(288,512))
        old=body_for(self.project,'shot-001-entry')
        self.upload('cast',png(color=b'\x70\x80\x90'))
        with self.assertRaises(RevisionConflict):upload_manual_image(self.root,self.project.name,old)
        old['expected_revision']=project_revision(self.project)
        with self.assertRaisesRegex(ValueError,'提示词'):upload_manual_image(self.root,self.project.name,old)
        store=JobStore(self.root);store.create_job(project_slug=self.project.name,kind='local:storyboard_preflight',provider='local',input={},idempotency_key='active')
        with self.assertRaisesRegex(ValueError,'active'):self.upload('cast')

    def test_manual_mode_prevents_flux_and_revisions_keep_it(self):
        with self.assertRaisesRegex(ValueError,'不会自动'):enqueue_storyboards(self.root,self.project.name)
        job=revise_episode(self.root,self.project.name,'Keep the same keeper, show the broken cord.')
        self.assertEqual(JobStore(self.root).get_job(job['job_id']).input['image_mode'],'manual_gpt')

    def test_switch_hides_old_failed_jobs_and_old_worker_cannot_overwrite(self):
        from mythoframe.studio import plan_digest, run_storyboards
        store=JobStore(self.root)
        old=store.create_job(project_slug=self.project.name,kind='local:storyboard_preflight',provider='local',input={'plan_sha256':plan_digest(self.project)},idempotency_key='old-flux')
        store.transition(old.id,'running');store.transition(old.id,'failed',error='old image failure')
        prepare_manual_images(self.root,self.project.name)
        self.assertEqual(episode_snapshot(self.root,self.project.name)['jobs'],[])
        with patch('mythoframe.local_runtime.ensure_comfy_running') as gpu:
            with self.assertRaisesRegex(ValueError,'manual image'):run_storyboards(self.root,self.project,old)
            gpu.assert_not_called()

    def test_planning_branches_to_handoff_without_gpu(self):
        from mythoframe.local_studio import run_local_plan
        with patch('mythoframe.local_studio._planner_prompt',return_value='fixture'),patch('mythoframe.codex_director.direct_json',return_value={}),patch('mythoframe.local_studio._normalize_plan',return_value={}),patch('mythoframe.local_studio._write_plan'),patch('mythoframe.studio.enqueue_storyboards') as flux,patch('mythoframe.local_studio.enqueue_local_h3_shot_bundles') as h3:
            result=run_local_plan(self.root,self.project,{'planner_provider':'codex_director','source_text':'A keeper stops a traveller at the gate.','target_seconds':20,'image_mode':'manual_gpt','production_mode':'automatic','auto_queue_video':True})
            self.assertEqual(result['queued_video_jobs'],0);flux.assert_not_called();h3.assert_not_called()

    def test_new_mode_is_validated_and_saved(self):
        result=create_episode(self.root,{'slug':'new-manual','book_title':'Original','source_text':'The keeper sees a damaged rope, stops the traveller and offers a new cord. '*3,'image_mode':'manual_gpt','production_mode':'storyboards'})
        self.assertEqual(JobStore(self.root).get_job(result['job_id']).input['image_mode'],'manual_gpt')
        with self.assertRaisesRegex(ValueError,'image mode'):
            create_episode(self.root,{'slug':'invalid','source_text':'original scene '*20,'image_mode':'unknown'})
        self.assertFalse((self.root/'projects/invalid').exists())

    def test_http_upload_token_revision_and_exact_file_serving(self):
        with patch('mythoframe.worker.LocalWorker.start'):
            server=create_server(self.root,port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        origin=f'http://127.0.0.1:{server.server_address[1]}'
        def post(body, token):
            request=urllib.request.Request(origin+f'/api/studio/{self.project.name}/manual-image',data=json.dumps(body).encode(),headers={'Content-Type':'application/json','Origin':origin,'X-MythoFrame-Token':token})
            with urllib.request.urlopen(request) as response:return json.load(response)
        try:
            with urllib.request.urlopen(origin+'/api/session') as response:token=json.load(response)['mutation_token']
            body=body_for(self.project,'cast')
            with self.assertRaises(HTTPError):post(body,'bad')
            result=post(body,token)
            with self.assertRaises(HTTPError) as error:post(body,token)
            self.assertEqual(error.exception.code,409)
            with urllib.request.urlopen(origin+f'/api/studio/{self.project.name}/files/'+result['saved']['path']) as response:self.assertEqual(response.read(),png())
            self.assertFalse(JobStore(self.root).list_jobs(project_slug=self.project.name))
        finally:server.shutdown();server.server_close();thread.join(3)
