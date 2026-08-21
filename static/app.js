/* MiniMax H3 Studio frontend */

const $ = (id) => document.getElementById(id);

const state = {
  tab: "t2v",
  t2v: { firstFrame: null, lastFrame: null },
  r2v: { images: [], videos: [] },   // {ref, name, note, useAudio?, url}
  currentJob: null,
  pollTimer: null,
  selectedHistoryJob: null,
  extensionPollTimer: null,
};

/* ---------------- health ---------------- */
async function checkHealth() {
  try {
    const r = await fetch("/health");
    const d = await r.json();
    const pc = $("pill-comfy");
    pc.textContent = d.comfyui ? "ComfyUI 已连接" : "ComfyUI 离线";
    pc.className = "pill " + (d.comfyui ? "ok" : "err");
    const pl = $("pill-llm");
    pl.textContent = d.llm ? `提示词优化 · ${d.llm_model}` : "LLM 未配置（模板模式）";
    pl.className = "pill " + (d.llm ? "ok" : "warn");
  } catch {
    $("pill-comfy").textContent = "后端离线";
    $("pill-comfy").className = "pill err";
  }
}

/* ---------------- tabs ---------------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tabpane").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    state.tab = btn.dataset.tab;
    document.body.dataset.tab = state.tab;
    $("tab-" + state.tab).classList.add("active");
  });
});

/* ---------------- upload helper ---------------- */
async function uploadFile(file) {
  const fd = new FormData();
  fd.append("image", file);
  fd.append("subfolder", "h3_frontend");
  fd.append("type", "input");
  fd.append("overwrite", "false");
  const r = await fetch("/api/upload", { method: "POST", body: fd });
  if (!r.ok) throw new Error((await r.json()).error || "上传失败");
  return r.json(); // {name, subfolder, ref}
}

/* ---------------- t2v keyframes ---------------- */
$("t2v-kf-toggle").addEventListener("click", () =>
  $("t2v-kf-panel").classList.toggle("hidden"));

function bindKeyframe(dropId, fileId, key) {
  const drop = $(dropId), input = $(fileId);
  drop.addEventListener("click", () => input.click());
  drop.addEventListener("dragover", (e) => e.preventDefault());
  drop.addEventListener("drop", (e) => {
    e.preventDefault();
    if (e.dataTransfer.files.length) handle(e.dataTransfer.files[0]);
  });
  input.addEventListener("change", () => input.files.length && handle(input.files[0]));

  async function handle(file) {
    try {
      const up = await uploadFile(file);
      state.t2v[key] = up.ref;
      drop.style.backgroundImage = `url(${URL.createObjectURL(file)})`;
      drop.classList.add("filled");
      drop.innerHTML = '<span class="kf-clear">✕ 移除</span>';
      drop.querySelector(".kf-clear").addEventListener("click", (e) => {
        e.stopPropagation();
        state.t2v[key] = null;
        drop.style.backgroundImage = "";
        drop.classList.remove("filled");
        drop.textContent = "点击或拖拽上传";
      });
    } catch (err) { alert(err.message); }
  }
}
bindKeyframe("t2v-first-drop", "t2v-first-file", "firstFrame");
bindKeyframe("t2v-last-drop", "t2v-last-file", "lastFrame");

/* ---------------- r2v reference images ---------------- */
$("r2v-add-image").addEventListener("click", () => $("r2v-image-file").click());
$("r2v-image-file").addEventListener("change", async (e) => {
  for (const f of [...e.target.files]) {
    if (state.r2v.images.length >= 9) { alert("参考图最多 9 张"); break; }
    await addRefImage(f);
  }
  e.target.value = "";
});

async function addRefImage(file) {
  try {
    const up = await uploadFile(file);
    state.r2v.images.push({
      ref: up.ref, name: file.name, note: "",
      url: URL.createObjectURL(file),
    });
    renderRefs();
  } catch (err) { alert(err.message); }
}

/* ---------------- r2v reference videos ---------------- */
$("r2v-add-video").addEventListener("click", () => $("r2v-video-file").click());
$("r2v-video-file").addEventListener("change", async (e) => {
  for (const f of [...e.target.files]) {
    if (state.r2v.videos.length >= 3) { alert("参考视频最多 3 段"); break; }
    try {
      const up = await uploadFile(f);
      state.r2v.videos.push({ ref: up.ref, name: f.name, note: "", useAudio: false,
                              url: URL.createObjectURL(f) });
      renderRefs();
    } catch (err) { alert(err.message); }
  }
  e.target.value = "";
});

function renderRefs() {
  // chips
  const chips = $("r2v-chips");
  chips.innerHTML = "";
  state.r2v.images.forEach((_, i) => {
    const c = document.createElement("span");
    c.className = "chip";
    c.textContent = `⟨Picture ${i + 1}⟩`;
    c.title = "点击插入 <Picture " + (i + 1) + ">";
    c.addEventListener("click", () => insertAtCursor($("r2v-raw"), `<Picture ${i + 1}>`));
    chips.appendChild(c);
  });
  state.r2v.videos.forEach((_, k) => {
    const c = document.createElement("span");
    c.className = "chip video";
    c.textContent = `⟨Video ${k + 1}⟩`;
    c.addEventListener("click", () => insertAtCursor($("r2v-raw"), `<Video ${k + 1}>`));
    chips.appendChild(c);
  });
  if (!state.r2v.images.length && !state.r2v.videos.length)
    chips.innerHTML = '<span class="hint">上传参考图 / 视频后，这里会出现可点击的引用标签</span>';

  // image cards
  const grid = $("r2v-images");
  grid.innerHTML = "";
  state.r2v.images.forEach((img, i) => {
    const card = document.createElement("div");
    card.className = "ref-card";
    card.innerHTML = `
      <span class="ref-tag">&lt;Picture ${i + 1}&gt;</span>
      <img class="ref-thumb" src="${img.url}">
      <input class="ref-note" type="text" placeholder="备注：如“女主小雨”" value="${escapeHtml(img.note)}">
      <div class="ref-actions">
        <button class="ghost-btn cite-btn">引用</button>
        <button class="ghost-btn ref-del">删除</button>
      </div>`;
    card.querySelector(".ref-note").addEventListener("input", (e) => (img.note = e.target.value));
    card.querySelector(".cite-btn").addEventListener("click", () =>
      insertAtCursor($("r2v-raw"), `<Picture ${i + 1}>`));
    card.querySelector(".ref-del").addEventListener("click", () => {
      state.r2v.images.splice(i, 1);
      renderRefs();
    });
    grid.appendChild(card);
  });

  // video cards
  const vgrid = $("r2v-videos");
  vgrid.innerHTML = "";
  state.r2v.videos.forEach((vid, k) => {
    const card = document.createElement("div");
    card.className = "ref-card";
    card.innerHTML = `
      <span class="ref-tag">&lt;Video ${k + 1}&gt;</span>
      <video class="ref-thumb" src="${vid.url}" muted></video>
      <input class="ref-note" type="text" placeholder="备注：如“运镜参考”" value="${escapeHtml(vid.note)}">
      <label class="ref-check"><input type="checkbox" ${vid.useAudio ? "checked" : ""}> 使用视频音轨</label>
      <div class="ref-actions">
        <button class="ghost-btn cite-btn">引用</button>
        <button class="ghost-btn ref-del">删除</button>
      </div>`;
    card.querySelector(".ref-note").addEventListener("input", (e) => (vid.note = e.target.value));
    card.querySelector('input[type=checkbox]').addEventListener("change", (e) => (vid.useAudio = e.target.checked));
    card.querySelector(".cite-btn").addEventListener("click", () =>
      insertAtCursor($("r2v-raw"), `<Video ${k + 1}>`));
    card.querySelector(".ref-del").addEventListener("click", () => {
      state.r2v.videos.splice(k, 1);
      renderRefs();
    });
    vgrid.appendChild(card);
  });
}

function insertAtCursor(textarea, text) {
  const start = textarea.selectionStart ?? textarea.value.length;
  const end = textarea.selectionEnd ?? textarea.value.length;
  const before = textarea.value.slice(0, start);
  const after = textarea.value.slice(end);
  const needSpace = before && !/[\s（(<【]$/.test(before);
  const insert = (needSpace ? " " : "") + text;
  textarea.value = before + insert + after;
  const pos = start + insert.length;
  textarea.setSelectionRange(pos, pos);
  textarea.focus();
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------------- duration display ---------------- */
$("param-duration").addEventListener("input", (e) => ($("dur-val").textContent = e.target.value));

/* ---------------- enhance ---------------- */
function currentMode() {
  if (state.tab === "r2v") return "r2v";
  if (state.t2v.firstFrame && state.t2v.lastFrame) return "fl2v";
  if (state.t2v.firstFrame) return "i2v";
  return "t2v";
}

async function doEnhance(prefix) {
  const raw = $(prefix + "-raw").value.trim();
  if (!raw) { alert("请先输入创意描述"); return; }
  const btn = $(prefix + "-enhance");
  const info = $(prefix + "-enhance-info");
  btn.disabled = true;
  btn.textContent = "⏳ 正在按官方规范改写…";
  info.textContent = "";
  try {
    const mode = currentMode();
    const payload = { mode, prompt: raw, duration: Number($("param-duration").value), extra: "" };
    if (prefix === "r2v") {
      payload.ref_images = state.r2v.images.map((x) => ({ name: x.name, note: x.note }));
      payload.ref_videos = state.r2v.videos.map((x) => ({ name: x.name, note: x.note, use_audio: x.useAudio }));
    } else if (mode === "i2v" || mode === "fl2v") {
      // keyframes become <Picture 1> / <Picture 2> for the rewrite
      payload.ref_images = [{ name: "first_frame", note: "首帧图（视频第一帧）" }];
      if (mode === "fl2v") payload.ref_images.push({ name: "last_frame", note: "尾帧图（视频最后一帧）" });
    }
    const r = await fetch("/api/enhance", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "改写失败");
    $(prefix + "-enhanced").value = d.enhanced;
    $(prefix + "-enhanced-wrap").classList.remove("hidden");
    info.textContent = d.engine === "llm"
      ? `✅ LLM 改写完成（${d.model}，${d.elapsed}s）`
      : `⚠️ ${d.notes}`;
  } catch (err) {
    info.textContent = "❌ " + err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = "✨ 优化提示词（官方 Skill）";
  }
}
$("t2v-enhance").addEventListener("click", () => doEnhance("t2v"));
$("r2v-enhance").addEventListener("click", () => doEnhance("r2v"));

$("random-start").addEventListener("click", async () => {
  const btn = $("random-start");
  const count = Number($("random-count").value);
  btn.disabled = true;
  $("random-info").textContent = `正在提交 ${count} 条随机提示词…`;
  try {
    const r = await fetch("/api/random-batch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        count,
        market_id: $("random-market").value || null,
        resolution: $("param-resolution").value,
        duration: Number($("param-duration").value),
        steps: Number($("param-steps").value),
      }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "随机任务提交失败");
    $("random-info").textContent = `✅ 已入队 ${d.jobs.length} 条；完整提示词在历史记录中。`;
    refreshHistory();
  } catch (err) {
    $("random-info").textContent = "❌ " + err.message;
  } finally {
    btn.disabled = false;
  }
});

/* ---------------- generate ---------------- */
$("btn-generate").addEventListener("click", async () => {
  const prefix = state.tab === "r2v" ? "r2v" : "t2v";
  const enhancedWrap = $(prefix + "-enhanced-wrap");
  const prompt = (!enhancedWrap.classList.contains("hidden") && $(prefix + "-enhanced").value.trim())
    ? $(prefix + "-enhanced").value.trim()
    : $(prefix + "-raw").value.trim();
  if (!prompt) { alert("请输入提示词（建议先点击“优化提示词”）"); return; }
  const usedEnhanced = !enhancedWrap.classList.contains("hidden") && $(prefix + "-enhanced").value.trim();
  if (!usedEnhanced) {
    if (!confirm("尚未使用“✨ 优化提示词”，将直接提交原始描述（效果可能较差）。继续吗？")) return;
  }

  const [w, h] = $("param-resolution").value.split("x").map(Number);
  const payload = {
    mode: currentMode(),
    prompt,
    width: w, height: h,
    duration: Number($("param-duration").value),
    steps: Number($("param-steps").value),
    seed: $("param-seed").value.trim() || "random",
  };
  if (state.tab === "t2v") {
    payload.first_frame = state.t2v.firstFrame;
    payload.last_frame = state.t2v.lastFrame;
  } else {
    if (!state.r2v.images.length && !state.r2v.videos.length) {
      alert("参考生视频模式请至少上传一张参考图或一段参考视频"); return;
    }
    payload.ref_images = state.r2v.images.map((x) => x.ref);
    payload.ref_videos = state.r2v.videos.map((x) => ({ file: x.ref, use_audio: x.useAudio }));
    payload.ref_image_size = $("r2v-ref-size").value;
  }

  const btn = $("btn-generate");
  btn.disabled = true;
  btn.textContent = "⏳ 提交中…";
  try {
    const r = await fetch("/api/generate", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "提交失败");
    startPolling(d.prompt_id);
  } catch (err) {
    alert("提交失败：" + err.message);
    btn.disabled = false;
    btn.textContent = "🎥 开始生成";
  }
});

/* ---------------- job polling ---------------- */
function startPolling(promptId) {
  state.currentJob = promptId;
  $("job-card").classList.remove("hidden");
  $("job-video-wrap").classList.add("hidden");
  $("job-error").classList.add("hidden");
  $("job-progress").style.width = "0%";
  $("btn-generate").textContent = "🎥 开始生成";

  if (state.pollTimer) clearInterval(state.pollTimer);
  const t0 = Date.now();
  const tick = async () => {
    try {
      const r = await fetch("/api/job?id=" + promptId);
      const d = await r.json();
      renderJob(d, t0);
      if (d.status === "done" || d.status === "error") {
        clearInterval(state.pollTimer);
        $("btn-generate").disabled = false;
        refreshHistory();
      }
    } catch { /* transient */ }
  };
  tick();
  state.pollTimer = setInterval(tick, 1500);
}

async function loadRandomMarkets() {
  try {
    const r = await fetch("/api/random/markets");
    const d = await r.json();
    const sel = $("random-market");
    const current = sel.value;
    sel.innerHTML = "";
    for (const m of (d.markets || []).filter((x) => x.is_enabled)) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = `${m.name} · ${m.default_resolution}`;
      opt.dataset.resolution = m.default_resolution;
      sel.appendChild(opt);
    }
    if (current) sel.value = current;
    if (sel.selectedIndex >= 0 && sel.options[sel.selectedIndex].dataset.resolution) {
      $("param-resolution").value = sel.options[sel.selectedIndex].dataset.resolution;
    }
  } catch { /* admin UI will show a meaningful error if needed */ }
}

$("random-market").addEventListener("change", (e) => {
  const opt = e.target.selectedOptions[0];
  if (opt?.dataset.resolution) $("param-resolution").value = opt.dataset.resolution;
});

const STATUS_TEXT = {
  queued: "排队中", running: "生成中", done: "✅ 完成", error: "❌ 失败", waiting: "等待中",
};

function renderJob(d, t0) {
  const pill = $("job-status");
  pill.textContent = STATUS_TEXT[d.status] || d.status;
  pill.className = "pill " + (d.status === "done" ? "ok" : d.status === "error" ? "err" : "warn");

  const elapsed = Math.round((Date.now() - t0) / 1000);
  let meta = `${d.mode || ""} · 已用时 ${elapsed}s`;
  if (d.queue_position) meta += ` · 队列第 ${d.queue_position} 位`;
  if (d.status === "running" && d.progress != null && d.progress_max)
    meta += ` · 采样 ${d.progress}/${d.progress_max}`;
  $("job-meta").textContent = meta;

  let pct = 0;
  if (d.status === "done") pct = 100;
  else if (d.status === "running" && d.progress != null && d.progress_max)
    pct = Math.min(96, Math.round((d.progress / d.progress_max) * 92));
  else if (d.status === "running") pct = 8;
  $("job-progress").style.width = pct + "%";

  if (d.video) {
    $("job-video-wrap").classList.remove("hidden");
    const v = $("job-video");
    if (v.dataset.src !== d.video.url) {
      v.src = d.video.url;
      v.dataset.src = d.video.url;
      $("job-download").href = d.video.url;
    }
  }
  if (d.error) {
    $("job-error").textContent = d.error;
    $("job-error").classList.remove("hidden");
  }
}

/* ---------------- history ---------------- */
async function refreshHistory() {
  try {
    const r = await fetch("/api/recent");
    const d = await r.json();
    const grid = $("history");
    const jobs = await Promise.all(d.jobs.map(async (j) => {
      const s = await (await fetch("/api/job?id=" + encodeURIComponent(j.id))).json();
      return { ...j, ...s };
    }));
    grid.innerHTML = "";
    if (!jobs.length) {
      grid.innerHTML = '<div class="hint">暂无记录</div>';
      return;
    }
    for (const j of jobs) {
      const el = document.createElement("div");
      el.className = "history-item";
      const visual = j.video
        ? `<video src="${j.video.url}" muted preload="metadata"></video>`
        : `<div class="history-placeholder">${escapeHtml(STATUS_TEXT[j.status] || "排队中")}</div>`;
      el.innerHTML = `
        ${visual}
        <div class="hi-meta">
          <div class="hi-prompt">${escapeHtml(j.title || j.prompt_short || "")}</div>
          <div>${escapeHtml(STATUS_TEXT[j.status] || "排队中")} · ${j.mode} · ${j.params.duration}s</div>
          <div class="hi-actions">
            <button class="hi-fork" type="button">Fork</button>
            <button class="hi-delete" type="button">删除</button>
          </div>
        </div>`;
      el.addEventListener("click", (e) => {
        if (e.target.closest("button")) return;
        state.selectedHistoryJob = j;
        $("job-card").classList.remove("hidden");
        $("job-status").textContent = STATUS_TEXT[j.status] || "排队中";
        $("job-status").className = "pill " + (j.status === "done" ? "ok" : j.status === "error" ? "err" : "warn");
        $("job-meta").textContent = `${j.title || ""} · ${j.mode} · ${j.params.duration}s`;
        $("job-progress").style.width = j.status === "done" ? "100%" : "0%";
        $("job-prompt").textContent = j.prompt || j.prompt_short || "";
        $("job-prompt-wrap").classList.remove("hidden");
        if (j.video) {
          $("job-video-wrap").classList.remove("hidden");
          const v = $("job-video");
          v.src = j.video.url; v.dataset.src = j.video.url;
          $("job-download").href = j.video.url;
        } else {
          $("job-video-wrap").classList.add("hidden");
        }
        $("extend-panel").classList.toggle("hidden", !j.video);
        $("extend-info").textContent = "";
        $("extend-result").classList.add("hidden");
        $("extend-storyboard").classList.add("hidden");
        window.scrollTo({ top: $("job-card").offsetTop - 80, behavior: "smooth" });
      });
      el.querySelector(".hi-fork").addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`Fork 这条「${j.title || j.prompt_short || j.id}」记录并重新生成？`)) return;
        try {
          const fr = await fetch("/api/job/fork", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: j.id }),
          });
          const fd = await fr.json();
          if (!fr.ok) throw new Error(fd.error || "Fork 失败");
          startPolling(fd.prompt_id);
          await refreshHistory();
        } catch (err) { alert("Fork 失败：" + err.message); }
      });
      el.querySelector(".hi-delete").addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`删除这条「${j.title || j.prompt_short || j.id}」记录？该操作只删除记录索引，不删除 ComfyUI 输出文件。`)) return;
        try {
          const dr = await fetch("/api/job/delete", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: j.id }),
          });
          const dd = await dr.json();
          if (!dr.ok) throw new Error(dd.error || "删除失败");
          await refreshHistory();
        } catch (err) { alert("删除失败：" + err.message); }
      });
      grid.appendChild(el);
    }
  } catch { /* ignore */ }
}

async function pollExtension(id) {
  try {
    const r = await fetch("/api/extension/status?id=" + encodeURIComponent(id));
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "无法读取续写进度");
    const done = d.segments.filter((s) => s.status === "done").length;
    const current = d.segments.find((s) => s.status === "running" || s.status === "queued");
    const shotList = $("extend-shots");
    shotList.innerHTML = "";
    for (const s of d.segments) {
      const card = document.createElement("div");
      card.className = "extend-shot";
      card.innerHTML = `<b>第 ${s.index} 段 · ${s.duration}s · ${escapeHtml(STATUS_TEXT[s.status] || s.status)}</b>`;
      if (s.direction) {
        const direction = document.createElement("div");
        direction.className = "hint";
        direction.textContent = "AI 分镜：" + s.direction;
        card.appendChild(direction);
      }
      if (s.prompt) {
        const pre = document.createElement("pre");
        pre.textContent = s.prompt;
        card.appendChild(pre);
      }
      shotList.appendChild(card);
    }
    $("extend-storyboard").classList.toggle("hidden", !d.segments.length);
    $("extend-info").textContent = d.status === "done"
      ? `✅ 已合成 ${d.requested_seconds} 秒成片`
      : d.status === "error" ? `❌ ${d.error || "生成失败"}`
      : `生成中：第 ${current?.index || done + 1}/${d.segments.length} 段（已完成 ${done} 段）`;
    if (d.final_url) {
      $("extend-result").classList.remove("hidden");
      $("extend-video").src = d.final_url;
      $("extend-download").href = d.final_url;
    }
    if (d.status === "done" || d.status === "error") {
      clearInterval(state.extensionPollTimer);
      state.extensionPollTimer = null;
      $("extend-start").disabled = false;
    }
  } catch (err) {
    $("extend-info").textContent = "❌ " + err.message;
    clearInterval(state.extensionPollTimer);
    state.extensionPollTimer = null;
    $("extend-start").disabled = false;
  }
}

$("extend-start").addEventListener("click", async () => {
  const j = state.selectedHistoryJob;
  if (!j?.video) return;
  const btn = $("extend-start");
  btn.disabled = true;
  $("extend-info").textContent = "AI 正在读取原片提示词并设计后续分镜…";
  try {
    const p = j.params || {};
    const r = await fetch("/api/extension/create", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        parent_id: j.id,
        seconds: Number($("extend-seconds").value),
        direction: $("extend-direction").value.trim(),
        width: p.width || 1152, height: p.height || 640, steps: p.steps || 20,
      }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "续写任务创建失败");
    $("extend-info").textContent = "已入队，正在生成第 1 段…";
    if (state.extensionPollTimer) clearInterval(state.extensionPollTimer);
    await pollExtension(d.id);
    if (state.extensionPollTimer === null && d.status !== "done" && d.status !== "error")
      state.extensionPollTimer = setInterval(() => pollExtension(d.id), 5000);
  } catch (err) {
    $("extend-info").textContent = "❌ " + err.message;
    btn.disabled = false;
  }
});

/* ---------------- init ---------------- */
checkHealth();
setInterval(checkHealth, 30000);
renderRefs();
loadRandomMarkets();
refreshHistory();
setInterval(refreshHistory, 30000);

window.addEventListener("h3:auth-change", () => {
  checkHealth();
  loadRandomMarkets();
  refreshHistory();
  if (window.dLoadProjects) dLoadProjects();
});
