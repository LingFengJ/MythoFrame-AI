const state = {
  projects: [],
  activeSlug: null,
  snapshot: null,
  mutationToken: null,
  view: "overview",
  jobs: [],
  jobNextCursor: null,
  jobTotal: 0,
  jobStateCounts: {},
  jobPageLoading: false,
  events: [],
  eventCursor: 0,
  refreshPromise: null,
  refreshAgain: false,
  snapshotLoadId: 0,
  projectLoads: new Set(),
  planning: null,
  review: null,
  workbench: null,
  workbenchProviderIds: new Map(),
  workbenchLoadId: 0,
  workbenchSwitching: null,
  eventSource: null,
  eventRetry: null,
  providers: [],
  externalEstimate: null,
  seedancePreflight: null,
  pendingApproval: null,
  externalEstimates: new Map(),
  seedancePreflights: new Map(),
  pendingApprovals: new Map(),
  simulationBusy: new Set(),
  shotFilter: "all",
  shotQuery: "",
  taskFilter: "all",
  candidateLimits: new Map(),
  bulkRetryReview: null,
  pendingRequests: 0,
  maintenance: null,
  tempCleanupPlan: null,
  assetCleanupPlan: null,
  maintenanceRefreshId: 0,
  doctor: null,
  nativeAudioPlaybackContext: "",
  nativeAudioPlaybackProofs: new Map(),
  localAI: null,
  localProductionSubmitting: false,
  localProductionFiles: [],
  localGenerationStarting: false,
};

const CANDIDATE_PAGE_SIZE = 12;

function setProjectSnapshot(snapshot) {
  const context = snapshot && state.activeSlug
    ? `${state.activeSlug}\u001f${String(snapshot.revision || "")}`
    : "";
  if (context !== state.nativeAudioPlaybackContext) {
    state.nativeAudioPlaybackProofs.clear();
    state.nativeAudioPlaybackContext = context;
  }
  state.snapshot = snapshot;
}

const $ = (selector) => document.querySelector(selector);
const els = {
  projectList: $("#project-list"),
  pageTitle: $("#page-title"),
  empty: $("#empty-state"),
  dashboard: $("#dashboard"),
  notice: $("#notice"),
  loadingIndicator: $("#loading-indicator"),
  projectTitle: $("#project-title"),
  projectMeta: $("#project-meta"),
  progressRing: $("#progress-ring"),
  progressValue: $("#progress-value"),
  progressLabel: $("#progress-label"),
  stats: $("#stats"),
  stageGrid: $("#stage-grid"),
  nextStageLabel: $("#next-stage-label"),
  requestList: $("#request-list"),
  requestCount: $("#request-count"),
  assetList: $("#asset-list"),
  assetCount: $("#asset-count"),
  validation: $("#validation-panel"),
  shotsGrid: $("#shots-grid"),
  generateSummary: $("#generate-summary"),
  generateNextAction: $("#generate-next-action"),
  generateProviderCard: $("#generate-provider-card"),
  generateInboxCard: $("#generate-inbox-card"),
  generateShotList: $("#generate-shot-list"),
  generatePostList: $("#generate-post-list"),
  localGenerationActions: $("#local-generation-actions"),
  shotSearch: $("#shot-search"),
  shotFilter: $("#shot-filter"),
  shotFilterSummary: $("#shot-filter-summary"),
  jobsSummary: $("#jobs-summary"),
  jobsList: $("#jobs-list"),
  taskFilter: $("#task-filter"),
  tasksBulkRetry: $("#tasks-bulk-retry-button"),
  tasksLoadMore: $("#tasks-load-more-button"),
  bulkRetryReview: $("#bulk-retry-review"),
  eventsList: $("#events-list"),
  eventCursor: $("#event-cursor"),
  fixtureVideo: $("#fixture-video-button"),
  fixtureRender: $("#fixture-render-button"),
  editSummary: $("#edit-summary"),
  editBlockers: $("#edit-blockers"),
  sequenceQa: $("#sequence-qa"),
  editPreview: $("#edit-preview"),
  releaseReviewPanel: $("#release-review-panel"),
  releaseReviewTarget: $("#release-review-target"),
  releaseReviewer: $("#release-reviewer"),
  releaseReviewNotes: $("#release-review-notes"),
  releaseReviewAccepted: $("#release-review-accepted"),
  releaseReviewSave: $("#release-review-save-button"),
  editClipStrip: $("#edit-clip-strip"),
  editTimingEditor: $("#edit-timing-editor"),
  editTimingSave: $("#edit-timing-save-button"),
  editAudioSummary: $("#edit-audio-summary"),
  voiceLineEditor: $("#voice-line-editor"),
  soundCueEditor: $("#sound-cue-editor"),
  editAudioCandidates: $("#edit-audio-candidates"),
  editExportList: $("#edit-export-list"),
  editBuild: $("#edit-build-button"),
  editRender: $("#edit-render-button"),
  storyForm: $("#story-form"),
  historyList: $("#history-list"),
  characterEditor: $("#character-editor"),
  locationEditor: $("#location-editor"),
  sceneEditor: $("#scene-editor"),
  propEditor: $("#prop-editor"),
  worldContinuityRules: $("#world-continuity-rules"),
  consistencyRules: $("#consistency-rules"),
  styleLockForm: $("#style-lock-form"),
  referenceGallery: $("#reference-gallery"),
  siblingPolicy: $("#sibling-policy"),
  shotEditor: $("#shot-editor"),
  reviewStage: $("#review-stage"),
  promptPreview: $("#prompt-preview"),
  reviewRequests: $("#review-request-list"),
  reviewOutputs: $("#review-output-list"),
  appliedBackups: $("#applied-backup-list"),
  providerGrid: $("#provider-grid"),
  doctorGrid: $("#doctor-grid"),
  productionForm: $("#production-profile-form"),
  simulationApproval: $("#simulation-approval"),
  seedanceApproval: $("#seedance-approval"),
  maintenanceStatus: $("#maintenance-status"),
  maintenanceBackupSelect: $("#maintenance-backup-select"),
  tempCleanupPlan: $("#temp-cleanup-plan"),
  assetCleanupPlan: $("#asset-cleanup-plan"),
  packProject: $("#pack-project-button"),
  importBundle: $("#import-bundle-button"),
  importDialog: $("#import-bundle-dialog"),
  importForm: $("#import-bundle-form"),
  mediaDialog: $("#import-media-dialog"),
  mediaForm: $("#import-media-form"),
  dialog: $("#new-project-dialog"),
  form: $("#new-project-form"),
  localProductionDialog: $("#local-production-dialog"),
  localProductionForm: $("#local-production-form"),
  localProductionSubmit: $("#local-production-submit"),
  localProductionFileList: $("#local-production-file-list"),
  localAiDialogStatus: $("#local-ai-dialog-status"),
  localAiGenerateStatus: $("#local-ai-generate-status"),
  localAiSettingsStatus: $("#local-ai-settings-status"),
};

async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (method !== "GET" && state.mutationToken) headers["X-MythoFrame-Token"] = state.mutationToken;
  const trackBusy = options.trackBusy !== false;
  if (trackBusy) setRequestBusy(1);
  try {
    const response = await fetch(path, { ...options, method, headers });
    const payload = await response.json();
    if (!response.ok) {
      const error = new Error(payload.error || `Request failed (${response.status})`);
      error.payload = payload;
      error.status = response.status;
      throw error;
    }
    return payload;
  } finally {
    if (trackBusy) setRequestBusy(-1);
  }
}

function setRequestBusy(delta) {
  state.pendingRequests = Math.max(0, state.pendingRequests + delta);
  const busy = state.pendingRequests > 0;
  document.body.toggleAttribute("data-busy", busy);
  $("#studio-main").setAttribute("aria-busy", String(busy));
  els.loadingIndicator.hidden = !busy;
}

async function loadSession() {
  const session = await api("/api/session");
  state.mutationToken = session.mutation_token;
}

let noticeTimer = null;

function showNotice(message, kind = "success") {
  els.notice.textContent = message;
  els.notice.className = `notice ${kind}`;
  els.notice.setAttribute("role", kind === "error" ? "alert" : "status");
  els.notice.setAttribute("aria-live", kind === "error" ? "assertive" : "polite");
  els.notice.hidden = false;
  if (noticeTimer !== null) window.clearTimeout(noticeTimer);
  noticeTimer = window.setTimeout(() => {
    els.notice.hidden = true;
    noticeTimer = null;
  }, 5000);
}

function localAiMarkup(compact = false, context = "runtime") {
  const status = state.localAI;
  if (!status) return `<article class="local-runtime-card"><div><strong>Checking local AI…</strong><span>Inspecting loopback services and model files.</span></div></article>`;
  const ready = Boolean(status.ready && status.image_ready);
  const comfy = status.services?.comfy || {};
  const ollama = status.services?.ollama || {};
  const h3Present = Object.values(status.models?.h3 || {}).filter((item) => item.present).length;
  const h3Total = Object.keys(status.models?.h3 || {}).length;
  const fluxPresent = Object.values(status.models?.flux2_klein || {}).filter((item) => item.present).length;
  const fluxTotal = Object.keys(status.models?.flux2_klein || {}).length;
  const upscalePresent = Object.values(status.models?.upscaler || {}).filter((item) => item.present).length;
  const upscaleTotal = Object.keys(status.models?.upscaler || {}).length;
  const runtimeInstalled = Boolean(comfy.installed);
  const activeRuntimeJobs = Math.max(0, Number(status.active_runtime_job_count || 0));
  const stopBlocked = activeRuntimeJobs > 0;
  const stopBlockedMessage = stopBlocked
    ? `Stop blocked: ${activeRuntimeJobs} task${activeRuntimeJobs === 1 ? " is" : "s are"} active or awaiting action across this workspace.`
    : "";
  return `<article class="local-runtime-card ${ready ? "ready" : "blocked"}">
    <div class="local-runtime-copy">
      <div><span class="status-dot"></span><strong>${ready ? "Local movie stack ready" : "Local model installation incomplete"}</strong></div>
      <span>${ready ? "Local media engines ready: FLUX 3 images, MiniMax H3 clips with native audio, and local upscaling. Use the studio home page for Codex Luna planning; the legacy offline planner is optional." : "See docs/local-studio.md to set up local generation. The dashboard does not download models."}</span>
      ${compact ? "" : `<small class="local-runtime-note">Stopping idle engines does not pause queued work. Cancel the relevant tasks or use Settings &amp; Doctor → Stop local studio to stop the worker too.</small>`}
      ${stopBlocked ? `<small id="local-engine-stop-blocked-${escapeHtml(context)}" class="local-runtime-note warning" role="status">${escapeHtml(stopBlockedMessage)} Cancel or finish those tasks, or use Stop local studio to stop the worker first.</small>` : ""}
      ${compact ? "" : `<dl class="compact-facts"><div><dt>H3</dt><dd>${h3Present}/${h3Total} files</dd></div><div><dt>FLUX 3</dt><dd>${fluxPresent}/${fluxTotal} files</dd></div><div><dt>Upscaler</dt><dd>${upscalePresent}/${upscaleTotal} files</dd></div><div><dt>Optional Qwen3-VL 8B</dt><dd>${status.models?.ollama?.installed ? "installed" : "not installed · not needed for Luna / H3"}</dd></div><div><dt>GPU profile</dt><dd>RTX 4080 Laptop / 12 GB / balanced 0.5 MP → 1080p</dd></div></dl>`}
    </div>
    <div class="screen-actions local-runtime-actions">
      <button class="button secondary" data-local-ai-action="refresh">Refresh</button>
      <button class="button secondary" data-local-ai-action="start" ${runtimeInstalled ? "" : "disabled"}>Start engines</button>
      <button class="button secondary danger" data-local-ai-action="stop" ${(comfy.managed || ollama.managed) && !stopBlocked ? "" : "disabled"} ${stopBlocked ? `aria-describedby="local-engine-stop-blocked-${escapeHtml(context)}"` : ""} title="${stopBlocked ? escapeHtml(stopBlockedMessage) : "Stop only idle model processes started by MythoFrame."}">Stop idle engines</button>
    </div>
  </article>`;
}

function renderLocalAI() {
  if (els.localAiDialogStatus) els.localAiDialogStatus.innerHTML = localAiMarkup(true, "dialog");
  if (els.localAiGenerateStatus) els.localAiGenerateStatus.innerHTML = localAiMarkup(false, "generate");
  if (els.localAiSettingsStatus) els.localAiSettingsStatus.innerHTML = localAiMarkup(false, "settings");
  if (els.localProductionSubmit) {
    const ready = Boolean(state.localAI?.ready && state.localAI?.image_ready && state.localAI?.offline_planning_ready);
    els.localProductionSubmit.disabled = !ready || state.localProductionSubmitting;
    els.localProductionSubmit.textContent = state.localProductionSubmitting ? "Preparing local project…" : state.localAI?.offline_planning_ready ? "Queue complete local movie" : "Offline planner unavailable · use studio home";
    els.localProductionSubmit.title = ready ? "" : "Use the studio home page and choose Codex Luna. This legacy form requires the optional offline planner and local media models.";
    els.localProductionForm.querySelectorAll('button[value="cancel"]').forEach((button) => {
      button.disabled = state.localProductionSubmitting;
    });
  }
}

async function refreshLocalAI() {
  state.localAI = await api("/api/local-ai");
  renderLocalAI();
  renderLocalGenerationActions();
  return state.localAI;
}

async function localAiAction(action) {
  if (action === "refresh") return refreshLocalAI();
  if (action === "stop") {
    const active = Math.max(0, Number(state.localAI?.active_runtime_job_count || 0));
    if (active) throw new Error(`${active} task${active === 1 ? " is" : "s are"} active or awaiting action across the workspace. Cancel or finish them, or use Stop local studio to stop the worker and managed engines together.`);
    if (!window.confirm("Stop idle Ollama and ComfyUI processes started by MythoFrame? A later queued task may start them again.")) return;
  }
  state.localAI = await api(`/api/local-ai/${action}`, { method: "POST", body: "{}" });
  renderLocalAI();
  showNotice(action === "start" ? "Local AI engines are running on this machine." : "Managed local AI engines stopped.");
}

async function openLocalProductionDialog() {
  await refreshLocalAI();
  const profileSelect = els.localProductionForm.elements.namedItem("generation_profile");
  const turboOption = profileSelect?.querySelector('option[value="turbo"]');
  if (turboOption) {
    turboOption.disabled = !state.localAI?.turbo_ready;
    turboOption.textContent = state.localAI?.turbo_ready
      ? "Official H3 Turbo 8-step — experimental A/B"
      : "Official H3 Turbo 8-step — run installer to add LoRA";
    if (profileSelect.value === "turbo" && turboOption.disabled) profileSelect.value = "balanced";
  }
  renderLocalQualityHelp();
  els.localProductionDialog.showModal();
  els.localProductionForm.elements.namedItem("title").focus();
}

function renderLocalQualityHelp() {
  const help = document.querySelector("#local-quality-help");
  if (!help) return;
  const form = els.localProductionForm;
  const aspect = String(form.elements.namedItem("aspect_ratio").value || "16:9");
  const profile = String(form.elements.namedItem("generation_profile").value || "balanced");
  const dimensions = {
    turbo: { "16:9": [960, 544], "9:16": [544, 960], "1:1": [704, 704] },
    fast: { "16:9": [736, 416], "9:16": [416, 736], "1:1": [544, 544] },
    balanced: { "16:9": [960, 544], "9:16": [544, 960], "1:1": [704, 704] },
    quality: { "16:9": [1344, 768], "9:16": [768, 1344], "1:1": [768, 768] },
  };
  const outputs = { "16:9": [1920, 1080], "9:16": [1080, 1920], "1:1": [1080, 1080] };
  const source = dimensions[profile]?.[aspect] || dimensions.balanced["16:9"];
  const output = outputs[aspect] || outputs["16:9"];
  const profileName = profile === "turbo" ? "Official H3 Turbo 8-step (experimental)" : profile === "fast" ? "Fast draft" : profile === "quality" ? "Maximum detail" : "Balanced 20-step baseline";
  const speedNote = profile === "turbo" ? " It uses the publisher's LoRA with the exact recommended Euler/12/3 settings; compare one shot against Balanced before trusting its motion, identity, or audio." : "";
  help.textContent = `Each preset uses sequential ~5-second H3 jobs: 20s = 4, 40s = 8, 60s = 12, and 90s = 18. ${profileName} creates a recoverable raw H3 clip at ${source[0]}×${source[1]}, then a separate pinned enhancement job creates an AI-upscaled ${output[0]}×${output[1]} delivery while stream-copying the model-native shot audio. On the reviewed0.47 runtime, new Balanced/Turbo landscape and portrait projects use RelayVSR x2; older projects and other sizes keep RealESRGAN.${speedNote} Shared first/last boundary frames, scene/world locks, and a continuous sound motif are frozen before generation. The assembled preview loudness-normalizes and re-encodes that H3-derived mix. Start with 20 seconds: longer films can still take hours. Human picture, continuity, audio, subtitle, and export review are required. No cloud API or paid provider is used.`;
}

function fileBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error(`Could not read ${file.name}.`));
    reader.onload = () => resolve(String(reader.result || "").split(",", 2)[1] || "");
    reader.readAsDataURL(file);
  });
}

function renderLocalProductionFiles() {
  if (!els.localProductionFileList) return;
  els.localProductionFileList.hidden = !state.localProductionFiles.length;
  els.localProductionFileList.innerHTML = state.localProductionFiles.map((file, index) => `
    <li>
      <div><strong>${index === 0 ? "Shared cast anchor" : `Planning reference ${index + 1}`}</strong><span>${escapeHtml(file.name)} / ${formatBytes(file.size)}</span></div>
      <div class="reference-order-actions">
        <button type="button" class="mini-button" data-local-reference-move="up" data-reference-index="${index}" ${index === 0 ? "disabled" : ""} aria-label="Move ${escapeHtml(file.name)} earlier">↑</button>
        <button type="button" class="mini-button" data-local-reference-move="down" data-reference-index="${index}" ${index === state.localProductionFiles.length - 1 ? "disabled" : ""} aria-label="Move ${escapeHtml(file.name)} later">↓</button>
      </div>
    </li>`).join("");
}

function moveLocalProductionFile(index, direction) {
  const target = direction === "up" ? index - 1 : index + 1;
  if (index < 0 || target < 0 || index >= state.localProductionFiles.length || target >= state.localProductionFiles.length) return;
  const next = [...state.localProductionFiles];
  [next[index], next[target]] = [next[target], next[index]];
  state.localProductionFiles = next;
  renderLocalProductionFiles();
}

async function submitLocalProduction(event) {
  event.preventDefault();
  if (event.submitter?.value === "cancel") {
    if (state.localProductionSubmitting) return;
    els.localProductionDialog.close();
    return;
  }
  if (state.localProductionSubmitting) return;
  state.localProductionSubmitting = true;
  renderLocalAI();
  const form = event.currentTarget;
  try {
    const data = new FormData(form);
    const files = [...state.localProductionFiles];
    if (files.length > 4) throw new Error("Choose at most four reference images.");
    const total = files.reduce((sum, file) => sum + file.size, 0);
    if (total > 25 * 1024 * 1024) throw new Error("Reference images must total no more than 25 MB.");
    const sourceText = String(data.get("source_text") || "").trim();
    if (!sourceText && !files.length) throw new Error("Supply source text, at least one reference image, or both.");
    const sourceImages = [];
    for (const file of files) {
      sourceImages.push({ name: file.name, content_type: file.type, data_base64: await fileBase64(file) });
    }
    const payload = await api("/api/local-productions", {
      method: "POST",
      body: JSON.stringify({
        title: data.get("title"),
        slug: data.get("slug"),
        target_seconds: Number(data.get("target_seconds")),
        aspect_ratio: data.get("aspect_ratio"),
        language: data.get("language"),
        visual_style: data.get("visual_style"),
        generation_profile: data.get("generation_profile"),
        source_text: sourceText,
        source_images: sourceImages,
        rights_basis: data.get("rights_basis"),
        rights_confirmed: data.get("rights_confirmed") === "on",
        auto_queue_video: data.get("auto_queue_video") === "true",
      }),
    });
    const slug = payload.project.slug;
    form.reset();
    state.localProductionFiles = [];
    renderLocalProductionFiles();
    form.elements.namedItem("language").value = "zh-CN";
    form.elements.namedItem("generation_profile").value = "balanced";
    form.elements.namedItem("visual_style").value = "cinematic Chinese fantasy realism";
    renderLocalQualityHelp();
    els.localProductionDialog.close();
    showNotice("Local production queued. Planning runs first; shot generation follows automatically.");
    await loadProjects(slug);
    activateView("tasks", { focusHeading: true });
  } finally {
    state.localProductionSubmitting = false;
    renderLocalAI();
  }
}

async function loadProjects(preferredSlug = null, expectedActiveSlug = undefined) {
  const payload = await api("/api/projects");
  if (expectedActiveSlug !== undefined && state.activeSlug !== expectedActiveSlug) return;
  state.projects = payload.projects;
  renderProjectNav();
  if (!state.projects.length) {
    state.activeSlug = null;
    setProjectSnapshot(null);
    state.jobs = [];
    stopEventStream();
    els.empty.hidden = false;
    els.dashboard.hidden = true;
    els.packProject.disabled = true;
    els.pageTitle.textContent = "MythoFrame Studio";
    return;
  }
  const slug = preferredSlug || state.activeSlug || state.projects[0].slug;
  const selected = state.projects.some((project) => project.slug === slug) ? slug : state.projects[0].slug;
  await openProject(selected);
}

function trackProjectLoad(operation) {
  const load = Promise.resolve().then(operation);
  state.projectLoads.add(load);
  if (state.refreshPromise) state.refreshAgain = true;
  return load.finally(() => state.projectLoads.delete(load));
}

async function waitForProjectLoads() {
  while (state.projectLoads.size) {
    await Promise.allSettled([...state.projectLoads]);
  }
}

function openProject(slug) {
  return trackProjectLoad(() => performOpenProject(slug));
}

function workbenchUrl(slug, exactProviderId = null) {
  const providerId = exactProviderId === null ? (state.workbenchProviderIds.get(slug) || "") : exactProviderId;
  const query = providerId ? `?provider_id=${encodeURIComponent(providerId)}` : "";
  return `/api/projects/${encodeURIComponent(slug)}/provider-workbench${query}`;
}

function beginWorkbenchLoad(slug, providerId = null) {
  if (providerId !== null) state.workbenchProviderIds.set(slug, providerId);
  return {
    id: ++state.workbenchLoadId,
    slug,
    providerId: state.workbenchProviderIds.get(slug) || "",
  };
}

function workbenchLoadIsCurrent(load) {
  return Boolean(
    load
    && state.activeSlug === load.slug
    && state.workbenchLoadId === load.id
    && (state.workbenchProviderIds.get(load.slug) || "") === load.providerId
  );
}

function adoptWorkbench(payload, load) {
  if (!workbenchLoadIsCurrent(load)) return false;
  const selectedProvider = payload?.selected_provider?.id || "";
  if (load.providerId && selectedProvider !== load.providerId) return false;
  state.workbench = payload;
  if (selectedProvider) state.workbenchProviderIds.set(load.slug, selectedProvider);
  if (
    state.workbenchSwitching?.slug === load.slug
    && state.workbenchSwitching?.providerId === selectedProvider
  ) state.workbenchSwitching = null;
  return true;
}

async function performOpenProject(slug) {
  const projectChanged = slug !== state.activeSlug;
  state.activeSlug = slug;
  const loadId = ++state.snapshotLoadId;
  const workbenchLoad = beginWorkbenchLoad(slug);
  stopEventStream();
  setProjectSnapshot(null);
  state.jobs = [];
  state.jobNextCursor = null;
  state.jobTotal = 0;
  state.jobStateCounts = {};
  state.jobPageLoading = false;
  state.events = [];
  state.eventCursor = 0;
  state.planning = null;
  state.review = null;
  state.workbench = null;
  state.pendingApproval = state.pendingApprovals.get(slug) || null;
  state.externalEstimate = state.externalEstimates.get(slug) || null;
  state.seedancePreflight = state.seedancePreflights.get(slug) || null;
  els.packProject.disabled = true;
  els.empty.hidden = true;
  els.dashboard.hidden = true;
  els.pageTitle.textContent = "Loading project…";
  renderProjectNav();
  if (projectChanged) {
    state.assetCleanupPlan = null;
    state.bulkRetryReview = null;
    state.candidateLimits = new Map();
  }
  const [snapshot, jobsPayload, planning, review, providers, workbench] = await Promise.all([
    api(`/api/projects/${encodeURIComponent(slug)}`),
    api(`/api/jobs?project=${encodeURIComponent(slug)}`),
    api(`/api/projects/${encodeURIComponent(slug)}/planning`),
    api(`/api/projects/${encodeURIComponent(slug)}/review`),
    api("/api/providers"),
    api(workbenchUrl(slug, workbenchLoad.providerId)),
  ]);
  if (state.activeSlug !== slug || state.snapshotLoadId !== loadId) return;
  const eventsPayload = await fetchEvents(slug, 0);
  if (state.activeSlug !== slug || state.snapshotLoadId !== loadId) return;
  setProjectSnapshot(snapshot);
  els.packProject.disabled = false;
  replaceJobPage(jobsPayload);
  state.planning = planning;
  state.review = review;
  adoptWorkbench(workbench, workbenchLoad);
  state.providers = providers.providers;
  replaceEvents(eventsPayload, state.jobs);
  renderProjectNav();
  renderDashboard();
  renderPlanningScreens();
  startEventStream();
  if (state.view === "settings") await refreshMaintenancePanels();
}

async function refreshActive() {
  if (!state.activeSlug) return;
  state.refreshAgain = true;
  if (state.projectLoads.size) {
    await waitForProjectLoads();
    return refreshActive();
  }
  if (state.refreshPromise) return state.refreshPromise;
  const refreshPromise = (async () => {
    try {
      while (state.refreshAgain && state.activeSlug) {
        state.refreshAgain = false;
        await waitForProjectLoads();
        if (!state.activeSlug) break;
        const slug = state.activeSlug;
        const loadId = state.snapshotLoadId;
        const workbenchLoad = beginWorkbenchLoad(slug);
        const cursor = state.eventCursor;
        const [snapshot, jobsPayload, eventsPayload, workbench] = await Promise.all([
          api(`/api/projects/${encodeURIComponent(slug)}`),
          api(`/api/jobs?project=${encodeURIComponent(slug)}`),
          fetchEvents(slug, cursor),
          api(workbenchUrl(slug, workbenchLoad.providerId)),
        ]);
        if (state.projectLoads.size || state.activeSlug !== slug || state.snapshotLoadId !== loadId) {
          state.refreshAgain = true;
          continue;
        }
        setProjectSnapshot(snapshot);
        adoptWorkbench(workbench, workbenchLoad);
        mergeLatestJobPage(jobsPayload);
        mergeEvents(eventsPayload, state.jobs);
        renderDashboard();
      }
    } finally {
      if (state.refreshPromise === refreshPromise) state.refreshPromise = null;
    }
  })();
  state.refreshPromise = refreshPromise;
  return refreshPromise;
}

function compareJobs(left, right) {
  const created = String(right.created_utc || "").localeCompare(String(left.created_utc || ""));
  return created || String(right.id || "").localeCompare(String(left.id || ""));
}

function replaceJobPage(payload) {
  state.jobs = [...(payload.jobs || [])].sort(compareJobs);
  state.jobNextCursor = payload.next_cursor || null;
  state.jobTotal = Number(payload.total ?? state.jobs.length);
  state.jobStateCounts = payload.state_counts || {};
}

function mergeLatestJobPage(payload) {
  const previousLength = state.jobs.length;
  const previousCursor = state.jobNextCursor;
  const byId = new Map(state.jobs.map((job) => [job.id, job]));
  (payload.jobs || []).forEach((job) => byId.set(job.id, job));
  state.jobs = [...byId.values()].sort(compareJobs);
  state.jobTotal = Number(payload.total ?? state.jobs.length);
  state.jobStateCounts = payload.state_counts || {};
  state.jobNextCursor = previousLength > (payload.jobs || []).length
    ? previousCursor
    : (payload.next_cursor || null);
  if (state.jobs.length >= state.jobTotal) state.jobNextCursor = null;
}

function mergeJobRows(jobs) {
  const byId = new Map(state.jobs.map((job) => [job.id, job]));
  jobs.filter((job) => job?.id).forEach((job) => byId.set(job.id, job));
  state.jobs = [...byId.values()].sort(compareJobs);
}

async function refreshJobRows(jobIds) {
  const loadedIds = new Set(state.jobs.map((job) => job.id));
  const ids = [...new Set(jobIds.filter((jobId) => jobId && loadedIds.has(jobId)))];
  if (!ids.length || !state.activeSlug) return;
  const slug = state.activeSlug;
  const loadId = state.snapshotLoadId;
  const details = await Promise.all(
    ids.map((jobId) => api(`/api/jobs/${encodeURIComponent(jobId)}`))
  );
  if (state.activeSlug !== slug || state.snapshotLoadId !== loadId) return;
  mergeJobRows(details.map((detail) => detail.job));
  renderJobs();
}

async function loadOlderJobs() {
  if (!state.activeSlug || !state.jobNextCursor || state.jobPageLoading) return;
  const slug = state.activeSlug;
  const loadId = state.snapshotLoadId;
  const cursor = state.jobNextCursor;
  state.jobPageLoading = true;
  renderJobs();
  try {
    const payload = await api(
      `/api/jobs?project=${encodeURIComponent(slug)}&cursor=${encodeURIComponent(cursor)}`
    );
    if (state.activeSlug !== slug || state.snapshotLoadId !== loadId) return;
    const byId = new Map(state.jobs.map((job) => [job.id, job]));
    (payload.jobs || []).forEach((job) => byId.set(job.id, job));
    state.jobs = [...byId.values()].sort(compareJobs);
    state.jobNextCursor = payload.next_cursor || null;
    state.jobTotal = Number(payload.total ?? state.jobs.length);
    state.jobStateCounts = payload.state_counts || {};
  } finally {
    state.jobPageLoading = false;
    if (state.activeSlug === slug && state.snapshotLoadId === loadId) renderJobs();
  }
}

function fetchEvents(slug, cursor) {
  return api(`/api/events?after=${cursor}&project=${encodeURIComponent(slug)}`);
}

function replaceEvents(payload, jobs) {
  const activeIds = new Set(jobs.map((job) => job.id));
  state.eventCursor = Number(payload.cursor || 0);
  state.events = payload.events.filter((event) => activeIds.has(event.job_id)).slice(-100);
}

function mergeEvents(payload, jobs) {
  const activeIds = new Set(jobs.map((job) => job.id));
  const byId = new Map(state.events.filter((event) => activeIds.has(event.job_id)).map((event) => [event.id, event]));
  payload.events.filter((event) => activeIds.has(event.job_id)).forEach((event) => byId.set(event.id, event));
  state.eventCursor = Math.max(Number(state.eventCursor || 0), Number(payload.cursor || 0));
  state.events = [...byId.values()].sort((left, right) => Number(left.id) - Number(right.id)).slice(-100);
}

function stopEventStream() {
  if (state.eventSource) state.eventSource.close();
  state.eventSource = null;
  if (state.eventRetry) window.clearTimeout(state.eventRetry);
  state.eventRetry = null;
}

function startEventStream() {
  stopEventStream();
  if (!state.activeSlug || !("EventSource" in window)) return;
  const slug = state.activeSlug;
  const source = new EventSource(`/api/events/stream?after=${state.eventCursor}&project=${encodeURIComponent(slug)}`);
  state.eventSource = source;
  source.addEventListener("job_event", (message) => {
    if (slug !== state.activeSlug) return;
    const event = JSON.parse(message.data);
    if (event.id <= state.eventCursor) return;
    state.eventCursor = event.id;
    state.events.push(event);
    state.events = state.events.slice(-100);
    renderJobs();
    refreshActive().catch(handleError);
  });
  source.onerror = () => {
    source.close();
    if (state.eventSource === source) state.eventSource = null;
    if (slug === state.activeSlug) {
      state.eventRetry = window.setTimeout(startEventStream, 1400);
    }
  };
}

function renderProjectNav() {
  els.projectList.innerHTML = state.projects.map((project) => `
    <button class="project-button ${project.slug === state.activeSlug ? "active" : ""}" data-slug="${escapeHtml(project.slug)}">
      <span class="project-monogram">${escapeHtml(project.title.slice(0, 1).toUpperCase())}</span>
      <span><strong>${escapeHtml(project.title)}</strong><small>${project.ready_stages}/${project.total_stages} ready / ${formatBytes(project.tracked_media_bytes || 0)} media / ${escapeHtml(String(project.last_activity_utc || "").slice(0, 10) || "no activity")}</small></span>
    </button>`).join("");
  els.projectList.querySelectorAll("[data-slug]").forEach((button) => {
    button.addEventListener("click", () => openProject(button.dataset.slug).catch(handleError));
  });
}

function renderDashboard() {
  const project = state.snapshot;
  if (!project) return;
  els.empty.hidden = true;
  els.dashboard.hidden = false;
  els.pageTitle.textContent = project.title;
  els.projectTitle.textContent = project.title;
  els.projectMeta.textContent = `${project.aspect_ratio} / ${project.runtime} / ${humanize(project.status)}`;

  const percent = project.progress.total ? Math.round(project.progress.ready / project.progress.total * 100) : 0;
  els.progressValue.textContent = `${percent}%`;
  els.progressLabel.textContent = `${project.progress.ready} of ${project.progress.total} planning stages ready`;
  els.progressRing.style.setProperty("--progress", `${percent * 3.6}deg`);

  const pending = project.requests.pending.length;
  const missing = project.missing_media.length;
  const activeJobs = state.jobs.filter((job) => !["succeeded", "failed", "cancelled"].includes(job.state)).length;
  els.stats.innerHTML = [
    ["Ready stages", `${project.progress.ready}/${project.progress.total}`, "Structured production artifacts"],
    ["Active tasks", activeJobs, `${state.jobs.length} durable task${state.jobs.length === 1 ? "" : "s"} recorded`],
    ["Selected assets", project.assets.selected, `${project.assets.count} candidate${project.assets.count === 1 ? "" : "s"} imported`],
    ["Missing media", missing, missing ? "Referenced files need attention" : "All referenced media is present"],
    ["Project disk", formatBytes(project.disk?.bytes || 0), `${project.disk?.files || 0} files / ${formatBytes(project.disk?.free_bytes || 0)} free`],
  ].map(([label, value, detail]) => `<article class="stat-card"><span>${label}</span><strong>${value}</strong><small>${detail}</small></article>`).join("");

  const releaseStatus = project.sequence_qa?.release_readiness?.status || "blocked";
  els.nextStageLabel.textContent = project.next_stage
    ? `Next / ${humanize(project.next_stage.stage)}`
    : (releaseStatus === "accepted" ? "Planning and real-media release gate complete" : `Planning complete / release ${humanize(releaseStatus)}`);
  els.stageGrid.innerHTML = project.stages.map((stage, index) => `
    <article class="stage-card ${stage.status}">
      <div class="stage-index">${String(index + 1).padStart(2, "0")}</div>
      <div><strong>${humanize(stage.stage)}</strong><span>${escapeHtml(stage.detail)}</span></div>
      <span class="stage-status">${stage.status}</span>
    </article>`).join("");

  els.requestCount.textContent = pending;
  els.requestList.innerHTML = pending ? project.requests.pending.map((request) => `
    <article class="list-item">
      <span class="item-icon">${request.state === "ready" ? "OK" : "UP"}</span>
      <div><strong>${humanize(request.stage)}</strong><span>${escapeHtml(request.target_site || "Unassigned provider")}</span></div>
      <div class="item-meta"><span class="tag">${humanize(request.mode)}</span><small>${request.state}</small></div>
    </article>`).join("") : emptyMessage("No pending requests", "Create the next request when you are ready to continue.");

  els.assetCount.textContent = project.assets.count;
  els.assetList.innerHTML = project.assets.recent.length ? project.assets.recent.slice(0, 6).map((asset) => `
    <article class="asset-card">
      ${assetPreview(asset)}
      <strong>${escapeHtml(asset.candidate_id || "candidate")}</strong>
      <span>${humanize(asset.asset_type || "asset")} / ${humanize(asset.status || "generated")}</span>
      <small>${provenanceSummary(asset)}</small>
    </article>`).join("") : emptyMessage("No media candidates", "Imported images, clips, and audio will appear here.");

  const validation = project.validation;
  els.validation.className = `panel validation-panel ${validation.ok ? "ok" : "warning"}`;
  els.validation.innerHTML = validation.ok
    ? `<div class="validation-icon">OK</div><div><strong>Project structure is valid</strong><span>The canonical files agree on their required shape and references.</span></div>`
    : `<div class="validation-icon">!</div><div><strong>${validation.problems.length} structural issue${validation.problems.length === 1 ? "" : "s"}</strong><span>${escapeHtml(validation.problems.slice(0, 2).join(" / "))}</span></div>`;

  renderShots();
  renderGenerate();
  renderEdit();
  renderJobs();
  renderScreen();
}

function renderGenerate() {
  renderLocalAI();
  renderLocalGenerationActions();
  const workbench = state.workbench;
  if (!workbench || !els.generateSummary) return;
  if (!workbench.available) {
    els.generateSummary.innerHTML = `<article class="workbench-banner blocked">
      <div><strong>Manual video fallback needs setup</strong><span>${escapeHtml(workbench.blocker || "Complete selected video prompts and first frames first.")}</span><small>Manual fallback needs selected first frames plus an exact provider URL/model and current terms, content-rule, download, and cost evidence. Presets only fill non-secret destination fields; review everything before saving or uploading.</small></div>
      <span class="tag">No upload or generation occurs here</span>
    </article>`;
    els.generateNextAction.innerHTML = `<div><span class="eyebrow">Safe manual fallback</span><strong>Choose a destination preset, then verify its current details in Settings &amp; Doctor.</strong></div>
      <div class="screen-actions"><button class="button secondary" data-manual-provider-preset="dreamina">Configure Dreamina</button><button class="button secondary" data-manual-provider-preset="jimeng">Configure 即梦</button><button class="button ghost" data-workbench-view="shots">Review first frames</button></div>`;
    els.generateProviderCard.innerHTML = "";
    els.generateInboxCard.innerHTML = "";
    els.generateShotList.innerHTML = "";
    els.generatePostList.innerHTML = "";
    return;
  }

  const provider = workbench.selected_provider || workbench.providers[0] || {};
  const acceptedShots = workbench.shots.filter((shot) => shot.complete).length;
  els.generateSummary.innerHTML = `
    <article class="workbench-banner ${workbench.source_rights_cleared ? "ready" : "blocked"}">
      <div><strong>${escapeHtml(workbench.title)}</strong><span>${acceptedShots}/${workbench.shots.length} clips have passed selection, continuity/motion, and full native-audio playback.</span></div>
      <span class="tag">Manual only / no automatic submission</span>
    </article>`;
  els.generateNextAction.innerHTML = `
    <div><span class="eyebrow">Do this next</span><strong>${escapeHtml(workbench.next_action.label)}</strong></div>
    <button class="button primary" data-workbench-view="${escapeHtml(workbench.next_action.view)}" data-focus-shot="${escapeHtml(workbench.next_action.shot_number || "")}" data-focus-candidate="${escapeHtml(workbench.next_action.candidate_id || "")}" ${workbench.next_action.code === "complete" ? "disabled" : ""}>${workbench.next_action.view === "generate" ? "Show exact shot" : `Open ${escapeHtml(humanize(workbench.next_action.view))}`}</button>`;

  els.generateProviderCard.innerHTML = `
    <label>Use this site
      <select id="workbench-provider-select">
        ${workbench.providers.map((item) => `<option value="${escapeHtml(item.id)}" ${item.id === provider.id ? "selected" : ""}>${escapeHtml(item.label)}</option>`).join("")}
      </select>
    </label>
    <dl class="compact-facts">
      <div><dt>Workflow</dt><dd>${escapeHtml(provider.workflow || "Image to video")}</dd></div>
      ${Object.entries(workbench.shared_settings).map(([key, value]) => `<div><dt>${escapeHtml(humanize(key))}</dt><dd>${escapeHtml(typeof value === "boolean" ? (value ? "Yes" : "No") : String(value))}</dd></div>`).join("")}
    </dl>
    <details><summary>Local finish settings</summary><dl class="compact-facts">${Object.entries(workbench.postprocess || {}).map(([key, value]) => `<div><dt>${escapeHtml(humanize(key))}</dt><dd>${escapeHtml(typeof value === "object" ? JSON.stringify(value) : String(value))}</dd></div>`).join("")}</dl></details>
    <div class="screen-actions">
      ${workbench.shots.some((shot) => shot.can_generate) ? `<a class="button secondary" href="${escapeHtml(provider.url)}" target="_blank" rel="noreferrer">Open ${escapeHtml(provider.label)}</a>` : ""}
      <button class="button secondary" data-workbench-copy="settings">Copy settings</button>
    </div>`;
  els.generateInboxCard.innerHTML = `
    <p>Recommended: use <strong>Choose downloaded MP4</strong> on the correct attempt. MythoFrame copies it into the frozen inbox name and imports it with exact prompt/provider provenance.</p>
    <code class="path-block">${escapeHtml(workbench.inbox_absolute_path)}</code>
    <div class="screen-actions"><button class="button secondary" data-workbench-copy="inbox">Copy inbox path</button><button class="button secondary" data-workbench-refresh>Check folder</button></div>`;

  els.generateShotList.innerHTML = workbench.shots.map((shot) => {
    const confirmation = shot.destination_rights_confirmation_id;
    const uploadGate = !workbench.source_rights_cleared
      ? `<button class="button secondary" data-workbench-view="story">Record source rights in Story</button>`
      : confirmation
        ? `<span class="tag ok">Exact destination confirmed</span>`
        : `<button class="button secondary" data-workbench-confirm="${shot.shot_number}">Confirm exact upload destination</button>`;
    const providerLink = shot.can_generate
      ? `<a class="button primary" href="${escapeHtml(provider.url)}" target="_blank" rel="noreferrer">Open ${escapeHtml(provider.label)} for Shot ${shot.shot_number}</a>`
      : "";
    const technical = shot.selected_candidate ? `<div class="technical-readout ${shot.technical_eligible ? "ok" : "blocked"}"><strong>${shot.technical_eligible ? "Selected clip is technically eligible" : "Selected clip failed source-quality checks"}</strong>${shot.selected_media ? `<span>${formatMediaFacts(shot.selected_media)}</span>` : ""}${(shot.technical_blockers || []).map((item) => `<small>${escapeHtml(item)}</small>`).join("")}</div>` : "";
    const attempts = shot.attempts.map((attempt) => {
      const attemptFacts = attempt.imported ? formatMediaFacts(attempt.media || {}) : "";
      const importedIdentity = attempt.imported
        ? [attempt.imported_provider || attempt.imported_provider_id, attempt.imported_model, attempt.original_filename].filter(Boolean).join(" / ")
        : "";
      const action = attempt.imported
        ? `<span class="tag ${attempt.imported_hash_matches ? "ok" : "blocked"}">${attempt.imported_hash_matches ? "Imported" : "Imported bytes missing / changed"} / ${escapeHtml(humanize(attempt.candidate_status || "unreviewed"))}</span>`
        : attempt.inbox_ready && attempt.eligible_for_collection
          ? `<button class="button primary" data-workbench-import="${shot.shot_number}" data-attempt="${attempt.attempt}">Import detected MP4</button>`
          : attempt.eligible_for_collection
            ? `<button class="button secondary" data-workbench-upload="${shot.shot_number}" data-attempt="${attempt.attempt}">Choose downloaded MP4</button>`
            : `<span class="tag">${attempt.inbox_ready ? "Review gate blocks import" : "Locked until prior take is reviewed"}</span>`;
      return `<div class="workbench-attempt">
        <div><strong>Attempt ${attempt.attempt}</strong><code>${escapeHtml(attempt.filename)}</code><small>${attempt.inbox_ready ? `${formatBytes(attempt.inbox_bytes)} detected in inbox` : (attempt.eligible_for_collection ? "Waiting for your downloaded file" : "Unavailable until the current decision gate is complete")}</small>${importedIdentity ? `<small>Recorded import: ${escapeHtml(importedIdentity)}</small>` : ""}${attemptFacts ? `<small>${attemptFacts} / hash ${attempt.imported_hash_matches ? "current" : "changed"}</small>` : ""}</div>
        <div class="screen-actions"><button class="button ghost" data-workbench-copy="filename" data-shot="${shot.shot_number}" data-attempt="${attempt.attempt}">Copy filename</button>${action}</div>
      </div>`;
    }).join("");
    const references = shot.references.length ? `<div class="reference-table" role="table" aria-label="Frozen references for Shot ${shot.shot_number}">${shot.references.map((item) => `<div class="reference-item ${item.hash_matches ? "ok" : "blocked"}" role="row"><img src="${mediaUrl(item.path)}" alt="Reference ${escapeHtml(item.candidate_id)}" loading="lazy" /><div><strong>${escapeHtml(item.candidate_id)}</strong><code>${escapeHtml(item.path)}</code><small>Expected SHA-256 ${escapeHtml(item.sha256)}</small><small>Actual SHA-256 ${escapeHtml(item.actual_sha256 || "missing")}</small></div><span class="tag ${item.hash_matches ? "ok" : ""}">${item.hash_matches ? "Exact bytes" : "Missing / changed"}</span></div>`).join("")}</div>` : `<p class="field-help">No frozen references.</p>`;
    return `<article id="workbench-shot-${shot.shot_number}" class="workbench-shot ${escapeHtml(shot.status)}" tabindex="-1">
      <header><div><span class="eyebrow">Order ${shot.order}${shot.proof_shot ? " / proof gate" : ""}</span><h3>Shot ${shot.shot_number}</h3></div><span class="status-badge">${escapeHtml(humanize(shot.status))}</span></header>
      <div class="workbench-shot-grid">
        <div class="workbench-source">
          ${shot.source_exists ? `<img src="${mediaUrl(shot.source_image)}" alt="Frozen selected first frame for Shot ${shot.shot_number}" loading="lazy" />` : ""}
          <code>${escapeHtml(shot.source_image)}</code>
          <small>SHA-256 ${escapeHtml(shot.source_sha256)}</small>
          <div class="screen-actions"><button class="button ghost" data-workbench-copy="source" data-shot="${shot.shot_number}">Copy source path</button></div>
        </div>
        <div class="workbench-instructions">
          ${shot.blockers.length ? `<div class="workbench-blockers">${shot.blockers.map((item) => `<p>${escapeHtml(item)}</p>`).join("")}</div>` : ""}
          <details open><summary>Chinese prompt (recommended for 即梦)</summary><div class="prompt-copy"><pre>${escapeHtml(shot.prompt_zh)}</pre><button class="button secondary" data-workbench-copy="prompt_zh" data-shot="${shot.shot_number}">Copy Chinese prompt</button></div></details>
          <details><summary>English prompt (Dreamina alternative)</summary><div class="prompt-copy"><pre>${escapeHtml(shot.prompt_en)}</pre><button class="button secondary" data-workbench-copy="prompt_en" data-shot="${shot.shot_number}">Copy English prompt</button></div></details>
          <details><summary>Accept only when all checks pass</summary><ul>${shot.acceptance.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></details>
          <details><summary>Exact frozen references and hashes</summary>${references}</details>
          ${technical}
          <div class="screen-actions">${uploadGate}${providerLink}${shot.selected_candidate ? `<button class="button secondary" data-workbench-view="shots" data-focus-shot="${shot.shot_number}" data-focus-candidate="${escapeHtml(shot.selected_candidate.candidate_id || "")}">Review exact candidate in Shots</button>` : ""}</div>
        </div>
      </div>
      <div class="workbench-attempts">${attempts}</div>
    </article>`;
  }).join("");

  els.generatePostList.innerHTML = workbench.post_steps.map((step, index) => `
    <article class="post-step ${step.complete ? "complete" : "pending"}"><span>${step.complete ? "✓" : index + 1}</span><div><strong>${escapeHtml(step.label)}</strong><small>${step.complete ? "Complete" : "Required after accepted clips"}</small></div>${!step.complete && step.id !== "real_clips" ? `<button class="button secondary" data-workbench-view="edit">Open Edit &amp; Export</button>` : ""}</article>`).join("");
  const switching = state.workbenchSwitching;
  if (switching && switching.slug === state.activeSlug) {
    const select = document.querySelector("#workbench-provider-select");
    if (select) select.value = switching.providerId;
    els.generateSummary.insertAdjacentHTML(
      "beforeend",
      `<p class="field-help" role="status">Loading the exact ${escapeHtml(switching.providerId)} destination. Provider actions are paused until its current gates arrive.</p>`,
    );
    [els.generateNextAction, els.generateProviderCard, els.generateInboxCard, els.generateShotList, els.generatePostList].forEach((container) => {
      container.querySelectorAll("button, select").forEach((control) => { control.disabled = true; });
      container.querySelectorAll("a.button").forEach((link) => {
        link.setAttribute("aria-disabled", "true");
        link.removeAttribute("href");
      });
    });
  }
}

function renderLocalGenerationActions() {
  if (!els.localGenerationActions) return;
  const shots = state.snapshot?.shots || [];
  const localPlanReady = state.jobs.some((job) => job.kind === "local:plan_and_queue" && job.state === "succeeded");
  const shotJobs = state.jobs.filter((job) => job.provider === "local_minimax_h3" && job.stage === "shot_bundle");
  if (!state.activeSlug || !shots.length || !localPlanReady || shotJobs.length) {
    els.localGenerationActions.innerHTML = "";
    return;
  }
  const ready = Boolean(state.localAI?.ready && state.localAI?.image_ready);
  els.localGenerationActions.innerHTML = `<article class="local-resume-card">
    <div><span class="eyebrow">Plan-only project</span><strong>Planning is ready; local video generation has not started.</strong><span>Queue ${shots.length} sequential FLUX/H3 raw shot bundle${shots.length === 1 ? "" : "s"}, ${shots.length} recoverable visual-enhancement job${shots.length === 1 ? "" : "s"}, then one automatic unreviewed preview. Existing canonical prompts and rights evidence are reused.</span></div>
    <button class="button primary" data-local-generation-resume ${ready && !state.localGenerationStarting ? "" : "disabled"}>${state.localGenerationStarting ? "Starting…" : `Generate ${shots.length} shots locally`}</button>
  </article>`;
}

async function resumeLocalGeneration() {
  if (!state.activeSlug || state.localGenerationStarting) return;
  const slug = state.activeSlug;
  const shotCount = state.snapshot?.shots?.length || 0;
  if (!shotCount) throw new Error("Finish local planning before starting video generation.");
  if (!state.localAI?.ready || !state.localAI?.image_ready) throw new Error("See docs/local-studio.md and refresh local AI status.");
  if (!window.confirm(`Queue ${shotCount} sequential local FLUX/H3 shots and one automatic unreviewed preview? This can run for hours; no cloud API or paid provider is used.`)) return;
  state.localGenerationStarting = true;
  renderLocalGenerationActions();
  try {
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/local-h3/jobs`, { method: "POST", body: "{}" });
    if (state.activeSlug !== slug) return;
    showNotice(`${result.jobs?.length || shotCount} local shot tasks and the automatic preview are queued.`);
    await openProject(slug);
    activateView("tasks", { focusHeading: true });
  } finally {
    state.localGenerationStarting = false;
    if (state.activeSlug === slug) renderLocalGenerationActions();
  }
}

function configureManualFallback(presetId) {
  if (!state.snapshot || !els.productionForm) return;
  const presets = {
    dreamina: {
      provider: "Dreamina",
      model: "Seedance 2.0 — verify the exact signed-in model label",
      site: "Dreamina",
      url: "https://dreamina.capcut.com/ai-tool/video/generate",
      terms_url: "https://dreamina.capcut.com/clause/dreamina-terms-of-service?lang=en&store_region=US",
      content_rules_url: "https://dreamina.capcut.com/clause/dreamina-community-guidelines",
      pricing_url: "https://dreamina.capcut.com/tools/ai-video-generator",
    },
    jimeng: {
      provider: "即梦AI",
      model: "",
      site: "即梦AI",
      url: "https://jimeng.jianying.com/",
      terms_url: "",
      content_rules_url: "",
      pricing_url: "",
    },
  };
  const preset = presets[presetId];
  if (!preset) return;
  activateView("settings", { focusHeading: true });
  const container = els.productionForm.querySelector('[data-production-stage="video"]');
  if (!container) return;
  const values = {
    execution_mode: "manual_file",
    candidate_count: 1,
    provider: preset.provider,
    model: preset.model,
    site: preset.site,
    url: preset.url,
    resolution: "1080p",
    duration_seconds: 5,
    audio_disposition: "native_audio",
    terms_url: preset.terms_url,
    terms_reviewed_utc: "",
    content_rules_url: preset.content_rules_url,
    content_rules_reviewed_utc: "",
    pricing_url: preset.pricing_url,
    pricing_reviewed_utc: "",
    download_format: "MP4 with native audio",
    operator_notes: "Manual browser operation only. Verify the exact signed-in model, current allowance/price, output settings, terms, content rules, and download behavior before every generation. Stop before any unexpected payment or upgrade.",
  };
  Object.entries(values).forEach(([name, value]) => {
    const control = container.querySelector(`[name="${name}"]`);
    if (control) control.value = String(value);
  });
  container.classList.add("workbench-focus");
  container.scrollIntoView({ block: "center", behavior: "smooth" });
  container.querySelector('[name="model"]')?.focus({ preventScroll: true });
  window.setTimeout(() => container.classList.remove("workbench-focus"), 1800);
  showNotice(`${preset.provider} manual fields are prefilled but not saved. Verify the model, current review links/dates, pricing or allowance, and rights before saving.`);
}

async function refreshWorkbench(providerId = null) {
  if (!state.activeSlug) return;
  const slug = state.activeSlug;
  const workbenchLoad = beginWorkbenchLoad(slug, providerId);
  if (providerId !== null) {
    state.workbenchSwitching = { slug, providerId: workbenchLoad.providerId, loadId: workbenchLoad.id };
    renderGenerate();
  }
  try {
    const payload = await api(workbenchUrl(slug, workbenchLoad.providerId));
    if (adoptWorkbench(payload, workbenchLoad)) renderGenerate();
  } finally {
    if (
      state.workbenchSwitching?.slug === slug
      && state.workbenchSwitching?.loadId === workbenchLoad.id
    ) {
      state.workbenchSwitching = null;
      renderGenerate();
    }
  }
}

async function copyWorkbenchValue(kind, shotNumber = 0, attemptNumber = 0) {
  const workbench = state.workbench;
  const shot = workbench?.shots?.find((item) => Number(item.shot_number) === Number(shotNumber));
  const attempt = shot?.attempts?.find((item) => Number(item.attempt) === Number(attemptNumber));
  const values = {
    settings: JSON.stringify({ generation: workbench?.shared_settings || {}, local_finish: workbench?.postprocess || {} }, null, 2),
    inbox: workbench?.inbox_absolute_path || "",
    source: shot?.source_absolute_path || "",
    prompt_zh: shot?.prompt_zh || "",
    prompt_en: shot?.prompt_en || "",
    filename: attempt?.filename || "",
  };
  const value = values[kind] || "";
  if (!value) throw new Error("Nothing is available to copy.");
  if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(value);
  else {
    const textarea = document.createElement("textarea");
    textarea.value = value;
    document.body.append(textarea);
    textarea.select();
    document.execCommand("copy");
    textarea.remove();
  }
  showNotice("Copied to clipboard.");
}

async function confirmWorkbenchDestination(shotNumber) {
  if (state.workbenchSwitching) throw new Error("Wait for the selected provider destination to finish loading.");
  const provider = state.workbench?.selected_provider;
  if (!provider) return;
  const slug = state.activeSlug;
  const providerId = provider.id;
  const revision = state.snapshot.revision;
  if (!window.confirm(`Confirm that you may upload every frozen reference shown for Shot ${shotNumber} to ${provider.label} at ${provider.url} for ${state.workbench.shared_settings.model} generation?`)) return;
  await api(`/api/projects/${encodeURIComponent(slug)}/provider-workbench/shots/${shotNumber}/confirm-destination`, {
    method: "POST",
    body: JSON.stringify({
      provider_id: providerId,
      rights_confirmed: true,
      expected_revision: revision,
    }),
  });
  if (state.activeSlug === slug && (state.workbenchProviderIds.get(slug) || "") === providerId) await refreshActive();
  showNotice(`Shot ${shotNumber} destination and exact reference hashes confirmed.`);
}

async function importWorkbenchAttempt(shotNumber, attempt) {
  if (state.workbenchSwitching) throw new Error("Wait for the selected provider destination to finish loading.");
  const provider = state.workbench?.selected_provider;
  if (!provider) return;
  const slug = state.activeSlug;
  const providerId = provider.id;
  const revision = state.snapshot.revision;
  await api(`/api/projects/${encodeURIComponent(slug)}/provider-workbench/shots/${shotNumber}/import`, {
    method: "POST",
    body: JSON.stringify({ provider_id: providerId, attempt, expected_revision: revision }),
  });
  if (state.activeSlug === slug && (state.workbenchProviderIds.get(slug) || "") === providerId) await refreshActive();
  showNotice(`Shot ${shotNumber} attempt ${attempt} imported unselected. Review it in Shots.`);
}

async function uploadWorkbenchAttempt(shotNumber, attempt) {
  if (state.workbenchSwitching) throw new Error("Wait for the selected provider destination to finish loading.");
  const provider = state.workbench?.selected_provider;
  const shot = state.workbench?.shots?.find((item) => Number(item.shot_number) === Number(shotNumber));
  const attemptPayload = shot?.attempts?.find((item) => Number(item.attempt) === Number(attempt));
  if (!provider || !attemptPayload?.eligible_for_collection) {
    throw new Error("This attempt is locked. Review or reject the current take before spending another attempt.");
  }
  const slug = state.activeSlug;
  const revision = state.snapshot?.revision;
  const mutationToken = state.mutationToken;
  const providerId = provider.id;
  const input = document.createElement("input");
  input.type = "file";
  input.accept = "video/mp4,.mp4";
  input.addEventListener("change", async () => {
    const file = input.files?.[0];
    if (!file) return;
    setRequestBusy(1);
    try {
      const query = new URLSearchParams({ attempt: String(attempt), provider_id: providerId, filename: file.name });
      const response = await fetch(`/api/projects/${encodeURIComponent(slug)}/provider-workbench/shots/${shotNumber}/upload?${query}`, {
        method: "POST",
        headers: {
          "Content-Type": file.type || "video/mp4",
          "X-MythoFrame-Token": mutationToken,
          "X-MythoFrame-Revision": revision,
        },
        body: file,
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || `Upload failed (${response.status})`);
      if (state.activeSlug === slug && (state.workbenchProviderIds.get(slug) || "") === providerId) await refreshActive();
      showNotice(`Shot ${shotNumber} attempt ${attempt} collected and imported unselected.`);
    } catch (error) {
      handleError(error);
    } finally {
      setRequestBusy(-1);
    }
  }, { once: true });
  input.click();
}

async function stopStudio() {
  if (!window.confirm("Stop the local MythoFrame server now? Unsaved form edits in this browser will be lost.")) return;
  await api("/api/shutdown", { method: "POST", body: "{}" });
  stopEventStream();
  document.body.dataset.stopped = "true";
  showNotice("Local studio stopped. You may close this tab; run Start MythoFrame.cmd to launch it again.");
}

function renderShots() {
  const project = state.snapshot;
  const visibleShots = project.shots.filter(shotMatchesFilter);
  if (els.shotFilterSummary) els.shotFilterSummary.textContent = `${visibleShots.length} / ${project.shots.length} shots`;
  const exportAsset = project.assets.recent.find((asset) => asset.asset_type === "export" && asset.status === "selected");
  const exportCard = exportAsset ? `
    <article class="rough-cut-card">
      <div><div class="eyebrow">Playable output</div><h3>${escapeHtml(exportAsset.candidate_id)}</h3></div>
      <video controls preload="metadata" src="${mediaUrl(exportAsset.path)}"></video>
    </article>` : "";
  els.shotsGrid.innerHTML = exportCard + (visibleShots.length ? visibleShots.map((shot) => {
    const images = shot.candidates.filter((candidate) => candidate.asset_type === "storyboard");
    const videos = shot.candidates.filter((candidate) => candidate.asset_type === "video_clip");
    const creativeAttempts = (project.creative_attempts?.attempts || []).filter((attempt) => Number(attempt.shot_number) === Number(shot.shot_number));
    const readiness = shot.production_readiness || { ready: false, blockers: [] };
    const continuity = shot.continuity_readiness || { ready: false, blockers: [] };
    const shotReview = (project.continuity_review?.shot_reviews || []).find((item) => item.shot_number === shot.shot_number) || {};
    const planned = shot.planned_continuity || {};
    const blockerText = readiness.ready
      ? "Real-shot gate satisfied"
      : (readiness.blockers || []).slice(0, 2).map((item) => item.message).join(" / ") || "Configure the production profile.";
    const continuityText = continuity.ready
      ? "Locked references and selected candidates explicitly reviewed"
      : (continuity.blockers || []).slice(0, 2).map((item) => item.message).join(" / ") || "Create the continuity review.";
    return `
      <article id="shots-review-${shot.shot_number}" class="shot-card" tabindex="-1">
        <div class="shot-heading"><span class="shot-number">SHOT ${String(shot.shot_number).padStart(3, "0")}</span><span class="pill">${escapeHtml(shot.duration)}</span></div>
        <h3>${escapeHtml(shot.visual_description)}</h3>
        <p>${escapeHtml(shot.camera_movement)} / ${escapeHtml(shot.framing)}</p>
        ${planned.story_beat ? `<div class="planned-continuity"><strong>${escapeHtml(planned.story_beat)}</strong><span>${escapeHtml(planned.scene_id || "")} · ${escapeHtml(humanize(planned.continuity_mode || ""))} · ${escapeHtml(planned.screen_direction || "")}</span><small>${escapeHtml(planned.entry_state || "")} → ${escapeHtml(planned.exit_state || "")} · ${planned.transition_out === "fade" ? "short fade" : "shared-boundary match cut"}</small></div>` : ""}
        <details class="shot-inspector"><summary>Prompt &amp; source inspection</summary>
          <div><strong>Image</strong><p>${escapeHtml(shot.image?.prompt || shot.image_prompt || "No image prompt yet")}</p><small>${escapeHtml(shot.image?.reference_assets || "No references")}</small></div>
          <div><strong>Video</strong><p>${escapeHtml(shot.video?.prompt || shot.video_prompt || "No video prompt yet")}</p><small>Selected frame: ${escapeHtml(shot.video?.source_image || "none")}</small></div>
        </details>
        <div class="shot-readiness ${readiness.ready ? "ready" : ""}"><strong>${readiness.ready ? "READY" : `${(readiness.blockers || []).length} BLOCKERS`}</strong><span>${escapeHtml(blockerText)}</span></div>
        <div class="shot-readiness continuity ${continuity.ready ? "ready" : ""}"><strong>${continuity.ready ? "CONTINUITY OK" : `${(continuity.blockers || []).length} REVIEW GATES`}</strong><span>${escapeHtml(continuityText)}</span></div>
        <details class="shot-continuity-editor"><summary>Continuity, negative prompt &amp; retry review</summary>
          <div class="editor-grid two">
            <label>Characters in shot<input data-shot-review-field="character_ids" value="${escapeHtml((shotReview.character_ids || []).join(", "))}" placeholder="courier" /></label>
            <label>Unresolved drift labels<input data-shot-review-field="drift_labels" value="${escapeHtml((shotReview.drift_labels || []).join(", "))}" placeholder="face, wardrobe, motion-warp" /></label>
          </div>
          <label>Negative image prompt<textarea rows="2" data-shot-negative-prompt>${escapeHtml(shot.image?.negative_prompt || "")}</textarea></label>
          <label>Retry reason<textarea rows="2" data-shot-review-field="retry_reason">${escapeHtml(shotReview.retry_reason || "")}</textarea></label>
          <label>Continuity notes<textarea rows="2" data-shot-review-field="notes">${escapeHtml(shotReview.notes || "")}</textarea></label>
          <div class="candidate-actions"><button class="mini-button quiet" data-save-negative="${shot.shot_number}">Save negative prompt</button><button class="mini-button" data-save-shot-review="${shot.shot_number}">Save shot review</button></div>
          <div class="continuity-blocker-list">${(continuity.blockers || []).map((item) => `<span>${escapeHtml(humanize(item.category || "review"))}: ${escapeHtml(item.message)}</span>`).join("")}</div>
        </details>
        <div class="shot-production-actions">
          <button class="mini-button quiet" data-rights-stage="image" data-shot="${shot.shot_number}">Confirm image rights</button>
          <button class="mini-button" data-prepare-role="image" data-shot="${shot.shot_number}">Prepare 2+ images</button>
          <button class="mini-button quiet" data-rights-stage="video" data-shot="${shot.shot_number}">Confirm video rights</button>
          <button class="mini-button" data-prepare-role="video" data-shot="${shot.shot_number}">Prepare video</button>
        </div>
        <div class="candidate-section"><div class="candidate-label">Image candidates</div>${candidateGrid(images, "storyboard", shotReview, shot.shot_number)}</div>
        <div class="candidate-section"><div class="candidate-label">Video candidates</div>${candidateGrid(videos, "video_clip", shotReview, shot.shot_number)}</div>
        ${creativeAttemptPanel(shot, creativeAttempts, images, videos, shotReview)}
      </article>`;
  }).join("") : emptyMessage(project.shots.length ? "No shots match" : "No shots yet", project.shots.length ? "Change the search or review filter to see other shots." : "Complete the shot table to begin visual production."));
  const fixture = project.status === "fixture_ready";
  els.fixtureVideo.hidden = !fixture;
  els.fixtureRender.hidden = !fixture;
  setupNativeAudioReviewPlayers();
}

function shotMatchesFilter(shot) {
  const query = state.shotQuery.trim().toLowerCase();
  if (query) {
    const haystack = [shot.shot_number, shot.visual_description, shot.image?.prompt, shot.video?.prompt, shot.camera_movement, shot.framing].join(" ").toLowerCase();
    if (!haystack.includes(query)) return false;
  }
  const images = shot.candidates.filter((candidate) => candidate.asset_type === "storyboard");
  const videos = shot.candidates.filter((candidate) => candidate.asset_type === "video_clip");
  const selectedMedia = images.some((candidate) => candidate.status === "selected") && videos.some((candidate) => candidate.status === "selected");
  const reviewReady = Boolean(shot.production_readiness?.ready && shot.continuity_readiness?.ready);
  if (state.shotFilter === "needs_media") return !selectedMedia;
  if (state.shotFilter === "blocked") return !reviewReady;
  if (state.shotFilter === "ready") return reviewReady;
  if (state.shotFilter === "failed") return state.jobs.some((job) => Number(job.shot_number) === Number(shot.shot_number) && ["failed", "interrupted"].includes(job.state));
  return true;
}

function creativeAttemptPanel(shot, attempts, images, videos, shotReview) {
  const imageSource = images.find((candidate) => candidate.status === "selected")?.candidate_id || "";
  const videoSource = videos.find((candidate) => candidate.status === "selected")?.candidate_id || "";
  const imagePrompt = shot.image?.prompt || shot.image_prompt || "";
  const videoPrompt = shot.video?.prompt || shot.video_prompt || "";
  const nextRevision = Math.max(0, ...attempts.map((attempt) => Number(attempt.prompt?.revision) || 0)) + 1;
  return `<details class="creative-attempt-panel">
    <summary>Creative retry lineage <span class="tag">${attempts.length}</span></summary>
    <p class="field-help">A creative retry freezes a new prompt/reference decision. Technical submission retries remain in the task ledger.</p>
    <div class="creative-attempt-form" data-creative-form data-shot-number="${shot.shot_number}" data-image-prompt="${escapeHtml(imagePrompt)}" data-video-prompt="${escapeHtml(videoPrompt)}" data-image-source="${escapeHtml(imageSource)}" data-video-source="${escapeHtml(videoSource)}">
      <div class="editor-grid two">
        <label>Output role<select data-creative-field="output_role"><option value="image">Image</option><option value="video">Video</option></select></label>
        <label>Prompt revision<input data-creative-field="prompt_revision" type="number" min="1" value="${nextRevision}" /></label>
        <label>Source candidate<input data-creative-field="source_candidate_id" value="${escapeHtml(imageSource)}" placeholder="Optional selected or rejected candidate ID" /></label>
        <label>Parent creative attempt<input data-creative-field="parent_attempt_id" placeholder="Optional attempt ID from this shot and role" /></label>
        <label>Drift labels<input data-creative-field="drift_labels" value="${escapeHtml((shotReview.drift_labels || []).join(", "))}" placeholder="face, wardrobe, camera-wobble" /></label>
        <label>Character IDs<input data-creative-field="character_ids" value="${escapeHtml((shotReview.character_ids || []).join(", "))}" placeholder="courier" /></label>
        <label>Candidate count<input data-creative-field="candidate_count" type="number" min="1" max="20" value="2" /></label>
        <label>Operator notes<input data-creative-field="notes" placeholder="Optional review context; no provider action is executed" /></label>
      </div>
      <label>Why this is a new creative attempt<textarea rows="2" data-creative-field="reason" placeholder="Describe the failed creative result and intended correction"></textarea></label>
      <label>Revised prompt<textarea rows="5" data-creative-field="prompt">${escapeHtml(imagePrompt)}</textarea></label>
      <div class="candidate-actions"><button class="mini-button" data-create-creative-attempt="${shot.shot_number}">Freeze local retry handoff</button></div>
    </div>
    <div class="creative-attempt-list">${attempts.length ? [...attempts].reverse().map(creativeAttemptCard).join("") : emptyMessage("No creative retries", "The original shot prompts remain canonical until a deliberate revision is recorded here.")}</div>
  </details>`;
}

function creativeAttemptCard(attempt) {
  const transitions = {
    ready_for_operator: ["submitted", "candidates_imported", "cancelled"],
    submitted: ["candidates_imported", "cancelled"],
    candidates_imported: ["selected", "rejected"],
  }[attempt.status] || [];
  const lineage = attempt.lineage || {};
  const handoff = attempt.handoff || {};
  const ancestry = (lineage.candidate_ancestry || []).join(" -> ") || lineage.root_candidate_id || "planned prompt";
  return `<article class="review-card creative-attempt-card" data-creative-attempt-id="${escapeHtml(attempt.attempt_id)}">
    <div class="review-card-heading"><div><strong>${humanize(attempt.output_role)} attempt ${escapeHtml(attempt.attempt_number)}</strong><span>${escapeHtml(attempt.attempt_id)}</span></div><span class="tag">${humanize(attempt.status)}</span></div>
    <small class="candidate-provenance">Prompt r${escapeHtml(attempt.prompt?.revision || "?")} / lineage ${escapeHtml(lineage.lineage_id || "unknown")}</small>
    <small class="candidate-provenance">Parent: ${escapeHtml(lineage.parent_attempt_id || "root")} / ancestry: ${escapeHtml(ancestry)}</small>
    <small class="candidate-provenance">Handoff: ${escapeHtml(handoff.json_path || "unavailable")} / ${escapeHtml(handoff.markdown_path || "unavailable")}</small>
    <details><summary>Frozen prompt and decision</summary><p>${escapeHtml(attempt.creative_review?.reason || "")}</p><pre>${escapeHtml(attempt.prompt?.text || "")}</pre></details>
    ${transitions.length ? `<details class="creative-status-editor"><summary>Update lifecycle status</summary>
      <div class="editor-grid two">
        <label>Next status<select data-creative-status-field="to_status">${transitions.map((status) => `<option value="${status}">${humanize(status)}</option>`).join("")}</select></label>
        <label>External request ID<input data-creative-status-field="external_request_id" value="${escapeHtml(attempt.external_request_id || "")}" /></label>
        <label>Imported candidate IDs<input data-creative-status-field="result_candidate_ids" value="${escapeHtml((attempt.result_candidate_ids || []).join(", "))}" /></label>
        <label>Selected candidate ID<input data-creative-status-field="selected_candidate_id" value="${escapeHtml(attempt.selected_candidate_id || "")}" /></label>
      </div>
      <label>Audit note<textarea rows="2" data-creative-status-field="note"></textarea></label>
      <div class="candidate-actions"><button class="mini-button" data-transition-creative-attempt="${escapeHtml(attempt.attempt_id)}">Save lifecycle transition</button></div>
    </details>` : ""}
  </article>`;
}

function renderEdit() {
  const edit = state.snapshot?.edit;
  if (!edit || !els.editSummary) return;
  const timeline = edit.timeline || {};
  const blockers = edit.blockers || [];
  const seconds = Number(timeline.planned_seconds || 0);
  els.editSummary.innerHTML = [
    ["Runtime", seconds ? `${seconds.toFixed(2)}s` : "Not built", "Sum of planned shot durations"],
    ["Picture", `${edit.clips.length} clip${edit.clips.length === 1 ? "" : "s"}`, timeline.aspect_ratio || state.snapshot.aspect_ratio],
    ["Captions", edit.subtitle_count, edit.subtitle_count ? "Timed from the edit plan" : "No caption cues"],
    ["Release blockers", blockers.length, edit.render_ready ? "Ready for deterministic render" : "Resolve before rendering"],
  ].map(([label, value, detail]) => `<article class="edit-stat"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(detail)}</small></article>`).join("");

  els.editBlockers.className = `edit-blockers ${blockers.length ? "warning" : "ready"}`;
  els.editBlockers.innerHTML = blockers.length
    ? `<div class="edit-gate-heading"><strong>${blockers.length} blocking gate${blockers.length === 1 ? "" : "s"}</strong><span>The task ledger will refuse a stale or incomplete render.</span></div><ul>${blockers.map((item) => `<li>${item.shot_number ? `<span>Shot ${escapeHtml(item.shot_number)}</span>` : ""}${escapeHtml(item.message)}</li>`).join("")}</ul>`
    : `<div class="edit-gate-heading"><strong>Local render gate passed</strong><span>Every edit clip exists, is selected, and matches the project timeline.</span></div>`;

  const qa = state.snapshot.sequence_qa || {};
  const qaSummary = qa.summary || {};
  const release = qa.release_readiness || {};
  const releaseSummary = release.summary || {};
  const releaseFindings = (release.blockers || []).map((finding) => ({ ...finding, severity: "blocker" }));
  const qaFindings = [
    ...releaseFindings,
    ...(qa.blockers || []).map((finding) => ({ ...finding, severity: "blocker" })),
    ...(qa.warnings || []).map((finding) => ({ ...finding, severity: "warning" })),
  ];
  const releaseHeading = release.accepted
    ? "Real-media release gate passed"
    : (release.classification === "animatic"
      ? "Animatic only — not a real video"
      : `Real-media release blocked (${releaseSummary.blocker_count || 0})`);
  els.sequenceQa.innerHTML = `
    <div class="sequence-qa-heading">
      <div><div class="eyebrow">Finishing QA / ${escapeHtml(humanize(release.classification || "incomplete"))}</div><h3>${escapeHtml(releaseHeading)}</h3></div>
      <div class="sequence-qa-facts"><span>${Number(qaSummary.runtime_seconds || 0).toFixed(2)}s</span><span>${releaseSummary.video_clip_count || 0} video assets / ${releaseSummary.still_clip_count || 0} still</span><span>${qaSummary.warning_count || 0} warnings</span></div>
    </div>
    ${qaFindings.length ? `<div class="qa-finding-list">${qaFindings.map((finding) => `<article class="qa-finding ${finding.severity}"><strong>${escapeHtml(humanize(finding.category || finding.severity))}</strong><span>${escapeHtml(finding.message || "")}</span>${finding.action ? `<small>${escapeHtml(finding.action)}</small>` : ""}</article>`).join("")}</div>` : `<p class="field-help">Timing, subtitle, ambience, ducking, output, and loudness checks have no deterministic findings.</p>`}
    <details class="human-review-list"><summary>Required human review (${qaSummary.human_review_count || 0})</summary>${(qa.human_review || []).map((finding) => `<article><strong>${escapeHtml(humanize(finding.category || "review"))}</strong><span>${escapeHtml(finding.message || "")}</span><small>${escapeHtml(finding.action || "")}</small></article>`).join("")}</details>
    <p class="field-help">Technical sequence checks may pass for an animatic. Real-media acceptance additionally requires selected non-simulated motion clips, release-eligible voices, cleared source rights, and a complete human review bound to the exact export hash. Watch and listen to the complete selected export before attesting.</p>`;

  const selectedExport = edit.selected_export;
  const reviewExport = selectedExport || edit.automatic_preview;
  const automaticPreview = Boolean(reviewExport?.automatic_preview);
  els.editPreview.hidden = !reviewExport;
  els.editPreview.innerHTML = reviewExport ? `
    <div class="edit-preview-copy">
      <div class="edit-preview-heading"><div><div class="eyebrow">${automaticPreview ? "Automatic local result" : "Selected review cut"}</div><h3>${escapeHtml(reviewExport.name)}</h3><p>${formatBytes(reviewExport.bytes)}${reviewExport.provider ? ` / ${escapeHtml(reviewExport.provider)}` : ""}</p></div>${automaticPreview ? `<span class="tag warning">Unreviewed preview — not release accepted</span>` : ""}</div>
      ${automaticPreview ? `<p class="automatic-preview-warning">This playable MP4 was assembled automatically from the only generated takes. No person has yet approved facial continuity, motion, native voices/audio, subtitles, or this exact export.</p>` : ""}
      ${(reviewExport.sidecars || []).length ? `<div class="screen-actions preview-sidecars">${reviewExport.sidecars.map((sidecar) => `<a class="button secondary" href="${mediaUrl(sidecar.path)}" download="${escapeHtml(sidecar.name)}">Download ${escapeHtml(sidecar.label)}</a>`).join("")}</div>` : ""}
    </div>
    <video controls preload="metadata" src="${mediaUrl(reviewExport.path)}"></video>` : "";

  const reviewed = release.quality_review || {};
  const reviewChecks = reviewed.checks || {};
  const releaseTarget = release.selected_export || {};
  els.releaseReviewTarget.innerHTML = releaseTarget.path
    ? `<strong>${escapeHtml(releaseTarget.path)}</strong><span>SHA-256 ${escapeHtml(releaseTarget.sha256 || "missing")}</span>`
    : `<strong>No selected export</strong><span>Render and select the real-media cut before human acceptance.</span>`;
  document.querySelectorAll("[data-release-check]").forEach((input) => {
    input.checked = reviewChecks[input.dataset.releaseCheck] === true;
  });
  els.releaseReviewer.value = reviewed.reviewer || "";
  els.releaseReviewNotes.value = reviewed.notes || "";
  els.releaseReviewAccepted.checked = reviewed.accepted === true;
  const nonHumanBlockers = (release.blockers || []).filter((item) => item.code !== "human_quality_acceptance_missing");
  els.releaseReviewSave.disabled = !releaseTarget.path || !qa.objective_checks_passed || nonHumanBlockers.length > 0 || release.accepted;
  els.releaseReviewSave.textContent = release.accepted ? "Exact export accepted" : "Record human acceptance";

  els.editClipStrip.innerHTML = edit.clips.length ? edit.clips.map((clip, index) => `
    <article class="edit-clip ${clip.exists && clip.selected ? "ready" : "blocked"}">
      <div class="edit-clip-preview">${clip.exists ? `<video preload="metadata" muted src="${mediaUrl(clip.video_asset)}"></video>` : `<span>!</span>`}</div>
      <div class="edit-clip-order">${String(index + 1).padStart(2, "0")}</div>
      <strong>Shot ${escapeHtml(clip.shot_number || "?")}</strong>
      <span>${Number(clip.duration_seconds || 0).toFixed(2)}s / ${clip.selected ? "selected" : "not selected"}</span>
    </article>`).join("") : emptyMessage("No edit clips", "Select one video per shot, then build the draft edit.");

  els.editTimingEditor.innerHTML = edit.clips.length ? edit.clips.map((clip, index) => `
    <article class="timing-row" data-timing-index="${index}" data-shot-number="${escapeHtml(clip.shot_number || "")}">
      <div><strong>Shot ${escapeHtml(clip.shot_number || "?")}</strong><span>Starts ${escapeHtml(clip.start || "00:00:00.000")}</span></div>
      <label>Duration (seconds)<input data-timing-field="duration_seconds" type="number" min="0.1" max="60" step="0.1" value="${escapeHtml(Number(clip.duration_seconds || 0).toFixed(2))}" required /></label>
      <label class="checkbox-label"><input data-timing-field="include_native_audio" type="checkbox" ${clip.include_native_audio === false ? "" : "checked"} /> Include native clip audio</label>
      <label>Transition in<select data-timing-field="transition_in"><option value="cut" ${clip.transition_in === "fade" ? "" : "selected"}>Match cut</option><option value="fade" ${clip.transition_in === "fade" ? "selected" : ""}>Short fade</option></select></label>
      <label>Transition out<select data-timing-field="transition_out"><option value="cut" ${clip.transition_out === "fade" ? "" : "selected"}>Match cut</option><option value="fade" ${clip.transition_out === "fade" ? "selected" : ""}>Short fade</option></select></label>
      <label class="timing-notes">Edit notes<input data-timing-field="notes" maxlength="2000" value="${escapeHtml(clip.notes || "")}" /></label>
    </article>`).join("") : emptyMessage("No editable pacing", "Build a draft edit plan first.");
  els.editTimingSave.disabled = !edit.clips.length;

  const audioGroups = Object.entries(edit.audio || {}).map(([name, items]) => [name, Array.isArray(items) ? items.length : 0]);
  els.editAudioSummary.innerHTML = audioGroups.length ? audioGroups.map(([name, count]) => `
    <article class="coverage-row"><span>${humanize(name)}</span><strong>${count}</strong></article>`).join("") + `
    <article class="coverage-row"><span>Subtitle cues</span><strong>${edit.subtitle_count}</strong></article>` : emptyMessage("No sound plan", "Dialogue, narration, ambience, music, and effects appear here when assigned.");

  els.editExportList.innerHTML = edit.exports.length ? [...edit.exports].reverse().map((output) => `
    <article class="export-row ${output.automatic_preview ? "automatic" : ""}">
      <a href="${mediaUrl(output.path)}" download="${escapeHtml(output.name)}"><span><strong>${escapeHtml(output.name)}</strong><small>${escapeHtml(output.suffix.slice(1).toUpperCase())} / ${formatBytes(output.bytes)}</small></span><span>Download</span></a>
      <div class="export-badges">${output.selected ? `<span class="tag ok">Selected</span>` : ""}${output.automatic_preview ? `<span class="tag warning">Automatic unreviewed preview</span>` : ""}</div>
      ${(output.sidecars || []).length ? `<div class="export-sidecars">${output.sidecars.map((sidecar) => `<a href="${mediaUrl(sidecar.path)}" download="${escapeHtml(sidecar.name)}">${escapeHtml(sidecar.label)}</a>`).join("")}</div>` : ""}
    </article>`).join("") : emptyMessage("No exports yet", "Create subtitle, manifest, or rough-cut files from the controls above.");
  els.editRender.disabled = !edit.render_ready;
}

function readEditTimingControls() {
  return [...els.editTimingEditor.querySelectorAll("[data-timing-index]")].map((row) => ({
    shot_number: Number(row.dataset.shotNumber),
    duration_seconds: Number(row.querySelector('[data-timing-field="duration_seconds"]').value),
    include_native_audio: row.querySelector('[data-timing-field="include_native_audio"]').checked,
    transition_in: row.querySelector('[data-timing-field="transition_in"]').value,
    transition_out: row.querySelector('[data-timing-field="transition_out"]').value,
    notes: row.querySelector('[data-timing-field="notes"]').value,
  }));
}

async function saveEditTiming() {
  if (!state.activeSlug || !state.snapshot) return;
  const controls = readEditTimingControls();
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/edit-plan/timing`, {
    method: "POST",
    body: JSON.stringify({ controls, expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice(`Saved pacing and match-cut/short-fade policy for ${controls.length} shot${controls.length === 1 ? "" : "s"}.`);
}

async function acceptReleaseQuality() {
  if (!state.activeSlug || !state.snapshot) return;
  const checks = Object.fromEntries(
    [...document.querySelectorAll("[data-release-check]")].map((input) => [input.dataset.releaseCheck, input.checked]),
  );
  if (!Object.values(checks).every(Boolean) || !els.releaseReviewAccepted.checked) {
    throw new Error("Watch and listen to the exact selected export, then affirm every quality check and the final acceptance statement.");
  }
  if (!window.confirm("Record human release acceptance for the exact selected export hash? This is your quality attestation, not an automated proof.")) return;
  const payload = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/release-review/accept`, {
    method: "POST",
    body: JSON.stringify({
      accepted: true,
      checks,
      reviewer: els.releaseReviewer.value,
      notes: els.releaseReviewNotes.value,
      expected_revision: state.snapshot.revision,
    }),
  });
  await reloadPlanningReview();
  showNotice(payload.release_readiness?.accepted
    ? "Human acceptance recorded for the exact selected export."
    : "Review recorded, but the real-media release gate still has blockers.");
}

function candidatePageKey(shotNumber, type) {
  return `${Number(shotNumber) || 0}:${type}`;
}

function nativeAudioPlaybackIdentity(candidate) {
  return [
    state.activeSlug || "",
    candidate.candidate_id || "",
    String(candidate.path || "").replaceAll("\\", "/"),
    String(candidate.media?.sha256 || "").toLowerCase(),
    state.snapshot?.revision || "",
  ].map((value) => encodeURIComponent(String(value))).join("|");
}

function nativeAudioReviewEligible(candidate) {
  return candidate.asset_type === "video_clip"
    && candidate.status === "selected"
    && candidate.media?.has_audio === true
    && Number(candidate.media?.duration_seconds) > 0
    && /^[0-9a-f]{64}$/i.test(String(candidate.media?.sha256 || ""))
    && ["unreviewed", "separate_audio_pending"].includes(candidate.sound_disposition || "unreviewed");
}

function candidateGrid(candidates, type, shotReview = {}, shotNumber = 0) {
  if (!candidates.length) return `<div class="candidate-empty">No ${type === "storyboard" ? "images" : "clips"} imported yet.</div>`;
  const annotations = new Map((shotReview.candidate_reviews || []).map((item) => [item.candidate_id, item]));
  const pageKey = candidatePageKey(shotNumber, type);
  const requestedLimit = state.candidateLimits.get(pageKey) || CANDIDATE_PAGE_SIZE;
  const limit = Math.min(Math.max(CANDIDATE_PAGE_SIZE, requestedLimit), candidates.length);
  const visibleCandidates = candidates.slice(0, limit);
  const visibleIds = new Set(visibleCandidates.map((candidate) => candidate.candidate_id));
  candidates.forEach((candidate) => {
    if (candidate.status === "selected" && !visibleIds.has(candidate.candidate_id)) {
      visibleCandidates.push(candidate);
      visibleIds.add(candidate.candidate_id);
    }
  });
  const hasMore = limit < candidates.length;
  return `<div class="candidate-grid">${visibleCandidates.map((candidate) => {
    const annotation = annotations.get(candidate.candidate_id) || {};
    const nativeAudioEligible = type === "video_clip" && nativeAudioReviewEligible(candidate);
    const playbackIdentity = nativeAudioEligible ? nativeAudioPlaybackIdentity(candidate) : "";
    const playbackProof = playbackIdentity ? state.nativeAudioPlaybackProofs.get(playbackIdentity) : null;
    const playbackReady = Boolean(
      playbackProof?.ended
      && playbackProof?.seeking_detected === false
      && playbackProof?.muted === false
      && Number(playbackProof?.volume) > 0
    );
    const deliveryKind = candidateDeliveryKind(candidate);
    return `
    <article id="candidate-${safeDomId(candidate.candidate_id)}" class="candidate-card ${candidate.status === "selected" ? "selected" : ""}" tabindex="-1">
      ${assetPreview(candidate, { nativeAudioReview: nativeAudioEligible, playbackIdentity })}
      <div class="candidate-meta"><strong>${escapeHtml(candidate.candidate_id)}</strong><span>${humanize(candidate.status)}</span></div>
      ${deliveryKind ? `<strong class="candidate-delivery-kind ${deliveryKind.tone}">${escapeHtml(deliveryKind.label)}</strong>` : ""}
      ${candidateCastSummary(candidate, candidates)}
      <small class="candidate-provenance">${provenanceSummary(candidate)}</small>
      <small class="candidate-provenance">${annotation.reviewed ? "Continuity reviewed" : "No continuity approval yet"}${type === "video_clip" ? (annotation.motion_reviewed ? " / motion reviewed" : " / motion pending") : ""}${annotation.drift_labels?.length ? ` / drift: ${escapeHtml(annotation.drift_labels.join(", "))}` : ""}</small>
      ${nativeAudioEligible ? `${nativeAudioChecklist(shotNumber)}<small class="candidate-provenance native-audio-playback-status" data-native-audio-playback-status="${escapeHtml(playbackIdentity)}">${playbackReady ? "Full audible 1x playback completed without seeking. Acceptance is unlocked for this exact clip snapshot." : "Listen to this clip from the beginning to the end at audible volume and 1x without seeking to unlock acceptance."}</small>` : ""}
      <details class="candidate-review-editor"><summary>Continuity, motion &amp; retry notes</summary><label>Drift labels<input data-candidate-review-field="drift_labels" value="${escapeHtml((annotation.drift_labels || []).join(", "))}" /></label>${type === "video_clip" ? `<label>Motion issue labels<input data-candidate-review-field="motion_issues" value="${escapeHtml((annotation.motion_issues || []).join(", "))}" placeholder="camera-wobble, limb-warp, unwanted-motion" /></label><label>Motion review notes<textarea rows="2" data-candidate-review-field="motion_notes">${escapeHtml(annotation.motion_notes || "")}</textarea></label>` : ""}<label>Retry reason<textarea rows="2" data-candidate-review-field="retry_reason">${escapeHtml(annotation.retry_reason || "")}</textarea></label><label>Review notes<textarea rows="2" data-candidate-review-field="notes">${escapeHtml(annotation.notes || "")}</textarea></label></details>
      <div class="candidate-actions">
        <button class="mini-button" data-candidate="${escapeHtml(candidate.candidate_id)}" data-status="selected" ${candidate.status === "selected" ? "disabled" : ""}>Select</button>
        <button class="mini-button" data-candidate-review="${escapeHtml(candidate.candidate_id)}" data-review-status="selected" data-motion="${type === "video_clip" ? "true" : "false"}" ${candidate.status === "selected" ? "" : "disabled"}>${type === "video_clip" ? "Approve continuity + motion" : "Approve no drift"}</button>
        ${nativeAudioEligible ? `<button class="mini-button" data-native-audio-accept="${escapeHtml(candidate.candidate_id)}" data-native-audio-identity="${escapeHtml(playbackIdentity)}" data-shot="${escapeHtml(shotNumber)}" ${playbackReady ? "" : "disabled"}>Accept reviewed native audio</button>` : ""}
        <button class="mini-button quiet" data-candidate-review="${escapeHtml(candidate.candidate_id)}" data-review-status="needs_review">Needs review</button>
        <button class="mini-button quiet" data-candidate-review="${escapeHtml(candidate.candidate_id)}" data-review-status="rejected" ${candidate.status === "rejected" ? "disabled" : ""}>Reject</button>
      </div>
    </article>`;
  }).join("")}</div>
  <div class="candidate-pagination">
    <span>Showing ${visibleCandidates.length} of ${candidates.length}</span>
    ${hasMore ? `<button class="mini-button quiet" data-candidate-page-more data-shot="${escapeHtml(shotNumber)}" data-candidate-kind="${escapeHtml(type)}" data-current-limit="${limit}" data-total="${candidates.length}">Show ${Math.min(CANDIDATE_PAGE_SIZE, candidates.length - limit)} more</button>` : ""}
  </div>`;
}

function candidateDeliveryKind(candidate) {
  if (candidate.asset_type !== "video_clip") return null;
  const label = String(candidate.label || "").toLowerCase();
  const operation = String(candidate.provenance?.settings?.operation || "").toLowerCase();
  if (label === "raw_h3_master" || operation === "generate") {
    return { label: "Raw H3 master · identity and native-audio evidence", tone: "raw" };
  }
  if (label === "ai_upscaled_delivery" || operation === "upscale") {
    return { label: "AI-upscaled delivery · review this for the final cut", tone: "delivery" };
  }
  return null;
}

function candidateCastSummary(candidate, shotCandidates = []) {
  if (!["storyboard", "video_clip"].includes(candidate.asset_type)) return "";
  let settings = candidate.provenance?.settings || {};
  const operation = String(settings.operation || "").toLowerCase();
  const sourceCandidateId = String(settings.source_candidate_id || "").trim();
  if (operation === "upscale" && sourceCandidateId) {
    const source = shotCandidates.find((item) => item.candidate_id === sourceCandidateId);
    const sourceSettings = source?.provenance?.settings || {};
    if (Array.isArray(sourceSettings.character_ids)) settings = sourceSettings;
  }
  if (!Array.isArray(settings.character_ids)) return "";
  const characterIds = settings.character_ids.map((value) => String(value || "").trim()).filter(Boolean);
  const message = characterIds.length
    ? `Frozen visible cast: ${characterIds.join(", ")} · shared identity reference applied`
    : "Frozen visible cast: none · cast reference intentionally bypassed";
  return `<small class="candidate-provenance candidate-cast-membership">${escapeHtml(message)}</small>`;
}

function showMoreCandidates(button) {
  const pageKey = candidatePageKey(button.dataset.shot, button.dataset.candidateKind);
  const currentLimit = Number(button.dataset.currentLimit) || CANDIDATE_PAGE_SIZE;
  const total = Number(button.dataset.total) || currentLimit;
  state.candidateLimits.set(pageKey, Math.min(total, currentLimit + CANDIDATE_PAGE_SIZE));
  renderShots();
}

function assetPreview(asset, options = {}) {
  const source = mediaUrl(asset.path);
  if (asset.asset_type === "storyboard" || asset.asset_type === "reference") {
    return `<div class="asset-preview media"><img src="${source}" alt="${escapeHtml(asset.candidate_id || "image candidate")}" loading="lazy" /></div>`;
  }
  if (asset.asset_type === "video_clip" || asset.asset_type === "export") {
    const reviewAttributes = options.nativeAudioReview
      ? ` data-native-audio-review-player data-native-audio-identity="${escapeHtml(options.playbackIdentity)}" data-candidate-id="${escapeHtml(asset.candidate_id || "")}" data-candidate-path="${escapeHtml(String(asset.path || "").replaceAll("\\", "/"))}" data-candidate-sha256="${escapeHtml(String(asset.media?.sha256 || "").toLowerCase())}" data-project-revision="${escapeHtml(state.snapshot?.revision || "")}"`
      : "";
    return `<div class="asset-preview media"><video src="${source}" preload="metadata" controls${reviewAttributes}></video></div>`;
  }
  if (["voice", "sfx", "music"].includes(asset.asset_type)) {
    return `<div class="asset-preview media audio-preview"><audio src="${source}" preload="metadata" controls></audio></div>`;
  }
  return `<div class="asset-preview"><span>${assetIcon(asset.asset_type)}</span></div>`;
}

function updateNativeAudioPlaybackUi(identity, message, ready = false) {
  const status = [...els.shotsGrid.querySelectorAll("[data-native-audio-playback-status]")]
    .find((item) => item.dataset.nativeAudioPlaybackStatus === identity);
  const button = [...els.shotsGrid.querySelectorAll("[data-native-audio-accept]")]
    .find((item) => item.dataset.nativeAudioIdentity === identity);
  if (status) status.textContent = message;
  if (button) button.disabled = !ready;
}

function setupNativeAudioReviewPlayers() {
  els.shotsGrid.querySelectorAll("video[data-native-audio-review-player]").forEach((player) => {
    const identity = player.dataset.nativeAudioIdentity || "";
    const expectedContext = state.nativeAudioPlaybackContext;
    const session = {
      started: false,
      invalid: false,
      playing: false,
      lastTick: 0,
      lastMediaTime: 0,
      playbackSeconds: 0,
      serverSessionId: "",
      sessionRequest: null,
      attemptId: 0,
    };
    const currentProof = () => state.nativeAudioPlaybackProofs.get(identity);
    const contextIsCurrent = () => expectedContext === state.nativeAudioPlaybackContext
      && identity === player.dataset.nativeAudioIdentity;
    const tick = () => {
      const now = performance.now();
      if (session.playing && session.lastTick) {
        session.playbackSeconds += Math.max(0, Math.min((now - session.lastTick) / 1000, 1));
      }
      session.lastTick = now;
    };
    const invalidate = (message) => {
      if (currentProof()?.ended) return;
      session.invalid = true;
      session.playing = false;
      session.serverSessionId = "";
      session.sessionRequest = null;
      session.attemptId += 1;
      state.nativeAudioPlaybackProofs.delete(identity);
      updateNativeAudioPlaybackUi(identity, message, false);
    };
    const beginServerPlaybackSession = () => {
      if (session.sessionRequest || session.serverSessionId || session.invalid) return;
      const attemptId = ++session.attemptId;
      updateNativeAudioPlaybackUi(identity, "Securing an exact playback-review session…", false);
      session.sessionRequest = api(
        `/api/projects/${encodeURIComponent(state.activeSlug)}/candidates/${encodeURIComponent(player.dataset.candidateId || "")}/native-audio-playback-session`,
        {
          method: "POST",
          body: JSON.stringify({
            candidate_path: player.dataset.candidatePath || "",
            candidate_sha256: player.dataset.candidateSha256 || "",
            expected_revision: player.dataset.projectRevision || "",
          }),
        },
      ).then((issued) => {
        session.sessionRequest = null;
        if (attemptId !== session.attemptId) return;
        if (
          session.invalid
          || !contextIsCurrent()
          || issued.candidate_id !== player.dataset.candidateId
          || issued.path !== player.dataset.candidatePath
          || issued.sha256 !== player.dataset.candidateSha256
          || issued.project_revision !== player.dataset.projectRevision
        ) {
          invalidate("Playback context changed while the review session was starting. Replay the current clip.");
          return;
        }
        session.serverSessionId = issued.session_id;
        player.play().catch((error) => invalidate(error.message || "Unable to resume playback review."));
      }).catch((error) => {
        session.sessionRequest = null;
        invalidate(error.message || "Unable to start the server-issued playback review session.");
        handleError(error);
      });
    };

    player.addEventListener("play", () => {
      if (!contextIsCurrent() || currentProof()?.ended) return;
      if (session.invalid) {
        if (
          player.currentTime <= 0.25
          && Math.abs(player.playbackRate - 1) <= 0.001
          && !player.muted
          && player.volume > 0
        ) {
          session.invalid = false;
          session.started = false;
          session.playbackSeconds = 0;
          session.lastMediaTime = 0;
          session.serverSessionId = "";
          session.sessionRequest = null;
        } else {
          updateNativeAudioPlaybackUi(identity, "Restart at the beginning at 1x to begin a new playback review.", false);
          return;
        }
      }
      if (player.muted || player.volume <= 0) {
        invalidate("Muted or zero-volume playback cannot verify native audio. Unmute, return to the beginning, and replay.");
        player.pause();
        return;
      }
      if (!session.serverSessionId) {
        player.pause();
        beginServerPlaybackSession();
        return;
      }
      if (!session.started) {
        if (player.currentTime > 0.25 || Math.abs(player.playbackRate - 1) > 0.001) {
          invalidate("Playback must restart at the beginning at 1x; seeking or speed changes do not count.");
          return;
        }
        session.started = true;
        session.lastMediaTime = player.currentTime;
      }
      if (!session.invalid) {
        session.playing = true;
        session.lastTick = performance.now();
        updateNativeAudioPlaybackUi(identity, "Playback review in progress. Do not seek or change speed.", false);
      }
    });
    player.addEventListener("timeupdate", () => {
      if (!session.started || session.invalid || currentProof()?.ended) return;
      tick();
      if (player.currentTime + 0.1 < session.lastMediaTime) {
        invalidate("Playback moved backward. Restart from the beginning and play through without seeking.");
        return;
      }
      session.lastMediaTime = player.currentTime;
    });
    player.addEventListener("pause", () => {
      if (!session.playing || currentProof()?.ended) return;
      tick();
      session.playing = false;
    });
    player.addEventListener("seeking", () => {
      invalidate("Seeking reset this review. Return to the beginning and replay the entire clip at 1x.");
    });
    player.addEventListener("ratechange", () => {
      if (Math.abs(player.playbackRate - 1) > 0.001) {
        invalidate("Speed changes reset this review. Replay the entire clip at normal 1x speed.");
      }
    });
    player.addEventListener("volumechange", () => {
      if (player.muted || player.volume <= 0) {
        invalidate("Muted or zero-volume playback reset this review. Unmute and replay the entire clip.");
      }
    });
    player.addEventListener("ended", () => {
      if (!contextIsCurrent() || currentProof()?.ended) return;
      tick();
      session.playing = false;
      const duration = Number(player.duration);
      const requiredPlayback = Math.max(0.1, duration - Math.max(0.5, duration * 0.08));
      const reachedEnd = Number.isFinite(duration)
        && duration > 0
        && player.currentTime >= duration - Math.max(0.25, duration * 0.03);
      if (
        !session.serverSessionId
        || !session.started
        || session.invalid
        || !reachedEnd
        || session.playbackSeconds < requiredPlayback
        || player.muted
        || player.volume <= 0
      ) {
        invalidate("Full uninterrupted 1x playback was not verified. Restart from the beginning and try again.");
        return;
      }
      const proof = {
        proof_version: 1,
        candidate_id: player.dataset.candidateId || "",
        path: player.dataset.candidatePath || "",
        sha256: player.dataset.candidateSha256 || "",
        project_revision: player.dataset.projectRevision || "",
        duration_seconds: duration,
        playback_seconds: Math.min(duration, session.playbackSeconds),
        playback_rate: 1,
        muted: false,
        volume: player.volume,
        ended: true,
        seeking_detected: false,
        completed_utc: new Date().toISOString(),
        session_id: session.serverSessionId,
      };
      state.nativeAudioPlaybackProofs.set(identity, proof);
      updateNativeAudioPlaybackUi(
        identity,
        "Full 1x playback completed without seeking. Acceptance is unlocked for this exact clip snapshot.",
        true,
      );
    });
  });
}

function provenanceSummary(asset) {
  const provenance = asset.provenance || {};
  const media = asset.media || {};
  const origin = [provenance.provider_id || asset.provider, provenance.model].filter(Boolean).join(" / ") || "Unlinked source";
  const task = provenance.job_id ? `task ${String(provenance.job_id).slice(0, 8)}` : "no task";
  const attempt = provenance.attempt_number ? `attempt ${provenance.attempt_number}` : "";
  const dimensions = media.width && media.height ? `${media.width}x${media.height}` : "";
  const duration = media.duration_seconds ? `${Number(media.duration_seconds).toFixed(2)}s` : "";
  const sound = asset.asset_type === "video_clip" ? humanize(asset.sound_disposition || "unreviewed") : "";
  const audio = asset.asset_type === "video_clip" ? (media.has_audio === true ? "audio stream verified" : "no verified audio") : "";
  return [origin, task, attempt, dimensions, duration, audio, sound].filter(Boolean).map(escapeHtml).join(" / ");
}

function formatMediaFacts(media = {}) {
  const dimensions = media.width && media.height ? `${media.width}×${media.height}` : "unknown dimensions";
  const duration = Number(media.duration_seconds) > 0 ? `${Number(media.duration_seconds).toFixed(2)}s` : "unknown duration";
  const audio = media.has_audio === true ? "audio verified" : "no verified audio";
  return [dimensions, duration, audio].map(escapeHtml).join(" / ");
}

function safeDomId(value) {
  return String(value || "").replace(/[^A-Za-z0-9_-]/g, "-");
}

function nativeAudioChecklist(shotNumber) {
  const lines = (state.planning?.voice_lines || []).filter((line) => Number(line.shot_number) === Number(shotNumber));
  const cues = (state.planning?.sound_cues || []).filter((cue) => Number(cue.shot_number) === Number(shotNumber));
  const lineItems = lines.map((line) => `<li><strong>${escapeHtml(line.speaker || "Voice")}:</strong> ${escapeHtml(line.text || "(no transcript)")}<small>${escapeHtml(line.voice_style || "Natural character-appropriate delivery")}</small></li>`).join("");
  const cueItems = cues.map((cue) => `<li><strong>${escapeHtml(humanize(cue.cue_type || "sound"))}:</strong> ${escapeHtml(cue.description || "planned native sound")}<small>${escapeHtml(cue.timing || "throughout shot")}</small></li>`).join("");
  return `<details class="native-audio-checklist" open><summary>Audible review target for Shot ${escapeHtml(shotNumber)}</summary><ul>${lineItems || "<li>No planned spoken line in this shot.</li>"}${cueItems || "<li>No separate planned sound cue.</li>"}</ul><p>Reject the take if the voice identity, Mandarin delivery, lip sync, room tone, ambience continuity, or absence of robotic artifacts does not match this target.</p></details>`;
}

function jobIsPaid(job) {
  return Boolean(
    job.requires_approval
    || job.approval_batch_id
    || job.approved_utc
    || job.approval_consumed_utc
    || job.input?.paid
    || job.settings?.paid
    || Number(job.estimated_cost_amount || 0) > 0
    || Number(job.actual_cost_amount || 0) > 0
  );
}

function jobRetryPresentation(job) {
  if (job.archived || !["failed", "cancelled", "interrupted"].includes(job.state)) return null;
  const reconciliationSafe = Boolean(job.settings?.idempotent_submit || job.settings?.supports_submission_reconciliation);
  if (job.submission_uncertain && !reconciliationSafe) return null;
  if (job.state === "cancelled" && job.remote_id) return null;
  const paid = jobIsPaid(job);
  if (paid && !job.approval_consumed_utc) return null;
  if (paid && !job.remote_id && !job.submission_uncertain && (job.submission_started_utc || job.submitted_utc)) return null;
  return {
    paid,
    label: paid ? "Resume approved work" : "Retry",
  };
}

function jobIsRetryable(job) {
  return Boolean(jobRetryPresentation(job));
}

function jobHasUnresolvedRemoteCancellation(job) {
  return Boolean(
    !job.archived
    && job.state === "cancelled"
    && job.remote_id
    && ["pending", "unresolved"].includes(job.output?.provider_cancel_status)
  );
}

function jobIsBulkRetryable(job) {
  return Boolean(
    jobIsRetryable(job)
    && !jobIsPaid(job)
    && !job.submission_uncertain
    && !job.remote_id
    && !job.submitted_utc
    && !job.submission_started_utc
  );
}

function normalizedJobOutputMessage(job) {
  const message = String(job.output?.message || "");
  if (
    job.kind === "local:assemble_preview"
    && message === "Automatic H3 native-audio preview rendered; human review gates remain open."
  ) {
    return "Automatic H3-derived normalized-audio preview rendered; human review gates remain open.";
  }
  return message;
}

function jobMatchesFilter(job) {
  if (state.taskFilter === "active") return ["queued", "running", "waiting_external", "waiting_for_user", "collecting"].includes(job.state);
  if (state.taskFilter === "approval") return job.state === "awaiting_approval";
  if (state.taskFilter === "failed") return ["failed", "interrupted"].includes(job.state);
  if (state.taskFilter === "completed") return ["succeeded", "cancelled"].includes(job.state) && !job.archived;
  if (state.taskFilter === "archived") return Boolean(job.archived);
  return true;
}

function filteredJobs() {
  return state.jobs.filter(jobMatchesFilter);
}

function jobCostFacts(jobs) {
  const totals = new Map();
  jobs.forEach((job) => {
    const currency = job.cost_currency || "USD";
    const item = totals.get(currency) || { estimate: 0, actual: 0 };
    if (Number.isFinite(job.estimated_cost_amount)) item.estimate += job.estimated_cost_amount;
    if (Number.isFinite(job.actual_cost_amount)) item.actual += job.actual_cost_amount;
    totals.set(currency, item);
  });
  return [...totals.entries()].filter(([, value]) => value.estimate || value.actual).map(([currency, value]) => `${value.estimate.toFixed(2)} estimated / ${value.actual.toFixed(2)} actual ${currency}`);
}

function renderJobs() {
  const counts = Object.keys(state.jobStateCounts).length
    ? state.jobStateCounts
    : state.jobs.reduce((result, job) => {
      result[job.state] = (result[job.state] || 0) + 1;
      return result;
    }, {});
  const visible = filteredJobs();
  const renderedApprovalBatches = new Set();
  const costs = jobCostFacts(state.jobs);
  const allLocal = state.jobs.filter((job) => ["local_ollama", "local_minimax_h3"].includes(job.provider) || job.kind.startsWith("local:"));
  const localProgress = allLocal.length
    ? Math.round(100 * allLocal.reduce((total, job) => total + (job.state === "succeeded" ? 1 : Math.max(0, Math.min(1, Number(job.output?.progress || 0)))), 0) / allLocal.length)
    : 0;
  const localSummary = allLocal.length ? `<div class="local-pipeline-progress"><div><strong>Local movie pipeline</strong><span>${allLocal.filter((job) => job.state === "succeeded").length}/${allLocal.length} durable steps complete</span></div><progress max="100" value="${localProgress}" aria-label="Local movie pipeline progress">${localProgress}%</progress><strong>${localProgress}%</strong></div>` : "";
  els.jobsSummary.innerHTML = localSummary + ((Object.entries(counts).map(([name, count]) => `<span class="job-count ${name}"><strong>${count}</strong>${humanize(name)}</span>`).join("") + costs.map((cost) => `<span class="job-count cost"><strong>${escapeHtml(cost.split(" ")[0])}</strong>${escapeHtml(cost.slice(cost.indexOf(" ") + 1))}</span>`).join("") + (state.jobTotal ? `<span class="job-count"><strong>${state.jobs.length}</strong>of ${state.jobTotal} loaded</span>` : "")) || `<span class="muted">No tasks recorded for this project.</span>`);

  const renderJobRow = (job) => {
    const retry = jobRetryPresentation(job);
    const retryRemoteCancellation = jobHasUnresolvedRemoteCancellation(job);
    const pendingBatch = job.state === "awaiting_approval" && job.approval_batch_id;
    const showBatchCancellation = pendingBatch && !renderedApprovalBatches.has(job.approval_batch_id);
    if (showBatchCancellation) renderedApprovalBatches.add(job.approval_batch_id);
    const cancellable = !job.archived && !pendingBatch && ["queued", "awaiting_approval", "running", "waiting_external", "waiting_for_user", "collecting"].includes(job.state);
    const cost = job.actual_cost_amount != null
      ? ` / actual ${job.actual_cost_amount.toFixed(2)} ${job.cost_currency}`
      : job.estimated_cost_amount != null ? ` / estimate ${job.estimated_cost_amount.toFixed(2)} ${job.cost_currency}` : "";
    const progress = Number(job.output?.progress);
    const hasProgress = Number.isFinite(progress) && progress >= 0 && progress <= 1 && !["succeeded", "failed", "cancelled"].includes(job.state);
    const title = job.kind === "local:plan_and_queue"
      ? "Plan story, cast, shots, voices & sound"
      : job.kind === "local:assemble_preview"
        ? "Automatic unreviewed preview"
        : job.provider === "local_minimax_h3" && job.input?.operation === "upscale"
          ? `Shot ${job.shot_number || "?"} — ${job.input?.upscale_model?.startsWith("relayvsr") ? "RelayVSR x2" : "RealESRGAN x2"} delivery + original H3 audio`
        : job.provider === "local_minimax_h3" && job.stage === "shot_bundle"
          ? `Shot ${job.shot_number || "?"} — cast lock, storyboard, raw H3 video + native audio`
          : humanize(job.kind);
    const detail = (job.error || normalizedJobOutputMessage(job) || job.output?.preview_path || job.output?.path || job.output?.request_path || `${job.provider} / ${job.model || "default model"} / attempt ${job.attempt_count}`) + cost;
    return `<article class="job-row" data-job-id="${escapeHtml(job.id)}">
      <span class="state-light ${job.state}"></span>
      <div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(detail)}</span>${hasProgress ? `<div class="job-progress"><progress max="100" value="${Math.round(progress * 100)}" aria-label="${escapeHtml(title)} progress">${Math.round(progress * 100)}%</progress><small>${Math.round(progress * 100)}%</small></div>` : ""}</div>
      <div class="job-state"><span class="tag">${humanize(job.state)}</span><small>${escapeHtml(job.id.slice(0, 9))}</small></div>
      <div class="job-actions">
        <button class="mini-button quiet" data-job="${job.id}" data-job-action="inspect">Inspect</button>
        ${retry ? `<button class="mini-button" data-job="${job.id}" data-job-action="retry">${retry.label}</button>` : ""}
        ${retryRemoteCancellation ? `<button class="mini-button" data-job="${job.id}" data-job-action="retry-remote-cancel">Retry remote cancellation</button>` : ""}
        ${showBatchCancellation ? `<button class="mini-button quiet" data-approval-batch="${job.approval_batch_id}" data-approval-batch-action="cancel">Cancel approval batch</button>` : ""}
        ${cancellable ? `<button class="mini-button quiet" data-job="${job.id}" data-job-action="cancel">Cancel</button>` : ""}
      </div>
      <pre id="job-inspection-${job.id}" class="prompt-preview" hidden></pre>
    </article>`;
  };
  const groups = [
    ["Planning", visible.filter((job) => job.kind === "local:plan_and_queue")],
    ["Shot generation", visible.filter((job) => job.provider === "local_minimax_h3" && job.stage === "shot_bundle")],
    ["Visual enhancement", visible.filter((job) => job.provider === "local_minimax_h3" && job.input?.operation === "upscale")],
    ["Automatic preview", visible.filter((job) => job.kind === "local:assemble_preview")],
  ];
  const groupedIds = new Set(groups.flatMap(([, jobs]) => jobs.map((job) => job.id)));
  groups.push(["Other tasks", visible.filter((job) => !groupedIds.has(job.id))]);
  els.jobsList.innerHTML = visible.length ? groups.filter(([, jobs]) => jobs.length).map(([label, jobs]) => `<section class="job-group"><div class="job-group-heading"><strong>${label}</strong><span>${jobs.filter((job) => job.state === "succeeded").length}/${jobs.length} complete</span></div>${jobs.map(renderJobRow).join("")}</section>`).join("") : emptyMessage(state.jobs.length ? "No tasks match" : "No tasks", state.jobs.length ? "Change the task queue filter to inspect other states." : "Demo and generation operations will be recorded here.");
  els.tasksLoadMore.hidden = !state.jobNextCursor;
  els.tasksLoadMore.disabled = state.jobPageLoading;
  els.tasksLoadMore.textContent = state.jobPageLoading ? "Loading older tasks..." : "Load older tasks";
  renderBulkRetryReview();

  els.eventCursor.textContent = `Cursor ${state.eventCursor}`;
  els.eventsList.innerHTML = state.events.length ? [...state.events].reverse().map((event) => `
    <article class="event-row"><span>${event.id}</span><div><strong>${humanize(event.event_type)}</strong><small>${escapeHtml(event.job_id.slice(0, 9))} / ${humanize(event.state)}</small></div><time>${escapeHtml(formatTime(event.created_utc))}</time></article>`).join("") : emptyMessage("No events yet", "Task lifecycle events are immutable and will appear here.");
}

function renderBulkRetryReview() {
  const review = state.bulkRetryReview;
  if (!review) {
    els.bulkRetryReview.hidden = true;
    els.bulkRetryReview.innerHTML = "";
    return;
  }
  const results = review.results || [];
  els.bulkRetryReview.hidden = false;
  els.bulkRetryReview.innerHTML = `
    <div class="retry-review-heading"><strong>${Number(review.retried_count || 0)} retried / ${Number(review.skipped_count || 0)} kept for review</strong><button class="mini-button quiet" data-dismiss-retry-review>Dismiss</button></div>
    <div class="retry-review-list">${results.map((item) => `
      <article><span class="tag ${item.outcome === "retried" ? "good" : "warning"}">${escapeHtml(humanize(item.outcome || "skipped"))}</span><div><strong>${escapeHtml(String(item.job_id || "").slice(0, 12))}</strong><small>${escapeHtml(humanize(item.reason_code || (item.outcome === "retried" ? "safe unpaid retry" : "review required")))}</small></div></article>`).join("")}</div>`;
  els.bulkRetryReview.querySelector("[data-dismiss-retry-review]")?.addEventListener("click", () => {
    state.bulkRetryReview = null;
    renderBulkRetryReview();
  });
}

async function retrySafeFilteredFailures() {
  const retryable = filteredJobs().filter((job) => jobIsBulkRetryable(job));
  if (!retryable.length) {
    showNotice("No retryable failures are visible in this queue.", "error");
    return;
  }
  if (!window.confirm(`Review and retry ${retryable.length} explicit visible failure${retryable.length === 1 ? "" : "s"}? The server will retry only unpaid work with no submitted or uncertain remote task; every skipped reason will remain visible.`)) return;
  const result = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/jobs/bulk-retry`, {
    method: "POST",
    body: JSON.stringify({ job_ids: retryable.map((job) => job.id) }),
  });
  state.bulkRetryReview = result;
  await refreshActive();
  await refreshJobRows(result.retried_job_ids || []);
  const retried = result.retried_job_ids?.length || 0;
  const skipped = result.skipped_job_ids?.length || 0;
  showNotice(
    retried
      ? `Retried ${retried} safe unpaid failure${retried === 1 ? "" : "s"}${skipped ? `; kept ${skipped} approval-sensitive task${skipped === 1 ? "" : "s"} for review` : ""}.`
      : "No tasks were retried; the selected failures require individual review or fresh paid approval.",
    retried ? "success" : "error",
  );
}

function renderPlanningScreens() {
  if (!state.planning || !state.review) return;
  renderStoryEditor();
  renderCharacterEditor();
  renderWorldEditors();
  renderShotEditor();
  renderSoundPlanEditor();
  renderReview();
  renderSettings();
}

function renderSettings() {
  els.providerGrid.innerHTML = state.providers.map((provider) => `
    <article class="provider-card">
      <div class="provider-card-heading"><strong>${escapeHtml(humanize(provider.provider_id))}</strong><span class="credential-state ${provider.credential_present ? "" : "missing"}">${provider.credential_present ? "Ready" : "Missing setup"}</span></div>
      <span>${escapeHtml(provider.model)} / ${escapeHtml(provider.mode)} / concurrency ${provider.max_concurrency} / candidate cap ${provider.candidate_limit}</span>
      <span>${provider.paid ? `${provider.unit_cost} ${escapeHtml(provider.currency)} estimated per candidate` : "No metered API cost"}</span>
    </article>`).join("");
  renderProductionProfile();
  const pending = state.pendingApproval;
  const simulationPending = pending?.workflow === "simulation" ? pending : null;
  const seedancePending = pending?.workflow === "seedance" ? pending : null;
  const simulationBusy = Boolean(state.activeSlug && state.simulationBusy.has(state.activeSlug));
  [$("#simulation-estimate-button"), $("#simulation-create-button"), $("#seedance-estimate-button"), $("#seedance-create-button")].forEach((button) => {
    if (!button) return;
    button.disabled = Boolean(pending) || simulationBusy;
    button.title = pending
      ? "Approve or cancel the current exact batch before preparing another."
      : (simulationBusy ? "Wait for the current batch operation to finish." : "");
  });
  const estimate = simulationPending?.estimate || state.externalEstimate;
  if (!estimate) {
    els.simulationApproval.innerHTML = emptyMessage("No batch estimate", "Estimate first; creating a batch still requires a separate approval click.");
  } else {
    const summary = `${estimate.total_candidates} candidate${estimate.total_candidates === 1 ? "" : "s"} / ${estimate.jobs} job${estimate.jobs === 1 ? "" : "s"} / ${estimate.estimated_cost_amount.toFixed(2)} ${estimate.currency}`;
    const exactScope = simulationPending?.scope
      ? `<span>Exact scope: ${escapeHtml(`${simulationPending.scope.provider} / ${simulationPending.scope.model} / ${simulationPending.scope.stage}`)}</span><span>${simulationPending.scope.job_ids.length} durable job ID${simulationPending.scope.job_ids.length === 1 ? "" : "s"}; ceiling ${Number(simulationPending.scope.total_ceiling_amount).toFixed(2)} ${escapeHtml(simulationPending.scope.currency)}</span>`
      : "";
    els.simulationApproval.innerHTML = `<article class="approval-card"><div><strong>${simulationPending ? "Batch is awaiting explicit approval" : "Estimated batch"}</strong><span>${escapeHtml(summary)}</span>${exactScope}</div>${simulationPending?.batchId && simulationPending.jobIds.length ? `<div class="screen-actions"><button id="simulation-approve-button" class="button primary" ${simulationBusy ? "disabled" : ""}>Approve exact batch atomically</button><button id="simulation-cancel-batch-button" class="button secondary" ${simulationBusy ? "disabled" : ""}>Cancel exact batch</button></div>` : ""}</article>`;
    $("#simulation-approve-button")?.addEventListener("click", () => approvePendingPaidBatch().catch(handleError));
    $("#simulation-cancel-batch-button")?.addEventListener("click", () => cancelApprovalBatch(simulationPending.batchId).catch(handleError));
  }

  const seedancePreflight = seedancePending?.preflight || state.seedancePreflight;
  const seedanceCreateButton = $("#seedance-create-button");
  if (seedanceCreateButton) {
    const submissionReady = seedancePreflight?.submission_ready === true;
    seedanceCreateButton.disabled = Boolean(pending) || simulationBusy || !submissionReady || !seedancePreflight?.rights_ready;
    if (!submissionReady && seedancePreflight) {
      seedanceCreateButton.title = seedancePreflight.submission_blocker || "Paid Seedance submission is estimate-only.";
    } else if (!pending && !simulationBusy && !seedancePreflight?.rights_ready) {
      seedanceCreateButton.title = "Estimate, then record separate exact-destination rights evidence before creating paid jobs.";
    }
  }
  if (!seedancePreflight) {
    els.seedanceApproval.innerHTML = emptyMessage("No paid estimate", "Estimate locally to inspect exact selected frames, references, and the USD ceiling. No generation occurs during estimation.");
  } else {
    const seedanceEstimate = seedancePreflight.estimate;
    const refs = seedancePreflight.references || [];
    const shots = seedancePreflight.shots || [];
    const submissionReady = seedancePreflight.submission_ready === true;
    const ceiling = Number(seedancePending?.scope?.total_ceiling_amount ?? seedanceEstimate.estimated_cost_amount).toFixed(3);
    const scopeDetail = seedancePending?.scope
      ? `<span>Exact durable scope: ${seedancePending.scope.job_ids.length} job ID${seedancePending.scope.job_ids.length === 1 ? "" : "s"}; ${ceiling} ${escapeHtml(seedancePending.scope.currency)}</span>`
      : `<span>Estimated maximum: ${ceiling} ${escapeHtml(seedanceEstimate.currency)}</span>`;
    const bindings = shots.map((shot) => `Shot ${shot.shot_number}: ${shot.first_frame_path} / ${shot.first_frame_sha256.slice(0, 12)}…`).join(" · ");
    const rightsStatus = !submissionReady
      ? `<span><strong>Estimate only; paid job creation is disabled.</strong> ${escapeHtml(seedancePreflight.submission_blocker || "Documented immutable public-HTTPS media staging and submission-time rights revalidation are not implemented yet.")}</span>`
      : seedancePreflight.rights_ready
      ? `<span>Upload/generation rights evidence matches this exact OpenRouter endpoint, model, and every displayed path/hash.</span>`
      : `<span><strong>Rights evidence missing or stale.</strong> Paid batch creation is blocked until you separately confirm you have rights to upload and generate from every displayed asset.</span>`;
    const rightsAction = submissionReady && !seedancePending && !seedancePreflight.rights_ready
      ? `<button id="seedance-rights-button" class="button secondary" ${simulationBusy ? "disabled" : ""}>Confirm exact upload/generation rights</button>`
      : "";
    els.seedanceApproval.innerHTML = `<article class="approval-card"><div><strong>${seedancePending ? "Paid batch created but not approved" : "Local paid preflight"}</strong><span>${shots.length} × 5-second Seedance 2.0 clip${shots.length === 1 ? "" : "s"}, one candidate each, native audio</span>${scopeDetail}<span>${refs.length} selected continuity reference${refs.length === 1 ? "" : "s"} available as local review anchors; ${escapeHtml(bindings)}</span>${rightsStatus}<span><strong>${submissionReady ? "No generation or charge occurs until the explicit paid approval below." : "No paid job can be created or submitted from this panel."}</strong></span></div>${rightsAction || (seedancePending?.batchId && seedancePending.jobIds.length) ? `<div class="screen-actions">${rightsAction}${seedancePending?.batchId && seedancePending.jobIds.length ? `<button id="seedance-approve-button" class="button primary" ${simulationBusy ? "disabled" : ""}>Approve paid ${ceiling} USD maximum and start</button><button id="seedance-cancel-batch-button" class="button secondary" ${simulationBusy ? "disabled" : ""}>Cancel without submitting</button>` : ""}</div>` : ""}</article>`;
    $("#seedance-rights-button")?.addEventListener("click", () => confirmSeedanceRights().catch(handleError));
    $("#seedance-approve-button")?.addEventListener("click", () => approvePendingPaidBatch().catch(handleError));
    $("#seedance-cancel-batch-button")?.addEventListener("click", () => cancelApprovalBatch(seedancePending.batchId).catch(handleError));
  }
}

async function refreshMaintenancePanels() {
  if (!state.activeSlug) return;
  const slug = state.activeSlug;
  const refreshId = ++state.maintenanceRefreshId;
  if (!state.maintenance) {
    els.maintenanceStatus.innerHTML = emptyMessage("Inspecting local recovery state", "Checking the task ledger, restore points, and cleanup plans.");
  }
  const [maintenance, tempCleanupPlan, assetCleanupPlan, doctor] = await Promise.all([
    api("/api/maintenance"),
    api("/api/maintenance/temp-cleanup"),
    api(`/api/projects/${encodeURIComponent(slug)}/asset-cleanup`),
    api(`/api/doctor?project=${encodeURIComponent(slug)}`),
  ]);
  if (slug !== state.activeSlug || refreshId !== state.maintenanceRefreshId) return;
  state.maintenance = maintenance;
  state.tempCleanupPlan = tempCleanupPlan;
  state.assetCleanupPlan = assetCleanupPlan;
  state.doctor = doctor;
  renderMaintenancePanels();
}

function renderMaintenancePanels() {
  const checks = state.doctor?.checks || [];
  els.doctorGrid.innerHTML = checks.length ? checks.map((check) => `
    <article class="doctor-card ${escapeHtml(check.status)}">
      <div><strong>${escapeHtml(humanize(check.name))}</strong><span>${escapeHtml(check.detail)}</span></div>
      <small>${escapeHtml(check.status)}</small>
    </article>`).join("") : emptyMessage("Diagnostics not loaded", "Open Settings or refresh maintenance to inspect local readiness.");

  const maintenance = state.maintenance;
  if (maintenance) {
    const live = maintenance.live || {};
    const backups = maintenance.backups || [];
    const invalid = maintenance.invalid_backups || [];
    els.maintenanceStatus.innerHTML = `
      <div class="maintenance-summary">
        <article><span>Live ledger</span><strong>${escapeHtml(live.integrity || "unknown")}</strong><small>schema ${escapeHtml(live.schema_version ?? "?")}</small></article>
      <article><span>Task history</span><strong>${Number(live.jobs || 0)}</strong><small>${Number(live.events || 0)} events / ${Number(live.attempts || 0)} attempts / ${Number(live.approval_batches || 0)} approval batches</small></article>
        <article><span>Restore points</span><strong>${backups.length}</strong><small>${invalid.length ? `${invalid.length} invalid ignored` : "all listed backups verified"}</small></article>
      </div>`;
    const selected = els.maintenanceBackupSelect.value;
    els.maintenanceBackupSelect.innerHTML = `<option value="">No backup selected</option>${backups.map((backup) => `
      <option value="${escapeHtml(backup.relative_path)}">${escapeHtml(backup.name)} / ${formatBytes(backup.bytes)} / ${Number(backup.jobs || 0)} jobs</option>`).join("")}`;
    if (backups.some((backup) => backup.relative_path === selected)) els.maintenanceBackupSelect.value = selected;
  } else {
    els.maintenanceStatus.innerHTML = emptyMessage("Maintenance status not loaded", "Open Settings or refresh to inspect local recovery state.");
  }

  const tempPlan = state.tempCleanupPlan;
  const tempButton = $("#temp-cleanup-button");
  if (!tempPlan) {
    els.tempCleanupPlan.innerHTML = emptyMessage("No cleanup plan", "Refresh maintenance to scan known temporary-file locations.");
    tempButton.disabled = true;
  } else {
    const candidates = tempPlan.candidates || [];
    tempButton.disabled = !candidates.length;
    els.tempCleanupPlan.innerHTML = candidates.length ? `
      <div class="cleanup-summary"><strong>${candidates.length} stale file${candidates.length === 1 ? "" : "s"}</strong><span>${formatBytes(tempPlan.candidate_bytes)} total / older than ${Math.round(Number(tempPlan.max_age_seconds || 0) / 3600)} hours</span></div>
      <div class="cleanup-list">${candidates.map((candidate) => `
        <article class="cleanup-row"><div><strong>${escapeHtml(candidate.path)}</strong><span>${escapeHtml(humanize(candidate.category))}</span></div><small>${formatBytes(candidate.bytes)}</small></article>`).join("")}</div>`
      : emptyMessage("No stale temporary files", "The guarded staging, render, atomic-write, and inbox locations are clean.");
  }

  const assetPlan = state.assetCleanupPlan;
  const assetButton = $("#asset-cleanup-button");
  if (!assetPlan) {
    els.assetCleanupPlan.innerHTML = emptyMessage("No rejected-asset plan", "Refresh maintenance to inspect this project's manifest.");
    assetButton.disabled = true;
  } else {
    const eligible = assetPlan.eligible || [];
    const protectedAssets = assetPlan.protected || [];
    assetButton.disabled = !eligible.length;
    const eligibleRows = eligible.map((candidate) => `
      <label class="cleanup-row cleanup-choice">
        <input type="checkbox" data-cleanup-candidate value="${escapeHtml(candidate.candidate_id)}" />
        <span><strong>${escapeHtml(candidate.candidate_id)}</strong><small>${escapeHtml(candidate.path)} / ${formatBytes(candidate.bytes)}</small></span>
      </label>`).join("");
    const protectedRows = protectedAssets.map((candidate) => `
      <article class="cleanup-row protected"><div><strong>${escapeHtml(candidate.candidate_id || candidate.path || "manifest candidate")}</strong><span>${escapeHtml((candidate.reasons || []).map((reason) => reason.message || reason.code).join(" / "))}</span></div><small>protected</small></article>`).join("");
    els.assetCleanupPlan.innerHTML = `
      <div class="cleanup-summary"><strong>${eligible.length} removable / ${protectedAssets.length} protected</strong><span>${formatBytes(assetPlan.eligible_bytes)} eligible; only checked items will be removed</span></div>
      ${eligibleRows ? `<fieldset class="cleanup-list"><legend>Eligible rejected assets</legend>${eligibleRows}</fieldset>` : emptyMessage("No removable rejected assets", "Selected, active, shared, referenced, missing, and unsafe candidates stay protected.")}
      ${protectedRows ? `<details class="cleanup-protected"><summary>Why ${protectedAssets.length} candidate${protectedAssets.length === 1 ? " is" : "s are"} protected</summary><div class="cleanup-list">${protectedRows}</div></details>` : ""}`;
  }
}

async function backupRuntimeUi() {
  const result = await api("/api/maintenance/backup", {
    method: "POST",
    body: JSON.stringify({ reason: "manual-ui" }),
  });
  await refreshMaintenancePanels();
  showNotice(`Verified task-ledger backup created: ${result.relative_path}`);
}

async function restoreRuntimeUi() {
  const backup = els.maintenanceBackupSelect.value;
  if (!backup) {
    showNotice("Select a verified restore point first.", "error");
    return;
  }
  if (!window.confirm(`Restore the local task ledger from ${backup}? A pre-restore backup will be created automatically. Project files are not replaced, and restored nonterminal tasks will be archived as interrupted rather than replayed.`)) return;
  const result = await api("/api/maintenance/restore", {
    method: "POST",
    body: JSON.stringify({ backup, confirmed: true }),
  });
  const quarantined = Number(result.quarantined_jobs || 0);
  state.pendingApprovals.clear();
  state.externalEstimates.clear();
  state.pendingApproval = null;
  state.externalEstimate = null;
  if (state.activeSlug) await openProject(state.activeSlug);
  await refreshMaintenancePanels();
  showNotice(`Task ledger restored from ${result.restored_from_relative}.${quarantined ? ` ${quarantined} historical nonterminal task${quarantined === 1 ? " was" : "s were"} quarantined as inert.` : ""}`);
}

async function rebuildRuntimeUi() {
  const phrase = window.prompt("Rebuild the task ledger from archived bundle histories? A pre-rebuild backup is automatic. Type REBUILD to continue.", "");
  if (phrase !== "REBUILD") return;
  const result = await api("/api/maintenance/rebuild", {
    method: "POST",
    body: JSON.stringify({ confirmed: true, confirmation_phrase: phrase }),
  });
  state.pendingApprovals.clear();
  state.externalEstimates.clear();
  state.pendingApproval = null;
  state.externalEstimate = null;
  if (state.activeSlug) await openProject(state.activeSlug);
  await refreshMaintenancePanels();
  showNotice(`Task ledger rebuilt: ${Number(result.jobs || 0)} archived job${Number(result.jobs || 0) === 1 ? "" : "s"} available.`);
}

async function cleanupTemporaryFilesUi() {
  const plan = state.tempCleanupPlan;
  if (!plan?.candidate_count) {
    showNotice("There are no stale temporary files in the reviewed plan.", "error");
    return;
  }
  if (!window.confirm(`Permanently delete exactly ${plan.candidate_count} reviewed temporary file${plan.candidate_count === 1 ? "" : "s"} (${formatBytes(plan.candidate_bytes)})? Canonical manifest assets are protected.`)) return;
  const result = await api("/api/maintenance/temp-cleanup", {
    method: "POST",
    body: JSON.stringify({ confirmed: true, confirmation_token: plan.confirmation_token }),
  });
  await refreshMaintenancePanels();
  showNotice(`Removed ${result.removed_count} stale temporary file${result.removed_count === 1 ? "" : "s"}.`);
}

async function cleanupRejectedAssetsUi() {
  const plan = state.assetCleanupPlan;
  const candidateIds = [...els.assetCleanupPlan.querySelectorAll("[data-cleanup-candidate]:checked")].map((control) => control.value);
  if (!candidateIds.length) {
    showNotice("Check at least one eligible rejected asset first.", "error");
    return;
  }
  const selectedBytes = (plan?.eligible || []).filter((candidate) => candidateIds.includes(candidate.candidate_id)).reduce((total, candidate) => total + Number(candidate.bytes || 0), 0);
  if (!window.confirm(`Permanently delete ${candidateIds.length} checked rejected asset${candidateIds.length === 1 ? "" : "s"} (${formatBytes(selectedBytes)}) from this project? Selected, referenced, shared, or active candidates cannot pass the server-side safety check.`)) return;
  const slug = state.activeSlug;
  const result = await api(`/api/projects/${encodeURIComponent(slug)}/asset-cleanup`, {
    method: "POST",
    body: JSON.stringify({
      candidate_ids: candidateIds,
      expected_revision: plan.revision,
      confirmed: true,
    }),
  });
  if (state.activeSlug === slug) await openProject(slug);
  showNotice(`Removed ${result.removed_count} rejected asset${result.removed_count === 1 ? "" : "s"} from ${slug}; canonical media was preserved.`);
}

function renderProductionProfile() {
  const profile = state.snapshot?.production_profile;
  if (!profile || !els.productionForm) return;
  for (const stage of ["image", "video"]) {
    const choice = profile.stages?.[stage] || {};
    const review = choice.review || {};
    const cost = choice.cost || {};
    const container = els.productionForm.querySelector(`[data-production-stage="${stage}"]`);
    if (!container) continue;
    const values = {
      execution_mode: choice.execution_mode,
      candidate_count: choice.candidate_count,
      provider: choice.provider,
      model: choice.model,
      site: choice.site,
      url: choice.url,
      aspect_ratio: choice.aspect_ratio,
      resolution: choice.resolution,
      duration_seconds: choice.duration_seconds,
      audio_disposition: choice.audio_disposition,
      terms_url: review.terms_url,
      terms_reviewed_utc: String(review.terms_reviewed_utc || "").slice(0, 10),
      content_rules_url: review.content_rules_url,
      content_rules_reviewed_utc: String(review.content_rules_reviewed_utc || "").slice(0, 10),
      pricing_url: review.pricing_url,
      pricing_reviewed_utc: String(review.pricing_reviewed_utc || "").slice(0, 10),
      download_format: review.download_format,
      paid: Boolean(cost.paid),
      unit_amount: cost.unit_amount,
      currency: cost.currency,
      operator_notes: choice.operator_notes,
    };
    Object.entries(values).forEach(([name, value]) => {
      const control = container.querySelector(`[name="${name}"]`);
      if (!control) return;
      if (control.type === "checkbox") control.checked = Boolean(value);
      else control.value = value ?? "";
    });
  }
}

function productionStageFromForm(stage) {
  const existing = state.snapshot.production_profile.stages[stage];
  const container = els.productionForm.querySelector(`[data-production-stage="${stage}"]`);
  const value = (name) => String(container.querySelector(`[name="${name}"]`)?.value || "").trim();
  const numberOrNull = (name) => value(name) === "" ? null : Number(value(name));
  return {
    ...existing,
    execution_mode: value("execution_mode"),
    provider: value("provider"),
    model: value("model"),
    site: value("site"),
    url: value("url"),
    candidate_count: Number(value("candidate_count")),
    aspect_ratio: value("aspect_ratio") || existing.aspect_ratio,
    resolution: value("resolution"),
    duration_seconds: stage === "video" ? numberOrNull("duration_seconds") : null,
    audio_disposition: stage === "video" ? value("audio_disposition") : "not_applicable",
    operator_notes: value("operator_notes"),
    cost: {
      ...existing.cost,
      paid: Boolean(container.querySelector('[name="paid"]')?.checked),
      unit_amount: numberOrNull("unit_amount"),
      currency: value("currency"),
    },
    review: {
      ...existing.review,
      terms_url: value("terms_url"),
      terms_reviewed_utc: value("terms_reviewed_utc"),
      content_rules_url: value("content_rules_url"),
      content_rules_reviewed_utc: value("content_rules_reviewed_utc"),
      pricing_url: value("pricing_url"),
      pricing_reviewed_utc: value("pricing_reviewed_utc"),
      download_format: value("download_format"),
    },
  };
}

async function saveProductionProfile(event) {
  event.preventDefault();
  const current = state.snapshot.production_profile;
  const profile = {
    ...current,
    stages: {
      image: productionStageFromForm("image"),
      video: productionStageFromForm("video"),
    },
  };
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/production-profile`, {
    method: "POST",
    body: JSON.stringify({ profile, expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice("Production profile saved without credentials.");
}

async function confirmShotRights(stage, shotNumber) {
  const choice = state.snapshot.production_profile.stages[stage];
  if (!choice.provider || !choice.site || !choice.url) {
    throw new Error(`Save the ${stage} provider, site, and exact destination URL first.`);
  }
  const accepted = window.confirm(
    `Confirm that you have the necessary rights to upload the exact Shot ${shotNumber} ${stage} references to ${choice.provider} at ${choice.url}. This records evidence; it does not upload anything.`
  );
  if (!accepted) return;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/rights-confirmations`, {
    method: "POST",
    body: JSON.stringify({ stage, shot_number: Number(shotNumber), expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice(`Recorded exact-destination ${stage} rights confirmation for Shot ${shotNumber}.`);
}

async function prepareShotMedia(role, shotNumber) {
  const choice = state.snapshot.production_profile.stages[role];
  if (!choice.provider || !choice.model || !choice.url) {
    throw new Error(`Save the ${role} provider, model, and destination URL first.`);
  }
  if (choice.execution_mode === "api_command") {
    throw new Error("This M4 handoff supports manual_file or codex_web. Configure and approve a real API adapter separately.");
  }
  const job = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/operator-media`, {
    method: "POST",
    body: JSON.stringify({
      role,
      shot_number: Number(shotNumber),
      mode: choice.execution_mode,
      expected_revision: state.snapshot.revision,
    }),
  });
  const readyJob = await waitForOperatorHandoff(job.id);
  state.view = "tasks";
  await openProject(state.activeSlug);
  state.view = "tasks";
  renderScreen();
  showNotice(`Prepared local ${role} handoff ${readyJob.id.slice(0, 9)}. No provider action or payment occurred.`);
}

async function prepareAudioMedia(button) {
  const assetType = button.dataset.prepareAudioType;
  const shotNumber = Number(button.dataset.audioShot);
  if (!assetType || !Number.isInteger(shotNumber) || shotNumber < 1) {
    throw new Error("Save the sound plan with a valid shot and identifier before preparing audio.");
  }
  const audioItem = assetType === "voice"
    ? { asset_type: "voice", line_id: Number(button.dataset.audioLine) }
    : { asset_type: assetType, cue_id: button.dataset.audioCue || "" };
  const job = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/operator-media`, {
    method: "POST",
    body: JSON.stringify({
      role: "audio",
      shot_number: shotNumber,
      mode: "manual_file",
      audio_item: audioItem,
      expected_revision: state.snapshot.revision,
    }),
  });
  const readyJob = await waitForOperatorHandoff(job.id);
  state.view = "tasks";
  await openProject(state.activeSlug);
  state.view = "tasks";
  renderScreen();
  showNotice(`Prepared local ${assetType} handoff ${readyJob.id.slice(0, 9)}. No provider action, upload, or payment occurred.`);
}

async function waitForOperatorHandoff(jobId) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    const detail = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (detail.job.state === "waiting_for_user") return detail.job;
    if (["failed", "cancelled", "interrupted"].includes(detail.job.state)) {
      throw new Error(detail.job.error || `Media handoff entered ${detail.job.state}.`);
    }
    await new Promise((resolve) => window.setTimeout(resolve, 100));
  }
  throw new Error("Timed out preparing the local media handoff.");
}

function renderStoryEditor() {
  const planning = state.planning;
  const bible = planning.project_bible || {};
  const project = bible.project || {};
  const creative = bible.creative_direction || {};
  const source = bible.source || {};
  const normalizedSourceRights = String(source.rights_status || "unknown").trim().toLowerCase().replace(/[\s-]+/g, "_");
  const allowedSourceRights = new Set(Array.from(els.storyForm.elements.namedItem("source_rights_status")?.options || []).map((option) => option.value));
  const values = {
    title: project.title,
    aspect_ratio: project.aspect_ratio,
    runtime: project.runtime,
    source_type: project.source_type,
    status: project.status,
    language: creative.language,
    visual_style: creative.visual_style,
    tone: creative.tone,
    rights_status: creative.rights_status,
    source_title: source.title,
    source_creator: source.creator,
    source_rights_status: allowedSourceRights.has(normalizedSourceRights) ? normalizedSourceRights : "unknown",
    source_license: source.license,
    source_reference_url: source.reference_url,
    source_notes: source.notes,
    source_brief: planning.source_brief,
    adaptation: planning.adaptation,
    script: planning.script,
  };
  Object.entries(values).forEach(([name, value]) => {
    const control = els.storyForm.elements.namedItem(name);
    if (control) control.value = value || "";
  });
  els.historyList.innerHTML = planning.history.length ? planning.history.slice(0, 20).map((item) => `
    <article class="history-row"><div><strong>${escapeHtml(humanize(item.label))}</strong><span>${escapeHtml(item.files.join(" / "))}</span></div><button class="mini-button quiet" data-history="${escapeHtml(item.history_id)}">Restore</button></article>`).join("") : emptyMessage("No edit history", "Each successful editor save creates a local recovery point.");
}

function renderCharacterEditor() {
  const characters = state.planning.characters || [];
  const continuity = state.snapshot.continuity_review || {};
  const styleLock = continuity.style_lock || {};
  const characterLocks = new Map((continuity.character_locks || []).map((lock) => [lock.character_id, lock]));
  els.consistencyRules.value = (state.planning.consistency_rules || []).join("\n");
  els.siblingPolicy.value = continuity.sibling_selection_policy || "keep_generated";
  for (const [name, value] of Object.entries({
    reference_candidate_ids: (styleLock.reference_candidate_ids || []).join(", "),
    reference_assets: (styleLock.reference_assets || []).join(", "),
    positive_prompt: styleLock.positive_prompt || "",
    negative_prompt: styleLock.negative_prompt || "",
    notes: styleLock.notes || "",
  })) {
    const control = els.styleLockForm.elements.namedItem(name);
    if (control) control.value = value;
  }
  $("#style-lock-state").textContent = styleLock.locked ? "Locked" : "Unlocked";
  $("#style-lock-unlock").disabled = !styleLock.locked;
  const references = state.snapshot.assets.references || [];
  els.referenceGallery.innerHTML = references.length ? references.map((candidate) => `
    <article class="candidate-card ${candidate.status === "selected" ? "selected" : ""}">
      ${assetPreview(candidate)}
      <div class="candidate-meta"><strong>${escapeHtml(candidate.candidate_id)}</strong><span>${escapeHtml(candidate.entity || "style / world")}</span></div>
      <small class="candidate-provenance">${provenanceSummary(candidate)}</small>
      <div class="candidate-actions"><button class="mini-button" data-reference-candidate="${escapeHtml(candidate.candidate_id)}" data-status="selected" ${candidate.status === "selected" ? "disabled" : ""}>Select</button><button class="mini-button quiet" data-reference-candidate="${escapeHtml(candidate.candidate_id)}" data-status="rejected" ${candidate.status === "rejected" ? "disabled" : ""}>Reject</button></div>
    </article>`).join("") : emptyMessage("No reference candidates", "Import a style or character reference, then lock its candidate ID above.");
  els.characterEditor.innerHTML = characters.length ? characters.map((character, index) => characterEditorCard(character, index, characterLocks.get(character.id))).join("") : emptyMessage("No characters yet", "Add a character to establish identity and continuity anchors.");
}

function characterEditorCard(character, index, lock = null) {
  const fields = [
    ["id", "ID"], ["name", "Name"], ["role", "Role"], ["visual_identity", "Visual identity"],
    ["age_range", "Visual age"], ["body_type", "Body & silhouette"], ["face", "Face"], ["hair", "Hair"],
    ["costume", "Costume"], ["personality", "Personality"],
    ["wardrobe", "Wardrobe summary"], ["continuity_notes", "Continuity notes"],
    ["reference_prompt", "Reference prompt"], ["consistency_prompt", "Consistency prompt"],
  ];
  const referenceLock = lock || {};
  return `<article class="character-edit-card" data-character-index="${index}" data-character-id="${escapeHtml(character.id || "")}">
    <div class="editor-card-heading"><strong>${escapeHtml(character.name || `Character ${index + 1}`)}</strong><button class="mini-button quiet" data-remove-character="${index}">Remove</button></div>
    <div class="editor-grid two">${fields.map(([field, label]) => {
      const multiline = field.includes("prompt") || field.includes("notes") || field === "visual_identity";
      const control = multiline
        ? `<textarea rows="3" data-character-field="${field}">${escapeHtml(character[field] || "")}</textarea>`
        : `<input data-character-field="${field}" value="${escapeHtml(character[field] || "")}" />`;
      return `<label>${label}${control}</label>`;
    }).join("")}</div>
    <label>Negative drift list<textarea rows="3" data-character-list-field="negative_drift">${escapeHtml((character.negative_drift || []).join("\n"))}</textarea></label>
    <div class="character-lock-editor">
      <div class="editor-card-heading"><div><strong>Identity reference lock</strong><span class="tag">${referenceLock.locked ? "Locked" : "Unlocked"}</span></div><div><button class="mini-button quiet" data-character-unlock="${escapeHtml(character.id || "")}" ${referenceLock.locked ? "" : "disabled"}>Unlock</button><button class="mini-button" data-character-lock="${escapeHtml(character.id || "")}">Save &amp; lock</button></div></div>
      <div class="editor-grid two"><label>Reference candidate IDs<input data-character-lock-field="reference_candidate_ids" value="${escapeHtml((referenceLock.reference_candidate_ids || []).join(", "))}" /></label><label>Reference asset paths<input data-character-lock-field="reference_assets" value="${escapeHtml((referenceLock.reference_assets || []).join(", "))}" /></label></div>
      <div class="editor-grid two"><label>Identity prompt<textarea rows="3" data-character-lock-field="identity_prompt">${escapeHtml(referenceLock.identity_prompt || character.consistency_prompt || "")}</textarea></label><label>Negative drift prompt<textarea rows="3" data-character-lock-field="negative_prompt">${escapeHtml(referenceLock.negative_prompt || "")}</textarea></label></div>
      <label>Lifecycle notes<textarea rows="2" data-character-lock-field="notes">${escapeHtml(referenceLock.notes || "")}</textarea></label>
    </div>
  </article>`;
}

const worldCommonFields = [
  ["name", "Name"],
  ["description", "Description"],
  ["continuity_notes", "Continuity notes"],
  ["reference_prompt", "Reference image prompt"],
  ["negative_prompt", "Negative / drift prompt"],
];

const worldEditorSpecs = {
  location: {
    collection: "locations",
    editor: () => els.locationEditor,
    fields: [["geography", "Geography"], ["architecture", "Architecture"], ["time_of_day", "Time of day"], ["weather", "Weather"], ["lighting", "Lighting"], ["atmosphere", "Atmosphere"], ["scale", "Scale"]],
    lists: [["palette", "Palette"], ["set_dressing", "Set dressing"]],
  },
  scene: {
    collection: "scenes",
    editor: () => els.sceneEditor,
    fields: [["location_id", "Location ID"], ["story_purpose", "Story purpose"], ["time_of_day", "Time of day"], ["weather", "Weather"], ["lighting", "Lighting"]],
    lists: [["cast_character_ids", "Cast character IDs"], ["prop_ids", "Prop IDs"], ["shot_numbers", "Shot numbers", true]],
  },
  prop: {
    collection: "props",
    editor: () => els.propEditor,
    fields: [["appearance", "Appearance"], ["scale", "Scale"], ["condition", "Condition"], ["handling_notes", "Handling notes"]],
    lists: [["materials", "Materials"], ["palette", "Palette"], ["owner_character_ids", "Owner character IDs"]],
  },
};

function renderWorldEditors() {
  const worlds = state.snapshot?.worlds || {};
  els.worldContinuityRules.value = (worlds.continuity_rules || []).join("\n");
  Object.entries(worldEditorSpecs).forEach(([type, spec]) => {
    const cards = worlds[spec.collection] || [];
    spec.editor().innerHTML = cards.length
      ? cards.map((card, index) => worldEditorCard(card, index, type)).join("")
      : emptyMessage(`No ${spec.collection}`, `Add a ${type} card to establish a stable visual anchor.`);
  });
}

function worldEditorCard(card, index, type) {
  const spec = worldEditorSpecs[type];
  const lifecycle = card.reference_lifecycle || {};
  const candidates = lifecycle.candidates || [];
  const fields = [...worldCommonFields, ...spec.fields];
  const blockers = lifecycle.blockers || [];
  const referenceGallery = candidates.length ? candidates.map((candidate) => `
    <article class="candidate-card ${candidate.status === "selected" ? "selected" : ""}">
      ${assetPreview({ ...candidate, asset_type: "reference" })}
      <div class="candidate-meta"><strong>${escapeHtml(candidate.candidate_id)}</strong><span>${humanize(candidate.status)}</span></div>
      <small class="candidate-provenance">${escapeHtml([candidate.provider, candidate.model].filter(Boolean).join(" / ") || "Local reference")}</small>
      <div class="candidate-actions"><button class="mini-button" data-world-candidate="${escapeHtml(candidate.candidate_id)}" data-status="selected" ${candidate.status === "selected" ? "disabled" : ""}>Select</button><button class="mini-button quiet" data-world-candidate="${escapeHtml(candidate.candidate_id)}" data-status="rejected" ${candidate.status === "rejected" ? "disabled" : ""}>Reject</button></div>
    </article>`).join("") : emptyMessage("No linked references", "Import a reference candidate for this card, then select it after review.");
  return `<article class="character-edit-card world-edit-card" data-world-type="${type}" data-world-index="${index}" data-world-id="${escapeHtml(card.id || "")}">
    <div class="editor-card-heading"><div><strong>${escapeHtml(card.name || `${humanize(type)} ${index + 1}`)}</strong><span class="tag ${lifecycle.ready ? "good" : ""}">${lifecycle.ready ? "Reference ready" : "Reference pending"}</span></div><button class="mini-button" data-world-import="${type}" data-world-id="${escapeHtml(card.id || "")}">Import reference</button></div>
    <label>Stable ID<input data-world-field="id" value="${escapeHtml(card.id || "")}" readonly /></label>
    <div class="editor-grid two">${fields.map(([field, label]) => {
      const multiline = ["description", "continuity_notes", "reference_prompt", "negative_prompt", "story_purpose", "handling_notes"].includes(field);
      const control = multiline
        ? `<textarea rows="3" data-world-field="${field}">${escapeHtml(card[field] || "")}</textarea>`
        : `<input data-world-field="${field}" value="${escapeHtml(card[field] || "")}" />`;
      return `<label>${label}${control}</label>`;
    }).join("")}</div>
    <div class="editor-grid two">${spec.lists.map(([field, label, numeric]) => `<label>${label}<textarea rows="3" data-world-list-field="${field}" ${numeric ? "data-world-numeric=\"true\"" : ""} placeholder="One value per line">${escapeHtml((card[field] || []).join("\n"))}</textarea></label>`).join("")}</div>
    <div class="reference-gallery world-reference-gallery">${referenceGallery}</div>
    ${blockers.length ? `<small class="candidate-provenance">${escapeHtml(blockers.map((item) => item.message).join(" "))}</small>` : ""}
  </article>`;
}

function readWorldCards(type) {
  const spec = worldEditorSpecs[type];
  const previousCards = state.snapshot?.worlds?.[spec.collection] || [];
  return [...spec.editor().querySelectorAll(`[data-world-type="${type}"]`)].map((card) => {
    const previous = previousCards.find((item) => item.id === card.dataset.worldId) || {};
    const value = {
      reference_candidate_ids: [...(previous.reference_candidate_ids || [])],
      updated_utc: previous.updated_utc || "",
    };
    card.querySelectorAll("[data-world-field]").forEach((control) => { value[control.dataset.worldField] = control.value; });
    card.querySelectorAll("[data-world-list-field]").forEach((control) => {
      const entries = control.value.split(/\r?\n|,/).map((item) => item.trim()).filter(Boolean);
      if (control.dataset.worldNumeric === "true") {
        const numbers = entries.map((item) => Number(item));
        if (numbers.some((item) => !Number.isInteger(item) || item < 1)) throw new Error(`${humanize(control.dataset.worldListField)} must contain positive whole numbers.`);
        value[control.dataset.worldListField] = numbers;
      } else {
        value[control.dataset.worldListField] = entries;
      }
    });
    return value;
  });
}

function addWorldCard(type) {
  const spec = worldEditorSpecs[type];
  const worlds = state.snapshot.worlds || { version: 1, locations: [], scenes: [], props: [], continuity_rules: [], updated_utc: "" };
  worlds.locations = type === "location" ? readWorldCards("location") : (worlds.locations || []);
  worlds.scenes = type === "scene" ? readWorldCards("scene") : (worlds.scenes || []);
  worlds.props = type === "prop" ? readWorldCards("prop") : (worlds.props || []);
  const cards = worlds[spec.collection];
  const used = new Set(cards.map((card) => card.id));
  let suffix = cards.length + 1;
  while (used.has(`${type}-${suffix}`)) suffix += 1;
  const card = {
    id: `${type}-${suffix}`,
    name: `New ${type}`,
    description: "",
    continuity_notes: "",
    reference_prompt: "",
    negative_prompt: "",
    reference_candidate_ids: [],
    updated_utc: "",
  };
  [...spec.fields, ...spec.lists].forEach(([field]) => { if (!(field in card)) card[field] = spec.lists.some(([name]) => name === field) ? [] : ""; });
  cards.push(card);
  state.snapshot.worlds = worlds;
  renderWorldEditors();
  spec.editor().querySelector(`[data-world-id="${CSS.escape(card.id)}"] [data-world-field="name"]`)?.focus();
}

async function saveWorlds() {
  const current = state.snapshot.worlds || {};
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/worlds`, {
    method: "POST",
    body: JSON.stringify({
      version: 1,
      locations: readWorldCards("location"),
      scenes: readWorldCards("scene"),
      props: readWorldCards("prop"),
      continuity_rules: els.worldContinuityRules.value.split("\n").map((item) => item.trim()).filter(Boolean),
      updated_utc: current.updated_utc || "",
      expected_revision: state.snapshot.revision,
    }),
  });
  await reloadPlanningReview();
  showNotice("Locations, scenes, props, and world continuity rules saved.");
}

function importWorldReference(type, cardId) {
  if (!cardId) throw new Error("Save the world card before importing a reference.");
  const spec = worldEditorSpecs[type];
  const card = (state.snapshot.worlds?.[spec.collection] || []).find((item) => item.id === cardId);
  const count = card?.reference_lifecycle?.candidates?.length || card?.reference_candidate_ids?.length || 0;
  const suffix = count < 26 ? String.fromCharCode(97 + count) : String(count + 1);
  els.mediaForm.reset();
  els.mediaForm.elements.namedItem("asset_type").value = "reference";
  els.mediaForm.elements.namedItem("entity").value = `world-${type}-${cardId}`;
  els.mediaForm.elements.namedItem("candidate_id").value = `${type}-${cardId}-ref-${suffix}`;
  els.mediaDialog.showModal();
}

function renderShotEditor() {
  const shots = state.planning.shots || [];
  els.shotEditor.innerHTML = shots.length ? shots.map((shot, index) => shotEditorRow(shot, index)).join("") : emptyMessage("No shot rows", "Add the first shot when the script is ready.");
}

function shotEditorRow(shot, index) {
  const compact = [["shot_number", "No."], ["duration", "Duration"], ["camera_movement", "Camera"], ["framing", "Framing"], ["review_status", "Status"]];
  const long = [["visual_description", "Visual description"], ["image_prompt", "Image prompt"], ["video_prompt", "Video prompt"], ["dialogue", "Dialogue"], ["narration", "Narration"], ["music", "Music"], ["sound_effects", "Sound effects"]];
  return `<article class="shot-edit-row" data-shot-index="${index}">
    <div class="editor-card-heading"><strong>Shot ${escapeHtml(shot.shot_number || index + 1)}</strong><button class="mini-button quiet" data-remove-shot="${index}">Remove</button></div>
    <div class="editor-grid five">${compact.map(([field, label]) => `<label>${label}<input data-shot-field="${field}" value="${escapeHtml(shot[field] || "")}" /></label>`).join("")}</div>
    <div class="editor-grid two">${long.map(([field, label]) => `<label>${label}<textarea rows="3" data-shot-field="${field}">${escapeHtml(shot[field] || "")}</textarea></label>`).join("")}</div>
  </article>`;
}

const planningStatuses = ["draft", "pending", "generated", "selected", "needs_review", "approved", "rejected"];

function renderSoundPlanEditor() {
  if (!els.voiceLineEditor || !els.soundCueEditor) return;
  const voiceLines = state.planning.voice_lines || [];
  const soundCues = state.planning.sound_cues || [];
  els.voiceLineEditor.innerHTML = voiceLines.length ? voiceLines.map((line, index) => `
    <article class="shot-edit-row" data-voice-index="${index}">
      <div class="editor-card-heading"><strong>Line ${escapeHtml(line.line_id || index + 1)}</strong><div class="screen-actions"><button class="mini-button" data-prepare-audio-type="voice" data-audio-line="${escapeHtml(line.line_id || "")}" data-audio-shot="${escapeHtml(line.shot_number || "")}">Prepare voice</button><button class="mini-button quiet" data-remove-voice="${index}">Remove</button></div></div>
      <div class="editor-grid five">
        <label>Line ID<input data-voice-field="line_id" inputmode="numeric" value="${escapeHtml(line.line_id || "")}" /></label>
        <label>Shot<input data-voice-field="shot_number" inputmode="numeric" value="${escapeHtml(line.shot_number || "")}" /></label>
        <label>Speaker<input data-voice-field="speaker" value="${escapeHtml(line.speaker || "")}" /></label>
        <label>Status<select data-voice-field="status">${planningStatusOptions(line.status)}</select></label>
        <label>Local audio asset<input data-voice-field="audio_asset" value="${escapeHtml(line.audio_asset || "")}" placeholder="assets/audio/voice/...wav" /></label>
      </div>
      <div class="editor-grid two"><label>Spoken text<textarea rows="3" data-voice-field="text">${escapeHtml(line.text || "")}</textarea></label><label>Voice direction<textarea rows="3" data-voice-field="voice_style">${escapeHtml(line.voice_style || "")}</textarea></label></div>
    </article>`).join("") : emptyMessage("No voice lines", "Add dialogue or narration only when the scene needs it.");
  els.soundCueEditor.innerHTML = soundCues.length ? soundCues.map((cue, index) => `
    <article class="shot-edit-row" data-cue-index="${index}">
      <div class="editor-card-heading"><strong>${escapeHtml(cue.cue_id || ("Cue " + (index + 1)))}</strong><div class="screen-actions"><button class="mini-button" data-prepare-audio-type="${cue.cue_type === "music" ? "music" : "sfx"}" data-audio-cue="${escapeHtml(cue.cue_id || "")}" data-audio-shot="${escapeHtml(cue.shot_number || "")}">Prepare ${cue.cue_type === "music" ? "music" : "sound"}</button><button class="mini-button quiet" data-remove-cue="${index}">Remove</button></div></div>
      <div class="editor-grid five">
        <label>Cue ID<input data-cue-field="cue_id" value="${escapeHtml(cue.cue_id || "")}" /></label>
        <label>Shot<input data-cue-field="shot_number" inputmode="numeric" value="${escapeHtml(cue.shot_number || "")}" /></label>
        <label>Type<select data-cue-field="cue_type"><option value="ambience" ${cue.cue_type === "ambience" ? "selected" : ""}>Ambience</option><option value="music" ${cue.cue_type === "music" ? "selected" : ""}>Music</option><option value="sfx" ${cue.cue_type === "sfx" ? "selected" : ""}>SFX</option></select></label>
        <label>Status<select data-cue-field="status">${soundCueStatusOptions(cue.status)}</select></label>
        <label>Local audio asset<input data-cue-field="audio_asset" value="${escapeHtml(cue.audio_asset || "")}" placeholder="assets/audio/sfx/...wav" /></label>
      </div>
      <div class="editor-grid two"><label>Description<textarea rows="3" data-cue-field="description">${escapeHtml(cue.description || "")}</textarea></label><label>Timing direction<textarea rows="3" data-cue-field="timing" placeholder="at 0.5s within shot, sustain 1.5s">${escapeHtml(cue.timing || "")}</textarea></label></div>
    </article>`).join("") : emptyMessage("No sound cues", "Add ambience, music, or sound effects with explicit timing.");
  const candidates = state.snapshot?.assets?.audio || [];
  els.editAudioCandidates.innerHTML = candidates.length ? candidates.map((candidate) => `
    <article class="candidate-card ${candidate.status === "selected" ? "selected" : ""}">
      ${assetPreview(candidate)}
      <div class="candidate-meta"><strong>${escapeHtml(candidate.candidate_id)}</strong><span>${humanize(candidate.asset_type)} / ${humanize(candidate.status)}</span></div>
      <small class="candidate-provenance">${candidate.line_id ? `Line ${escapeHtml(candidate.line_id)}` : `Cue ${escapeHtml(candidate.cue_id || "unlinked")}`} / ${provenanceSummary(candidate)}</small>
      <div class="candidate-actions"><button class="mini-button" data-audio-candidate="${escapeHtml(candidate.candidate_id)}" data-status="selected" ${candidate.status === "selected" ? "disabled" : ""}>Select for plan</button><button class="mini-button quiet" data-audio-candidate="${escapeHtml(candidate.candidate_id)}" data-status="rejected" ${candidate.status === "rejected" ? "disabled" : ""}>Reject</button></div>
    </article>`).join("") : emptyMessage("No imported audio", "Import a voice, SFX, or music candidate and link its line or cue ID.");
}

function planningStatusOptions(selected) {
  return planningStatuses.map((status) => `<option value="${status}" ${status === (selected || "pending") ? "selected" : ""}>${humanize(status)}</option>`).join("");
}

function soundCueStatusOptions(selected) {
  return [...planningStatuses, "optional", "omitted_optional", "not_applicable"].map((status) => `<option value="${status}" ${status === (selected || "pending") ? "selected" : ""}>${humanize(status)}</option>`).join("");
}

function readSoundRows(container, rowSelector, fieldSelector) {
  return [...container.querySelectorAll(rowSelector)].map((card) => {
    const row = {};
    card.querySelectorAll(fieldSelector).forEach((control) => {
      const field = control.dataset.voiceField || control.dataset.cueField;
      row[field] = control.value;
    });
    return row;
  });
}

function readVoiceLines() {
  return readSoundRows(els.voiceLineEditor, "[data-voice-index]", "[data-voice-field]");
}

function readSoundCues() {
  return readSoundRows(els.soundCueEditor, "[data-cue-index]", "[data-cue-field]");
}

function addVoiceLine() {
  state.planning.voice_lines = readVoiceLines();
  const highest = Math.max(0, ...state.planning.voice_lines.map((line) => Number(line.line_id) || 0));
  state.planning.voice_lines.push({ line_id: highest + 1, shot_number: 1, speaker: "", text: "", voice_style: "", status: "pending", audio_asset: "" });
  renderSoundPlanEditor();
}

function addSoundCue() {
  state.planning.sound_cues = readSoundCues();
  const index = state.planning.sound_cues.length + 1;
  state.planning.sound_cues.push({ cue_id: `cue-${index}`, shot_number: 1, cue_type: "ambience", description: "", timing: "at 0s", status: "pending", audio_asset: "" });
  renderSoundPlanEditor();
}

function removeVoiceLine(index) {
  const lines = readVoiceLines();
  const label = lines[index]?.line_id || lines[index]?.speaker || `row ${index + 1}`;
  if (!window.confirm(`Remove voice line ${label} from the editor? The canonical file changes only after you choose Save sound plan.`)) return;
  state.planning.voice_lines = lines.filter((_line, itemIndex) => itemIndex !== index);
  renderSoundPlanEditor();
}

function removeSoundCue(index) {
  const cues = readSoundCues();
  const label = cues[index]?.cue_id || cues[index]?.description || `row ${index + 1}`;
  if (!window.confirm(`Remove sound cue ${label} from the editor? The canonical file changes only after you choose Save sound plan.`)) return;
  state.planning.sound_cues = cues.filter((_cue, itemIndex) => itemIndex !== index);
  renderSoundPlanEditor();
}

async function saveSoundPlan() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/sound`, {
    method: "POST",
    body: JSON.stringify({ voice_lines: readVoiceLines(), sound_cues: readSoundCues(), expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Voice lines and sound cues saved together.");
}

function renderReview() {
  const review = state.review;
  const selectedStage = els.reviewStage.value;
  els.reviewStage.innerHTML = review.prompt_stages.map((stage) => `<option value="${stage}">${humanize(stage)}</option>`).join("");
  if (review.prompt_stages.includes(selectedStage)) els.reviewStage.value = selectedStage;
  els.reviewRequests.innerHTML = review.requests.pending.length ? review.requests.pending.map((request) => `
    <article class="review-card">
      <div class="review-card-heading"><div><strong>${humanize(request.stage)}</strong><span>${humanize(request.mode)} / ${escapeHtml(request.target_site || "unassigned")}</span></div><span class="tag">${request.ready ? "Ready" : "Waiting"}</span></div>
      <textarea rows="10" data-response-id="${escapeHtml(request.request_id)}" placeholder="Paste the model response here">${escapeHtml(request.response || "")}</textarea>
      <div class="review-actions"><button class="mini-button quiet" data-save-response="${escapeHtml(request.request_id)}">Save response</button><button class="mini-button" data-collect-response="${escapeHtml(request.request_id)}" ${request.ready ? "" : "disabled"}>Collect for review</button></div>
    </article>`).join("") : emptyMessage("No pending responses", "Queue a planning stage above to create a durable operator handoff.");

  els.reviewOutputs.innerHTML = review.outputs.length ? review.outputs.map((output) => `
    <article class="review-card output-card">
      <div class="review-card-heading"><div><strong>${humanize(output.stage)}</strong><span>${escapeHtml(output.output_id)}</span></div><span class="tag ${output.inspection.parse_ok ? "good" : "bad"}">${output.inspection.parse_ok ? "Parsed" : "Needs repair"}</span></div>
      <div class="inspection-messages">${output.inspection.messages.map((message) => `<span>${escapeHtml(message)}</span>`).join("")}</div>
      <details><summary>Raw output</summary><pre>${escapeHtml(output.content)}</pre></details>
      <details ${output.inspection.diff ? "open" : ""}><summary>Proposed diff</summary><pre class="diff-view">${escapeHtml(output.inspection.diff || "No textual changes detected.")}</pre></details>
      <div class="review-actions"><button class="mini-button quiet" data-output-action="repair" data-output-stage="${output.stage}" data-output-id="${escapeHtml(output.output_id)}">Normalize</button><button class="mini-button" data-output-action="apply" data-output-stage="${output.stage}" data-output-id="${escapeHtml(output.output_id)}" ${output.inspection.parse_ok ? "" : "disabled"}>Apply approved change</button></div>
    </article>`).join("") : emptyMessage("No collected outputs", "Paste and collect a response before applying it to canonical files.");

  els.appliedBackups.innerHTML = review.applied_backups.length ? review.applied_backups.slice(0, 30).map((backup) => `
    <article class="history-row"><div><strong>${escapeHtml(backup.backup_id)}</strong><span>${escapeHtml(backup.files.join(" / "))}</span></div><button class="mini-button quiet" data-applied-backup="${escapeHtml(backup.backup_id)}">Restore</button></article>`).join("") : emptyMessage("No applied backups", "Applying a reviewed output creates a rollback point here.");
}

function renderScreen() {
  document.querySelectorAll("[data-screen]").forEach((screen) => { screen.hidden = screen.dataset.screen !== state.view; });
  document.querySelectorAll(".nav-item[data-view]").forEach((button) => {
    const active = button.dataset.view === state.view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
}

function activateView(view, { focusHeading = false } = {}) {
  const available = document.querySelector(`[data-screen="${CSS.escape(view)}"]`);
  if (!available) return;
  state.view = view;
  renderScreen();
  if (view === "settings") refreshMaintenancePanels().catch(handleError);
  if (focusHeading) {
    const heading = available.querySelector("h2, h3");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      heading.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }
}

function activateWorkbenchView(button) {
  const view = button.dataset.workbenchView;
  const shotNumber = Number(button.dataset.focusShot || 0);
  const candidateId = button.dataset.focusCandidate || "";
  activateView(view, { focusHeading: !shotNumber && view !== "story" });
  window.setTimeout(() => {
    let target = null;
    if (view === "generate" && shotNumber) target = document.getElementById(`workbench-shot-${shotNumber}`);
    else if (view === "shots" && candidateId) target = document.getElementById(`candidate-${safeDomId(candidateId)}`);
    else if (view === "shots" && shotNumber) target = document.getElementById(`shots-review-${shotNumber}`);
    else if (view === "story") target = els.storyForm.elements.namedItem("source_rights_status");
    if (!target) return;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: "center", behavior: "smooth" });
    target.classList?.add("workbench-focus");
    window.setTimeout(() => target.classList?.remove("workbench-focus"), 1800);
  }, 0);
}

async function createPilot() {
  const project = await api("/api/projects/pilot", { method: "POST", body: JSON.stringify({ slug: "pilot-scene" }) });
  await loadProjects(project.slug);
  showNotice("Original pilot created locally.");
}

async function createMediumFixture() {
  const result = await api("/api/projects/medium-fixture", {
    method: "POST",
    body: JSON.stringify({ slug: "medium-beacon" }),
  });
  await loadProjects(result.slug);
  showNotice("Created the 10-shot, 40-second account-free planning rehearsal.");
}

async function createLongFixture() {
  const result = await api("/api/projects/long-fixture", {
    method: "POST",
    body: JSON.stringify({ slug: "long-beacon" }),
  });
  await loadProjects(result.slug);
  showNotice("Created the 18-shot, 72-second account-free workload rehearsal.");
}

async function createDemo() {
  const project = await api("/api/projects/demo", { method: "POST", body: JSON.stringify({ slug: "demo-lantern" }) });
  state.view = "shots";
  await loadProjects(project.slug);
  showNotice("Two-shot demo created. Offline image tasks are running.");
}

async function createNextRequest() {
  if (!state.activeSlug) return;
  const mode = $("#request-mode").value;
  const payload = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/next`, {
    method: "POST",
    body: JSON.stringify({ mode, expected_revision: state.snapshot.revision }),
  });
  await refreshActive();
  showNotice(payload.complete ? "Every planning stage is ready for review." : `Created ${humanize(payload.request.stage)} request.`);
}

function reloadPlanningReview() {
  return trackProjectLoad(performReloadPlanningReview);
}

async function performReloadPlanningReview() {
  if (!state.activeSlug) return;
  const slug = state.activeSlug;
  const loadId = ++state.snapshotLoadId;
  const workbenchLoad = beginWorkbenchLoad(slug);
  const [snapshot, planning, review, jobsPayload, workbench] = await Promise.all([
    api(`/api/projects/${encodeURIComponent(slug)}`),
    api(`/api/projects/${encodeURIComponent(slug)}/planning`),
    api(`/api/projects/${encodeURIComponent(slug)}/review`),
    api(`/api/jobs?project=${encodeURIComponent(slug)}`),
    api(workbenchUrl(slug, workbenchLoad.providerId)),
  ]);
  if (state.activeSlug !== slug || state.snapshotLoadId !== loadId) return;
  setProjectSnapshot(snapshot);
  state.planning = planning;
  state.review = review;
  adoptWorkbench(workbench, workbenchLoad);
  mergeLatestJobPage(jobsPayload);
  renderDashboard();
  renderPlanningScreens();
}

async function saveStory() {
  const values = Object.fromEntries(new FormData(els.storyForm).entries());
  const payload = {
    ...values,
    source: {
      title: values.source_title,
      creator: values.source_creator,
      rights_status: values.source_rights_status,
      license: values.source_license,
      reference_url: values.source_reference_url,
      notes: values.source_notes,
    },
    expected_revision: state.snapshot.revision,
  };
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/story`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
  await reloadPlanningReview();
  showNotice("Story and rights metadata saved with a recovery point.");
}

function readCharacters() {
  return [...els.characterEditor.querySelectorAll("[data-character-index]")].map((card) => {
    const index = Number(card.dataset.characterIndex);
    const character = {
      reference_assets: state.planning.characters[index]?.reference_assets || [],
      negative_drift: [],
    };
    card.querySelectorAll("[data-character-field]").forEach((control) => { character[control.dataset.characterField] = control.value; });
    card.querySelectorAll("[data-character-list-field]").forEach((control) => {
      character[control.dataset.characterListField] = control.value.split("\n").map((value) => value.trim()).filter(Boolean);
    });
    return character;
  });
}

function addCharacter() {
  state.planning.characters = readCharacters();
  state.planning.characters.push({
    id: `character-${state.planning.characters.length + 1}`,
    name: "",
    role: "",
    age_range: "",
    body_type: "",
    face: "",
    hair: "",
    costume: "",
    personality: "",
    visual_identity: "",
    wardrobe: "",
    continuity_notes: "",
    reference_prompt: "",
    consistency_prompt: "",
    reference_assets: [],
    negative_drift: [],
  });
  renderCharacterEditor();
}

function removeCharacter(index) {
  const characters = readCharacters();
  const label = characters[index]?.name || characters[index]?.id || `row ${index + 1}`;
  if (!window.confirm(`Remove character ${label} from the editor? The canonical file changes only after you choose Save cast.`)) return;
  state.planning.characters = characters.filter((_character, itemIndex) => itemIndex !== index);
  renderCharacterEditor();
}

async function saveCharacters() {
  const characters = readCharacters();
  const consistencyRules = els.consistencyRules.value.split("\n").map((value) => value.trim()).filter(Boolean);
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/characters`, {
    method: "POST",
    body: JSON.stringify({ characters, consistency_rules: consistencyRules, expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Cast and continuity rules saved.");
}

function commaList(value) {
  return String(value || "").split(",").map((item) => item.trim()).filter(Boolean);
}

async function saveSiblingPolicy() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/policy`, {
    method: "POST",
    body: JSON.stringify({ policy: els.siblingPolicy.value, expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice("Sibling candidate policy saved in the portable project.");
}

async function saveStyleLock(event) {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(els.styleLockForm).entries());
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/style-lock`, {
    method: "POST",
    body: JSON.stringify({
      reference_candidate_ids: commaList(values.reference_candidate_ids),
      reference_assets: commaList(values.reference_assets),
      positive_prompt: values.positive_prompt,
      negative_prompt: values.negative_prompt,
      notes: values.notes,
      locked: true,
      expected_revision: state.snapshot.revision,
    }),
  });
  await openProject(state.activeSlug);
  showNotice("Style references saved and locked.");
}

async function unlockStyleLock() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/style-lock`, {
    method: "POST",
    body: JSON.stringify({ action: "unlock", expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice("Style reference lifecycle explicitly unlocked for revision.");
}

async function saveCharacterLock(characterId, card) {
  if (!characterId) throw new Error("Save the character ID before creating its reference lock.");
  const value = (field) => card.querySelector(`[data-character-lock-field="${field}"]`)?.value || "";
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/characters/${encodeURIComponent(characterId)}/lock`, {
    method: "POST",
    body: JSON.stringify({
      reference_candidate_ids: commaList(value("reference_candidate_ids")),
      reference_assets: commaList(value("reference_assets")),
      identity_prompt: value("identity_prompt"),
      negative_prompt: value("negative_prompt"),
      notes: value("notes"),
      locked: true,
      expected_revision: state.snapshot.revision,
    }),
  });
  await openProject(state.activeSlug);
  showNotice(`Identity references locked for ${characterId}.`);
}

async function unlockCharacterLock(characterId) {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/characters/${encodeURIComponent(characterId)}/unlock`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice(`Identity references explicitly unlocked for ${characterId}.`);
}

function readShots() {
  return [...els.shotEditor.querySelectorAll("[data-shot-index]")].map((card) => {
    const shot = {};
    card.querySelectorAll("[data-shot-field]").forEach((control) => { shot[control.dataset.shotField] = control.value; });
    return shot;
  });
}

function addShot() {
  state.planning.shots = readShots();
  const highest = Math.max(0, ...state.planning.shots.map((shot) => Number(shot.shot_number) || 0));
  state.planning.shots.push({
    shot_number: highest + 1,
    duration: "3s",
    camera_movement: "locked",
    framing: "medium",
    visual_description: "",
    image_prompt: "",
    video_prompt: "",
    dialogue: "",
    narration: "",
    music: "",
    sound_effects: "",
    review_status: "draft",
  });
  renderShotEditor();
}

function removeShot(index) {
  const shots = readShots();
  const label = shots[index]?.shot_number || index + 1;
  if (!window.confirm(`Remove shot ${label} from the editor? The canonical file changes only after you choose Save shot table.`)) return;
  state.planning.shots = shots.filter((_shot, itemIndex) => itemIndex !== index);
  renderShotEditor();
}

async function saveShots() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/shots`, {
    method: "POST",
    body: JSON.stringify({ shots: readShots(), expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Canonical shot table saved.");
}

async function restoreHistory(historyId) {
  if (!window.confirm("Restore this editor history snapshot? Current canonical planning files will be replaced and remain recoverable through history.")) return;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/planning/history/${encodeURIComponent(historyId)}/restore`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Editor history restored.");
}

async function previewPrompt(stageOverride = null) {
  const stage = stageOverride || els.reviewStage.value;
  if (stageOverride) els.reviewStage.value = stageOverride;
  const payload = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/prompts/${encodeURIComponent(stage)}`);
  els.promptPreview.textContent = payload.prompt;
  els.promptPreview.hidden = false;
}

async function queueStage(mode, stageOverride = null) {
  const stage = stageOverride || els.reviewStage.value;
  if (stageOverride) els.reviewStage.value = stageOverride;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/stage-jobs`, {
    method: "POST",
    body: JSON.stringify({ stage, mode }),
  });
  showNotice(`${humanize(mode)} handoff queued for ${humanize(stage)}.`);
  for (let attempt = 0; attempt < 12; attempt += 1) {
    await new Promise((resolve) => window.setTimeout(resolve, 120));
    const review = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/review`);
    state.review = review;
    if (review.requests.pending.some((request) => request.stage === stage && request.mode === mode)) break;
  }
  await reloadPlanningReview();
}

async function contextualHandoff(button) {
  const toolbar = button.closest(".contextual-handoff");
  const stage = toolbar.querySelector("[data-context-stage]").value;
  state.view = "review";
  renderScreen();
  els.reviewStage.value = stage;
  await previewPrompt(stage);
  if (button.dataset.contextAction === "queue") await queueStage("manual_file", stage);
}

async function saveReviewResponse(requestId) {
  const textarea = els.reviewRequests.querySelector(`[data-response-id="${CSS.escape(requestId)}"]`);
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/requests/${encodeURIComponent(requestId)}/response`, {
    method: "POST",
    body: JSON.stringify({ response: textarea.value, expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Response saved. Review it, then collect explicitly.");
}

async function collectReviewResponse(requestId) {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/requests/${encodeURIComponent(requestId)}/collect`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Response collected as raw reviewable output.");
}

async function actOnOutput(stage, outputId, action) {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/outputs/${encodeURIComponent(stage)}/${encodeURIComponent(outputId)}/${action}`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice(action === "apply" ? "Approved output applied; rollback backup created." : "Normalized review candidate created.");
}

async function restoreAppliedBackup(backupId) {
  if (!window.confirm("Restore this applied-output backup? Current canonical artifacts will be replaced.")) return;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/applied-backups/${encodeURIComponent(backupId)}/restore`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice("Applied artifact backup restored.");
}

async function setCandidate(candidateId, status) {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/candidates/${encodeURIComponent(candidateId)}`, {
    method: "POST",
    body: JSON.stringify({ status, expected_revision: state.snapshot.revision }),
  });
  await reloadPlanningReview();
  showNotice(`${humanize(status)} ${candidateId}.`);
}

function creativeFormValue(form, field) {
  return form.querySelector(`[data-creative-field="${field}"]`)?.value || "";
}

function creativeRoleChanged(select) {
  const form = select.closest("[data-creative-form]");
  if (!form) return;
  const role = select.value;
  form.querySelector('[data-creative-field="prompt"]').value = role === "video" ? form.dataset.videoPrompt : form.dataset.imagePrompt;
  form.querySelector('[data-creative-field="source_candidate_id"]').value = role === "video" ? form.dataset.videoSource : form.dataset.imageSource;
  form.querySelector('[data-creative-field="candidate_count"]').value = role === "video" ? "1" : "2";
}

async function createCreativeAttempt(button) {
  const form = button.closest("[data-creative-form]");
  const shotNumber = Number(form?.dataset.shotNumber || button.dataset.createCreativeAttempt);
  const prompt = creativeFormValue(form, "prompt").trim();
  const reason = creativeFormValue(form, "reason").trim();
  if (!prompt) throw new Error("A revised creative prompt is required.");
  if (!reason) throw new Error("Explain why this is a new creative attempt.");
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/shots/${shotNumber}/creative-attempts`, {
    method: "POST",
    body: JSON.stringify({
      output_role: creativeFormValue(form, "output_role"),
      prompt,
      prompt_revision: Number(creativeFormValue(form, "prompt_revision")),
      reason,
      drift_labels: commaList(creativeFormValue(form, "drift_labels")),
      source_candidate_id: creativeFormValue(form, "source_candidate_id").trim(),
      parent_attempt_id: creativeFormValue(form, "parent_attempt_id").trim(),
      character_ids: commaList(creativeFormValue(form, "character_ids")),
      reference_assets: [],
      desired_output: { candidate_count: Number(creativeFormValue(form, "candidate_count") || 1) },
      operator_target: {},
      settings: {},
      notes: creativeFormValue(form, "notes"),
      expected_revision: state.snapshot.revision,
    }),
  });
  await reloadPlanningReview();
  showNotice(`Creative retry handoff frozen locally for shot ${shotNumber}; no provider action occurred.`);
}

async function transitionCreativeAttempt(button) {
  const card = button.closest("[data-creative-attempt-id]");
  const value = (field) => card.querySelector(`[data-creative-status-field="${field}"]`)?.value || "";
  const attemptId = button.dataset.transitionCreativeAttempt;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/creative-attempts/${encodeURIComponent(attemptId)}/status`, {
    method: "POST",
    body: JSON.stringify({
      to_status: value("to_status"),
      external_request_id: value("external_request_id").trim(),
      result_candidate_ids: commaList(value("result_candidate_ids")),
      selected_candidate_id: value("selected_candidate_id").trim(),
      note: value("note").trim(),
      expected_revision: state.snapshot.revision,
    }),
  });
  await reloadPlanningReview();
  showNotice(`Creative attempt ${attemptId} lifecycle updated.`);
}

async function reviewCandidate(button) {
  const card = button.closest(".candidate-card");
  const value = (field) => card.querySelector(`[data-candidate-review-field="${field}"]`)?.value || "";
  const status = button.dataset.reviewStatus;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/candidates/${encodeURIComponent(button.dataset.candidateReview)}`, {
    method: "POST",
    body: JSON.stringify({
      status,
      reviewed: status === "selected",
      drift_labels: commaList(value("drift_labels")),
      motion_reviewed: status === "selected" && button.dataset.motion === "true",
      motion_issues: commaList(value("motion_issues")),
      motion_notes: value("motion_notes"),
      retry_reason: value("retry_reason"),
      notes: value("notes"),
      expected_revision: state.snapshot.revision,
    }),
  });
  await refreshActive();
  showNotice(status === "selected" ? (button.dataset.motion === "true" ? "Selected clip explicitly approved for continuity and motion." : "Selected frame explicitly approved with its current drift review.") : `${humanize(status)} disposition and retry notes saved.`);
}

async function acceptNativeAudio(button) {
  const shotNumber = Number(button.dataset.shot);
  const playbackIdentity = button.dataset.nativeAudioIdentity || "";
  const playbackProof = state.nativeAudioPlaybackProofs.get(playbackIdentity);
  if (
    !playbackProof?.ended
    || playbackProof.seeking_detected !== false
    || playbackProof.muted !== false
    || Number(playbackProof.volume) <= 0
  ) {
    throw new Error("Play the exact selected clip audibly from beginning to end at 1x without seeking before accepting its native audio.");
  }
  const currentCandidate = (state.snapshot?.shots || [])
    .flatMap((shot) => shot.candidates || [])
    .find((candidate) => candidate.candidate_id === button.dataset.nativeAudioAccept);
  if (!currentCandidate || nativeAudioPlaybackIdentity(currentCandidate) !== playbackIdentity) {
    state.nativeAudioPlaybackProofs.delete(playbackIdentity);
    throw new Error("The selected clip, file hash, or project revision changed. Replay the current clip before accepting audio.");
  }
  const lineIds = (state.planning?.voice_lines || [])
    .filter((line) => Number(line.shot_number) === shotNumber && String(line.status || "").toLowerCase() === "pending")
    .map((line) => Number(line.line_id))
    .filter((lineId) => Number.isInteger(lineId) && lineId > 0)
    .sort((left, right) => left - right);
  const cueIds = (state.planning?.sound_cues || [])
    .filter((cue) => Number(cue.shot_number) === shotNumber && ["", "pending"].includes(String(cue.status || "").toLowerCase()))
    .map((cue) => String(cue.cue_id || "").trim())
    .filter(Boolean)
    .sort();
  const linkedLines = lineIds.length ? `voice line${lineIds.length === 1 ? "" : "s"} ${lineIds.join(", ")}` : "no pending voice lines";
  const linkedCues = cueIds.length ? `sound cue${cueIds.length === 1 ? "" : "s"} ${cueIds.join(", ")}` : "no pending sound cues";
  const candidateId = button.dataset.nativeAudioAccept;
  if (!window.confirm(`Confirm that you watched and listened to the entire selected Shot ${shotNumber} clip (${candidateId}). Accept its native audio for ${linkedLines} and ${linkedCues}? Optional cues remain optional. This updates the exact edit clip and is a human review action; selection/import never accepts sound automatically.`)) return;
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/candidates/${encodeURIComponent(button.dataset.nativeAudioAccept)}/native-audio-acceptance`, {
    method: "POST",
    body: JSON.stringify({
      watched_entire_clip: true,
      accepted: true,
      line_ids: lineIds,
      cue_ids: cueIds,
      expected_revision: state.snapshot.revision,
      playback_proof: playbackProof,
      notes: "Explicit post-watch native-audio acceptance in localhost UI.",
    }),
  });
  await refreshActive();
  showNotice(`Accepted native audio for Shot ${shotNumber}; linked ${linkedLines} and ${linkedCues}.`);
}

async function saveShotReview(button) {
  const card = button.closest(".shot-card");
  const value = (field) => card.querySelector(`[data-shot-review-field="${field}"]`)?.value || "";
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/shots/${button.dataset.saveShotReview}/review`, {
    method: "POST",
    body: JSON.stringify({
      character_ids: commaList(value("character_ids")),
      drift_labels: commaList(value("drift_labels")),
      retry_reason: value("retry_reason"),
      notes: value("notes"),
      expected_revision: state.snapshot.revision,
    }),
  });
  await refreshActive();
  showNotice(`Shot ${button.dataset.saveShotReview} continuity review saved.`);
}

async function saveShotNegativePrompt(button) {
  const card = button.closest(".shot-card");
  const negativePrompt = card.querySelector("[data-shot-negative-prompt]")?.value || "";
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/continuity/shots/${button.dataset.saveNegative}/negative-prompt`, {
    method: "POST",
    body: JSON.stringify({ negative_prompt: negativePrompt, expected_revision: state.snapshot.revision }),
  });
  await openProject(state.activeSlug);
  showNotice(`Shot ${button.dataset.saveNegative} negative prompt saved canonically.`);
}

async function createFixtureVideos() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/fixture/videos`, { method: "POST", body: "{}" });
  state.view = "tasks";
  await refreshActive();
  showNotice("Video tasks queued from the selected frames.");
}

async function createFixtureRender() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/fixture/render`, { method: "POST", body: "{}" });
  state.view = "tasks";
  await refreshActive();
  showNotice("Rough-cut render queued.");
}

async function buildDraftEdit() {
  await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/edit-plan/draft`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await refreshActive();
  state.view = "edit";
  renderScreen();
  showNotice("Draft edit rebuilt from the current selected clips and planned durations.");
}

async function exportEditSidecar(kind) {
  const result = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/exports/${kind}`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  const download = document.createElement("a");
  download.href = mediaUrl(result.path);
  download.download = result.path.split("/").pop();
  document.body.append(download);
  download.click();
  download.remove();
  await refreshActive();
  showNotice(`Exported ${kind === "manifest" ? "edit manifest" : kind.toUpperCase()} locally.`);
}

async function queueRoughCutRender() {
  const job = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/render`, {
    method: "POST",
    body: JSON.stringify({ expected_revision: state.snapshot.revision }),
  });
  await refreshActive();
  showNotice(`Deterministic rough-cut task ${job.id.slice(0, 8)} queued.`);
}

async function jobAction(jobId, action) {
  if (action === "inspect") {
    const detail = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
    const target = document.getElementById(`job-inspection-${jobId}`);
    target.textContent = JSON.stringify(detail, null, 2);
    target.hidden = !target.hidden;
    return;
  }
  if (action === "retry-remote-cancel") {
    if (!window.confirm("Retry cancelling this already-recorded remote task? This will never resubmit paid work.")) return;
    const result = await api(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST", body: "{}" });
    mergeJobRows([result]);
    await refreshActive();
    await refreshJobRows([jobId]);
    if (result.output?.provider_cancel_status === "confirmed") {
      showNotice("Remote cancellation confirmed; no work was resubmitted.");
    } else {
      showNotice("Remote cancellation is still unresolved. The failed attempt was recorded and can be retried.", "error");
    }
    return;
  }
  if (action === "cancel" && !window.confirm("Cancel this task? Remote work may not be cancellable and will remain in the audit history.")) return;
  const result = await api(`/api/jobs/${encodeURIComponent(jobId)}/${action}`, { method: "POST", body: "{}" });
  mergeJobRows([result]);
  await refreshActive();
  await refreshJobRows([jobId]);
  showNotice(`${humanize(action)} requested.`);
}

async function submitNewProject(event) {
  event.preventDefault();
  const submitter = event.submitter;
  if (submitter?.value === "cancel") { els.dialog.close(); return; }
  const data = Object.fromEntries(new FormData(els.form).entries());
  const project = await api("/api/projects", { method: "POST", body: JSON.stringify(data) });
  els.dialog.close();
  els.form.reset();
  await loadProjects(project.slug);
  showNotice("Project created locally.");
}

async function packActiveProject() {
  if (!state.activeSlug) return;
  const result = await api(`/api/projects/${encodeURIComponent(state.activeSlug)}/bundle`, {
    method: "POST",
    body: "{}",
  });
  const download = document.createElement("a");
  download.href = result.download_url;
  download.download = result.bundle_id;
  document.body.append(download);
  download.click();
  download.remove();
  showNotice(`Packed ${result.files} files and ${result.jobs} task histories into ${result.bundle_id}.`);
}

async function submitImportBundle(event) {
  event.preventDefault();
  if (event.submitter?.value === "cancel") { els.importDialog.close(); return; }
  const data = new FormData(els.importForm);
  const file = data.get("bundle");
  const slug = String(data.get("slug") || "").trim();
  if (!(file instanceof File) || !file.size) throw new Error("Choose a MythoFrame bundle first.");
  const response = await fetch(`/api/bundles/import${slug ? `?slug=${encodeURIComponent(slug)}` : ""}`, {
    method: "POST",
    headers: {
      "Content-Type": file.type || "application/zip",
      "X-MythoFrame-Token": state.mutationToken,
    },
    body: file,
  });
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.error || `Import failed (${response.status})`);
    error.payload = payload;
    error.status = response.status;
    throw error;
  }
  els.importDialog.close();
  els.importForm.reset();
  const history = payload.archived_history || { jobs: 0 };
  await loadProjects(payload.project.slug);
  showNotice(`Imported ${payload.files} files and ${history.jobs} archived task histories as ${payload.project.slug}.`);
}

async function submitMediaUpload(event) {
  event.preventDefault();
  if (event.submitter?.value === "cancel") { els.mediaDialog.close(); return; }
  const data = new FormData(els.mediaForm);
  const file = data.get("media");
  if (!(file instanceof File) || !file.size) throw new Error("Choose a local media file first.");
  const slug = state.activeSlug;
  if (!slug) throw new Error("Open a project before importing media.");
  const currentSnapshot = await api(`/api/projects/${encodeURIComponent(slug)}`);
  if (state.activeSlug !== slug) throw new Error("The active project changed while preparing the import. Reopen the media dialog and retry.");
  const params = new URLSearchParams({ filename: file.name });
  for (const name of ["asset_type", "candidate_id", "shot", "entity", "line", "cue", "provider", "model", "job_id", "request_id", "remote_id", "attempt", "sound_disposition", "notes"]) {
    const value = String(data.get(name) || "").trim();
    if (value) params.set(name, value);
  }
  const response = await fetch(`/api/projects/${encodeURIComponent(slug)}/uploads?${params}`, {
    method: "POST",
    headers: {
      "Content-Type": file.type || "application/octet-stream",
      "X-MythoFrame-Token": state.mutationToken,
      "X-MythoFrame-Revision": currentSnapshot.revision,
    },
    body: file,
  });
  const payload = await response.json();
  if (!response.ok) {
    const error = new Error(payload.error || `Media import failed (${response.status})`);
    error.payload = payload;
    error.status = response.status;
    throw error;
  }
  els.mediaDialog.close();
  els.mediaForm.reset();
  if (state.activeSlug === slug) {
    await openProject(slug);
    showNotice(`Imported ${payload.candidate_id} after local type and signature checks.`);
  } else {
    showNotice(`Imported ${payload.candidate_id} into ${slug}; the active project was not changed.`);
  }
}

function simulationPayload() {
  const shotNumbers = $("#simulation-shots").value.split(",").map((value) => Number(value.trim())).filter(Number.isInteger);
  const payload = {
    stage: $("#simulation-stage").value,
    shot_numbers: shotNumbers,
    candidate_count: Number($("#simulation-candidates").value),
  };
  const requestedShots = [...new Set(shotNumbers)].sort((left, right) => left - right);
  const cancelledBatchIds = [...new Set(state.jobs
    .filter((job) => job.state === "cancelled" && job.approval_batch_id && job.requires_approval && !job.approval_consumed_utc)
    .map((job) => job.approval_batch_id))];
  const cancelledBatch = cancelledBatchIds
    .map((batchId) => state.jobs.filter((job) => job.approval_batch_id === batchId))
    .filter((members) => {
      const memberShots = [...new Set(members.map((job) => Number(job.shot_number)))].sort((left, right) => left - right);
      return members.length > 0
        && members.every((job) => (
          job.state === "cancelled"
          && !job.approval_consumed_utc
          && job.provider === "simulated_external"
          && job.stage === payload.stage
          && Number(job.input?.candidate_count) === payload.candidate_count
        ))
        && JSON.stringify(memberShots) === JSON.stringify(requestedShots);
    })
    .sort((left, right) => String(right[0]?.updated_utc || "").localeCompare(String(left[0]?.updated_utc || "")))[0]?.[0];
  if (cancelledBatch?.approval_batch_id) {
    payload.simulation = {
      retry_reason: `replacement-for-cancelled-batch-${cancelledBatch.approval_batch_id}`,
    };
  }
  return payload;
}

function beginSimulationOperation(slug) {
  if (state.simulationBusy.has(slug)) return false;
  state.simulationBusy.add(slug);
  if (state.activeSlug === slug && state.snapshot) renderSettings();
  return true;
}

function endSimulationOperation(slug) {
  state.simulationBusy.delete(slug);
  if (state.activeSlug === slug && state.snapshot) renderSettings();
}

async function estimateSimulationBatch() {
  const slug = state.activeSlug;
  if (!slug) return;
  if (state.pendingApprovals.has(slug)) throw new Error("Approve or cancel the current exact batch before estimating another.");
  if (!beginSimulationOperation(slug)) return;
  try {
    const payload = simulationPayload();
    const estimate = await api(`/api/projects/${encodeURIComponent(slug)}/external/estimate`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.externalEstimates.set(slug, estimate);
    if (state.activeSlug === slug) {
      state.externalEstimate = estimate;
      state.pendingApproval = null;
      renderSettings();
    }
    showNotice(`Batch estimated locally; nothing was submitted. Project: ${slug}.`);
  } finally {
    endSimulationOperation(slug);
  }
}

async function createSimulationBatch() {
  const slug = state.activeSlug;
  if (!slug) return;
  if (state.pendingApprovals.has(slug)) throw new Error("Approve or cancel the current exact batch before creating another.");
  if (!beginSimulationOperation(slug)) return;
  try {
    const payload = simulationPayload();
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/external/jobs`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const pendingApproval = result.approval_batch_id ? {
      workflow: "simulation",
      estimate: result.estimate,
      token: result.approval_token,
      batchId: result.approval_batch_id,
      scope: result.approval_scope,
      jobIds: result.approvable_job_ids,
    } : null;
    state.externalEstimates.set(slug, result.estimate);
    if (pendingApproval) state.pendingApprovals.set(slug, pendingApproval);
    if (state.activeSlug === slug) {
      state.externalEstimate = result.estimate;
      state.pendingApproval = pendingApproval;
      renderSettings();
      await refreshActive();
    }
    showNotice(result.approvable_job_ids.length
      ? `Batch created but not submitted. Review the exact estimate, then approve. Project: ${slug}.`
      : `Matching jobs already exist; no duplicate batch was created. Project: ${slug}.`);
  } finally {
    endSimulationOperation(slug);
  }
}

function seedanceShotNumbers() {
  const text = $("#seedance-shots").value.trim();
  if (!text) return [];
  const values = text.split(",").map((value) => Number(value.trim()));
  if (!values.length || values.some((value) => !Number.isInteger(value) || value < 1 || value > 999)) {
    throw new Error("Seedance shot numbers must be comma-separated integers between 1 and 999.");
  }
  return [...new Set(values)].sort((left, right) => left - right);
}

async function estimateSeedanceBatch() {
  const slug = state.activeSlug;
  if (!slug) return;
  if (state.pendingApprovals.has(slug)) throw new Error("Approve or cancel the current exact batch before estimating another.");
  if (!beginSimulationOperation(slug)) return;
  try {
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/openrouter-seedance/estimate`, {
      method: "POST",
      body: JSON.stringify({ shot_numbers: seedanceShotNumbers() }),
    });
    state.seedancePreflights.set(slug, result);
    if (state.activeSlug === slug) {
      state.seedancePreflight = result;
      renderSettings();
    }
    showNotice(`Seedance paid scope estimated locally at ${Number(result.estimate.estimated_cost_amount).toFixed(3)} ${result.estimate.currency}; no generation or charge occurred.`);
  } finally {
    endSimulationOperation(slug);
  }
}

async function createSeedanceBatch() {
  const slug = state.activeSlug;
  if (!slug) return;
  if (state.seedancePreflight?.submission_ready !== true) {
    throw new Error(state.seedancePreflight?.submission_blocker || "Paid Seedance submission is estimate-only until documented immutable HTTPS staging is available.");
  }
  if (state.pendingApprovals.has(slug)) throw new Error("Approve or cancel the current exact batch before creating another.");
  if (!beginSimulationOperation(slug)) return;
  try {
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/openrouter-seedance/jobs`, {
      method: "POST",
      body: JSON.stringify({ shot_numbers: seedanceShotNumbers() }),
    });
    const preflight = {
      estimate: result.estimate,
      shots: result.shots,
      references: result.references,
      rights_destination: result.rights_destination,
      rights_by_shot: result.rights_by_shot,
      rights_ready: result.rights_ready,
      submission_occurred: false,
      requires_explicit_paid_approval: true,
    };
    const pendingApproval = result.approval_batch_id ? {
      workflow: "seedance",
      preflight,
      estimate: result.estimate,
      token: result.approval_token,
      batchId: result.approval_batch_id,
      scope: result.approval_scope,
      jobIds: result.approvable_job_ids,
    } : null;
    state.seedancePreflights.set(slug, preflight);
    if (pendingApproval) state.pendingApprovals.set(slug, pendingApproval);
    if (state.activeSlug === slug) {
      state.seedancePreflight = preflight;
      state.pendingApproval = pendingApproval;
      renderSettings();
      await refreshActive();
    }
    showNotice(result.approvable_job_ids.length
      ? `Paid Seedance batch created but still unapproved. Nothing was submitted or charged. Review ${Number(result.approval_scope.total_ceiling_amount).toFixed(3)} ${result.approval_scope.currency}, then use the separate paid approval button.`
      : "Matching Seedance jobs already exist; no duplicate paid batch or submission was created.");
  } finally {
    endSimulationOperation(slug);
  }
}

async function confirmSeedanceRights() {
  const slug = state.activeSlug;
  const preflight = state.seedancePreflight;
  if (!slug || !preflight?.shots?.length || preflight.rights_ready) return;
  const destination = preflight.rights_destination;
  const listed = [
    ...preflight.shots.map((shot) => `Shot ${shot.shot_number}: ${shot.first_frame_path} (${shot.first_frame_sha256})`),
    ...preflight.references.map((reference) => `Reference: ${reference.path} (${reference.sha256})`),
  ].join("\n");
  const accepted = window.confirm(
    `Confirm truthfully that you have the necessary rights to upload every exact asset below to ${destination.provider} at ${destination.destination_url} and use ${destination.model} for generation. This records rights evidence only; it does not create, approve, upload, generate, or charge anything.\n\n${listed}`
  );
  if (!accepted) return;
  if (!beginSimulationOperation(slug)) return;
  try {
    await api(`/api/projects/${encodeURIComponent(slug)}/openrouter-seedance/rights-confirmations`, {
      method: "POST",
      body: JSON.stringify({
        shot_numbers: seedanceShotNumbers(),
        rights_confirmed: true,
        expected_revision: state.snapshot.revision,
        notes: "Explicit localhost UI confirmation for exact OpenRouter Seedance inputs.",
      }),
    });
    const refreshed = await api(`/api/projects/${encodeURIComponent(slug)}/openrouter-seedance/estimate`, {
      method: "POST",
      body: JSON.stringify({ shot_numbers: seedanceShotNumbers() }),
    });
    state.seedancePreflights.set(slug, refreshed);
    if (state.activeSlug === slug) {
      state.seedancePreflight = refreshed;
      await refreshActive();
      renderSettings();
    }
    showNotice("Exact-destination rights evidence recorded locally. No paid job, upload, generation, or charge occurred.");
  } finally {
    endSimulationOperation(slug);
  }
}

async function approvePendingPaidBatch() {
  const slug = state.activeSlug;
  const approval = state.pendingApproval;
  if (!slug || !approval?.batchId || !approval?.scope || !approval.jobIds.length) return;
  if (approval.workflow === "seedance") {
    const ceiling = Number(approval.scope.total_ceiling_amount).toFixed(3);
    if (!window.confirm(`Approve this exact ${ceiling} ${approval.scope.currency} maximum Seedance batch? This explicit approval releases ${approval.jobIds.length} paid job${approval.jobIds.length === 1 ? "" : "s"} for provider submission.`)) return;
  }
  if (!beginSimulationOperation(slug)) return;
  try {
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/approval-batches/${encodeURIComponent(approval.batchId)}/approve`, {
      method: "POST",
      body: JSON.stringify({ approval_token: approval.token, scope: approval.scope }),
    });
    if (result.approved_job_ids.length !== approval.jobIds.length) {
      throw new Error("Atomic approval returned an unexpected job count; inspect Tasks before continuing.");
    }
    state.pendingApprovals.delete(slug);
    if (state.activeSlug === slug) {
      state.pendingApproval = null;
      renderSettings();
      state.view = "tasks";
      renderScreen();
      await refreshActive();
      await refreshJobRows(result.approved_job_ids);
    }
    const label = approval.workflow === "seedance" ? "paid Seedance" : "simulated";
    showNotice(`${result.approved_job_ids.length} exact ${label} job${result.approved_job_ids.length === 1 ? "" : "s"} approved atomically for ${slug}; external work may now submit.`);
  } finally {
    endSimulationOperation(slug);
  }
}

async function cancelApprovalBatch(batchId) {
  const slug = state.activeSlug;
  if (!batchId || !slug) return;
  const members = state.jobs.filter((job) => job.approval_batch_id === batchId);
  const count = members.length || state.pendingApproval?.jobIds?.length || 0;
  if (!window.confirm(`Cancel this exact approval batch and all ${count || ""} pending job${count === 1 ? "" : "s"}? Nothing will be submitted. A later retry will create a fresh batch for review.`)) return;
  if (!beginSimulationOperation(slug)) return;
  try {
    const result = await api(`/api/projects/${encodeURIComponent(slug)}/approval-batches/${encodeURIComponent(batchId)}/cancel`, {
      method: "POST",
      body: "{}",
    });
    if (state.pendingApprovals.get(slug)?.batchId === batchId) state.pendingApprovals.delete(slug);
    state.externalEstimates.delete(slug);
    state.seedancePreflights.delete(slug);
    if (state.activeSlug === slug) {
      if (state.pendingApproval?.batchId === batchId) state.pendingApproval = null;
      state.externalEstimate = null;
      state.seedancePreflight = null;
      renderSettings();
      await refreshActive();
      await refreshJobRows(result.cancelled_job_ids);
    }
    showNotice(`${result.cancelled_job_ids.length} pending paid job${result.cancelled_job_ids.length === 1 ? "" : "s"} cancelled atomically for ${slug}. Create again to get fresh durable jobs and a new exact approval.`);
  } finally {
    endSimulationOperation(slug);
  }
}

function humanize(value) {
  return String(value || "").replaceAll("_", " ").replaceAll(":", " / ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[character]));
}

function emptyMessage(title, detail) {
  return `<div class="inline-empty"><strong>${title}</strong><span>${detail}</span></div>`;
}

function assetIcon(type) {
  return ({ voice: "VO", music: "MU", sfx: "FX" })[type] || "AS";
}

function mediaUrl(path) {
  return `/api/projects/${encodeURIComponent(state.activeSlug)}/media/${String(path || "").split("/").map(encodeURIComponent).join("/")}`;
}

function formatBytes(value) {
  const bytes = Number(value || 0);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleTimeString();
}

function handleError(error) {
  console.error(error);
  showNotice(error.message || "Something went wrong.", "error");
}

function handlePlanningError(error) {
  document.querySelectorAll(".field-error").forEach((element) => element.classList.remove("field-error"));
  const issue = error.payload?.issues?.[0];
  if (issue) {
    const view = { characters: "cast", shots: "shots", story: "story", voice_lines: "edit", sound_cues: "edit" }[issue.editor];
    if (view) {
      state.view = view;
      renderScreen();
    }
    let control = null;
    if (issue.editor === "characters" && Number.isInteger(issue.row)) {
      control = els.characterEditor.querySelector(`[data-character-index="${issue.row}"] [data-character-field="${CSS.escape(issue.field || "")}"]`);
    } else if (issue.editor === "shots" && Number.isInteger(issue.row)) {
      control = els.shotEditor.querySelector(`[data-shot-index="${issue.row}"] [data-shot-field="${CSS.escape(issue.field || "")}"]`);
      control?.closest("details")?.setAttribute("open", "");
    } else if (issue.editor === "voice_lines" && Number.isInteger(issue.row)) {
      control = els.voiceLineEditor.querySelector(`[data-voice-index="${issue.row}"] [data-voice-field="${CSS.escape(issue.field || "")}"]`);
    } else if (issue.editor === "sound_cues" && Number.isInteger(issue.row)) {
      control = els.soundCueEditor.querySelector(`[data-cue-index="${issue.row}"] [data-cue-field="${CSS.escape(issue.field || "")}"]`);
    } else if (issue.editor === "story" && issue.field) {
      control = els.storyForm.elements.namedItem(issue.field);
    }
    if (control) {
      control.classList.add("field-error");
      control.focus();
      control.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }
  handleError(error);
}

$("#refresh-button").addEventListener("click", () => {
  const slug = state.activeSlug;
  Promise.all([loadProjects(slug, slug), refreshLocalAI()]).catch(handleError);
});
$("#local-studio-button").addEventListener("click", () => openLocalProductionDialog().catch(handleError));
$("#generate-new-local-button").addEventListener("click", () => openLocalProductionDialog().catch(handleError));
els.packProject.addEventListener("click", () => packActiveProject().catch(handleError));
els.importBundle.addEventListener("click", () => els.importDialog.showModal());
$("#import-media-button").addEventListener("click", () => els.mediaDialog.showModal());
$("#reference-import-button").addEventListener("click", () => {
  els.mediaForm.elements.namedItem("asset_type").value = "reference";
  els.mediaDialog.showModal();
});
$("#new-project-button").addEventListener("click", () => els.dialog.showModal());
$("#demo-button").addEventListener("click", () => createDemo().catch(handleError));
$("#medium-button").addEventListener("click", () => createMediumFixture().catch(handleError));
$("#long-button").addEventListener("click", () => createLongFixture().catch(handleError));
$("#create-demo-button").addEventListener("click", () => createDemo().catch(handleError));
$("#create-pilot-button").addEventListener("click", () => createPilot().catch(handleError));
$("#create-medium-button").addEventListener("click", () => createMediumFixture().catch(handleError));
$("#create-long-button").addEventListener("click", () => createLongFixture().catch(handleError));
$("#next-request-button").addEventListener("click", () => createNextRequest().catch(handleError));
$("#tasks-refresh-button").addEventListener("click", () => refreshActive().catch(handleError));
$("#generate-refresh-button").addEventListener("click", () => refreshWorkbench().catch(handleError));
$("#stop-studio-button").addEventListener("click", () => stopStudio().catch(handleError));
els.tasksBulkRetry.addEventListener("click", () => retrySafeFilteredFailures().catch(handleError));
els.tasksLoadMore.addEventListener("click", () => loadOlderJobs().catch(handleError));
els.taskFilter.addEventListener("change", () => {
  state.taskFilter = els.taskFilter.value;
  renderJobs();
});
els.shotFilter.addEventListener("change", () => {
  state.shotFilter = els.shotFilter.value;
  renderShots();
});
els.shotSearch.addEventListener("input", () => {
  state.shotQuery = els.shotSearch.value;
  renderShots();
});
$("#story-save-button").addEventListener("click", () => saveStory().catch(handlePlanningError));
$("#character-add-button").addEventListener("click", addCharacter);
$("#characters-save-button").addEventListener("click", () => saveCharacters().catch(handlePlanningError));
$("#world-location-add").addEventListener("click", () => addWorldCard("location"));
$("#world-scene-add").addEventListener("click", () => addWorldCard("scene"));
$("#world-prop-add").addEventListener("click", () => addWorldCard("prop"));
$("#worlds-save-button").addEventListener("click", () => saveWorlds().catch(handlePlanningError));
$("#sibling-policy-save").addEventListener("click", () => saveSiblingPolicy().catch(handleError));
els.styleLockForm.addEventListener("submit", (event) => saveStyleLock(event).catch(handleError));
$("#style-lock-unlock").addEventListener("click", () => unlockStyleLock().catch(handleError));
$("#shot-add-button").addEventListener("click", addShot);
$("#shots-save-button").addEventListener("click", () => saveShots().catch(handlePlanningError));
$("#voice-line-add-button").addEventListener("click", addVoiceLine);
$("#sound-cue-add-button").addEventListener("click", addSoundCue);
$("#sound-plan-save-button").addEventListener("click", () => saveSoundPlan().catch(handlePlanningError));
$("#edit-import-audio-button").addEventListener("click", () => {
  els.mediaForm.elements.namedItem("asset_type").value = "voice";
  els.mediaDialog.showModal();
});
$("#prompt-preview-button").addEventListener("click", () => previewPrompt().catch(handleError));
$("#queue-manual-button").addEventListener("click", () => queueStage("manual_file").catch(handleError));
$("#queue-codex-button").addEventListener("click", () => queueStage("codex_web").catch(handleError));
els.fixtureVideo.addEventListener("click", () => createFixtureVideos().catch(handleError));
els.fixtureRender.addEventListener("click", () => createFixtureRender().catch(handleError));
els.editBuild.addEventListener("click", () => buildDraftEdit().catch(handleError));
els.editTimingSave.addEventListener("click", () => saveEditTiming().catch(handleError));
els.releaseReviewSave.addEventListener("click", () => acceptReleaseQuality().catch(handleError));
els.editRender.addEventListener("click", () => queueRoughCutRender().catch(handleError));
$("#edit-srt-button").addEventListener("click", () => exportEditSidecar("srt").catch(handleError));
$("#edit-vtt-button").addEventListener("click", () => exportEditSidecar("vtt").catch(handleError));
$("#edit-manifest-button").addEventListener("click", () => exportEditSidecar("manifest").catch(handleError));
$("#edit-shot-csv-button").addEventListener("click", () => exportEditSidecar("shot-csv").catch(handleError));
$("#edit-edl-button").addEventListener("click", () => exportEditSidecar("edl").catch(handleError));
$("#edit-asset-list-button").addEventListener("click", () => exportEditSidecar("asset-list").catch(handleError));
els.form.addEventListener("submit", (event) => submitNewProject(event).catch(handleError));
els.localProductionForm.addEventListener("submit", (event) => submitLocalProduction(event).catch(handleError));
els.localProductionForm.elements.namedItem("source_images").addEventListener("change", (event) => {
  state.localProductionFiles = [...event.target.files];
  renderLocalProductionFiles();
});
els.localProductionForm.elements.namedItem("aspect_ratio").addEventListener("change", renderLocalQualityHelp);
els.localProductionForm.elements.namedItem("generation_profile").addEventListener("change", renderLocalQualityHelp);
els.localProductionFileList.addEventListener("click", (event) => {
  const button = event.target.closest("[data-local-reference-move]");
  if (!button) return;
  moveLocalProductionFile(Number(button.dataset.referenceIndex), button.dataset.localReferenceMove);
});
els.importForm.addEventListener("submit", (event) => submitImportBundle(event).catch(handleError));
els.mediaForm.addEventListener("submit", (event) => submitMediaUpload(event).catch(handleError));
els.productionForm.addEventListener("submit", (event) => saveProductionProfile(event).catch(handleError));
$("#simulation-estimate-button").addEventListener("click", () => estimateSimulationBatch().catch(handleError));
$("#simulation-create-button").addEventListener("click", () => createSimulationBatch().catch(handleError));
$("#seedance-estimate-button").addEventListener("click", () => estimateSeedanceBatch().catch(handleError));
$("#seedance-create-button").addEventListener("click", () => createSeedanceBatch().catch(handleError));
$("#maintenance-refresh-button").addEventListener("click", () => refreshMaintenancePanels().catch(handleError));
$("#maintenance-backup-button").addEventListener("click", () => backupRuntimeUi().catch(handleError));
$("#maintenance-restore-button").addEventListener("click", () => restoreRuntimeUi().catch(handleError));
$("#maintenance-rebuild-button").addEventListener("click", () => rebuildRuntimeUi().catch(handleError));
$("#temp-cleanup-button").addEventListener("click", () => cleanupTemporaryFilesUi().catch(handleError));
$("#asset-cleanup-button").addEventListener("click", () => cleanupRejectedAssetsUi().catch(handleError));
document.querySelectorAll(".nav-item[data-view]").forEach((button) => {
  button.addEventListener("click", () => {
    activateView(button.dataset.view, { focusHeading: true });
  });
});
document.querySelector(".sidebar nav").addEventListener("keydown", (event) => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const buttons = [...document.querySelectorAll(".nav-item[data-view]")].filter((button) => !button.disabled);
  const index = buttons.indexOf(document.activeElement);
  if (index < 0) return;
  event.preventDefault();
  const targetIndex = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 : event.key === "ArrowRight" ? (index + 1) % buttons.length : (index - 1 + buttons.length) % buttons.length;
  buttons[targetIndex].focus();
});
document.addEventListener("keydown", (event) => {
  const target = event.target;
  const editing = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement || target?.isContentEditable;
  if (event.altKey && !event.ctrlKey && !event.metaKey && /^[1-9]$/.test(event.key)) {
    event.preventDefault();
    const button = document.querySelectorAll(".nav-item[data-view]")[Number(event.key) - 1];
    if (button && !button.disabled) activateView(button.dataset.view, { focusHeading: true });
  } else if (event.key === "/" && !editing && state.view === "shots") {
    event.preventDefault();
    els.shotSearch.focus();
  }
});
document.addEventListener("click", (event) => {
  const localAi = event.target.closest("[data-local-ai-action]");
  if (localAi) {
    localAiAction(localAi.dataset.localAiAction).catch(handleError);
    return;
  }
  const button = event.target.closest("[data-context-action]");
  if (button) contextualHandoff(button).catch(handleError);
});
els.generateShotList.addEventListener("click", (event) => {
  const copy = event.target.closest("[data-workbench-copy]");
  const confirmDestination = event.target.closest("[data-workbench-confirm]");
  const importButton = event.target.closest("[data-workbench-import]");
  const uploadButton = event.target.closest("[data-workbench-upload]");
  const view = event.target.closest("[data-workbench-view]");
  if (copy) copyWorkbenchValue(copy.dataset.workbenchCopy, copy.dataset.shot, copy.dataset.attempt).catch(handleError);
  else if (confirmDestination) confirmWorkbenchDestination(Number(confirmDestination.dataset.workbenchConfirm)).catch(handleError);
  else if (importButton) importWorkbenchAttempt(Number(importButton.dataset.workbenchImport), Number(importButton.dataset.attempt)).catch(handleError);
  else if (uploadButton) uploadWorkbenchAttempt(Number(uploadButton.dataset.workbenchUpload), Number(uploadButton.dataset.attempt)).catch(handleError);
  else if (view) activateWorkbenchView(view);
});
[els.generateSummary, els.generateNextAction, els.generateProviderCard, els.generateInboxCard, els.generatePostList].forEach((container) => {
  container.addEventListener("click", (event) => {
    const preset = event.target.closest("[data-manual-provider-preset]");
    const copy = event.target.closest("[data-workbench-copy]");
    const refresh = event.target.closest("[data-workbench-refresh]");
    const view = event.target.closest("[data-workbench-view]");
    if (preset) configureManualFallback(preset.dataset.manualProviderPreset);
    else if (copy) copyWorkbenchValue(copy.dataset.workbenchCopy, copy.dataset.shot, copy.dataset.attempt).catch(handleError);
    else if (refresh) refreshWorkbench().catch(handleError);
    else if (view) activateWorkbenchView(view);
  });
});
els.localGenerationActions?.addEventListener("click", (event) => {
  if (event.target.closest("[data-local-generation-resume]")) resumeLocalGeneration().catch(handleError);
});
els.generateProviderCard.addEventListener("change", (event) => {
  if (event.target.id === "workbench-provider-select") {
    refreshWorkbench(event.target.value).catch(handleError);
  }
});
els.shotsGrid.addEventListener("click", (event) => {
  const pageMore = event.target.closest("[data-candidate-page-more]");
  const candidate = event.target.closest("[data-candidate]");
  const candidateReview = event.target.closest("[data-candidate-review]");
  const nativeAudio = event.target.closest("[data-native-audio-accept]");
  const rights = event.target.closest("[data-rights-stage]");
  const prepare = event.target.closest("[data-prepare-role]");
  const saveReview = event.target.closest("[data-save-shot-review]");
  const saveNegative = event.target.closest("[data-save-negative]");
  const createCreative = event.target.closest("[data-create-creative-attempt]");
  const transitionCreative = event.target.closest("[data-transition-creative-attempt]");
  if (pageMore) showMoreCandidates(pageMore);
  else if (createCreative) createCreativeAttempt(createCreative).catch(handleError);
  else if (transitionCreative) transitionCreativeAttempt(transitionCreative).catch(handleError);
  else if (candidateReview) reviewCandidate(candidateReview).catch(handleError);
  else if (nativeAudio) acceptNativeAudio(nativeAudio).catch(handleError);
  else if (candidate) setCandidate(candidate.dataset.candidate, candidate.dataset.status).catch(handleError);
  else if (rights) confirmShotRights(rights.dataset.rightsStage, rights.dataset.shot).catch(handleError);
  else if (prepare) prepareShotMedia(prepare.dataset.prepareRole, prepare.dataset.shot).catch(handleError);
  else if (saveReview) saveShotReview(saveReview).catch(handleError);
  else if (saveNegative) saveShotNegativePrompt(saveNegative).catch(handleError);
});
els.shotsGrid.addEventListener("change", (event) => {
  const role = event.target.closest('[data-creative-field="output_role"]');
  if (role) creativeRoleChanged(role);
});
els.jobsList.addEventListener("click", (event) => {
  const approvalBatchButton = event.target.closest("[data-approval-batch-action]");
  const button = event.target.closest("[data-job-action]");
  if (approvalBatchButton) cancelApprovalBatch(approvalBatchButton.dataset.approvalBatch).catch(handleError);
  if (button) jobAction(button.dataset.job, button.dataset.jobAction).catch(handleError);
});
els.historyList.addEventListener("click", (event) => {
  const button = event.target.closest("[data-history]");
  if (button) restoreHistory(button.dataset.history).catch(handleError);
});
els.characterEditor.addEventListener("click", (event) => {
  const remove = event.target.closest("[data-remove-character]");
  const saveLock = event.target.closest("[data-character-lock]");
  const unlock = event.target.closest("[data-character-unlock]");
  if (remove) removeCharacter(Number(remove.dataset.removeCharacter));
  else if (saveLock) saveCharacterLock(saveLock.dataset.characterLock, saveLock.closest(".character-edit-card")).catch(handleError);
  else if (unlock) unlockCharacterLock(unlock.dataset.characterUnlock).catch(handleError);
});
[els.locationEditor, els.sceneEditor, els.propEditor].forEach((editor) => {
  editor.addEventListener("click", (event) => {
    const importButton = event.target.closest("[data-world-import]");
    const candidate = event.target.closest("[data-world-candidate]");
    if (importButton) importWorldReference(importButton.dataset.worldImport, importButton.dataset.worldId);
    else if (candidate) setCandidate(candidate.dataset.worldCandidate, candidate.dataset.status).catch(handleError);
  });
});
els.referenceGallery.addEventListener("click", (event) => {
  const button = event.target.closest("[data-reference-candidate]");
  if (!button) return;
  setCandidate(button.dataset.referenceCandidate, button.dataset.status)
    .then(() => renderCharacterEditor())
    .catch(handleError);
});
els.shotEditor.addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove-shot]");
  if (button) removeShot(Number(button.dataset.removeShot));
});
els.voiceLineEditor.addEventListener("click", (event) => {
  const prepare = event.target.closest("[data-prepare-audio-type]");
  const button = event.target.closest("[data-remove-voice]");
  if (prepare) prepareAudioMedia(prepare).catch(handleError);
  else if (button) removeVoiceLine(Number(button.dataset.removeVoice));
});
els.soundCueEditor.addEventListener("click", (event) => {
  const prepare = event.target.closest("[data-prepare-audio-type]");
  const button = event.target.closest("[data-remove-cue]");
  if (prepare) prepareAudioMedia(prepare).catch(handleError);
  else if (button) removeSoundCue(Number(button.dataset.removeCue));
});
els.editAudioCandidates.addEventListener("click", (event) => {
  const button = event.target.closest("[data-audio-candidate]");
  if (button) setCandidate(button.dataset.audioCandidate, button.dataset.status).catch(handleError);
});
els.reviewRequests.addEventListener("click", (event) => {
  const save = event.target.closest("[data-save-response]");
  const collect = event.target.closest("[data-collect-response]");
  if (save) saveReviewResponse(save.dataset.saveResponse).catch(handleError);
  if (collect) collectReviewResponse(collect.dataset.collectResponse).catch(handleError);
});
els.reviewOutputs.addEventListener("click", (event) => {
  const button = event.target.closest("[data-output-action]");
  if (button) actOnOutput(button.dataset.outputStage, button.dataset.outputId, button.dataset.outputAction).catch(handleError);
});
els.appliedBackups.addEventListener("click", (event) => {
  const button = event.target.closest("[data-applied-backup]");
  if (button) restoreAppliedBackup(button.dataset.appliedBackup).catch(handleError);
});

window.setInterval(() => {
  if (state.activeSlug && state.jobs.some((job) => !["succeeded", "failed", "cancelled", "interrupted"].includes(job.state))) {
    refreshActive().catch(handleError);
  }
}, 1200);

loadSession().then(() => Promise.all([refreshLocalAI(), loadProjects()])).catch(handleError);
