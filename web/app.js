/* Ai꼬쪼미 v4.0.0 웹 대시보드 (의존성 없음) */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = {
    token: localStorage.getItem("kkomi_token") || "",
    user: null,
    authMode: "login",
    chat: [],
    plans: [],
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  let toastTimer = null;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2600);
  }

  async function api(path, method, body, opts) {
    opts = opts || {};
    const headers = { "Content-Type": "application/json" };
    if (state.token && opts.auth !== false) headers["Authorization"] = "Bearer " + state.token;
    let resp;
    try {
      resp = await fetch(path, { method: method || "GET", headers, body: body ? JSON.stringify(body) : undefined });
    } catch (e) {
      return { ok: false, status: 0, data: { detail: "서버에 연결하지 못했습니다." } };
    }
    let data = {};
    try { data = await resp.json(); } catch (e) { data = {}; }
    if (resp.status === 401 && opts.auth !== false) {
      logout(false);
    }
    return { ok: resp.ok, status: resp.status, data };
  }

  function detailOf(res) {
    const d = res && res.data ? res.data.detail : "";
    if (typeof d === "string") return d;
    if (d) return JSON.stringify(d).slice(0, 200);
    return "요청을 처리하지 못했습니다 (" + (res ? res.status : "?") + ")";
  }

  // ---------------- 인증 ----------------
  function showLogin() {
    $("loginView").classList.remove("hidden");
    $("appView").classList.add("hidden");
    $("accountBox").classList.add("hidden");
  }

  function showApp() {
    $("loginView").classList.add("hidden");
    $("appView").classList.remove("hidden");
    $("accountBox").classList.remove("hidden");
    $("whoami").textContent = (state.user && (state.user.display_name || state.user.email)) || "";
    $("creditPill").textContent = "크레딧 " + ((state.user && state.user.credits) != null ? state.user.credits : "-");
    $("statusLine").textContent = "서버 연결됨 · v4.0.0";
    switchView("chat");
  }

  function logout(showToast) {
    state.token = "";
    state.user = null;
    localStorage.removeItem("kkomi_token");
    showLogin();
    if (showToast) toast("로그아웃했습니다.");
  }

  async function loadMe() {
    if (!state.token) { showLogin(); return; }
    const res = await api("/api/me");
    if (res.ok) {
      state.user = res.data;
      showApp();
    } else {
      logout(false);
    }
  }

  $("authTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-auth]");
    if (!btn) return;
    state.authMode = btn.dataset.auth;
    document.querySelectorAll("#authTabs .tab").forEach((b) => b.classList.toggle("active", b === btn));
    $("nameRow").classList.toggle("hidden", state.authMode !== "signup");
    $("authSubmit").textContent = state.authMode === "signup" ? "회원가입" : "로그인";
    $("authError").textContent = "";
  });

  $("authForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("authError").textContent = "";
    const email = $("authEmail").value.trim();
    const password = $("authPassword").value;
    const displayName = $("authName").value.trim();
    $("authSubmit").disabled = true;
    const path = state.authMode === "signup" ? "/api/auth/signup" : "/api/auth/login";
    const body = state.authMode === "signup" ? { email, password, display_name: displayName } : { email, password };
    const res = await api(path, "POST", body, { auth: false });
    $("authSubmit").disabled = false;
    if (!res.ok) {
      $("authError").textContent = detailOf(res);
      return;
    }
    state.token = res.data.access_token;
    state.user = res.data.user;
    localStorage.setItem("kkomi_token", state.token);
    toast(state.authMode === "signup" ? "가입이 완료되었습니다." : "로그인했습니다.");
    showApp();
  });

  $("logoutBtn").addEventListener("click", () => logout(true));

  // ---------------- 탭 전환 ----------------
  const loaders = {
    chat: () => {},
    agent: () => { loadSchedules(); },
    approvals: loadApprovals,
    memories: loadMemories,
    browser: refreshBrowserState,
    tasks: loadTasks,
  };

  function switchView(view) {
    document.querySelectorAll("#mainTabs .tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    document.querySelectorAll(".view").forEach((v) => v.classList.toggle("hidden", v.id !== "view-" + view));
    if (loaders[view]) loaders[view]();
  }

  $("mainTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-view]");
    if (btn) switchView(btn.dataset.view);
  });

  // ---------------- 채팅 ----------------
  function renderChat() {
    const log = $("chatLog");
    log.innerHTML = state.chat.map((m) => {
      const meta = m.meta ? '<span class="meta">' + esc(m.meta) + "</span>" : "";
      return '<div class="bubble ' + (m.role === "user" ? "user" : "assistant") + '">' + esc(m.text) + meta + "</div>";
    }).join("");
    log.scrollTop = log.scrollHeight;
  }

  $("chatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("chatInput");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    state.chat.push({ role: "user", text });
    renderChat();
    const history = state.chat.slice(-11, -1).map((m) => ({ role: m.role, text: m.text.slice(0, 2000) }));
    const pending = { role: "assistant", text: "생각 중…" };
    state.chat.push(pending);
    renderChat();
    const res = await api("/api/ai/generate", "POST", { prompt: text, history });
    state.chat.pop();
    if (res.ok) {
      state.chat.push({ role: "assistant", text: res.data.reply || "", meta: "크레딧 " + res.data.credits_left + " · 이번 답변 " + res.data.cost + "크레딧" });
      if (state.user && res.data.credits_left != null) {
        state.user.credits = res.data.credits_left;
        $("creditPill").textContent = "크레딧 " + res.data.credits_left;
      }
    } else {
      state.chat.push({ role: "assistant", text: "답변을 받지 못했어요: " + detailOf(res), meta: "" });
    }
    renderChat();
  });

  // ---------------- 에이전트 ----------------
  function renderPlan(plan) {
    if (!plan) return "";
    const steps = (plan.steps || []).map((s) => {
      const badge = s.status === "done" ? "done" : (s.status === "failed" || s.status === "denied" ? "fail" : "warn");
      const r = s.result || {};
      const note = r.summary || r.note || r.error || r.report || "";
      const art = r.artifact_id ? ' <button class="ghost small" data-art="' + esc(r.artifact_id) + '">결과물 보기</button>' : "";
      return '<div class="card"><div class="head"><span class="title">' + esc(s.idx + 1) + ". " + esc(s.title) + '</span><span class="badge ' + badge + '">' + esc(s.status) + (s.requires_approval ? " · 승인 필요" : "") + "</span></div>" +
        (note ? '<div class="detail">' + esc(String(note).slice(0, 600)) + "</div>" : "") + (art ? '<div class="actions">' + art + "</div>" : "") + "</div>";
    }).join("");
    return '<div class="card"><div class="head"><span class="title">' + esc(plan.goal) + '</span><span class="badge">' + esc(plan.status) + "</span></div>" +
      '<div class="detail">계획 ID: ' + esc(plan.id) + "</div></div>" + steps;
  }

  $("planForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const goal = $("planGoal").value.trim();
    if (!goal) return;
    $("planResult").innerHTML = '<p class="muted">계획을 만들고 실행하는 중…</p>';
    const res = await api("/api/agent/plans", "POST", { goal, auto_run: true, background: true });
    if (!res.ok) { $("planResult").innerHTML = '<p class="error">' + esc(detailOf(res)) + "</p>"; return; }
    $("planResult").innerHTML = renderPlan(res.data.plan);
    if (res.data.plan && res.data.plan.status === "awaiting_approval") toast("승인 대기 중 — 승인 대기함에서 확인하세요.");
    setTimeout(async () => {
      if (!res.data.plan) return;
      const fresh = await api("/api/agent/plans/" + encodeURIComponent(res.data.plan.id));
      if (fresh.ok) $("planResult").innerHTML = renderPlan(fresh.data.plan);
    }, 1200);
  });

  async function loadSchedules() {
    const res = await api("/api/agent/schedules");
    if (!res.ok) return;
    const items = res.data.schedules || [];
    $("scheduleList").innerHTML = items.length ? items.map((s) =>
      '<li><div class="grow"><b>' + esc(s.title) + "</b><br><small>" + esc(s.prompt) + " · " + esc(s.interval_minutes) + "분마다 · " + (s.enabled ? "켜짐" : "꺼짐") + "</small></div>" +
      '<button class="ghost" data-sched-toggle="' + esc(s.id) + '" data-enabled="' + (s.enabled ? "1" : "0") + '">' + (s.enabled ? "끄기" : "켜기") + "</button>" +
      '<button class="danger" data-sched-del="' + esc(s.id) + '">삭제</button></li>"
    ).join("") : '<li><div class="grow muted">등록된 예약 작업이 없습니다.</div></li>';
  }

  $("scheduleForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = $("schedTitle").value.trim();
    const prompt = $("schedPrompt").value.trim();
    const interval = parseInt($("schedMinutes").value, 10) || 1440;
    if (!title || !prompt) return;
    const res = await api("/api/agent/schedules", "POST", { title, prompt, interval_minutes: interval });
    if (!res.ok) { toast(detailOf(res)); return; }
    $("schedTitle").value = ""; $("schedPrompt").value = "";
    loadSchedules();
  });

  $("scheduleList").addEventListener("click", async (e) => {
    const t = e.target.closest("[data-sched-toggle]");
    const d = e.target.closest("[data-sched-del]");
    if (t) {
      await api("/api/agent/schedules/" + t.dataset.schedToggle, "PATCH", { enabled: t.dataset.enabled !== "1" });
      loadSchedules();
    } else if (d) {
      await api("/api/agent/schedules/" + d.dataset.schedDel, "DELETE");
      loadSchedules();
    }
  });

  // ---------------- 승인 ----------------
  async function loadApprovals() {
    const res = await api("/api/agent/approvals?status=all");
    if (!res.ok) return;
    const items = res.data.approvals || [];
    $("approvalList").innerHTML = items.length ? items.map((a) => {
      const isPending = a.status === "pending" || a.status === "later";
      const actions = isPending ? (
        '<div class="actions">' +
        '<button class="primary" data-decide="approve" data-scope="once" data-id="' + esc(a.id) + '">한 번만 승인</button>' +
        '<button class="ghost" data-decide="approve" data-scope="type" data-id="' + esc(a.id) + '">이 유형 허용</button>' +
        '<button class="ghost" data-decide="approve" data-scope="always" data-id="' + esc(a.id) + '">항상 허용</button>' +
        '<button class="danger" data-decide="deny" data-scope="once" data-id="' + esc(a.id) + '">거절</button>' +
        '<button class="ghost" data-decide="later" data-scope="once" data-id="' + esc(a.id) + '">나중에</button>' +
        "</div>") : "";
      const badge = a.status === "approved" ? "done" : a.status === "denied" ? "fail" : "warn";
      return '<div class="card"><div class="head"><span class="title">' + esc(a.title) + '</span><span class="badge ' + badge + '">' + esc(a.status) + "</span></div>" +
        '<div class="detail">유형: ' + esc(a.action_type) + " · " + esc(a.detail) + "</div>" + actions + "</div>";
    }).join("") : '<div class="card"><div class="detail">승인 요청이 없습니다.</div></div>';
  }

  $("approvalList").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-decide]");
    if (!btn) return;
    btn.disabled = true;
    const res = await api("/api/agent/approvals/" + btn.dataset.id + "/decide", "POST", { decision: btn.dataset.decide, scope: btn.dataset.scope });
    btn.disabled = false;
    if (!res.ok) { toast(detailOf(res)); return; }
    toast("승인 결과를 저장했습니다.");
    loadApprovals();
  });

  // ---------------- 기억 ----------------
  async function loadMemories() {
    const res = await api("/api/agent/memories");
    if (!res.ok) return;
    const items = res.data.memories || [];
    $("memoryList").innerHTML = items.length ? items.map((m) =>
      '<li><div class="grow">' + esc(m.text) + "<br><small>" + esc(m.created_at) + " · " + esc(m.source) + "</small></div>" +
      '<button class="ghost" data-mem-edit="' + esc(m.id) + '" data-text="' + esc(m.text) + '">수정</button>' +
      '<button class="danger" data-mem-del="' + esc(m.id) + '">삭제</button></li>'
    ).join("") : '<li><div class="grow muted">저장된 기억이 없습니다.</div></li>';
  }

  $("memoryForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = $("memoryInput").value.trim();
    if (!text) return;
    const res = await api("/api/agent/memories", "POST", { text });
    if (!res.ok) { toast(detailOf(res)); return; }
    $("memoryInput").value = "";
    loadMemories();
    toast("기억에 추가했습니다.");
  });

  $("memoryList").addEventListener("click", async (e) => {
    const ed = e.target.closest("[data-mem-edit]");
    const del = e.target.closest("[data-mem-del]");
    if (ed) {
      const next = window.prompt("기억 내용을 수정하세요", ed.dataset.text || "");
      if (next == null || !next.trim()) return;
      const res = await api("/api/agent/memories/" + ed.dataset.memEdit, "PATCH", { text: next.trim() });
      if (!res.ok) { toast(detailOf(res)); return; }
      loadMemories();
    } else if (del) {
      if (!window.confirm("이 기억을 삭제할까요?")) return;
      await api("/api/agent/memories/" + del.dataset.memDel, "DELETE");
      loadMemories();
    }
  });

  // ---------------- 브라우저 ----------------
  async function refreshBrowserState() {
    const res = await api("/api/agent/browser/screenshot");
    if (!res.ok) return;
    const st = res.data.state || {};
    $("browserState").textContent = st.active ? ("현재 페이지: " + (st.title || "") + " · " + (st.url || "") + (st.handoff ? " (사용자 인계 상태)" : "")) : "열린 브라우저 세션이 없습니다.";
    const shot = res.data.screenshot || {};
    $("browserShot").innerHTML = shot.base64 ? '<img alt="브라우저 화면" src="data:image/png;base64,' + shot.base64 + '">' : "";
  }

  async function browserAction(body) {
    $("browserResult").textContent = "실행 중…";
    const res = await api("/api/agent/browser/action", "POST", body);
    if (!res.ok) { $("browserResult").textContent = detailOf(res); return; }
    const d = res.data;
    if (d.ok === false) { $("browserResult").textContent = d.error || "실패했습니다."; return; }
    if (d.base64) {
      $("browserShot").innerHTML = '<img alt="브라우저 화면" src="data:image/png;base64,' + d.base64 + '">';
      $("browserResult").textContent = "스크린샷 " + d.width + "x" + d.height + " · " + (d.title || "") + " · " + (d.url || "");
    } else if (d.results) {
      $("browserResult").textContent = d.results.map((r, i) => (i + 1) + ". " + r.title + "\n   " + r.url + "\n   " + r.snippet).join("\n\n") || (d.note || "결과 없음");
      $("browserState").textContent = "현재 페이지: " + (d.title || "") + " · " + (d.url || "");
    } else if (d.text) {
      $("browserResult").textContent = d.text;
      $("browserState").textContent = "현재 페이지: " + (d.title || "") + " · " + (d.url || "");
    } else {
      $("browserResult").textContent = JSON.stringify(d, null, 2);
    }
  }

  $("gotoBtn").addEventListener("click", () => {
    const url = $("browserUrl").value.trim();
    if (url) browserAction({ action: "goto", url }).then(refreshBrowserState);
  });
  $("searchBtn").addEventListener("click", () => {
    const query = $("browserQuery").value.trim();
    if (query) browserAction({ action: "search", query, engine: "bing" });
  });
  $("shotBtn").addEventListener("click", () => browserAction({ action: "screenshot" }).then(refreshBrowserState));
  $("textBtn").addEventListener("click", () => browserAction({ action: "extract_text", max_chars: 6000 }));
  $("handoffBtn").addEventListener("click", async () => { await browserAction({ action: "handoff" }); refreshBrowserState(); });
  $("resumeBtn").addEventListener("click", async () => { await browserAction({ action: "resume" }); refreshBrowserState(); });

  // ---------------- 작업 이력 ----------------
  async function loadTasks() {
    const [plans, act] = await Promise.all([api("/api/agent/plans"), api("/api/agent/activity?limit=50")]);
    if (plans.ok) {
      state.plans = plans.data.plans || [];
      $("planList").innerHTML = state.plans.length ? state.plans.map((p) => {
        const badge = p.status === "done" ? "done" : (p.status === "failed" ? "fail" : "warn");
        return '<div class="card"><div class="head"><span class="title">' + esc(p.goal) + '</span><span class="badge ' + badge + '">' + esc(p.status) + "</span></div>" +
          '<div class="detail">' + esc(p.created_at) + ' · <button class="ghost" data-plan-view="' + esc(p.id) + '">자세히</button></div></div>';
      }).join("") : '<div class="card"><div class="detail">아직 만든 계획이 없습니다.</div></div>';
    }
    if (act.ok) {
      const items = act.data.activity || [];
      $("activityList").innerHTML = items.length ? items.map((a) =>
        '<li><div class="grow"><b>' + esc(a.title) + "</b><br><small>" + esc(a.detail) + "</small></div><small>" + esc(a.created_at) + "</small></li>"
      ).join("") : '<li><div class="grow muted">활동 기록이 없습니다.</div></li>';
    }
  }

  $("refreshPlans").addEventListener("click", loadTasks);

  $("planList").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-plan-view]");
    if (!btn) return;
    const res = await api("/api/agent/plans/" + btn.dataset.planView);
    if (res.ok) {
      switchView("agent");
      $("planResult").innerHTML = renderPlan(res.data.plan);
    }
  });

  document.addEventListener("click", async (e) => {
    const art = e.target.closest("[data-art]");
    if (!art) return;
    const res = await api("/api/agent/artifacts/" + art.dataset.art);
    if (!res.ok) { toast(detailOf(res)); return; }
    const a = res.data.artifact;
    switchView("browser");
    $("browserResult").textContent = "[" + a.title + "]\n\n" + String(a.content || "").slice(0, 12000);
  });

  // ---------------- 시작 ----------------
  loadMe();
})();
