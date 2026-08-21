/* H3 Studio system-configuration UI.  Admin-only API endpoints are behind the
   same bearer token, so this file only needs to build forms and call fetch. */

(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const state = { users: [], providers: [], skills: [], markets: [],
                  operations: [], operationKey: null, operationScope: "global",
                  providerId: null, marketId: null, skillKey: null };

  async function getJSON(path) {
    const r = await fetch(path);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "请求失败");
    return d;
  }
  async function postJSON(path, body) {
    const r = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "请求失败");
    return d;
  }

  function buttons(html) {
    const box = document.createElement("div");
    box.className = "toolbar";
    box.innerHTML = html;
    return box;
  }

  function flash(id, text, ok = true) {
    const el = $(id);
    if (el) { el.textContent = text; el.className = "hint" + (ok ? "" : " err"); }
  }

  async function loadAll() {
    try {
      const isAdmin = H3Auth.user()?.role === "admin";
      const requests = [
        getJSON("/api/admin/providers"),
        getJSON("/api/admin/skills"),
        getJSON("/api/admin/markets"),
        getJSON("/api/admin/operations"),
      ];
      if (isAdmin) requests.unshift(getJSON("/api/admin/users"));
      const results = await Promise.all(requests);
      if (isAdmin) {
        state.users = results.shift().users || [];
      } else {
        state.users = [];
      }
      const [p, s, m, o] = results;
      state.providers = p.providers || [];
      state.skills = s.skills || [];
      state.markets = m.markets || [];
      state.operations = o.operations || [];
      renderUsers(); renderProviders(); renderSkills(); renderOperations(); renderMarkets();
    } catch (e) {
      flash("admin-users-info", e.message, false);
      flash("admin-provider-info", e.message, false);
      flash("admin-skill-info", e.message, false);
      flash("admin-operation-info", e.message, false);
      flash("admin-market-info", e.message, false);
    }
  }

  /* ------------------------------- users ------------------------------- */
  function renderUsers() {
    const pane = $("apane-users");
    pane.innerHTML = `
      <div class="admin-section">
        <h3>现有账户</h3>
        <div id="admin-users-list" class="admin-list"></div>
        <span id="admin-users-info" class="hint"></span>
      </div>
      <div class="admin-section">
        <h3>新建账户</h3>
        <div class="stack-form">
          <input id="new-username" placeholder="用户名（字母/数字/._-）">
          <input id="new-password" type="password" placeholder="密码（至少 4 位）">
          <input id="new-display" placeholder="显示名称（可选）">
          <select id="new-role"><option value="user">普通用户</option><option value="admin">管理员</option></select>
          <button id="new-user-save" class="accent-btn">创建账户</button>
        </div>
      </div>`;
    const list = $("admin-users-list");
    for (const u of state.users) {
      const row = document.createElement("div");
      row.className = "admin-row";
      row.innerHTML = `
        <div><b>${esc(u.display_name || u.username)}</b>
          <span class="hint">@${esc(u.username)} · ${u.role === "admin" ? "管理员" : "用户"}</span></div>
        <div class="toolbar">
          <button data-act="toggle" data-id="${u.id}" class="ghost-btn">${u.is_disabled ? "启用" : "停用"}</button>
          <button data-act="password" data-id="${u.id}" class="ghost-btn">重置密码</button>
          <button data-act="delete" data-id="${u.id}" class="ghost-btn">删除</button>
        </div>`;
      list.appendChild(row);
    }
    list.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const user = state.users.find((x) => x.id === id);
      try {
        if (btn.dataset.act === "toggle") {
          await postJSON("/api/admin/users/update", { id, is_disabled: !user.is_disabled });
        } else if (btn.dataset.act === "password") {
          const pwd = prompt(`为 @${user.username} 设置新密码（至少 4 位）：`);
          if (!pwd) return;
          await postJSON("/api/admin/users/password", { id, password: pwd });
        } else if (btn.dataset.act === "delete") {
          if (!confirm(`确定删除账户 @${user.username}？其生成记录仍会保留，但不再归属于该账户。`)) return;
          await postJSON("/api/admin/users/delete", { id });
        }
        flash("admin-users-info", "✅ 已更新");
        await loadAll();
      } catch (err) { flash("admin-users-info", "❌ " + err.message, false); }
    });
    $("new-user-save").addEventListener("click", async () => {
      try {
        await postJSON("/api/admin/users/create", {
          username: $("new-username").value,
          password: $("new-password").value,
          display_name: $("new-display").value,
          role: $("new-role").value,
        });
        $("new-username").value = $("new-password").value = $("new-display").value = "";
        await loadAll();
      } catch (err) { flash("admin-users-info", "❌ " + err.message, false); }
    });
  }

  /* ------------------------------ providers ---------------------------- */
  function providerForm(p) {
    $("provider-id").value = p?.id || "";
    $("provider-name").value = p?.name || "";
    $("provider-kind").value = p?.kind || "llm";
    $("provider-base").value = p?.base_url || "";
    $("provider-key").value = p?.api_key || "";
    $("provider-model").value = p?.model || "";
    $("provider-extra").value = JSON.stringify(p?.extra || {}, null, 2);
    $("provider-active").checked = p ? !!p.is_active : true;
    state.providerId = p?.id || null;
  }

  function renderProviders() {
    const pane = $("apane-providers");
    pane.innerHTML = `
      <div class="admin-section">
        <h3>AI 接口</h3>
        <div id="admin-provider-list" class="admin-list"></div>
      </div>
      <div class="admin-section">
        <h3>${state.providerId ? "编辑 Provider" : "新增 Provider"}</h3>
        <div class="stack-form">
          <input id="provider-id" type="hidden">
          <input id="provider-name" placeholder="名称，如 DeepSeek / GPT-Image">
          <select id="provider-kind"><option value="llm">LLM（提示词/剧本）</option><option value="image">图像生成</option></select>
          <input id="provider-base" placeholder="Base URL，如 https://api.deepseek.com/anthropic">
          <input id="provider-key" type="password" placeholder="API Key（留空表示不修改）">
          <input id="provider-model" placeholder="模型名，如 deepseek-v4-flash / gpt-image-2">
          <textarea id="provider-extra" rows="3" placeholder='{"timeout": 180}'></textarea>
          <label class="check-inline"><input id="provider-active" type="checkbox" checked> 设为当前启用</label>
          <button id="provider-save" class="accent-btn">保存 Provider</button>
          <span id="admin-provider-info" class="hint"></span>
        </div>
      </div>`;
    const list = $("admin-provider-list");
    const isAdmin = H3Auth.user()?.role === "admin";
    for (const p of state.providers) {
      const row = document.createElement("div");
      row.className = "admin-row";
      const readOnly = p.scope === "global" && !isAdmin;
      row.innerHTML = `
        <div><b>${esc(p.name)}</b> <span class="hint">${esc(p.kind)} · ${esc(p.model || "未填模型")}</span><br>
          <span class="hint">${esc(p.base_url || "未填 Base URL")} ${p.is_active ? "· 当前启用" : ""}${readOnly ? " · 全局默认（只读）" : ""}</span></div>
        <div class="toolbar">
          ${readOnly ? "" : `
            <button data-act="edit" data-id="${p.id}" class="ghost-btn">编辑</button>
            <button data-act="active" data-id="${p.id}" class="ghost-btn">启用</button>
            <button data-act="delete" data-id="${p.id}" class="ghost-btn">删除</button>`}
        </div>`;
      list.appendChild(row);
    }
    list.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const p = state.providers.find((x) => x.id === id);
      try {
        if (btn.dataset.act === "edit") providerForm(p);
        else if (btn.dataset.act === "active") {
          await postJSON("/api/admin/providers/active", { id, active: true });
          await loadAll();
        } else if (btn.dataset.act === "delete") {
          if (!confirm(`删除 Provider「${p.name}」？`)) return;
          await postJSON("/api/admin/providers/delete", { id });
          providerForm(null);
          await loadAll();
        }
      } catch (err) { flash("admin-provider-info", "❌ " + err.message, false); }
    });
    $("provider-save").addEventListener("click", async () => {
      try {
        let extra = {};
        try { extra = JSON.parse($("provider-extra").value || "{}"); } catch { throw new Error("extra 不是合法 JSON"); }
        await postJSON("/api/admin/providers/save", {
          id: state.providerId || undefined,
          name: $("provider-name").value,
          kind: $("provider-kind").value,
          base_url: $("provider-base").value,
          api_key: $("provider-key").value,
          model: $("provider-model").value,
          extra,
          is_active: $("provider-active").checked,
        });
        providerForm(null);
        await loadAll();
      } catch (err) { flash("admin-provider-info", "❌ " + err.message, false); }
    });
  }

  /* ------------------------------- skills ------------------------------ */
  function skillOptions(selected) {
    return state.skills.map((s) =>
      `<option value="${esc(s.skill_key)}" ${s.skill_key === selected ? "selected" : ""}>${esc(s.name)}（${esc(s.skill_key)}）</option>`).join("");
  }

  function fillSkill() {
    const s = state.skills.find((x) => x.skill_key === state.skillKey) || state.skills[0];
    if (!s) return;
    state.skillKey = s.skill_key;
    $("skill-name").value = s.name || "";
    $("skill-mode").value = s.mode || "";
    $("skill-system").value = s.system_prompt || "";
    $("skill-user").value = s.user_template || "";
    $("skill-guide").value = s.guide_text || "";
    $("skill-shared").value = s.shared_guide || "";
    $("skill-active").checked = !!s.is_active;
  }

  function renderSkills() {
    const pane = $("apane-skills");
    pane.innerHTML = `
      <div class="admin-section">
        <h3>Prompt / Skill 覆盖</h3>
        <p class="hint">留空的 system_prompt / user_template 表示沿用代码内置模板。可用 <code>\${guide}</code>、<code>\${user_prompt}</code> 等占位符。</p>
        <select id="skill-select">${skillOptions(state.skillKey)}</select>
        <div class="stack-form">
          <input id="skill-name" placeholder="显示名称">
          <input id="skill-mode" placeholder="模式（如 h3_prompt / drama_llm）">
          <label class="lbl">System Prompt（留空 = 内置）</label>
          <textarea id="skill-system" rows="8" class="mono"></textarea>
          <label class="lbl">User Template（留空 = 内置）</label>
          <textarea id="skill-user" rows="6" class="mono"></textarea>
          <label class="lbl">Guide 文本（可选，覆盖官方参考文档）</label>
          <textarea id="skill-guide" rows="8" class="mono"></textarea>
          <label class="lbl">Shared Format 文本（可选）</label>
          <textarea id="skill-shared" rows="6" class="mono"></textarea>
          <label class="check-inline"><input id="skill-active" type="checkbox" checked> 启用</label>
          <div class="toolbar">
            <button id="skill-save" class="accent-btn">保存覆盖</button>
            <button id="skill-reset" class="ghost-btn">恢复内置</button>
          </div>
          <span id="admin-skill-info" class="hint"></span>
        </div>
      </div>`;
    fillSkill();
    $("skill-select").addEventListener("change", () => {
      state.skillKey = $("skill-select").value;
      fillSkill();
    });
    $("skill-save").addEventListener("click", async () => {
      try {
        await postJSON("/api/admin/skills/save", {
          skill_key: state.skillKey,
          name: $("skill-name").value,
          mode: $("skill-mode").value,
          system_prompt: $("skill-system").value,
          user_template: $("skill-user").value,
          guide_text: $("skill-guide").value,
          shared_guide: $("skill-shared").value,
          source: "custom",
          is_active: $("skill-active").checked,
        });
        flash("admin-skill-info", "✅ 已保存");
        await loadAll();
      } catch (err) { flash("admin-skill-info", "❌ " + err.message, false); }
    });
    $("skill-reset").addEventListener("click", async () => {
      if (!confirm(`恢复 ${state.skillKey} 为内置模板？`)) return;
      try {
        await postJSON("/api/admin/skills/reset", { skill_key: state.skillKey });
        await loadAll();
      } catch (err) { flash("admin-skill-info", "❌ " + err.message, false); }
    });
  }

  /* ----------------------------- AI operations ------------------------- */
  function operationOptions(selected) {
    return state.operations.map((op) =>
      `<option value="${esc(op.key)}" ${op.key === selected ? "selected" : ""}>${esc(op.name)}（${esc(op.key)}）</option>`).join("");
  }

  function fillOperation() {
    const op = state.operations.find((x) => x.key === state.operationKey) || state.operations[0];
    if (!op) return;
    state.operationKey = op.key;
    $("operation-name").textContent = op.name || op.key;
    $("operation-desc").textContent = op.description || "";
    $("operation-group").textContent = op.group || "";
    $("operation-json").value = JSON.stringify(op.effective || op.defaults || {}, null, 2);
    const fields = $("operation-fields");
    fields.innerHTML = "";
    for (const [fieldKey, field] of Object.entries(op.fields || {})) {
      const row = document.createElement("div");
      row.className = "admin-row";
      row.innerHTML = `
        <div>
          <b>${esc(fieldKey)}</b>
          <span class="hint">${esc(field.type || "string")}</span><br>
          <span class="hint">${esc(field.help || "")}</span>
        </div>`;
      fields.appendChild(row);
    }
    const scopeBox = $("operation-scope-box");
    if (scopeBox) scopeBox.style.display = H3Auth.user()?.role === "admin" ? "" : "none";
  }

  function renderOperations() {
    const pane = $("apane-operations");
    const isAdmin = H3Auth.user()?.role === "admin";
    pane.innerHTML = `
      <div class="admin-section">
        <h3>AI 操作清单与运行参数</h3>
        <p class="hint">这里列出系统中所有会触发 AI 的功能，以及可覆盖的请求/运行参数。提示词正文仍在“提示词 / Skill”页维护。</p>
        <select id="operation-select">${operationOptions(state.operationKey)}</select>
        <div id="operation-scope-box" style="${isAdmin ? "" : "display:none"}">
          <label class="lbl-inline">生效范围</label>
          <select id="operation-scope">
            <option value="global" ${state.operationScope === "global" ? "selected" : ""}>全局默认（所有用户）</option>
            <option value="user" ${state.operationScope === "user" ? "selected" : ""}>仅当前用户</option>
          </select>
        </div>
        <div class="admin-row">
          <div>
            <b id="operation-name"></b> <span id="operation-group" class="hint"></span><br>
            <span id="operation-desc" class="hint"></span>
          </div>
        </div>
        <label class="lbl">字段说明</label>
        <div id="operation-fields" class="admin-list"></div>
        <label class="lbl">当前生效 JSON（可编辑）</label>
        <textarea id="operation-json" rows="14" class="mono"></textarea>
        <div class="toolbar">
          <button id="operation-save" class="accent-btn">保存覆盖</button>
          <button id="operation-reset" class="ghost-btn">恢复默认</button>
        </div>
        <span id="admin-operation-info" class="hint"></span>
      </div>`;
    fillOperation();
    $("operation-select").addEventListener("change", () => {
      state.operationKey = $("operation-select").value;
      fillOperation();
    });
    $("operation-scope")?.addEventListener("change", () => {
      state.operationScope = $("operation-scope").value;
    });
    $("operation-save").addEventListener("click", async () => {
      try {
        let config = {};
        try { config = JSON.parse($("operation-json").value || "{}"); } catch { throw new Error("配置不是合法 JSON"); }
        const scope = H3Auth.user()?.role === "admin" ? $("operation-scope").value : "user";
        await postJSON("/api/admin/operations/save", {
          operation_key: state.operationKey,
          config,
          scope,
        });
        flash("admin-operation-info", "✅ 已保存");
        await loadAll();
      } catch (err) { flash("admin-operation-info", "❌ " + err.message, false); }
    });
    $("operation-reset").addEventListener("click", async () => {
      if (!confirm(`恢复 ${state.operationKey} 为内置默认配置？`)) return;
      try {
        const scope = H3Auth.user()?.role === "admin" ? $("operation-scope").value : "user";
        await postJSON("/api/admin/operations/reset", {
          operation_key: state.operationKey,
          scope,
        });
        flash("admin-operation-info", "✅ 已恢复默认");
        await loadAll();
      } catch (err) { flash("admin-operation-info", "❌ " + err.message, false); }
    });
  }

  /* ------------------------------- markets ----------------------------- */
  function marketOptions(selected) {
    return state.markets.map((m) =>
      `<option value="${m.id}" ${String(m.id) === String(selected) ? "selected" : ""}>${esc(m.name)}</option>`).join("");
  }

  function fillMarket() {
    const m = state.markets.find((x) => String(x.id) === String(state.marketId)) || state.markets[0];
    if (!m) return;
    state.marketId = m.id;
    $("market-name").value = m.name || "";
    $("market-desc").value = m.description || "";
    $("market-res").value = m.default_resolution || "1152x640";
    $("market-enabled").checked = !!m.is_enabled;
    $("market-config").value = JSON.stringify(m.config || {}, null, 2);
  }

  function renderMarkets() {
    const pane = $("apane-markets");
    const isAdmin = H3Auth.user()?.role === "admin";
    pane.innerHTML = `
      <div class="admin-section">
        <h3>随机抽卡市场</h3>
        <p class="hint">config JSON 需包含 scenes / events / cameras / sounds / music 五类数组。</p>
        <select id="market-select">${marketOptions(state.marketId)}</select>
        <div class="stack-form">
          <input id="market-name" placeholder="市场名称">
          <input id="market-desc" placeholder="描述">
          <input id="market-res" placeholder="默认分辨率，如 1152x640">
          <label class="check-inline"><input id="market-enabled" type="checkbox" checked> 启用</label>
          <label class="lbl">Config JSON</label>
          <textarea id="market-config" rows="18" class="mono"></textarea>
          <div class="toolbar">
            <button id="market-save" class="accent-btn">保存市场</button>
            <button id="market-new" class="ghost-btn">新建空市场</button>
            <button id="market-delete" class="ghost-btn">删除当前市场</button>
          </div>
          <span id="admin-market-info" class="hint"></span>
        </div>
      </div>`;
    fillMarket();
    function applyReadonly() {
      const selected = state.markets.find((x) => String(x.id) === String(state.marketId));
      const readOnly = !!selected && selected.scope === "global" && !isAdmin;
      ["market-name", "market-desc", "market-res", "market-enabled", "market-config"].forEach((id) => {
        $(id).disabled = readOnly;
      });
      $("market-save").disabled = readOnly;
      $("market-delete").disabled = readOnly;
      $("market-new").disabled = false;
    }
    applyReadonly();
    $("market-select").addEventListener("change", () => {
      state.marketId = $("market-select").value;
      fillMarket();
      applyReadonly();
    });
    $("market-save").addEventListener("click", async () => {
      try {
        let config = {};
        try { config = JSON.parse($("market-config").value || "{}"); } catch { throw new Error("config 不是合法 JSON"); }
        await postJSON("/api/admin/markets/save", {
          id: state.marketId,
          name: $("market-name").value,
          description: $("market-desc").value,
          default_resolution: $("market-res").value,
          is_enabled: $("market-enabled").checked,
          config,
        });
        flash("admin-market-info", "✅ 已保存");
        await loadAll();
      } catch (err) { flash("admin-market-info", "❌ " + err.message, false); }
    });
    $("market-new").addEventListener("click", () => {
      state.marketId = null;
      $("market-name").value = "";
      $("market-desc").value = "";
      $("market-res").value = "1152x640";
      $("market-enabled").checked = true;
      $("market-config").value = JSON.stringify({
        scenes: [], events: [], cameras: [], sounds: [], music: [],
      }, null, 2);
      applyReadonly();
    });
    $("market-delete").addEventListener("click", async () => {
      if (!state.marketId) return;
      if (!confirm("删除当前市场？")) return;
      try {
        await postJSON("/api/admin/markets/delete", { id: Number(state.marketId) });
        state.marketId = null;
        await loadAll();
      } catch (err) { flash("admin-market-info", "❌ " + err.message, false); }
    });
  }

  document.querySelectorAll(".admin-tabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".admin-tabs button").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".apane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById("apane-" + btn.dataset.apane)?.classList.add("active");
    });
  });

  document.getElementById("admin-close")?.addEventListener("click", () =>
    document.getElementById("admin-modal")?.classList.add("hidden"));

  window.addEventListener("h3:admin-open", loadAll);
  window.addEventListener("h3:auth-change", loadAll);
  document.querySelector('[data-apane="users"]')?.classList.toggle(
    "hidden", H3Auth.user()?.role !== "admin");
  document.querySelector('.admin-tabs button[data-apane="users"]')?.classList.toggle(
    "hidden", H3Auth.user()?.role !== "admin");
})();
