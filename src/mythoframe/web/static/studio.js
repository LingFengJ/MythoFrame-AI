"use strict";
const $ = (selector) => document.querySelector(selector);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const state = {token:"", slug:"", episode:null, projects:[], tab:"", busy:false, frameKey:"", reviewedDigest:"", playerKey:"", failures:0, offlineReady:false, bonsaiReady:false, director:null, artTask:""};
const tabs = ["images","shots","script","voices","files","video"];
const terminal = new Set(["succeeded","failed","cancelled","interrupted"]);
const labels = {queued:"排队中",running:"执行中",waiting_external:"模型运行中",collecting:"导入素材",succeeded:"已完成",failed:"失败",cancelled:"已停止",interrupted:"已中断",waiting_for_user:"需要操作",awaiting_approval:"等待批准"};
const kinds = {"local:plan_and_queue":"编剧 / 导演", "local:image_tool":"本机动漫出图 / 图片编辑", "local:voice_tool":"固定角色配音", "local:storyboard_preflight":"角色与分镜", "external:shot_bundle":"H3 动画与声音", "external:video":"画面放大", "local:assemble_preview":"剪辑与导出"};
const names = {"script.md":"剧本", "adaptation.md":"改编方案", "shot_table.csv":"分镜表", "characters.json":"角色设定", "worlds.json":"场景与道具", "voice_lines.csv":"对白 / 旁白", "sound_plan.csv":"声音设计", "video_prompts.csv":"视频生成提示词"};
function message(text) { const box=$("#message"); box.textContent=text; box.hidden=false; }
function clearMessage(){ $("#message").hidden=true; }
async function api(path, body) {
  const response=await fetch(path, {method:body===undefined?"GET":"POST", headers:body===undefined?{}:{"Content-Type":"application/json","X-MythoFrame-Token":state.token}, ...(body===undefined?{}:{body:JSON.stringify(body)})});
  const data=await response.json(); if(!response.ok) throw new Error(typeof data.error==="string"?data.error:JSON.stringify(data.error||data)); return data;
}
function fileURL(relative){return `/api/studio/${encodeURIComponent(state.slug)}/files/${relative.split("/").map(encodeURIComponent).join("/")}`;}
function frameReviewKey(e){return JSON.stringify([e.frames.plan_sha256,e.frames.prepared_frames]);}
function storeDraft(){const data=Object.fromEntries(new FormData($("#brief-form")));try{localStorage.setItem("mythoframe.episode-brief",JSON.stringify(data));}catch{} estimate();}
function estimate(){const form=$("#brief-form"), manual=form.image_mode.value==="manual_gpt", offline=form.planner_provider.value!=="codex_director";form.production_mode.querySelector('[value="automatic"]').disabled=offline||manual;if((offline||manual)&&form.production_mode.value==="automatic")form.production_mode.value="storyboards";form.production_mode.disabled=manual;$("#image-mode-hint").textContent=manual?"先写剧本并列出图片任务 → 你到网页出图、上传 → 收齐后整批制作本地 H3 视频。不调用图像 API，不会偷偷改用 FLUX。":"不需要图像 API。对本地出图不满意时，也可在作品中切换为网页出图。";const count=form.source_text.value.length, shots=Math.ceil(Number(form.target_seconds.value)/5), quality=form.generation_profile.value==="quality";$("#char-count").textContent=`${count.toLocaleString()} 字 · 草稿仅保存在此浏览器`;$("#estimate").textContent=`${shots} 个约 5 秒的镜头。已有本机测试：H3 动画约 ${shots*(quality?18:6)}–${shots*(quality?26:10)} 分钟，另需分镜、冷启动、放大与剪辑时间；不是完成时间保证。`;$("#create-button").textContent=manual?"生成剧本与网页出图任务 →":form.production_mode.value==="plan"?"生成剧本与制作计划 →":form.production_mode.value==="automatic"?"开始自动制作 →":"开始制作分镜 →";const unavailable=offline?!(form.planner_provider.value==="local_bonsai"?state.bonsaiReady:state.offlineReady):!state.director?.ready;$("#create-button").disabled=state.busy||unavailable;$("#planner-hint").textContent=unavailable?(offline?"草稿选择的本地导演不可用。请明确选择一个已就绪的导演；不会自动切换到云端。":state.director?.message||"正在检查导演连接，请稍候。"):offline?"Bonsai 在本机写剧本、分镜与图片提示词，不消耗 Codex 额度。完成后请检查剧情与中文对白；本地不是 Luna 的同等质量保证。":"GPT-6 Luna / max 写剧本与分镜；普通额度用尽时自动尝试 Luna Reserve。两者均不可用时，可改用本地 Bonsai。图片按你选择的方式制作。";}
function home(){state.slug="";state.episode=null;location.hash="";$("#home").hidden=false;$("#workspace").hidden=true;clearMessage();loadProjects();}
async function openEpisode(slug){state.slug=slug;state.frameKey="";state.playerKey="";state.tab="";state.artTask="";location.hash=`episode=${encodeURIComponent(slug)}`;$("#home").hidden=true;$("#workspace").hidden=false;await refreshEpisode();}
async function loadProjects(){try{state.projects=(await api("/api/projects")).projects;renderProjects();}catch(error){message(error.message);}}
function renderProjects(){const projects=state.projects.filter(p=>$("#show-all").checked||!/(fixture|acceptance|e2e|smoke|quality-pilot|test-|baseline|local-h3-(?:proof|test))/i.test(p.slug)).sort((a,b)=>(b.last_activity_utc||"").localeCompare(a.last_activity_utc||""));$("#episode-list").innerHTML=projects.length?projects.map(p=>`<button class="episode-link" data-episode="${esc(p.slug)}">${esc(p.title)}<small>${esc(p.aspect_ratio)} · ${esc(p.runtime)} · ${p.asset_count} 个素材</small></button>`).join(""):"<p class='caption'>还没有作品。先提供一段原文，开始第一场戏。</p>";}
async function runtime(){try{const result=await api("/api/studio/status"), r=result.runtime;state.director=result.director;state.offlineReady=Boolean(r.offline_planning_ready);state.bonsaiReady=Boolean(r.models?.bonsai?.ready);const bonsai=$('#brief-form [value="local_bonsai"]');bonsai.disabled=!state.bonsaiReady;bonsai.textContent=state.bonsaiReady?"Bonsai 2 27B · 完全本地 · 不用 Codex 额度":"Bonsai 2 27B · 未安装 / 不可用";const option=$('#brief-form [value="local_ollama"]');option.disabled=!state.offlineReady;option.hidden=!state.offlineReady;option.textContent=state.offlineReady?"旧版 Qwen3-VL 8B · 完全离线":"旧版 Qwen3-VL 8B · 未安装 / 不可用";$("#runtime-status").innerHTML=`<div class="status-line">Codex 导演 <b>${esc(result.director.message||"连接状态未知")}</b></div><div class="status-line">本地导演 <b>${esc(r.models?.bonsai?.message||"Bonsai 未就绪")}</b></div><div class="status-line">FLUX 3 图像 <b>${r.image_ready?"模型已就绪":"需要安装"}</b></div><div class="status-line">MiniMax H3 <b>${r.ready?"模型已就绪":"需要安装"}</b></div><p class="caption">开始任务时自动启动模型引擎。安装状态不代表登录额度或生成质量已验证。Bonsai 按需启动，用完释放显存；不会自动替你改换导演。</p>`;estimate();}catch(error){state.director={ready:false,message:"连接检查失败，请点重新检查。"};state.offlineReady=false;state.bonsaiReady=false;$('#brief-form [value="local_bonsai"]').disabled=true;$('#brief-form [value="local_ollama"]').disabled=true;$("#runtime-status").textContent=error.message;estimate();}}
function setTab(tab){if(!tabs.includes(tab))return;state.tab=tab;document.querySelectorAll("[data-tab]").forEach(button=>{button.setAttribute("aria-selected",String(button.dataset.tab===tab));button.tabIndex=button.dataset.tab===tab?0:-1;});for(const name of tabs) $("#view-"+name).hidden=name!==tab;}
function errorHelp(error){
  const raw=String(error||"");
  if(/Codex CLI|未找到 Codex/.test(raw))return {title:"剧本没有开始：工作室未找到 Codex",detail:"原文和设置已保存，因此暂时没有图片提示词。现在先重新检查导演连接，再重试剧本；不必重新建作品。"};
  if(/usage.?limit|rate.?limit|额度|reserve/i.test(raw))return {title:/已明确尝试 Luna Reserve|Luna Reserve（gpt-reserve）不可用/.test(raw)?"普通额度与 Reserve 均未完成":"导演额度暂不可用",detail:"现在重试会先用 GPT-6 Luna，额度拒绝后自动尝试一次 Luna Reserve。也可直接改用本地 Bonsai，继续生成同一作品的剧本和图片提示词。"};
  if(/sign.in|登录/.test(raw))return {title:"需要恢复 Codex 的 ChatGPT 登录",detail:"打开 Codex 确认登录，然后重新检查连接并重试。不会使用图片 API 或离线 8B 兜底。"};
  if(/WinError 5|PermissionError/.test(raw))return {title:"文件暂时无法写入",detail:"已完成内容保留。关闭正在占用项目文件的程序后重试；若重复出现，请保留下面的错误详情。"};
  return {title:"这一步没有完成",detail:"查看错误详情后重试。原文、已经上传的图片和已生成的素材都会保留。"};
}
function renderWorkflow(e){
  const planned=e.shots.length>0, images=e.manual_images, active=e.jobs.find(j=>!terminal.has(j.state)), failed=e.jobs.find(j=>j.state==="failed"||j.state==="interrupted");
  const ready=e.frames.complete&&!e.frames.stale, hasVideo=Boolean(e.latest_export?.path);
  const stage=!planned?0:!ready?1:2;
  $("#production-steps").innerHTML=[['剧本与分镜',planned?`${e.shots.length} 个镜头`:'先生成制作计划'],['图片工作台',images?.enabled?`${images.done}/${images.total} 张已上传`:'角色与首尾帧'],['动画与成片',hasVideo?'有导出 · 待审片':'本机 H3 制作']].map(([title,detail],i)=>`<li class="${i===stage?'current':i<stage?'complete':''}" ${i===stage?'aria-current="step"':''}><span class="step-number">${i<stage?'✓':i+1}</span><div><strong>${title}</strong><small>${detail}</small></div></li>`).join('');
  const banner=$("#workflow-banner");banner.className='workflow-banner'+(failed?' failed':'');
  if(failed){const help=errorHelp(failed.error);banner.innerHTML=`<div><h2>${esc(help.title)}</h2><p>${esc(help.detail)}</p></div><div class="banner-actions"><button data-check-director class="quiet">重新检查连接</button><button data-retry="${esc(failed.id)}" class="primary">${planned?'重试失败步骤':'重试剧本与图片提示词'}</button>${!planned&&failed.kind==="local:plan_and_queue"?`<button data-recover-director="local_bonsai" class="quiet" ${state.bonsaiReady?"":"disabled"}>改用本地 Bonsai</button><button data-recover-director="codex_director" class="quiet" ${state.director?.ready?"":"disabled"}>用 GPT-6 Luna 重试</button>`:""}</div>`;}
  else if(active){banner.innerHTML=`<div><h2>${planned?'正在制作':'正在生成剧本与图片提示词'}</h2><p>${planned?'任务在本机队列中运行，可在右侧查看状态。':'导演先安排人物、场景和镜头；完成后，图片提示词与上传入口会自动出现在下方。无需重建作品。'}</p></div><span class="status-pill">${esc(labels[active.state]||active.state)}</span>`;}
  else if(images?.enabled&&images.total&&!ready){banner.innerHTML=`<div><h2>现在，到网页生成图片</h2><p>选择下方任务，下载参考图并复制提示词 → 到网页出图 → 把原图上传回同一任务。完成一张会解锁依赖它的下一张。</p></div><button class="primary" data-go-tab="images">打开图片工作台</button>`;}
  else if(ready&&!hasVideo){banner.innerHTML=`<div><h2>图片已收齐，可以开始动画</h2><p>检查整组人物和分镜，右侧确认后批量制作 H3 视频。无需守着每个镜头生成。</p></div><button class="quiet" data-go-tab="shots">查看整组分镜</button>`;}
  else if(hasVideo){banner.innerHTML=`<div><h2>已有视频可查看</h2><p>播放视频检查人物、动作、声音与转场；历史导出不代表本次任务已完成。</p></div><button class="primary" data-go-tab="video">播放视频</button>`;}
  else{banner.innerHTML='<div><h2>制作计划尚未就绪</h2><p>先完成剧本与分镜，才能确定人物参考图、图片提示词和上传位置。</p></div>';}
}
function framingLabel(s){const text=s.framing||s.shot_type||s.shot_size||"";if(/over.?shoulder/i.test(text))return "过肩镜头";if(/full.body|head.to.boots/i.test(text))return "全身镜头";if(/medium.close/i.test(text))return "中近景";if(/medium.wide/i.test(text))return "中远景";return text.length>35?text.slice(0,35)+"…":text;}
function shotCard(s){return `<article class="shot-card"><div class="shot-header"><span>镜头 ${String(s.shot_number).padStart(2,"0")}</span>${esc(framingLabel(s))}<small>${esc(String(s.duration_seconds||s.duration||5).replace(/s$/,""))} 秒 · ${esc(s.continuity.continuity_mode==="scene_change"?"场景切换":"连续场景")}</small></div><div class="shot-body"><div class="shot-images">${s.entry?`<figure><a href="${fileURL(s.entry)}" target="_blank" rel="noopener"><img loading="lazy" src="${fileURL(s.entry)}" alt="镜头 ${s.shot_number} 起始分镜"></a><figcaption>起始画面 · 生成使用此图</figcaption></figure>`:"<div class='shot-placeholder'>等待分镜</div>"}${s.exit?`<figure><a href="${fileURL(s.exit)}" target="_blank" rel="noopener"><img loading="lazy" src="${fileURL(s.exit)}" alt="镜头 ${s.shot_number} 结束分镜"></a><figcaption>结束画面</figcaption></figure>`:""}</div><div class="shot-copy"><p>${esc(s.description||s.action||s.visual_description||s.subject||s.scene||"")}</p>${s.dialogue?`<blockquote>${esc(s.dialogue)}</blockquote>`:""}${s.narration?`<p>旁白：${esc(s.narration)}</p>`:""}<details><summary>画面与动作指令</summary><p>${esc(s.framing||"")}</p><p>${esc(s.continuity.entry_frame_prompt||s.image_prompt||"")}</p><p>${esc(s.video_prompt||s.motion_prompt||s.camera_movement||"")}</p></details>${s.video?`<p><a target="_blank" rel="noopener" href="${fileURL(s.video)}">播放单镜头 ↗</a></p>`:""}</div></div></article>`;}
function renderEpisode(episode){
  if (window.MythoVoiceTools) window.MythoVoiceTools.render(episode,{fileURL,queue:body=>mutate("voice-tool",body),configure:body=>mutate("audio-policy",body),retry:async id=>{try{await api(`/api/jobs/${id}/retry`,{});await refreshEpisode();}catch(error){message(error.message);}},cancel:async id=>{try{await api(`/api/jobs/${id}/cancel`,{});await refreshEpisode();}catch(error){message(error.message);}}});
  state.episode=episode;$("#episode-title").textContent=episode.title;$("#episode-source").textContent=[episode.source.book_title||episode.brief.book_title||"本机项目",episode.source.book_author||episode.brief.book_author,episode.source.chapters||episode.brief.chapters].filter(Boolean).join(" · ");$("#episode-format").textContent=`${episode.brief.aspect_ratio||episode.generation.aspect_ratio||""} · ${episode.shots.length} 镜头`;
  if(!state.tab)setTab(episode.latest_export?.path?"video":episode.manual_images?.enabled?"images":"shots");
  const recipe=episode.generation.upscale_model||"";
  if(recipe) $("episode-format").textContent+=` · ${recipe.startsWith("relayvsr")?"Relay 时序超分":"RealESRGAN 超分"}${episode.generation.deflicker_strength?" + 轻度去闪烁":""}`;
  renderWorkflow(episode);
  const video=episode.latest_export?.path||"";
  if(video!==state.playerKey||!$("#player-area").hasChildNodes()){state.playerKey=video;const area=$("#player-area");area.className=video?"":"player-empty";area.innerHTML=video?`<video controls playsinline preload="metadata" aria-label="当前导出视频"><source src="${fileURL(video)}" type="video/mp4"></video>`:`<span class="eyebrow">YOUR EPISODE</span><h2>先让每个镜头讲清楚故事</h2><p>完成分镜和动画后，视频会出现在这里。<br>已有文件不会被当作新一轮制作的结果。</p>`;}
  const currentFinished=episode.run.phase==="final_review"&&video===episode.run.final_path;
  $("#download-video").hidden=!video;$("#download-video").href=video?fileURL(video):"#";$("#output-status").textContent=currentFinished?"本次成片 · 等待你的审片反馈":video?"已有导出 · 待审片（不代表本次制作已完成）":"等待第一版视频";
  const key=JSON.stringify([episode.revision,episode.shots.map(s=>s.video)]);
  if(key!==state.frameKey){state.frameKey=key;$("#script-content").textContent=episode.script||"导演尚未完成剧本。提供实际原文后，将在这里显示改编后的场景与对白。";
    const cast=Object.values(episode.frames.prepared_frames||{}).find(f=>f.cast)?.cast?.path;
    $("#cast-strip").innerHTML=episode.characters.length?`<div class="cast-row">${cast?`<a href="${fileURL(cast)}" target="_blank" rel="noopener"><img src="${fileURL(cast)}" alt="固定角色设计参考"></a>`:""}<div><h2>固定角色设计</h2>${episode.characters.map(c=>`<p><strong>${esc(c.name||c.id)}</strong> · ${esc([c.age_range,c.role].filter(Boolean).join(" · "))}</p><details><summary>外观与一致性规则</summary><p>${esc([c.face,c.hair,c.costume||c.wardrobe].filter(Boolean).join(" ")||c.visual_identity||c.consistency_prompt||c.appearance||c.description||"")}</p></details>`).join("")}</div></div>`:"";
    $("#shot-list").innerHTML=episode.shots.length?episode.shots.map(shotCard).join(""):"<section class='panel'><h2>尚未生成分镜</h2><p class='caption'>剧本步骤完成后，这里才会显示角色和镜头。若上方有错误，请先处理或重试；当前没有后台生成的分镜。</p></section>";
    $("#deliverables").innerHTML=episode.deliverables.map(name=>`<a href="${fileURL(name)}" download>${esc(names[name]||name)} <span class="subtle">${esc(name)} ↓</span></a>`).join("")||"<p>还没有制作文件。</p>";
  }
  renderRun(episode);
  renderArtworkDesk(episode);
  window.MythoFrameImageTools?.render(episode, {api, fileURL, refresh:refreshEpisode});
}
function renderArtworkDesk(e){
  const panel=$("#manual-art-panel"), packet=e.manual_images, active=e.jobs.some(j=>!terminal.has(j.state));
  const tasks=packet?.tasks||[], failure=e.jobs.some(j=>j.state==='failed'||j.state==='interrupted');
  panel.hidden=false;
  if(!tasks.length){panel.innerHTML=`<div class="art-empty"><span class="art-empty-symbol" aria-hidden="true">▧</span><h2>${failure?'图片提示词还未生成':active?'正在准备图片任务':'等待制作计划'}</h2><p>${failure?'上方剧本步骤失败了，所以现在没有提示词，也还不能上传对应人物或分镜图。点击上方重试，无需重填原文。':'剧本与分镜完成后，这里会列出每张图的完整提示词、参考图和上传按钮。'}</p><ol class="art-preview-steps"><li>复制完整提示词</li><li>网页出图并下载原图</li><li>上传到对应图片任务</li></ol><p class="caption">这是网页生图模式，不需要图像 API，也不会调用 FLUX 代替你出图。</p></div>`;panel.dataset.renderKey='';return;}
  if(!packet.enabled){panel.innerHTML=`<h2>图片制作方式</h2><p>当前使用本机 FLUX 3。你也可以改用网页 GPT 或其他工具：这里会提供提示词和上传入口，已生成的素材仍保留。</p><button id="manual-art-start" class="primary" ${active?'disabled':''}>改用网页出图与图片上传</button>`;return;}
  let task=tasks.find(t=>t.id===state.artTask)||tasks.find(t=>!t.image.path&&t.ready_for_upload)||tasks[0];state.artTask=task.id;
  const key=JSON.stringify([e.slug,e.revision,active,state.busy,task.id,tasks.map(t=>[t.id,t.image.path,t.ready_for_upload])]);
  if(panel.dataset.renderKey===key)return;panel.dataset.renderKey=key;
  const index=tasks.indexOf(task), blocked=!task.ready_for_upload;
  const roleText=task.roles.map(([n,r])=>r==='cast'?'全剧人物身份参考':`镜头 ${n} ${r==='entry'?'首帧':'尾帧'}`).join(' / ');
  panel.innerHTML=`<div class="section-top"><div><h2>网页出图工作台</h2><p class="caption">提示词和上传位置在同一个任务里。图片会保存在本机，刷新或关闭页面不会丢失。</p></div><span class="art-count">${packet.done}<small> / ${packet.total} 张</small></span></div>
    <div class="art-workspace"><nav class="art-task-nav" aria-label="图片任务">${tasks.map((t,i)=>`<button data-art-task="${esc(t.id)}" aria-pressed="${t.id===task.id}" class="art-task-link"><span class="art-task-number">${t.image.path?'✓':String(i+1).padStart(2,'0')}</span><span><strong>${esc(t.label)}</strong><small>${t.image.path?'已上传':t.ready_for_upload?'可以出图':'等待前置参考图'}</small></span></button>`).join('')}</nav>
    <article class="art-editor"><div class="art-editor-title"><div><span class="caption">图片 ${index+1} / ${tasks.length}</span><h3>${esc(task.label)}</h3></div><span class="status-pill">${task.image.path?'已上传':blocked?'待解锁':'待出图'}</span></div><p class="caption">${esc(roleText)}${task.roles.length>1?'。多处共用同一张原图，只上传一次即可。':''}</p>
    ${blocked?'<div class="dependency-note">请先完成左侧前置参考图。任务解锁后，再把参考图与提示词一起交给网页 GPT，才能保持人物一致。</div>':''}
    <section class="art-operation"><h4><span>1</span> 准备参考图</h4><div class="manual-art-refs">${task.references.length?task.references.map((r,i)=>`<div class="art-reference">${r.path?`<a href="${fileURL(r.path)}" download><img src="${fileURL(r.path)}" alt="附件 ${i+1} ${esc(r.label)}"><span>下载附件 ${i+1}：${esc(r.label)}</span></a>`:`<span>附件 ${i+1}：${esc(r.label)}（尚未上传）</span>`}</div>`).join(''):'这张图不需要参考图片；先确定人物设计。'}</div><p class="caption">有参考图时，请按附件顺序一同上传到出图网页，不要只粘贴文字。</p></section>
    <div class="art-making"><section class="art-operation"><h4><span>2</span> 复制提示词，到网页出图</h4><label class="sr-only" for="art-prompt">完整出图提示词</label><textarea id="art-prompt" readonly rows="8" data-prompt="${esc(task.id)}">${esc(task.prompt)}</textarea><div class="art-actions"><button class="primary" data-copy-art="${esc(task.id)}" ${blocked?'disabled':''}>复制完整提示词</button><a class="button-link" href="https://chatgpt.com/" target="_blank" rel="noopener">打开网页 ChatGPT ↗</a></div></section>
    <section class="art-operation"><h4><span>3</span> ${task.image.path?'图片已收到，可查看或替换':'上传生成的原图'}</h4>${task.image.path?`<a href="${fileURL(task.image.path)}" target="_blank" rel="noopener"><img class="manual-art-preview" src="${fileURL(task.image.path)}" alt="${esc(task.label)}已上传原图"></a>`:''}<label class="manual-art-upload upload-zone">${task.image.path?'选择图片替换（旧文件保留）':'点击选择你从网页下载的图片'}<input type="file" accept="image/png,image/jpeg,image/webp" data-upload-art="${esc(task.id)}" ${blocked||active||state.busy?'disabled':''}><span class="caption">PNG / JPG / WebP，最大 10 MB。系统检查尺寸和画幅；不会重画你的图片。</span></label></section>
    </div>${task.image.path&&index<tasks.length-1?`<button class="quiet wide" data-art-task="${esc(tasks[index+1].id)}">下一张：${esc(tasks[index+1].label)}</button>`:''}
    </article></div>`;
}
function renderRun(e){
  const jobs=e.jobs, active=jobs.filter(j=>!terminal.has(j.state)), errors=jobs.filter(j=>j.state==="failed"||j.state==="interrupted"), done=jobs.filter(j=>j.state==="succeeded").length, current=active.find(j=>j.state!=="queued")||active[0], ready=e.frames.complete&&!e.frames.stale, reviewing=!!e.frames.review?.defects?.length;
  const finalReady=e.run.phase==="final_review"&&e.latest_export?.path===e.run.final_path;
  const assembled=!!e.latest_export?.path&&jobs.some(j=>j.kind==="local:assemble_preview"&&j.state==="succeeded"&&j.id===e.latest_export?.provenance?.job_id);
  const shotsDone=e.run.phase==="animation"&&done===jobs.length&&jobs.length>0;
  const proof=e.run.phase==="proof", proofDone=proof&&done===jobs.length&&jobs.length>0;
  const pendingArt=e.frames.curated_inputs&&!ready;
  $("#run-title").textContent=current?(kinds[current.kind]||current.kind):errors.length?"本次制作需要处理":finalReady?"成片已生成 · 等待审片":assembled?"预览已导出 · 等待后期审片":shotsDone?"镜头已完成 · 等待后期":ready?"分镜已准备好":e.script?"剧本已准备好":"等待制作";
  $("#run-description").textContent=current?`${current.shot?`镜头 ${current.shot} · `:""}${labels[current.state]||current.state}${e.frames.preparing_shot&&current.kind==="local:storyboard_preflight"?` · 正在准备 ${e.frames.preparing_shot}/${e.frames.total_shots} 镜头`:""}。${current.kind==="local:plan_and_queue"?"导演正在读取原文并安排可执行的场景；可能需要几分钟。":""}`:errors.length?"已完成的文件保留。查看错误后重试失败任务，或修改计划。":finalReady?"已完成字幕与声音后期。请播放上方成片，检查故事、人物、动作和声音；生成完成不等于质量验收。":assembled||shotsDone?"真实动画已保存。后期仍需检查声音衔接、对白字幕与成片，不需要重新生成已完成镜头。":ready?"检查每个镜头的角色、站位、起止姿态和动作因果，再投入动画生成。":e.frames.stale?"计划已经改变，旧分镜不能用于新一轮动画。":"可以先准备角色与分镜，确认故事和画面。";
  if(proof&&!errors.length){
    $("#run-title").textContent=proofDone?"动作测试已完成 · 等待审片":"局部动作测试 · 非完整成片";
    $("#run-description").textContent=proofDone?"请在对应镜头卡片播放测试，检查交锋动作与衔接。已完成镜头保留，完整成片尚未生成。":`仅测试已审核的 ${jobs.map(j=>j.shot).filter(Boolean).join("、")} 号镜头。${current?.shot?`当前镜头 ${current.shot}：${labels[current.state]||current.state}。`:""}不会自动重做全片。`;
  }
  $("#run-progress").value=jobs.length?Math.round(done/jobs.length*100):0;
  $("#run-estimate").textContent=`本次 ${done}/${jobs.length} 个任务完成${e.remaining_minutes[1]?` · 剩余 H3 工作量约 ${e.remaining_minutes[0]}–${e.remaining_minutes[1]} 分钟，另加排队、冷启动和后期`:""}。`;
  if(current?.kind==='local:plan_and_queue')$("#run-progress").removeAttribute('value');
  if(e.manual_images?.enabled&&!active.length&&!errors.length){const p=e.manual_images;$("#run-progress").value=p.total?Math.round(100*p.done/p.total):0;$("#run-estimate").textContent=p.total?`已收到 ${p.done}/${p.total} 张图片`:'等待剧本与图片任务';}
  $("#local-run-hint").textContent=e.manual_images?.enabled&&!active.length?'网页出图等待期间，本作品不占用模型。你可以关闭页面，稍后回来继续上传。':'本机制作时请接通电源，不要合盖或手动睡眠。可以关闭浏览器和 Codex 对话，但不要关闭工作室。';
  $("#stop-run").hidden=!active.length;$("#revise-episode").disabled=!!active.length||state.busy||!e.shots.length;
  $("#job-list").innerHTML=jobs.map(j=>`<div class="job-row"><span>${j.shot?`镜头 ${j.shot} · `:""}${esc(kinds[j.kind]||j.kind)}</span><span>${esc(labels[j.state]||j.state)}</span></div>`).join("");
  if(String(e.run.operation||'').startsWith('image_tool')){
    const adopted=e.run.operation==='image_tool_adopted',saved=jobs.some(j=>j.state==='succeeded');
    $("#run-title").textContent=adopted?'候选图已采用':active.length?'图像工具运行中':errors.length?'本次图像编辑未完成':saved?'候选图已保存 · 待比较':'图像任务已停止';
    $("#run-description").textContent=adopted?'已应用到选定图片任务。如有依赖图片失效，补齐后再开始动画；旧图和视频保留。':'结果在图片工作台的本机工具区。生成候选不会替换原图，也不代表产生了新视频。';
  }
  $("#run-errors").innerHTML=errors.map(j=>`<div class="error-card"><strong>${esc(errorHelp(j.error).title)}</strong><details><summary>查看技术详情</summary><p>${esc(j.error||"任务被中断，输出保留。")}</p></details>${j.state==="failed"||j.state==="interrupted"?`<p><button class="quiet" data-retry="${esc(j.id)}">重试此任务</button></p>`:""}</div>`).join("")+(reviewing?`<div class="error-card">导演审查：${esc(e.frames.review.notes)}<ul>${e.frames.review.defects.map(d=>`<li>${esc(d)}</li>`).join("")}</ul></div>`:"");
const action=$("#next-action");if(!active.length&&jobs.some(j=>j.state==="cancelled"||j.state==="interrupted")){action.innerHTML=`<button id="resume-button" class="primary wide">继续本次制作 →</button><p class="caption">保留已完成任务；仅继续或补做未完成部分。</p>`;}else if(active.length||errors.length||finalReady){action.innerHTML="";}else if(ready&&e.run.phase!=="animation"&&e.run.phase!=="final_review"){action.innerHTML=`<label class="inline"><input id="frames-reviewed" type="checkbox" ${state.reviewedDigest===frameReviewKey(e)?"checked":""}>我已检查角色、分镜与衔接</label><button id="animate-button" class="primary wide" ${state.busy?"disabled":""}>用这些分镜生成动画 →</button>`;}else if(e.script&&(!ready||e.frames.stale)){action.innerHTML=`<button id="frames-button" class="primary wide" ${state.busy?"disabled":""}>准备角色与分镜 →</button>`;}else{action.innerHTML="";}
  if(proofDone&&ready&&e.capabilities?.reuse_proof_jobs){
    action.innerHTML=`<label class="inline"><input id="frames-reviewed" type="checkbox" ${state.reviewedDigest===frameReviewKey(e)?"checked":""}>我已检查分镜、动作测试与转场</label><button id="animate-button" class="primary wide" ${state.busy?"disabled":""}>保留测试镜头，继续生成整片 →</button><p class="caption">只生成剩余镜头，随后统一超分、配字幕并拼接。成功测试不会重做。</p>`;
  }else if(proofDone&&ready&&!e.capabilities?.reuse_proof_jobs){
    action.innerHTML=`<p class="caption">测试已完成。服务仍是更新前的版本，请先通过“启动 / 关闭”关闭服务，再运行 Start-MythoFrame.cmd。重启后可保留成功镜头继续整片；现在不要从头生成。</p>`;
  }else if(!active.length&&!errors.length&&!jobs.some(j=>j.state==="cancelled"||j.state==="interrupted")&&(proofDone||pendingArt)){
    action.innerHTML=`<p class="caption">${esc(e.frames.pending_reason||"先审查已生成的动作测试，再继续尚未完成的镜头。不要重复生成已完成素材。")}</p>`;
  }
  if(!String(e.run.operation||"").startsWith("image_tool")&&e.manual_images?.enabled&&e.manual_images.total>0&&!active.length&&!errors.length&&!ready){
    $("#run-title").textContent="等待网页生成的图片";
    $("#run-description").textContent=`已收到 ${e.manual_images.done}/${e.manual_images.total} 张。到左侧网页出图工作台复制提示词和上传图片。可以关闭页面，下次继续；等待期间不运行模型。`;
    action.innerHTML='<p class="caption">补齐全部图片后，才会开放整片动画生成。不会自动用 FLUX 补图。</p>';
  }
}
async function refreshEpisode(){const slug=state.slug;if(!slug)return;try{const result=await api(`/api/studio/${encodeURIComponent(slug)}`);if(state.slug===slug){renderEpisode(result);state.failures=0;}}catch(error){if(++state.failures===1)message(error.message);}}
async function mutate(action,extra={}){if(state.busy)return;state.busy=true;clearMessage();try{await api(`/api/studio/${encodeURIComponent(state.slug)}/${action}`,{expected_revision:state.episode.revision,...extra});state.frameKey="";await refreshEpisode();}catch(error){message(error.message);await refreshEpisode();}finally{state.busy=false;}}
$("#brief-form").addEventListener("input",storeDraft);$("#brief-form").addEventListener("change",storeDraft);
$("#brief-form").addEventListener("submit",async event=>{event.preventDefault();if(state.busy)return;state.busy=true;$("#create-button").disabled=true;clearMessage();try{const data=Object.fromEntries(new FormData(event.target));data.target_seconds=Number(data.target_seconds);data.production_mode=event.target.production_mode.value;const reference=$("#source-reference").files[0];if(reference){if(reference.size>10*1024*1024)throw new Error("角色参考图不能超过 10 MB。");const encoded=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(",")[1]);reader.onerror=()=>reject(new Error("参考图读取失败。"));reader.readAsDataURL(reference);});data.source_images=[{name:reference.name,content_type:reference.type,data_base64:encoded}];}const result=await api("/api/studio/episodes",data);await openEpisode(result.slug);}catch(error){message(error.message);}finally{state.busy=false;estimate();}});
$("#clear-draft").onclick=()=>{if(confirm("清空此浏览器保存的原文草稿？已经创建的项目不会删除。")){$("#source-text").value="";storeDraft();}};
$("#new-episode").onclick=home;$("#back-home").onclick=home;$("#show-all").onchange=renderProjects;$("#refresh-status").onclick=runtime;
$("#episode-list").onclick=event=>{const button=event.target.closest("[data-episode]");if(button)openEpisode(button.dataset.episode);};
document.querySelector(".tabs").onclick=event=>{const button=event.target.closest("[data-tab]");if(button)setTab(button.dataset.tab);};
document.querySelector(".tabs").onkeydown=event=>{if(!["ArrowLeft","ArrowRight","Home","End"].includes(event.key))return;event.preventDefault();const i=tabs.indexOf(state.tab), next=event.key==="Home"?0:event.key==="End"?tabs.length-1:(i+(event.key==="ArrowRight"?1:tabs.length-1))%tabs.length;setTab(tabs[next]);$("#tab-"+tabs[next]).focus();};
$("#next-action").onclick=event=>{if(event.target.id==="resume-button")mutate("resume");if(event.target.id==="frames-button")mutate("storyboards");if(event.target.id==="animate-button"){if(!$("#frames-reviewed").checked){message("请先检查角色、分镜和镜头衔接，并勾选确认。");return;}mutate("generate",{reviewed:true});}};
$("#stop-run").onclick=()=>{if(confirm("停止本次制作？已完成文件保留，正在执行的步骤可能需要一点时间退出。"))mutate("stop");};
$("#next-action").onchange=event=>{if(event.target.id==="frames-reviewed")state.reviewedDigest=event.target.checked?frameReviewKey(state.episode):"";};
$("#revise-episode").onclick=()=>mutate("revise",{feedback:$("#director-feedback").value});
async function retryFromButton(button){if(state.busy)return;state.busy=true;button.disabled=true;try{const job=state.episode.jobs.find(j=>j.id===button.dataset.retry);if(job?.kind==='local:plan_and_queue'){await runtime();if(state.episode.brief.planner_provider!=='local_ollama'&&state.episode.brief.planner_provider!=='local_bonsai'&&!state.director?.ready)throw new Error(state.director?.message||'请先连接 Codex。');}await api(`/api/jobs/${button.dataset.retry}/retry`,{});await refreshEpisode();}catch(error){message(error.message);}finally{state.busy=false;button.disabled=false;}}
$("#run-errors").onclick=event=>{const button=event.target.closest("[data-retry]");if(button)retryFromButton(button);};
$("#workflow-banner").onclick=async event=>{const recover=event.target.closest('[data-recover-director]');if(recover){if(confirm('保留原文和失败记录，用所选导演重新生成剧本与图片任务？不会生成视频。'))await mutate('retry-planning',{provider:recover.dataset.recoverDirector});return;}const retry=event.target.closest('[data-retry]'),tab=event.target.closest('[data-go-tab]');if(retry)return retryFromButton(retry);if(tab){setTab(tab.dataset.goTab);return;}if(event.target.closest('[data-check-director]')){await runtime();message(state.director?.message||'连接检查未完成。');}};
$("#manual-art-panel").onclick=async event=>{
  if(event.target.id==="manual-art-start"){mutate("manual-images");return;}
  const choice=event.target.closest('[data-art-task]');if(choice){state.artTask=choice.dataset.artTask;renderArtworkDesk(state.episode);return;}
  const button=event.target.closest("[data-copy-art]");if(!button)return;
  const task=state.episode.manual_images.tasks.find(t=>t.id===button.dataset.copyArt);
  try{await navigator.clipboard.writeText(task.prompt);button.textContent="已复制 ✓";}catch{const field=$(`[data-prompt="${task.id}"]`);field.focus();field.select();message("浏览器不允许自动复制；提示词已选中，请按 Ctrl+C。");}
};
$("#manual-art-panel").onchange=async event=>{
  const input=event.target.closest("[data-upload-art]");if(!input||!input.files[0]||state.busy)return;
  const task=state.episode.manual_images.tasks.find(t=>t.id===input.dataset.uploadArt), file=input.files[0];
  if(file.size>10*1024*1024){message("图片不能超过 10 MB，请上传 PNG/JPG/WebP 原图。");input.value="";return;}
  if(task.image.path&&!confirm("替换此参考图后，依赖它的后续图片需要重新上传。旧文件和视频仍保留。继续？")){input.value="";return;}
  const slug=state.slug, revision=state.episode.revision;state.busy=true;input.disabled=true;clearMessage();
  try{const encoded=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result.split(',')[1]);r.onerror=()=>reject(new Error('图片读取失败'));r.readAsDataURL(file);});
    const result=await api(`/api/studio/${encodeURIComponent(slug)}/manual-image`,{expected_revision:revision,task_id:task.id,input_sha256:task.input_sha256,image:{name:file.name,content_type:file.type,data_base64:encoded}});
    message(result.invalidated.length?`图片已保存。以下依赖图片需要重新出图：${result.invalidated.join('、')}`:`${task.label}已保存。可选择左侧下一张图片任务。`);
  }catch(error){message(error.message);}finally{state.busy=false;input.disabled=false;input.value="";if(state.slug===slug)await refreshEpisode();}
};
$("#help-open").onclick=()=>$("#help-dialog").showModal();$("#help-close").onclick=()=>$("#help-dialog").close();$("#shutdown-app").onclick=async()=>{if(!confirm("关闭工作室与其管理的模型服务？未完成任务将中断。"))return;try{await api("/api/shutdown",{});$("#help-dialog").close();message("MythoFrame 正在关闭。下次运行 Start-MythoFrame.cmd 即可重新启动。");}catch(error){message(error.message);}};
window.addEventListener("hashchange",()=>{const match=location.hash.match(/^#episode=(.+)$/);if(match){const slug=decodeURIComponent(match[1]);if(slug!==state.slug)openEpisode(slug);}else if(state.slug)home();});
(async()=>{try{const draft=JSON.parse(localStorage.getItem("mythoframe.episode-brief")||"null");if(draft)for(const [key,value] of Object.entries(draft))if($("#brief-form").elements.namedItem(key))$("#brief-form").elements.namedItem(key).value=value;}catch{}estimate();try{state.token=(await api("/api/session")).mutation_token;await Promise.all([loadProjects(),runtime()]);const match=location.hash.match(/^#episode=(.+)$/);if(match)await openEpisode(decodeURIComponent(match[1]));}catch(error){message(error.message);}setInterval(()=>{if(state.slug&&!state.busy&&!document.hidden)refreshEpisode();},5000);})();
