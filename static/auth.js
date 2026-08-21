/* H3 Studio authentication bootstrap.
 *
 * It monkey-patches `fetch` so every existing API call automatically carries
 * the bearer token.  The login endpoint itself is intentionally excluded.
 */

(function () {
  const TOKEN_KEY = "h3_token";
  const rawFetch = window.fetch.bind(window);

  window.H3Auth = {
    token() { return localStorage.getItem(TOKEN_KEY) || ""; },
    user() {
      try { return JSON.parse(localStorage.getItem("h3_user") || "null"); }
      catch { return null; }
    },
    setSession(token, user) {
      localStorage.setItem(TOKEN_KEY, token);
      document.cookie = `h3_token=${encodeURIComponent(token)}; path=/; SameSite=Strict`;
      if (user) localStorage.setItem("h3_user", JSON.stringify(user));
    },
    clear() {
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem("h3_user");
      document.cookie = "h3_token=; path=/; max-age=0; SameSite=Strict";
    },
    isAuthPath(input) {
      const path = typeof input === "string" ? input : (input?.url || "");
      return /\/api\/auth\/(login|status)$/.test(path);
    },
    async refreshUI() {
      const label = document.getElementById("user-label");
      const loginBtn = document.getElementById("login-btn");
      const logoutBtn = document.getElementById("logout-btn");
      const adminBtn = document.getElementById("admin-btn");
      if (!label) return;
      if (!this.token()) {
        label.textContent = "未登录";
        loginBtn?.classList.remove("hidden");
        logoutBtn?.classList.add("hidden");
        adminBtn?.classList.add("hidden");
        return;
      }
      try {
        const r = await window.fetch("/api/auth/status");
        const d = await r.json();
        if (!d.authenticated || !d.user) {
          this.clear();
          label.textContent = "未登录";
          loginBtn?.classList.remove("hidden");
          logoutBtn?.classList.add("hidden");
          adminBtn?.classList.add("hidden");
          return;
        }
        this.setSession(this.token(), d.user);
        label.textContent = `${d.user.display_name || d.user.username}（${d.user.role === "admin" ? "管理员" : "用户"}）`;
        loginBtn?.classList.add("hidden");
        logoutBtn?.classList.remove("hidden");
        adminBtn?.classList.remove("hidden");
      } catch {
        label.textContent = "后端离线";
      }
    },
    showLogin() {
      document.getElementById("login-modal")?.classList.remove("hidden");
    },
    hideLogin() {
      document.getElementById("login-modal")?.classList.add("hidden");
    },
  };

  window.fetch = async function (input, init) {
    init = init || {};
    const headers = new Headers(init.headers || {});
    const token = H3Auth.token();
    if (token && !headers.has("Authorization")) {
      headers.set("Authorization", "Bearer " + token);
    }
    const res = await rawFetch(input, { ...init, headers });
    if (res.status === 401 && !H3Auth.isAuthPath(input)) {
      H3Auth.clear();
      H3Auth.showLogin();
    }
    return res;
  };
})();

document.addEventListener("DOMContentLoaded", () => {
  const loginBtn = document.getElementById("login-btn");
  const logoutBtn = document.getElementById("logout-btn");
  const adminBtn = document.getElementById("admin-btn");
  const close = document.getElementById("login-close");
  const form = document.getElementById("login-form");

  loginBtn?.addEventListener("click", () => H3Auth.showLogin());
  close?.addEventListener("click", () => H3Auth.hideLogin());
  logoutBtn?.addEventListener("click", async () => {
    try { await fetch("/api/auth/logout", { method: "POST" }); } catch {}
    H3Auth.clear();
    await H3Auth.refreshUI();
    location.reload();
  });
  adminBtn?.addEventListener("click", () => {
    document.getElementById("admin-modal")?.classList.remove("hidden");
    window.dispatchEvent(new CustomEvent("h3:admin-open"));
  });
  form?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const info = document.getElementById("login-info");
    const username = document.getElementById("login-username").value.trim();
    const password = document.getElementById("login-password").value;
    info.textContent = "登录中…";
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || "登录失败");
      H3Auth.setSession(d.token, d.user);
      H3Auth.hideLogin();
      await H3Auth.refreshUI();
      window.dispatchEvent(new CustomEvent("h3:auth-change"));
    } catch (err) {
      info.textContent = "❌ " + err.message;
    }
  });
  H3Auth.refreshUI();
});
