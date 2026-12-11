"use strict";
window.MythoVoiceTools = (() => {
  const drafts = new Map();
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  function render(episode, context) {
    const panel = document.getElementById("voice-tool-panel");
    if (!panel) return;
    const data = episode.voice_tools || {status:{ready:false,voices:{}},lines:[],jobs:[],cast:{}};
    const key = JSON.stringify([episode.slug, data]);
    if (panel.dataset.snapshot === key) return;
    panel.dataset.snapshot = key;
    const draft = drafts.get(episode.slug) || {cast:{...data.cast,...data.policy?.cast},mode:data.policy?.mode||"native",instruct:data.policy?.instruct||"自然、清晰，情绪克制，只说台词。"};
    drafts.set(episode.slug, draft);
    const speakers = [...new Set(data.lines.map(line => line.speaker))];
    const choices = Object.entries(data.status.voices || {});
    for (const [index, speaker] of speakers.entries()) {
      if (!choices.some(([value]) => value === draft.cast[speaker])) draft.cast[speaker] = choices[index % Math.max(1, choices.length)]?.[0] || "";
    }
    panel.innerHTML = `<h2>角色配音与试听</h2><p class="caption">为每位说话人固定声线。试听只生成独立 WAV，不会盖掉原片对白、环境声或配乐，也不代表口型已对齐。保存设置后，下一次动画可使用这些声音。</p>
      ${!data.status.ready?'<p role="status" class="caption">本机声线工具尚未就绪；不会在点击时偷偷下载模型。</p>':""}
      ${data.lines.length?`<form id="voice-preview-form"><div class="two-col">${speakers.map(speaker => `<label>${esc(speaker)}<select data-voice-speaker="${esc(speaker)}">${choices.map(([value,label])=>`<option value="${esc(value)}" ${draft.cast[speaker]===value?"selected":""}>${esc(label)}</option>`).join("")}</select></label>`).join("")}</div>
      <label>语气说明<input name="instruct" maxlength="200" value="${esc(draft.instruct)}"></label>
      <label>接下来动画的配音方式<select name="speech_mode"><option value="native" ${draft.mode==="native"?"selected":""}>H3 原生音画</option><option value="fixed_narration" ${draft.mode==="fixed_narration"?"selected":""}>固定旁白 · 角色仍用原生表演（试验）</option><option value="fixed_all" ${draft.mode==="fixed_all"?"selected":""}>固定全部声线 · 按声音重新生成音画（试验）</option></select></label><p class="caption">先合成台词，再把实际声音作为 H3 时间锚点生成音画，最后统一混音导出。旁白要求画内人物闭嘴。不会给旧视频强行套新声音；口型与听感仍需审片。</p><button type="button" id="save-audio-policy">保存声线，用于接下来的动画</button>
      <fieldset><legend>选择要试听的台词（最多 30 句）</legend>${data.lines.map((line,index)=>`<label class="inline"><input type="checkbox" name="line_id" value="${Number(line.line_id)}" ${index<3?"checked":""}><span>${esc(line.speaker)}：${esc(line.text)}</span></label>`).join("")}</fieldset>
      <button type="submit" class="primary" ${data.status.ready?"":"disabled"}>生成所选声线试听</button></form>`:'<p>先生成剧本与分镜，这里会列出对白和旁白。</p>'}
      <div id="voice-preview-results">${data.jobs.map(job=>`<section class="voice-result"><h3>${esc(({queued:"排队中",running:"正在合成",succeeded:"试听已生成",failed:"合成失败",cancelled:"已停止",interrupted:"已中断"})[job.state]||job.state)}</h3>
        ${job.error?`<p role="status">${esc(job.error)}</p>`:""}
        ${job.state==="running"?`<p role="status">${esc(({verifying_runtime:"正在校验运行库，尚未进行 GPU 合成",verifying_voice_weights:"正在校验声线模型，尚未进行 GPU 合成",loading_voice_model:"正在加载声线模型",running:`已合成 ${job.progress?.completed||0}/${job.progress?.total||0} 句`})[job.progress?.phase]||"准备本机语音任务")}</p>`:""}
        ${(job.output.clips||[]).map(clip=>`<p>${esc(clip.speaker)}：${esc(clip.text)}</p><audio controls preload="none" aria-label="${esc(clip.speaker)}的声线试听" src="${esc(context.fileURL(clip.path))}"></audio><p><a download href="${esc(context.fileURL(clip.path))}">下载 WAV</a></p>`).join("")}
        ${["failed","interrupted"].includes(job.state)?`<button type="button" data-voice-retry="${esc(job.id)}">重试这个试听任务</button>`:""}
        ${["queued","running"].includes(job.state)?`<button type="button" data-voice-cancel="${esc(job.id)}">停止这个试听任务</button>`:""}</section>`).join("")}</div>`;
    const form = panel.querySelector("form");
    if (form) {
      form.onchange = () => {
        form.querySelectorAll("[data-voice-speaker]").forEach(select=>{draft.cast[select.dataset.voiceSpeaker]=select.value;});
        draft.instruct = form.elements.instruct.value;
        draft.mode = form.elements.speech_mode.value;
      };
      form.onsubmit = event => {
        event.preventDefault(); form.onchange();
        const lineIds = [...form.querySelectorAll('[name="line_id"]:checked')].map(input=>Number(input.value));
        context.queue({cast:{...draft.cast},instruct:draft.instruct,line_ids:lineIds});
      };
    }
    panel.onclick = event => {
      if(event.target.closest("#save-audio-policy")){form.onchange();context.configure({mode:draft.mode,cast:{...draft.cast},instruct:draft.instruct,expected_policy_sha256:data.policy_sha256});return;}
      const retry=event.target.closest("[data-voice-retry]"), cancel=event.target.closest("[data-voice-cancel]");
      if(retry) context.retry(retry.dataset.voiceRetry);
      if(cancel) context.cancel(cancel.dataset.voiceCancel);
    };
  }
  return {render};
})();
