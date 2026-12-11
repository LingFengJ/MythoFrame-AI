/* Local image candidates are explicit: never silently replace source artwork. */
(() => {
  const escapeHTML = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const terminal = new Set(['succeeded','failed','cancelled','interrupted']);
  const names = {sdxl_draft:'SDXL 动漫概念图',sdxl_style:'SDXL 动漫风格化',fibo_edit:'FIBO 指令修图',birefnet_mask:'BiRefNet 前景遮罩',h3_image:'H3 Image（已停用）'};
  const states = {queued:'排队中',running:'正在本机生成',succeeded:'候选已保存',failed:'未完成',cancelled:'已停止',interrupted:'已中断'};
  let episode, helpers, slug = '', sourceFile = null, sourceURL = '', drawing = false, lastPoint = null, hasMask = false, busy = false;
  let maskCanvas = document.createElement('canvas');
  const panel = () => document.querySelector('#image-tool-panel');
  const field = name => panel().querySelector(`[name="${name}"]`);
  function note(text) { panel().querySelector('[data-tool-message]').textContent = text; }
  async function encoded(file) {
    if (file.size > 10*1024*1024) throw new Error('图片最大 10MB，请使用下载的 PNG/JPG/WebP 原图。');
    const data = await new Promise((resolve,reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]); reader.onerror = () => reject(new Error('图片读取失败。')); reader.readAsDataURL(file); });
    return {name:file.name,content_type:file.type,data_base64:data};
  }
  function resetMask() {
    if (!sourceFile) return;
    const ctx = maskCanvas.getContext('2d'); ctx.fillStyle = '#000'; ctx.fillRect(0,0,maskCanvas.width,maskCanvas.height);
    hasMask = false; paintPreview();
    const uploaded=field('mask_file');if(uploaded)uploaded.value='';
  }
  function clearSourceImage(){
    if(sourceURL)URL.revokeObjectURL(sourceURL);sourceURL='';sourceFile=null;hasMask=false;
    field('image').value='';field('mask_file').value='';panel().querySelector('[data-mask-editor]').hidden=true;
    field('mode').value='sdxl_draft';updateMode();
  }
  function paintPreview() {
    const visible = panel().querySelector('canvas');
    if (!visible || !sourceFile) return;
    const ctx = visible.getContext('2d'); ctx.clearRect(0,0,visible.width,visible.height);
    ctx.drawImage(maskCanvas,0,0); // luminance mask preview blended over the original img
    visible.style.opacity = hasMask ? '.48' : '0';
  }
  function pointer(event) {
    const canvas = event.currentTarget, box = canvas.getBoundingClientRect();
    return {x:(event.clientX-box.left)*canvas.width/box.width,y:(event.clientY-box.top)*canvas.height/box.height};
  }
  function stroke(event) {
    if (!drawing || !sourceFile) return;
    event.preventDefault();
    const p=pointer(event), ctx=maskCanvas.getContext('2d');
    ctx.strokeStyle='#fff';ctx.fillStyle='#fff';ctx.lineCap='round';ctx.lineJoin='round';
    ctx.lineWidth=Number(field('brush').value)*maskCanvas.width/600;
    if(lastPoint){ctx.beginPath();ctx.moveTo(lastPoint.x,lastPoint.y);ctx.lineTo(p.x,p.y);ctx.stroke();}
    else {ctx.beginPath();ctx.arc(p.x,p.y,ctx.lineWidth/2,0,2*Math.PI);ctx.fill();}
    lastPoint=p;hasMask=true;paintPreview();
  }
  async function setSource(file) {
    if (!file) return;
    const selectedSlug=slug;
    await encoded(file); // validate size/readability before changing the selection
    const url=URL.createObjectURL(file), img=new Image();
    try {await new Promise((resolve,reject)=>{img.onload=resolve;img.onerror=()=>reject(new Error('无法读取原图。'));img.src=url;});}
    catch(error){URL.revokeObjectURL(url);throw error;}
    if(slug!==selectedSlug){URL.revokeObjectURL(url);return;}
    if(Math.min(img.naturalWidth,img.naturalHeight)<256||img.naturalWidth*img.naturalHeight>16*1024*1024){URL.revokeObjectURL(url);throw new Error('原图至少256像素，涂抹修图建议不超过1600万像素。');}
    if(sourceURL)URL.revokeObjectURL(sourceURL);
    sourceURL=url;sourceFile=file;
    const canvas=panel().querySelector('canvas');canvas.width=maskCanvas.width=img.naturalWidth;canvas.height=maskCanvas.height=img.naturalHeight;
    panel().querySelector('[data-source-preview]').src=url;resetMask();
    panel().querySelector('[data-mask-editor]').hidden=false;
    if(field('mode').value==='sdxl_draft')field('mode').value='sdxl_style';
    updateMode();note('原图已载入。修图模式可直接涂出要修改的部位；原图文件不会改变。');
  }
  function updateMode(){
    const mode=field('mode').value;
    const isMatte=mode==='birefnet_mask';
    field('prompt').placeholder=mode==='fibo_edit'?'例如：只将白衣袖口改成深绿色，保持人物脸、动作、衣服其他部分和背景不变。':mode==='sdxl_draft'?'1boy, adult man, black hair, white hanfu, serious expression, upper body, anime screencap, cinematic lighting':'anime screencap, cel shading, clean lineart, cinematic lighting';
    panel().querySelector('[data-mode-help]').textContent=mode==='sdxl_draft'?'从简短英文标签生成动漫概念图。没有身份参考绑定，不自动用于连续剧人物。':mode==='sdxl_style'?'以原图构图为底，低强度转动漫风格；仍可能改变脸或服装，请先比较。建议简短英文描述。':'描述要改的内容。可在原图上涂抹修复范围；黑色未涂区域取回原图。未涂抹则是整图编辑。';
    panel().querySelector('[data-brush-controls]').hidden=mode!=='fibo_edit';
    field('prompt').required=!isMatte;
    field('prompt').closest('label').hidden=isMatte;
    field('seed').closest('label').hidden=isMatte;
    field('denoise').closest('label').hidden=mode!=='sdxl_style';
    const status=episode.image_tools?.status||{},active=(episode.image_tools?.jobs||[]).some(j=>!terminal.has(j.state));
    const action=panel().querySelector('[data-tool-generate]');
    action.disabled=busy||active||!(isMatte?status.birefnet_ready:mode==='fibo_edit'?status.fibo_ready:status.sdxl_ready);
    action.textContent=isMatte?'提取前景遮罩':'生成候选图 · 原图不变';
    if(isMatte)panel().querySelector('[data-mode-help]').textContent=status.birefnet_ready
      ?'上传原图即可，不用写提示词。输出同尺寸黑白 PNG：白色为前景，可下载后在 FIBO 中作为修改区域。请检查头发和道具边缘。'
      :'当前运行库还未启用 BiRefNet。需要已验证的 ComfyUI 0.48 和本地权重。';
    panel().querySelector('[data-tool-availability]').textContent=status.runtime_ready?'实验工具：先生成候选、再比较和采用。不会自动覆盖原图。':'本机图像工具正在准备，尚未启用；不会临时下载模型或调用图像 API。';
  }
  async function submit(event){
    event.preventDefault();if(busy)return;
    const capturedSlug=slug, mode=field('mode').value;
    busy=true;updateMode();note('正在保存图像任务…');
    try{
      if(mode!=='sdxl_draft'&&!sourceFile)throw new Error('请先选择原图。');
      if(mode==='sdxl_draft'&&sourceFile)throw new Error('已经载入原图，请改选动漫风格化或修图。');
      const body={expected_revision:episode.revision,mode,prompt:field('prompt').value,seed:Number(field('seed').value),denoise:Number(field('denoise').value)};
      if(sourceFile)body.image=await encoded(sourceFile);
      if(mode==='fibo_edit'&&field('mask_file').files[0])body.mask=await encoded(field('mask_file').files[0]);
      else if(mode==='fibo_edit'&&hasMask)body.mask={name:'repair-mask.png',content_type:'image/png',data_base64:maskCanvas.toDataURL('image/png').split(',')[1]};
      if(slug!==capturedSlug)return;
      const result=await helpers.api(`/api/studio/${encodeURIComponent(capturedSlug)}/image-tool`,body);
      note(result.message);if(slug===capturedSlug)await helpers.refresh();
    }catch(error){note(error.message);}finally{busy=false;if(slug===capturedSlug)updateMode();}
  }
  function results(){
    const host=panel().querySelector('[data-tool-results]'),jobs=episode.image_tools?.jobs||[];
    const key=JSON.stringify([jobs,episode.manual_images?.tasks.map(t=>[t.id,t.ready_for_upload,t.input_sha256,t.image?.sha256])]);
    if(host.dataset.key===key)return;host.dataset.key=key;
    const tasks=episode.manual_images?.enabled?episode.manual_images.tasks.filter(t=>t.ready_for_upload):[];
    host.innerHTML=jobs.map(job=>{
      const mask=job.mode==='birefnet_mask';
      const path=job.output?.image?.path;
      const url=path?helpers.fileURL(path):'';
      const label=mask?'白色前景遮罩':episode.manual_images?.tasks.some(t=>t.image?.generation?.job_id===job.id)?'已采用到分镜':'候选 · 尚未采用';
      return `<article class="image-tool-result">
        <div class="section-top"><h3>${escapeHTML(names[job.mode]||job.mode)}</h3><span>${escapeHTML(states[job.state]||job.state)}</span></div>
        ${job.error?`<p role="alert">${escapeHTML(job.error)}</p>`:''}
        ${!terminal.has(job.state)?`<button type="button" data-tool-cancel="${escapeHTML(job.id)}" class="quiet">停止此图像任务</button>`:''}
        ${url?`<div class="image-tool-compare">
          ${job.source?.path?`<figure><img src="${helpers.fileURL(job.source.path)}" alt="未修改的原图"><figcaption>原图 · 保留</figcaption></figure>`:''}
          <figure><a href="${url}" target="_blank" rel="noopener"><img src="${url}" alt="${label}"></a><figcaption>${label}</figcaption></figure></div>
          <a href="${url}" download>${mask?'下载遮罩 PNG':'下载候选原图'}</a>
          ${mask?'':tasks.length?`<div class="image-tool-adopt"><label>用于哪个图片任务<select data-tool-target="${escapeHTML(job.id)}">${tasks.map(t=>`<option value="${escapeHTML(t.id)}">${escapeHTML(t.label)}</option>`).join('')}</select></label><button type="button" data-tool-adopt="${escapeHTML(job.id)}" class="quiet">采用到该图片任务</button></div>`:'<p class="caption">若要替换分镜，先在上方启用图片上传任务。</p>'}`:''}
        </article>`;
    }).join('')||'<p class="caption">还没有候选图。生成结果会保留在本机，刷新后仍能查看。</p>';
  }
  function initialize(){
    panel().innerHTML=`<h2>本机动漫出图与修图</h2><p class="caption" data-tool-availability></p><form class="image-tool-form"><label>这次要做什么<select name="mode"><option value="sdxl_style">把原图转为动漫风格 · SDXL</option><option value="fibo_edit">按指令改图／局部编辑 · FIBO</option><option value="sdxl_draft">从文字画动漫概念图 · SDXL</option></select></label><p class="caption" data-mode-help></p><label>原图<input name="image" type="file" accept="image/png,image/jpeg,image/webp"></label><div data-mask-editor hidden><div class="image-tool-canvas"><img data-source-preview alt="待编辑的原图"><canvas aria-label="用鼠标或触摸涂抹要修复的区域"></canvas></div><div data-brush-controls><label>修复笔刷大小<input name="brush" type="range" min="5" max="150" value="35"></label><button type="button" data-clear-mask class="quiet">清除涂抹</button><p class="caption">拖动涂出要修的部位。未涂抹部分将与原图合成保留；范围边缘仍需要检查。</p></div></div><label>绘图描述／修改内容<textarea name="prompt" rows="4" required maxlength="10000" placeholder="例如：只修复人物右手，使五根手指自然握住剑柄；保持脸、衣服、背景和站位不变。"></textarea></label><div class="two-col"><label>风格化强度<input name="denoise" type="number" min="0.1" max="0.6" step="0.05" value="0.3"></label><label>固定种子<input name="seed" type="number" min="0" max="2147483647" value="20261107"></label></div><button data-tool-generate type="submit" class="primary">生成候选图 · 原图不变</button><p data-tool-message role="status" aria-live="polite"></p></form><div data-tool-results></div>`;
    panel().querySelector('form').onsubmit=submit;
    const matteOption=new Option('提取前景遮罩 · BiRefNet','birefnet_mask');
    field('mode').add(matteOption);
    const presets=document.createElement('div');presets.className='image-tool-presets';
    presets.innerHTML='<label>从现有图片任务开始<select data-tool-preset aria-label="选择现有角色或分镜"></select></label><button type="button" data-load-preset class="quiet">载入原图／英文分镜描述</button><p class="caption">SDXL 可使用计划中已有的英文描述；修图模式仍请写清要修改的细节。首次调用需要校验模型并启动引擎，准备期间不会占满 GPU。</p>';
    panel().querySelector('form').before(presets);
    presets.querySelector('button').onclick=async()=>{
      const capturedSlug=slug;
      const task=episode.manual_images?.tasks.find(t=>t.id===presets.querySelector('select').value);
      if(!task)return;
      try{
        if(task.image?.path){const response=await fetch(helpers.fileURL(task.image.path));if(!response.ok)throw new Error('原图读取失败，请刷新。');const blob=await response.blob();if(slug!==capturedSlug)return;await setSource(new File([blob],task.image.path.split('/').pop(),{type:blob.type||'image/png'}));}
        else if(['fibo_edit','birefnet_mask'].includes(field('mode').value))throw new Error('这个图片任务还没有原图，请先生成或上传原图。不会套用上一任务的图片。');
        else clearSourceImage();
        if(slug!==capturedSlug)return;
        if(field('mode').value.startsWith('sdxl')){
          const number=task.roles?.[0]?.[0],shot=episode.shots.find(s=>Number(s.shot_number)===Number(number));
          const text=task.id==='cast'?episode.characters.map(c=>c.reference_prompt||c.consistency_prompt||'').join('; '):shot?.image_prompt;
          if(text)field('prompt').value=('anime screencap, cel shading, clean lineart, '+text).slice(0,2000);
        }
        note(task.image?.path?'已载入当前任务原图。生成结果仍先作为候选。':'此任务还没有原图；可以先使用计划中的英文描述生成概念图。');
      }catch(error){note(error.message);}
    };
    field('mode').onchange=updateMode;
    field('image').onchange=async event=>{try{await setSource(event.target.files[0]);}catch(error){note(error.message);}};
    const canvas=panel().querySelector('canvas');
    canvas.onpointerdown=event=>{if(field('mode').value!=='fibo_edit')return;field('mask_file').value='';drawing=true;lastPoint=null;canvas.setPointerCapture(event.pointerId);stroke(event);};
    canvas.onpointermove=stroke;canvas.onpointerup=canvas.onpointercancel=()=>{drawing=false;lastPoint=null;};
    panel().querySelector('[data-clear-mask]').onclick=resetMask;
    const maskLabel=document.createElement('label');
    maskLabel.textContent='已有黑白遮罩（可选；也可直接在原图上涂）';
    const maskInput=document.createElement('input');maskInput.type='file';maskInput.name='mask_file';maskInput.accept='image/png,image/jpeg,image/webp';
    maskInput.onchange=()=>{if(!maskInput.files[0])return;const ctx=maskCanvas.getContext('2d');ctx.fillStyle='#000';ctx.fillRect(0,0,maskCanvas.width,maskCanvas.height);hasMask=false;paintPreview();note('已选择黑白遮罩文件，将使用这个文件；重新涂抹会改用画笔选区。');};
    maskLabel.append(maskInput);panel().querySelector('[data-brush-controls]').append(maskLabel);
    const clearSource=document.createElement('button');clearSource.type='button';clearSource.className='quiet';clearSource.textContent='清除原图，改为文生图';
    clearSource.onclick=clearSourceImage;
    field('image').closest('label').after(clearSource);
    panel().querySelector('[data-tool-results]').onclick=async event=>{
      const adopt=event.target.closest('[data-tool-adopt]'),cancel=event.target.closest('[data-tool-cancel]');
      if(!adopt&&!cancel||busy)return;
      try{
        busy=true;
        if(cancel){await helpers.api(`/api/jobs/${encodeURIComponent(cancel.dataset.toolCancel)}/cancel`,{});note('已请求停止此图像任务。');}
        else{
          const target=panel().querySelector(`[data-tool-target="${adopt.dataset.toolAdopt}"]`).value;
          const task=episode.manual_images.tasks.find(t=>t.id===target);
          if(!confirm(`采用到“${task.label}”？依赖这张图的后续分镜将失效，需要重新制作；旧图和视频保留。`))return;
          await helpers.api(`/api/studio/${encodeURIComponent(slug)}/adopt-image-tool`,{expected_revision:episode.revision,job_id:adopt.dataset.toolAdopt,task_id:task.id,input_sha256:task.input_sha256});
          note('已采用候选图，旧图和生成来源记录保留。');
        }
        await helpers.refresh();
      }catch(error){note(error.message);}finally{busy=false;updateMode();}
    };
  }
  window.MythoFrameImageTools={render(current,callbacks){
    episode=current;helpers=callbacks;if(!panel())return;
    if(slug!==current.slug){slug=current.slug;if(sourceURL)URL.revokeObjectURL(sourceURL);sourceURL='';sourceFile=null;hasMask=false;initialize();}
    const select=panel().querySelector('[data-tool-preset]'),tasks=current.manual_images?.tasks||[];
    const presetsKey=JSON.stringify(tasks.map(t=>[t.id,t.label,t.image?.sha256]));
    if(select.dataset.key!==presetsKey){const previous=select.value;select.innerHTML=tasks.map(t=>`<option value="${escapeHTML(t.id)}">${escapeHTML(t.label)}${t.image?.path?' · 有原图':' · 仅计划'}</option>`).join('');if(tasks.some(t=>t.id===previous))select.value=previous;select.dataset.key=presetsKey;select.closest('.image-tool-presets').hidden=!tasks.length;}
    const jump=document.querySelector('#open-image-tools');if(jump)jump.onclick=()=>{panel().scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'start'});panel().focus({preventScroll:true});};
    updateMode();results();
  }};
})();
