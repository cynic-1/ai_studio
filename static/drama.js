/* MiniMax H3 Studio — 漫剧工坊 wizard (novel -> script -> assets -> shots -> compose) */

const D = { pid: null, meta: null, bible: null, script: null, shots: [],
            step: 1, maxStep: 1, poll: null, bootJob: null, pickFrame: null,
            uploadTarget: null, timingSummary: null, assetJob: null, assetPoll: null };

const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const splitReasonLabel = (r) => r === "duration_limit" ? "⏱ 时长上限续接"
  : r === "scene_change" ? "🎬 场景/机位切换" : "▶ 开场镜头";

async function dGet(path) {
  const r = await fetch(path);
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || "请求失败");
  return d;
}
async function dPost(path, body) {
  const r = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || "请求失败");
  return d;
}

/* ---------------- project list / load ---------------- */

const STAGE_STEP = { bible: 1, assets: 2, shots: 3, generating: 4, composed: 5 };

async function dLoadProjects() {
  const d = await dGet("/api/drama/list");
  const sel = $("d-project");
  sel.innerHTML = '<option value="">＋ 新建项目…</option>' +
    d.projects.map((p) => `<option value="${p.id}">${esc(p.title)} · ${esc(p.stage)}</option>`).join("");
  if (D.pid) sel.value = D.pid;
}

async function dOpenProject(pid) {
  D.pid = pid;
  $("d-fork").disabled = !pid;
  $("d-delete").disabled = !pid;
  const d = await dGet("/api/drama/project?id=" + pid);
  D.meta = d.meta; D.bible = d.bible; D.script = d.script; D.shots = d.shots;
  D.timingSummary = d.timing_summary || null;
  $("d-title").value = D.meta.title || "";
  $("d-style").value = D.meta.style_preset || "2d_comic";
  $("d-speech-cps").value = D.meta.timing?.speech_cps || 3.2;
  $("d-sub").checked = D.meta.compose?.subtitles !== false;
  $("d-burn").checked = D.meta.compose?.burn_in !== false;
  D.maxStep = STAGE_STEP[D.meta.stage] || 1;
  if (D.bible && D.bible.characters) renderBiblePreview();
  if (D.maxStep >= 2) renderAssets();
  if (D.maxStep >= 3 && D.shots.length) {
    renderShots();
    if (D.timingSummary?.legacy_unestimated) {
      $("d-plan-info").textContent = `⚠ ${D.timingSummary.legacy_unestimated} 个旧镜头尚未做容量估算，建议重新分镜`;
    }
    if (D.timingSummary?.legacy_script) {
      $("d-plan-info").textContent += "；旧剧本没有原子动作节拍，重新分镜可完整恢复对白，但无法恢复此前已丢失的原文叙事动作";
    }
  }
  if (D.maxStep >= 5) showFinalIfReady();
  gotoStep(Math.min(D.maxStep, 5));
  if (D.maxStep >= 4) startStatusPoll();
}

function gotoStep(n) {
  D.step = n;
  document.querySelectorAll("#d-steps li").forEach((li) => {
    const s = Number(li.dataset.step);
    li.classList.toggle("active", s === n);
    li.classList.toggle("done", s < n || (s <= D.maxStep && s !== n));
  });
  for (let i = 1; i <= 5; i++) $("d-stage-" + i).classList.toggle("hidden", i !== n);
}

document.querySelectorAll("#d-steps li").forEach((li) =>
  li.addEventListener("click", async () => {
    const s = Number(li.dataset.step);
    if (s <= D.maxStep) {
      gotoStep(s);
      if (s === 3 && D.pid && D.shots.length) {
        try {  // 回到分镜页时拉取最新生成状态，让视频/尾帧预览保持最新
          const d = await dGet("/api/drama/status?id=" + D.pid);
          D.shots = D.shots.map((old) => {
            const n = d.shots.find((x) => x.id === old.id);
            return n ? { ...old, ...n } : old;
          });
          renderShots();
        } catch { /* keep current */ }
      }
    }
  }));

$("d-project").addEventListener("change", async (e) => {
  if (e.target.value) await dOpenProject(e.target.value);
});
$("d-fork").addEventListener("click", async () => {
  if (!D.pid) return;
  if (!confirm(`复制项目「${D.meta?.title || D.pid}」为新的工作副本？`)) return;
  try {
    const d = await dPost("/api/drama/fork", { project_id: D.pid });
    await dLoadProjects();
    await dOpenProject(d.meta.id);
  } catch (e) { alert(e.message); }
});
$("d-delete").addEventListener("click", async () => {
  if (!D.pid) return;
  if (!confirm(`永久删除项目「${D.meta?.title || D.pid}」及本地文件？此操作不可恢复。`)) return;
  try {
    await dPost("/api/drama/delete", { project_id: D.pid });
    D.pid = null;
    $("d-fork").disabled = true;
    $("d-delete").disabled = true;
    await dLoadProjects();
    location.reload();
  } catch (e) { alert(e.message); }
});
$("d-style").addEventListener("change", (e) =>
  $("d-style-custom").classList.toggle("hidden", e.target.value !== "custom"));

/* ---------------- stage 1: bible ---------------- */

$("d-bible-btn").addEventListener("click", async () => {
  const novel = $("d-novel").value.trim();
  if (!novel) { alert("请先粘贴小说原文"); return; }
  const btn = $("d-bible-btn"), info = $("d-bible-info");
  btn.disabled = true; btn.textContent = "⏳ 正在拆解剧本…"; info.textContent = "";
  try {
    if (!D.pid) {
      const created = await dPost("/api/drama/create", {
        title: $("d-title").value.trim() || novel.slice(0, 12),
        style_preset: $("d-style").value,
        style_string: $("d-style").value === "custom" ? $("d-style-custom").value : "",
        speech_cps: Number($("d-speech-cps").value || 3.2),
      });
      D.pid = created.id;
      await dLoadProjects();
      $("d-project").value = D.pid;
    }
    const d = await dPost("/api/drama/bible", { project_id: D.pid, novel });
    D.bible = d.bible; D.script = d.script;
    D.meta = (await dGet("/api/drama/project?id=" + D.pid)).meta;
    D.maxStep = 2;
    renderBiblePreview(); renderAssets();
    gotoStep(2);
    info.textContent = "✅ 剧本完成";
    await dLoadProjects();
  } catch (e) {
    info.textContent = "❌ " + e.message;
  } finally {
    btn.disabled = false; btn.textContent = "📜 生成剧本（人物 / 场景 / 台词）";
  }
});

function renderBiblePreview() {
  const b = D.bible, s = D.script;
  if (!b || !b.characters) return;
  const el = $("d-bible-preview");
  el.classList.remove("hidden");
  el.innerHTML =
    `<b>风格</b>：${esc(b.style?.header || "")}<br>` +
    `<b>人物</b>：` + b.characters.map((c) => `${esc(c.name)}（${esc(c.appearance || "")}）`).join("、") + `<br>` +
    `<b>场景</b>：` + (b.locations || []).map((l) => esc(l.name)).join("、") + `<br>` +
    `<b>分场</b>：` + (s?.scenes || []).map((sc) =>
      `${esc(sc.summary || sc.id)}（台词 ${sc.dialogue?.length || 0} 句）`).join("；");
}

/* ---------------- stage 2: assets ---------------- */

function renderAssets() {
  const chars = $("d-chars"), locs = $("d-locs"), propsBox = $("d-props");
  chars.innerHTML = ""; locs.innerHTML = ""; propsBox.innerHTML = "";
  for (const c of D.bible.characters || []) {
    const card = document.createElement("div");
    card.className = "d-char-card";
    const imgPath = c.asset?.local || (c.asset?.file ? `assets/${c.id}.png` : "");
    card.innerHTML = `
      <img src="${imgPath ? `/api/drama/file?id=${D.pid}&path=${encodeURIComponent(imgPath)}` : ""}"
           style="${imgPath ? "" : "display:none"}" alt="">
      <div class="d-meta"><b>${esc(c.name)}</b><br>${esc(c.appearance || "")}<br>${esc(c.outfit || "")}
        ${c.personality ? `<br><span class="hint">🎭 ${esc(c.personality)}</span>` : ""}
        ${c.face_asset?.local ? `<br><span class="hint">脸</span><img src="/api/drama/file?id=${D.pid}&path=${encodeURIComponent(c.face_asset.local)}" style="width:64px;margin-top:4px;border-radius:6px" alt="脸">` : ""}
        ${c.outfit_asset?.local ? `<span class="hint"> 服装</span><img src="/api/drama/file?id=${D.pid}&path=${encodeURIComponent(c.outfit_asset.local)}" style="width:64px;margin-left:4px;margin-top:4px;border-radius:6px" alt="服装">` : ""}</div>
      <div class="toolbar">
        <button class="ghost-btn d-up" data-id="${c.id}" data-kind="char">⬆ 上传</button>
        <button class="ghost-btn d-ai" data-id="${c.id}" data-kind="char">🎨 AI 出图</button>
        <button class="ghost-btn d-ai" data-id="${c.id}" data-kind="char_face">👤 脸</button>
        <button class="ghost-btn d-ai" data-id="${c.id}" data-kind="char_outfit">👕 服装</button>
        ${c.face_asset?.file && c.outfit_asset?.file
          ? `<button class="ghost-btn d-fuse" data-id="${c.id}">🔀 融合定妆</button>` : ""}
        <button class="ghost-btn d-boot" data-id="${c.id}">✨ 视频抽帧</button>
      </div>`;
    chars.appendChild(card);
  }
  for (const l of D.bible.locations || []) {
    const card = document.createElement("div");
    card.className = "d-char-card";
    const imgPath = l.asset?.local || (l.asset?.file ? `assets/${l.id}.png` : "");
    card.innerHTML = `
      <img src="${imgPath ? `/api/drama/file?id=${D.pid}&path=${encodeURIComponent(imgPath)}` : ""}"
           style="${imgPath ? "" : "display:none"}" alt="">
      <div class="d-meta"><b>📍 ${esc(l.name)}</b><br>${esc(l.description || "")}</div>
      <div class="toolbar">
        <button class="ghost-btn d-up" data-id="${l.id}" data-kind="loc">⬆ 上传场景图（可选）</button>
        <button class="ghost-btn d-ai" data-id="${l.id}" data-kind="loc">🎨 AI 出图</button>
      </div>`;
    locs.appendChild(card);
  }
  for (const p of D.bible.props || []) {
    const card = document.createElement("div");
    card.className = "d-char-card";
    const imgPath = p.asset?.local || (p.asset?.file ? `assets/${p.id}.png` : "");
    card.innerHTML = `
      <img src="${imgPath ? `/api/drama/file?id=${D.pid}&path=${encodeURIComponent(imgPath)}` : ""}"
           style="${imgPath ? "" : "display:none"}" alt="">
      <div class="d-meta"><b>⚙️ ${esc(p.name)}</b><br>${esc(p.description || "")}</div>
      <div class="toolbar">
        <button class="ghost-btn d-up" data-id="${p.id}" data-kind="prop">⬆ 上传</button>
        <button class="ghost-btn d-ai" data-id="${p.id}" data-kind="prop">🎨 AI 出图</button>
      </div>`;
    propsBox.appendChild(card);
  }
}

document.addEventListener("click", async (e) => {
  const up = e.target.closest(".d-up");
  const boot = e.target.closest(".d-boot");
  const ai = e.target.closest(".d-ai");
  const fuse = e.target.closest(".d-fuse");
  const aiAll = e.target.closest("#d-ai-all");
  if (up) {
    D.uploadTarget = { kind: up.dataset.kind, id: up.dataset.id };
    $("d-file").click();
  }
  if (boot) await startBootstrap(boot.dataset.id);
  if (ai) await aiGen(ai.dataset.kind, ai.dataset.id);
  if (fuse) await fuseAsset(fuse.dataset.id);
  if (aiAll) await startAllAssets();
});

$("d-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f || !D.uploadTarget) return;
  const fd = new FormData();
  fd.append("project_id", D.pid);
  fd.append("kind", D.uploadTarget.kind);
  fd.append("target_id", D.uploadTarget.id);
  fd.append("file", f);
  try {
    const r = await fetch("/api/drama/asset/upload", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "上传失败");
    const pool = D.uploadTarget.kind === "char" ? D.bible.characters
      : D.uploadTarget.kind === "prop" ? D.bible.props : D.bible.locations;
    const entry = pool.find((x) => x.id === D.uploadTarget.id);
    entry.asset = { source: "upload", file: d.ref };
    renderAssets();
  } catch (err) { alert(err.message); }
  e.target.value = "";
});

async function startBootstrap(charId) {
  try {
    const variants = Number($("d-boot-variants")?.value || 1);
    const d = await dPost("/api/drama/asset/bootstrap", {
      project_id: D.pid, character_id: charId, variants,
    });
    D.bootJob = { ...d, charId };
    alert(`已开始生成人设短片（${d.variants} 个候选，每个约 1-3 分钟），完成后自动弹出选帧窗口。`);
    pollBootstrap();
  } catch (e) { alert(e.message); }
}

async function aiGen(kind, targetId) {
  const labels = { char: "人设图", char_face: "脸部", char_outfit: "服装",
                   loc: "场景图", prop: "道具图" };
  const label = labels[kind] || kind;
  if (!confirm(`用 gpt-image-2 生成${label}（${targetId}）？约 10-60 秒。`)) return;
  try {
    const d = await dPost("/api/drama/asset/generate", {
      project_id: D.pid, kind, target_id: targetId,
    });
    const proj = await dGet("/api/drama/project?id=" + D.pid);
    D.bible = proj.bible;
    renderAssets();
  } catch (e) { alert(e.message); }
}

async function startAllAssets() {
  const btn = $("d-ai-all"), info = $("d-ai-all-info");
  const force = $("d-ai-force")?.checked === true;
  if (!D.pid) { alert("请先创建或打开项目"); return; }
  btn.disabled = true;
  info.textContent = "⏳ 正在启动…";
  try {
    const d = await dPost("/api/drama/asset/generate_all", {
      project_id: D.pid,
      kinds: ["char", "loc", "prop"],
      force,
    });
    D.assetJob = d.job_id;
    info.textContent = "⏳ 排队中…";
    pollAllAssets();
  } catch (e) {
    info.textContent = "❌ " + e.message;
    btn.disabled = false;
  }
}

function pollAllAssets() {
  clearInterval(D.assetPoll);
  D.assetPoll = setInterval(async () => {
    if (!D.assetJob) { clearInterval(D.assetPoll); return; }
    try {
      const j = await dGet("/api/drama/asset/generate_all/status?job_id=" + D.assetJob);
      const info = $("d-ai-all-info");
      if (j.status === "not_found") {
        clearInterval(D.assetPoll);
        $("d-ai-all").disabled = false;
        info.textContent = "❌ 任务不存在";
        return;
      }
      if (j.status === "done" || j.status === "error") {
        clearInterval(D.assetPoll);
        $("d-ai-all").disabled = false;
        const errs = (j.results || []).filter((r) => r.status === "error");
        const proj = await dGet("/api/drama/project?id=" + D.pid);
        D.bible = proj.bible;
        renderAssets();
        info.textContent = j.status === "error"
          ? "❌ " + (j.error || "生成中断")
          : (errs.length
              ? `⚠️ 完成 ${j.done}/${j.total}，${errs.length} 项失败：${errs.map((e) => e.label).join("、")}`
              : `✅ 全部资产生成完成（${j.done}/${j.total}）`);
        if (errs.length) {
          info.textContent += "（失败详情见各卡片点击后的提示或浏览器控制台）";
        }
        return;
      }
      info.textContent = `⏳ ${j.done}/${j.total} · ${j.current || "准备中"}…`;
    } catch { /* transient; keep polling */ }
  }, 2000);
}

async function fuseAsset(charId) {
  const c = D.bible.characters.find((x) => x.id === charId);
  if (!c?.face_asset?.file || !c?.outfit_asset?.file) {
    alert("请先分别生成「脸」和「服装」再融合。");
    return;
  }
  try {
    const d = await dPost("/api/drama/asset/fusion", {
      project_id: D.pid, character_id: charId,
      face_ref: c.face_asset.file, outfit_ref: c.outfit_asset.file,
    });
    D.bootJob = { ...d, charId };
    alert("已开始融合定妆（H3 Ref2VA，约 1-3 分钟），完成后自动弹出选帧窗口。");
    pollBootstrap();
  } catch (e) { alert(e.message); }
}

function pollBootstrap() {
  const t = setInterval(async () => {
    try {
      const ids = D.bootJob.prompt_ids || [D.bootJob.prompt_id];
      const jobs = await Promise.all(ids.map((id) => dGet("/api/job?id=" + id)));
      const failed = jobs.find((j) => j.status === "error");
      if (failed) { clearInterval(t); alert("人设生成失败：" + (failed.error || "")); return; }
      if (jobs.every((j) => j.status === "done")) {
        clearInterval(t);
        const fr = await dGet(`/api/drama/asset/bootstrap/frames?id=${D.bootJob.job_id}`);
        openFrameModal(fr.frames);
      }
    } catch { /* keep polling */ }
  }, 3000);
}

function openFrameModal(frames) {
  D.pickFrame = null;
  const grid = $("d-modal-grid");
  grid.innerHTML = frames.map((f) =>
    `<img src="/api/drama/file?id=${D.pid}&path=assets/${encodeURIComponent(f)}" data-f="${f}">`).join("");
  $("d-modal-pick").disabled = true;
  $("d-modal").classList.remove("hidden");
  grid.querySelectorAll("img").forEach((img) => img.addEventListener("click", () => {
    grid.querySelectorAll("img").forEach((x) => x.classList.remove("sel"));
    img.classList.add("sel");
    D.pickFrame = img.dataset.f;
    $("d-modal-pick").disabled = false;
  }));
}

$("d-modal-close").addEventListener("click", () => $("d-modal").classList.add("hidden"));
$("d-modal-pick").addEventListener("click", async () => {
  if (!D.pickFrame) return;
  try {
    const d = await dPost("/api/drama/asset/bootstrap/pick",
      { job_id: D.bootJob.job_id, frame: D.pickFrame });
    const ch = D.bible.characters.find((c) => c.id === D.bootJob.charId);
    ch.asset = { source: "bootstrap", file: d.ref };
    $("d-modal").classList.add("hidden");
    renderAssets();
  } catch (e) { alert(e.message); }
});

$("d-to-3").addEventListener("click", () => { if (D.pid) gotoStep(3); });

/* ---------------- stage 3: shots ---------------- */

$("d-plan-btn").addEventListener("click", async () => {
  const btn = $("d-plan-btn"), info = $("d-plan-info");
  if (D.shots.length && !confirm("重新分镜会归档当前分镜并建立一套新的镜头计划；已有视频和成片文件会保留。继续吗？")) return;
  btn.disabled = true; info.textContent = "⏳ 正在分镜…";
  try {
    const d = await dPost("/api/drama/shots/plan", {
      project_id: D.pid, speech_cps: Number($("d-speech-cps").value || 3.2),
    });
    D.shots = d.shots;
    D.timingSummary = d.summary;
    D.meta = (await dGet("/api/drama/project?id=" + D.pid)).meta;
    D.maxStep = Math.max(D.maxStep, 4);
    renderShots();
    const audit = d.audit || {};
    info.textContent = `✅ ${D.shots.length} 个镜头` +
      (audit.ok === false ? `，⚠ ${audit.issues?.length || 0} 项待检查` : "，校验通过");
    if (audit.ok === false) {
      const list = (audit.issues || []).slice(0, 6).join("；");
      info.textContent += `（${list}）`;
    }
  } catch (e) {
    info.textContent = "❌ " + e.message;
  } finally {
    btn.disabled = false; btn.textContent = "🎬 生成分镜";
  }
});

function charName(id) { return D.bible?.characters?.find((c) => c.id === id)?.name || id; }

function refRoleZh(role) {
  if (!role) return "未知";
  if (role.startsWith("character:")) {
    const cid = role.slice("character:".length);
    return `人物·${charName(cid)}`;
  }
  if (role.startsWith("prop:")) {
    const pid = role.slice("prop:".length);
    const p = D.bible?.props?.find((x) => x.id === pid);
    return `道具·${p?.name || pid}`;
  }
  if (role.startsWith("location:")) {
    const lid = role.slice("location:".length);
    const l = D.bible?.locations?.find((x) => x.id === lid);
    return `场景·${l?.name || lid}`;
  }
  if (role === "continuity") return "连续性·上一镜尾帧";
  if (role === "anchor") return "关键帧锚点";
  return role;
}

function refSourceZh(src) {
  return { registered: "登记", cast_position: "场景事实", text_match: "文本提及",
           anchor: "关键帧", continuity: "连续性" }[src] || src || "";
}

function shotGenInfo(s) {
  const refs = (s.ref_pictures || []).map((r) => {
    const tag = refSourceZh(r.source);
    return refRoleZh(r.role) + (tag ? `〔${tag}〕` : "");
  }).join("、");
  const kfs = (s.keyframes || []).length;
  const firstLast = s.first_last_frame || "none";
  const modeZh = { r2v: "Ref2VA 参考生视频", t2v: "T2VA 文生视频",
                   i2v: "I2VA 图生视频（首帧）", fl2v: "FL2VA 首尾帧" }[s.mode || "r2v"] || (s.mode || "r2v");
  let out = `模式：${modeZh}`;
  out += firstLast === "none" ? " · 首尾帧：未使用" : ` · 首尾帧：${firstLast}`;
  if (kfs) out += ` · 关键帧锚点：${kfs} 张`;
  if (refs) out += `<br>参考图：${esc(refs)}`;
  return out;
}

function shotVideoHtml(s) {
  const localClip = `/api/drama/file?id=${D.pid}&path=${encodeURIComponent(`shots/${s.id}/clip.mp4`)}`;
  const lastFrame = `/api/drama/file?id=${D.pid}&path=${encodeURIComponent(`shots/${s.id}/last_frame.png`)}`;
  if (s.output_video) {
    const view = `/view?filename=${encodeURIComponent(s.output_video.filename || "")}` +
      `&subfolder=${encodeURIComponent(s.output_video.subfolder || "")}` +
      `&type=${encodeURIComponent(s.output_video.type || "output")}`;
    return `<div class="shot-video">
      <video controls preload="metadata" src="${localClip}"></video>
      <div class="vid-toolbar"><span>${esc(s.status)}${s.actual_duration ? ` · ${Number(s.actual_duration).toFixed(1)}s` : ""}</span>
        <a href="${view}" target="_blank" rel="noopener">打开原片 ↗</a></div>
    </div>`;
  }
  if (s.last_frame) {
    return `<div class="shot-video">
      <img src="${lastFrame}" alt="尾帧预览">
      <div class="vid-toolbar"><span>${esc(s.status)} · 上一版尾帧</span></div>
    </div>`;
  }
  return `<div class="shot-video hint">（${esc(s.status)}，暂无视频预览）</div>`;
}

async function runSingleShot(sid) {
  const shot = D.shots.find((x) => x.id === sid);
  const label = shot ? `镜头 ${shot.index + 1}` : sid;
  if (!confirm(`仅生成「${label}」（${sid}）这一镜？其它镜头不受影响。`)) return;
  try {
    const d = await dPost("/api/drama/run", { project_id: D.pid, shot_ids: [sid] });
    if (d.shots) {
      D.shots = d.shots; D.timingSummary = d.summary;
      if (d.repair?.changed) renderShots();
    }
    startStatusPoll();
    alert(`已提交单镜生成：${d.status}。进度见「下一步：生成」页。`);
  } catch (e) { alert(e.message); }
}

function fmtDuration(seconds) {
  const n = Math.max(0, Number(seconds || 0));
  const m = Math.floor(n / 60), s = Math.round(n % 60);
  return m ? `${m}分${s}秒` : `${s}秒`;
}

function seatingSummary(seating) {
  if (!seating) return "（无车内座位信息）";
  if (typeof seating === "string") return esc(seating);
  if (typeof seating === "object") {
    const entries = Object.entries(seating)
      .map(([k, v]) => `${k}: ${v}`).join(" · ");
    return entries ? esc(entries) : "（无车内座位信息）";
  }
  return esc(String(seating));
}

function renderTimingSummary() {
  const el = $("d-plan-summary");
  const summary = D.timingSummary || {
    shot_count: D.shots.length,
    estimated_runtime: D.shots.reduce((n, s) => n + Number(s.effective_duration || s.duration || 0), 0),
    overloaded: D.shots.filter((s) => s.capacity?.status === "over").length,
    legacy_unestimated: D.shots.filter((s) => !s.capacity).length,
    duration_limit_splits: D.shots.filter((s) => s.split_reason === "duration_limit").length,
    scene_change_splits: D.shots.filter((s) => s.split_reason === "scene_change").length,
  };
  if (!D.shots.length) { el.classList.add("hidden"); return; }
  el.classList.remove("hidden");
  el.innerHTML = `预计 <b>${summary.shot_count}</b> 个镜头 · 整集约 <b>${fmtDuration(summary.estimated_runtime)}</b>` +
    (summary.duration_limit_splits ? ` · <b>${summary.duration_limit_splits}</b> 镜为时长上限续接` : "") +
    (summary.scene_change_splits ? ` · ${summary.scene_change_splits} 镜为场景/机位切换` : "") +
    (summary.overloaded ? ` · <span class="err">${summary.overloaded} 镜超载</span>` : " · 全部容量安全") +
    (summary.legacy_unestimated ? ` · ${summary.legacy_unestimated} 个旧镜头待重新估算` : "") +
    ((summary.warnings || []).includes("legacy_script_source_limited") ?
      " · ⚠ 旧剧本只能恢复对白与场景摘要，无法补回此前未保存的叙事动作" : "");
}

function renderShots() {
  const wrap = $("d-shots");
  wrap.innerHTML = "";
  renderTimingSummary();
  D.shots.forEach((s, i) => {
    const card = document.createElement("div");
    const timingStatus = s.capacity?.status || "unknown";
    card.className = `shot-card timing-${timingStatus}`;
    const cap = s.capacity || {};
    card.innerHTML = `
      <div class="shot-head">
        <b>#${i + 1} ${esc(s.id.slice(-3))}</b>
        <span class="pill">${esc(s.status)}</span>
        <span class="pill split-reason">${splitReasonLabel(s.split_reason)}</span>
        <span class="hint">${esc((s.character_ids || []).map(charName).join("、"))} · ${s.duration}s</span>
        <button type="button" class="ghost-btn d-rerun" data-sid="${s.id}"
          title="重置本镜并用最新设定重新生成">🔄 重新生成</button>
      </div>
      ${shotVideoHtml(s)}
      <div class="d-lines">💬 ` + ((s.dialogue || []).length
        ? s.dialogue.map((l) => `${esc(charName(l.speaker_id))}：${esc(l.text)}`).join("<br>💬 ")
        : "（无台词）") + `</div>
      <div class="shot-gen-info hint">${shotGenInfo(s)}</div>
      <details class="shot-edit">
        <summary>✏️ 编辑中文导演稿</summary>
        <div class="field">
          <textarea rows="16" class="mono d-prompt-zh" data-sid="${s.id}">${esc(s.prompt_zh || s.prompt || "（运行前构建）")}</textarea>
        </div>
        <div class="edit-actions">
          <input class="d-ai-instr" data-sid="${s.id}" placeholder="AI 调整方向，如：强化雨滴质感、镜头更慢">
          <button type="button" class="ghost-btn d-ai-adj" data-sid="${s.id}">🤖 AI 调整提示词</button>
          <button type="button" class="accent-btn d-save-regen" data-sid="${s.id}">💾 保存并重新生成本镜</button>
        </div>
        <div class="timing-meter ${timingStatus}">⏱ 所需 ${Number(s.estimated_duration || cap.required || 0).toFixed(1)}s
          · 分配 ${Number(s.duration || 0).toFixed(1)}s
          · 对白 ${Number(cap.dialogue_seconds || 0).toFixed(1)}s
          · 动作 ${Number(cap.action_seconds || 0).toFixed(1)}s
          ${timingStatus === "safe" ? "· ✓ 容量安全" : timingStatus === "over" ? "· ⚠ 超载" : "· 待重新估算"}</div>
        <details class="shot-advanced">
          <summary>高级参数（一般不用改）</summary>
          <div class="field">
            <label>动作（中文）</label>
            <textarea rows="2" data-sid="${s.id}" data-f="action">${esc(s.action)}</textarea>
          </div>
          <div class="field">
            <label>动作（英文，入提示词）</label>
            <textarea rows="2" data-sid="${s.id}" data-f="action_en">${esc(s.action_en)}</textarea>
          </div>
          <div class="field">
            <label>导演注记（英文）</label>
            <textarea rows="2" data-sid="${s.id}" data-f="director_notes">${esc(s.director_notes || "")}</textarea>
          </div>
          <div class="field">
            <label>视线 / 眼神（英文）</label>
            <input data-sid="${s.id}" data-f="eyelines" value="${esc(s.eyelines || "")}">
          </div>
          <div class="field">
            <label>座位状态（自动锁定）</label>
            <div class="hint">${seatingSummary(s.seating)}</div>
          </div>
          <div class="field">
            <label>镜头语言</label>
            <input data-sid="${s.id}" data-f="camera" value="${esc(s.camera)}">
          </div>
          <div class="field">
            <label>道具（id，逗号分隔）</label>
            <input data-sid="${s.id}" data-f="props" value="${esc((s.props || []).join(", "))}">
          </div>
          <div class="field">
            <label>时长（秒）</label>
            <input type="number" min="4" max="15" step="0.5" data-sid="${s.id}" data-f="duration" value="${s.duration}">
          </div>
          <div class="field">
            <label>关键帧锚点</label>
            <div class="toolbar">
              <input type="file" accept="image/*" class="d-kf" data-sid="${s.id}" style="display:none">
              <button type="button" class="ghost-btn d-kf-btn" data-sid="${s.id}">
                🎯 上传关键帧锚点（${(s.keyframes || []).length}）
              </button>
            </div>
          </div>
        </details>
      </details>
      `;
    wrap.appendChild(card);
  });
  wrap.querySelectorAll("[data-sid]").forEach((el) =>
    el.addEventListener("change", async () => {
      if (el.classList.contains("d-prompt-zh")) return;   // 中文提示词通过“保存并重新生成”提交
      const patch = {};
      if (el.dataset.f === "props") {
        patch.props = el.value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
      } else {
        patch[el.dataset.f] = el.dataset.f === "duration" ? Number(el.value) : el.value;
      }
      try {
        const d = await dPost("/api/drama/shots/edit",
          { project_id: D.pid, shot_id: el.dataset.sid, patch });
        D.shots = d.shots;
        D.timingSummary = d.summary;
        renderShots();
        if (d.repair?.changed) alert(`已按容量自动修复，当前内容拆为 ${d.repair.replacement_count} 个镜头。`);
      } catch (e) { alert(e.message); }
    }));
  wrap.querySelectorAll(".d-kf-btn").forEach((btn) =>
    btn.addEventListener("click", () => {
      const inp = wrap.querySelector(`.d-kf[data-sid="${btn.dataset.sid}"]`);
      if (inp) inp.click();
    }));
  wrap.querySelectorAll(".d-kf").forEach((inp) =>
    inp.addEventListener("change", async () => {
      const f = inp.files[0];
      if (!f) return;
      const fd = new FormData();
      fd.append("project_id", D.pid);
      fd.append("shot_id", inp.dataset.sid);
      fd.append("file", f);
      try {
        const r = await fetch("/api/drama/shots/keyframe", { method: "POST", body: fd });
        const d = await r.json();
        if (!r.ok) throw new Error(d.error || "上传失败");
        const shot = D.shots.find((x) => x.id === inp.dataset.sid);
        if (shot) shot.keyframes = d.keyframes;
        renderShots();
      } catch (err) { alert(err.message); }
      inp.value = "";
    }));
  wrap.querySelectorAll(".d-ai-adj").forEach((btn) =>
    btn.addEventListener("click", async () => {
      const sid = btn.dataset.sid;
      const instr = wrap.querySelector(`.d-ai-instr[data-sid="${sid}"]`)?.value || "";
      const original = btn.textContent;
      btn.disabled = true;
      btn.textContent = "⏳ 已排队…";
      try {
        const start = await dPost("/api/drama/shots/ai-adjust",
          { project_id: D.pid, shot_id: sid, instruction: instr });
        while (true) {
          const st = await dGet(`/api/drama/shots/ai-adjust/status?job_id=${encodeURIComponent(start.job_id)}`);
          if (st.status === "done") {
            const shot = D.shots.find((x) => x.id === sid);
            if (shot) shot.prompt_zh = st.prompt_zh;
            const ta = wrap.querySelector(`.d-prompt-zh[data-sid="${sid}"]`);
            if (ta) ta.value = st.prompt_zh;
            btn.textContent = "✅ 已完成";
            alert("AI 已调整中文提示词，请检查后点「保存并重新生成本镜」。");
            break;
          }
          if (st.status === "error") {
            btn.textContent = "⚠ 失败";
            alert(st.message || st.error || "AI 调整失败");
            break;
          }
          btn.textContent = `⏳ ${st.message || "处理中…"}`;
          await new Promise((r) => setTimeout(r, 1000));
        }
      } catch (e) { alert(e.message); }
      btn.disabled = false;
      btn.textContent = original;
    }));
  wrap.querySelectorAll(".d-single-run").forEach((btn) =>
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try { await runSingleShot(btn.dataset.sid); } catch (e) { alert(e.message); }
      btn.disabled = false;
    }));
  wrap.querySelectorAll(".d-rerun").forEach((btn) =>
    btn.addEventListener("click", async () => {
      const sid = btn.dataset.sid;
      const label = `镜头 ${(D.shots.find((x) => x.id === sid)?.index ?? 0) + 1} (${sid})`;
      if (!confirm(`确定重新生成「${label}」这一镜？会覆盖该镜旧结果，并使用最新 bible / 分镜设定重新构建提示词。`)) return;
      btn.disabled = true;
      try {
        const d = await dPost("/api/drama/shots/rerun", { project_id: D.pid, shot_id: sid });
        const shot = D.shots.find((x) => x.id === sid);
        if (shot) {
          shot.status = "pending";
          shot.error = null;
          shot.prompt = null;
          shot.prompt_id = null;
          shot.output_video = null;
        }
        startStatusPoll();
        alert(`已提交重新生成：${d.status}。可在「下一步：生成」页查看进度。`);
      } catch (e) { alert(e.message); }
      btn.disabled = false;
    }));
  wrap.querySelectorAll(".d-save-regen").forEach((btn) =>
    btn.addEventListener("click", async () => {
      const sid = btn.dataset.sid;
      const ta = wrap.querySelector(`.d-prompt-zh[data-sid="${sid}"]`);
      const zh = ta?.value || "";
      if (!confirm(`用当前中文提示词重写英文提示词并重新生成「${sid}」这一镜？`)) return;
      btn.disabled = true;
      try {
        const d = await dPost("/api/drama/shots/regenerate",
          { project_id: D.pid, shot_id: sid, prompt_zh: zh });
        const shot = D.shots.find((x) => x.id === sid);
        if (shot) { shot.prompt = d.prompt; shot.prompt_zh = d.prompt_zh; shot.status = "pending"; }
        alert(`已提交重跑：${d.status}。可在「下一步：生成」页查看进度。`);
      } catch (e) { alert(e.message); }
      btn.disabled = false;
    }));
}

$("d-to-4").addEventListener("click", () => { if (D.shots.length) gotoStep(4); });

/* ---------------- stage 4: run ---------------- */

$("d-run-btn").addEventListener("click", async () => {
  try {
    const d = await dPost("/api/drama/run", { project_id: D.pid });
    if (d.asset_warnings?.length) alert("提示：\n" + d.asset_warnings.join("\n"));
    if (d.shots) {
      D.shots = d.shots; D.timingSummary = d.summary;
      if (d.repair?.changed) renderShots();
    }
    startStatusPoll();
  } catch (e) { alert(e.message); }
});
$("d-run-force").addEventListener("click", async () => {
  if (!confirm("将把全部镜头重置为待生成并用当前提示词重新生成（旧的成片会被覆盖，已保留的尾帧会继续作为连续性参考）。继续吗？")) return;
  try {
    const d = await dPost("/api/drama/run", { project_id: D.pid, force: true });
    if (d.asset_warnings?.length) alert("提示：\n" + d.asset_warnings.join("\n"));
    if (d.shots) {
      D.shots = d.shots; D.timingSummary = d.summary;
      if (d.repair?.changed) renderShots();
    }
    startStatusPoll();
  } catch (e) { alert(e.message); }
});
$("d-stop-btn").addEventListener("click", async () => {
  await dPost("/api/drama/run/stop", { project_id: D.pid });
});

function startStatusPoll() {
  if (D.poll) clearInterval(D.poll);
  D.poll = setInterval(pollStatus, 1500);
  pollStatus();
}

async function pollStatus() {
  if (!D.pid) return;
  try {
    const d = await dGet("/api/drama/status?id=" + D.pid);
    D.shots = D.shots.map((s) => {
      const n = d.shots.find((x) => x.id === s.id);
      return n ? { ...s, ...n } : s;
    });
    D.timingSummary = d.summary || D.timingSummary;
    $("d-run-info").textContent = `已完成 ${d.done}/${d.total}` +
      (d.current ? ` · 正在生成 ${d.current}` : "");
    $("d-overall").style.width = d.total ? `${(d.done / d.total) * 100}%` : "0%";
    const rail = $("d-rail");
    rail.innerHTML = d.shots.map((s) => `
      <div class="rail-item">
        <span style="width:70px">${esc(s.id.slice(-3))} 号</span>
        <span class="pill ${s.status === "done" ? "ok" : s.status === "error" ? "err" : ""}">${esc(s.status)}</span>
        <div class="progress-track"><div class="progress-fill" style="width:${
          s.status === "done" ? 100 : (s.progress_max ? (s.progress / s.progress_max) * 100 : 0)}%"></div></div>
        <button class="ghost-btn d-single-run" data-sid="${s.id}" title="仅生成/重跑这一镜">▶ 单镜</button>
        <span class="hint">${esc(s.error || "")}</span>
      </div>`).join("");
    rail.querySelectorAll(".d-single-run").forEach((b) => b.addEventListener("click", async () => {
      await runSingleShot(b.dataset.sid);
    }));
    if (d.total && d.done === d.total) {
      D.maxStep = 5;
      gotoStep(5);
      clearInterval(D.poll); D.poll = null;
    }
  } catch { /* transient */ }
}

/* ---------------- stage 5: compose ---------------- */

$("d-compose-btn").addEventListener("click", async () => {
  const info = $("d-compose-info");
  info.textContent = "⏳ 合成中…";
  try {
    await dPost("/api/drama/compose", {
      project_id: D.pid,
      subtitles: $("d-sub").checked, burn_in: $("d-burn").checked,
    });
    const t = setInterval(async () => {
      const st = await dGet("/api/drama/compose/status?id=" + D.pid);
      if (st.status === "done") {
        clearInterval(t);
        info.textContent = "✅ 成片完成";
        showFinal(st);
      } else if (st.status === "error") {
        clearInterval(t);
        info.textContent = "❌ " + (st.error || "合成失败");
      }
    }, 2000);
  } catch (e) { info.textContent = "❌ " + e.message; }
});

function showFinal(st) {
  $("d-final-wrap").classList.remove("hidden");
  const url = `/api/drama/file?id=${D.pid}&path=final.mp4&t=${Date.now()}`;
  $("d-final").src = url;
  $("d-final-dl").href = url;
  if (st.srt) {
    $("d-srt-dl").classList.remove("hidden");
    $("d-srt-dl").href = `/api/drama/file?id=${D.pid}&path=final.srt`;
  }
}

async function showFinalIfReady() {
  if (D.meta?.stage === "composed") {
    try { showFinal({ srt: D.meta.compose?.subtitles ? "final.srt" : null }); } catch { }
  }
}

/* ---------------- init ---------------- */
dLoadProjects();

window.addEventListener("h3:auth-change", dLoadProjects);
