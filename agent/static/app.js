(function (global) {
  "use strict";

  const UI = global.AtlasUI;
  const Pages = global.AtlasPages;
  const esc = UI.escapeHtml;

  const state = {
    route: global.location.pathname || "/",
    routeQuery: {},
    online: navigator.onLine !== false,
    session: null,
    settings: null,
    dashboard: null,
    chats: [],
    activeChatId: null,
    activeChat: null,
    running: false,
    runningChatId: null,
    liveTokenUsage: null,
    chatSearch: "",
    pendingAttachments: [],
    tasks: null,
    taskFilter: "all",
    taskSort: "due_at",
    taskSearch: "",
    calendarStatus: null,
    calendars: [],
    events: null,
    calendarView: "month",
    calendarDate: new Date().toISOString(),
    calendarShowTasks: true,
    calendarFilterId: "",
    memory: null,
    memSearch: "",
    memKind: "",
    drawer: null, // { type: "task"|"new_task"|"event"|"new_event"|"memory"|"attention", data: ... }
    attention: { items: [], count: 0, approval_count: 0 },
    artifacts: null,
    artifactType: "",
    artifactSearch: "",
    sessionsList: [],
    commandPaletteOpen: false,
    commandQuery: "",
    commandResults: null,
    onboardingStep: 1,
    mobileMenuOpen: false,
    mobileChatListOpen: false,
    loading: {},
    errors: {},
  };

  function parseRoute() {
    state.route = global.location.pathname || "/";
    const params = new URLSearchParams(global.location.search || "");
    const q = {};
    params.forEach(function (v, k) { q[k] = v; });
    state.routeQuery = q;
  }

  async function apiJson(url, method, body) {
    const opts = {
      method: method || "GET",
      headers: {},
    };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(function () { return {}; });
    if (!res.ok) {
      throw new Error(data.error || "Request failed (" + res.status + ")");
    }
    return data;
  }

  function applyThemeSettings() {
    const app = (state.settings && state.settings.appearance) || {};
    const theme = app.theme || "system";
    const prefersDark = global.matchMedia && global.matchMedia("(prefers-color-scheme: dark)").matches;
    const effective = theme === "system" ? (prefersDark ? "dark" : "light") : theme;
    document.documentElement.setAttribute("data-theme", effective);
    document.documentElement.setAttribute("data-compact", app.compact_mode ? "true" : "false");
    document.documentElement.setAttribute("data-reduced-motion", app.reduced_motion ? "true" : "false");
  }

  function navigate(path) {
    if (path !== global.location.pathname + global.location.search) {
      global.history.pushState({}, "", path);
    }
    function openCommandPalette() {
    const root = document.getElementById("dialog-root");
    if (!root) return;
    root.innerHTML =
      '<div id="cmd-backdrop" class="cmd-backdrop" role="dialog" aria-modal="true" aria-label="Search Atlas">' +
      '  <div class="cmd-palette">' +
      '    <input id="cmd-input" class="cmd-input" type="search" placeholder="Search chats, tasks, events, memories, artifacts…" autocomplete="off" />' +
      '    <div id="cmd-results" class="cmd-results">' +
      '      <div class="cmd-group-label">Quick Navigation</div>' +
      [
        ["Home", "/home"],
        ["New Chat", "/chat"],
        ["Calendar", "/calendar"],
        ["Tasks", "/tasks"],
        ["Memory", "/memory"],
        ["Artifacts", "/artifacts"],
        ["Settings", "/settings"],
      ].map(function (item) {
        return '<div class="row-item" data-cmd-nav="' + item[1] + '"><div class="row-main"><div class="row-title">' + item[0] + "</div></div></div>";
      }).join("") +
      "    </div>" +
      "  </div>" +
      "</div>";

    const backdrop = document.getElementById("cmd-backdrop");
    const input = document.getElementById("cmd-input");
    const resultsEl = document.getElementById("cmd-results");
    input.focus();

    function close() { root.innerHTML = ""; }
    backdrop.addEventListener("click", function (ev) {
      if (ev.target === backdrop) close();
      const navItem = ev.target.closest("[data-cmd-nav]");
      if (navItem) {
        const dest = navItem.getAttribute("data-cmd-nav");
        close();
        navigate(dest);
      }
    });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") close();
    });
    let timer = null;
    input.addEventListener("input", function () {
      const q = input.value.trim();
      clearTimeout(timer);
      if (!q) return;
      timer = setTimeout(async function () {
        try {
          const data = await apiJson("/api/search?q=" + encodeURIComponent(q));
          const groups = data.groups || {};
          let html = "";
          Object.keys(groups).forEach(function (g) {
            const list = groups[g] || [];
            if (!list.length) return;
            html += '<div class="cmd-group-label">' + esc(g) + "</div>";
            html += list.map(function (r) {
              return '<div class="row-item" data-cmd-nav="' + esc(r.route) + '">' +
                '<div class="row-main"><div class="row-title">' + esc(r.title) + '</div>' +
                '<div class="row-meta"><span>' + esc(r.subtitle || "") + "</span></div></div></div>";
            }).join("");
          });
          resultsEl.innerHTML = html || '<div style="padding:16px;text-align:center;color:var(--muted);">No matching results</div>';
        } catch (_) {}
      }, 150);
    });
  }

  parseRoute();
    state.mobileMenuOpen = false;
    state.drawer = null;
    loadRouteData();
    render();
  }

  async function loadInitial() {
    try {
      const snap = await apiJson("/api/state");
      state.session = snap.session || { authenticated: true, user: { display_name: "Atlas User" } };
      state.settings = snap.settings || { appearance: { theme: "system" }, notifications: {}, privacy: {} };
      state.chats = snap.chats || [];
      state.running = !!snap.running;
      state.runningChatId = snap.running_chat_id || null;
      state.liveTokenUsage = snap.token_usage || null;
      applyThemeSettings();
    } catch (err) {
      UI.showToast(err.message, "err");
    }
    loadAttention();
    await loadRouteData();
    render();
  }

  async function loadAttention() {
    try {
      state.attention = await apiJson("/api/attention");
    } catch (_) {}
  }

  async function openArtifactPreview(artifactId) {
    try {
      const data = await apiJson("/api/artifacts/" + encodeURIComponent(artifactId) + "/preview");
      const root = document.getElementById("dialog-root");
      if (!root) return;
      const art = data.artifact || {};
      let body = "";
      if (data.preview_type === "spreadsheet") {
        const sheets = data.sheets || [];
        body = sheets.map(function (sh) {
          const rows = sh.rows || [];
          const head = rows.length ? "<tr>" + rows[0].map(function (c) { return "<th>" + esc(c) + "</th>"; }).join("") + "</tr>" : "";
          const rest = rows.slice(1).map(function (r) {
            return "<tr>" + r.map(function (c) { return "<td>" + esc(c) + "</td>"; }).join("") + "</tr>";
          }).join("");
          return '<div style="margin-bottom:12px;"><strong style="font-size:12.5px;">' + esc(sh.name) + '</strong>' +
            '<div class="preview-table-wrap"><table class="preview-table"><thead>' + head + "</thead><tbody>" + rest + "</tbody></table></div></div>";
        }).join("");
      } else if (data.preview_type === "pdf") {
        body = '<iframe src="' + esc(data.stream_url) + '" style="width:100%;height:62vh;border:1px solid var(--border);border-radius:8px;"></iframe>';
      } else if (data.preview_type === "image") {
        body = '<img src="' + esc(data.stream_url) + '" alt="' + esc(art.name) + '" style="max-width:100%;max-height:62vh;border-radius:8px;" />';
      } else if (data.preview_type === "text") {
        body = '<pre style="max-height:60vh;overflow:auto;background:var(--code-bg);color:var(--code-text);padding:12px;border-radius:8px;font-size:12px;">' + esc(data.content || "") + "</pre>";
      } else {
        body = '<p style="color:var(--text-2);">Preview is not available for this file type. Use Download below.</p>';
      }
      root.innerHTML =
        '<div class="modal-backdrop" role="dialog" aria-modal="true">' +
        '  <div class="modal-card" style="width:min(820px,94vw);">' +
        '    <div style="display:flex;justify-content:space-between;align-items:center;">' +
        '      <strong>' + esc(art.name || "Artifact Preview") + '</strong>' +
        '      <button id="prev-close" class="icon-btn" type="button" aria-label="Close preview">✕</button>' +
        '    </div>' +
        body +
        '    <div style="display:flex;justify-content:flex-end;gap:8px;">' +
        (art.download_url ? '<a class="btn btn-primary btn-sm" href="' + esc(art.download_url) + '" download>Download original</a>' : "") +
        '      <button id="prev-close-2" class="btn btn-ghost btn-sm" type="button">Close</button>' +
        '    </div>' +
        '  </div>' +
        '</div>';
      document.getElementById("prev-close").onclick = function () { root.innerHTML = ""; };
      document.getElementById("prev-close-2").onclick = function () { root.innerHTML = ""; };
    } catch (err) {
      UI.showToast(err.message, "err");
    }
  }

  async function loadRouteData() {
    const p = state.route;
    if (state.session && !state.session.authenticated && p !== "/login" && p !== "/signup" && p !== "/privacy") {
      return;
    }
    if (p === "/" || p === "/home") {
      state.loading.dashboard = true;
      state.errors.dashboard = null;
      render();
      try {
        const [dash, att] = await Promise.all([apiJson("/api/dashboard"), apiJson("/api/attention").catch(function () { return state.attention; })]);
        state.dashboard = dash;
        state.attention = att;
        state.calendarStatus = state.dashboard.calendar_status;
      } catch (err) {
        state.errors.dashboard = err.message;
      } finally {
        state.loading.dashboard = false;
        render();
      }
    } else if (p === "/chat" || p.startsWith("/chat/")) {
      const cid = p.startsWith("/chat/") ? p.slice(6) : null;
      if (cid && cid !== state.activeChatId) {
        state.activeChatId = cid;
        try {
          const d = await apiJson("/api/chats/" + encodeURIComponent(cid));
          state.activeChat = d.chat;
        } catch (err) {
          UI.showToast(err.message, "err");
        }
      } else if (!cid && !state.activeChat && state.chats.length) {
        state.activeChatId = state.chats[0].chat_id;
        try {
          const d = await apiJson("/api/chats/" + encodeURIComponent(state.activeChatId));
          state.activeChat = d.chat;
        } catch (_) {}
      }
    } else if (p === "/calendar") {
      state.loading.calendar = true;
      render();
      try {
        const [cals, evs, tsk] = await Promise.all([
          apiJson("/api/calendar/calendars"),
          apiJson("/api/calendar/events" + (state.calendarFilterId ? "?calendar_id=" + encodeURIComponent(state.calendarFilterId) : "")),
          apiJson("/api/tasks?filter=all").catch(function () { return { tasks: state.tasks || [] }; }),
        ]);
        state.calendars = cals.calendars || [];
        state.events = evs.events || [];
        state.tasks = tsk.tasks || state.tasks || [];
        state.calendarStatus = evs.status || state.calendarStatus;
      } catch (err) {
        UI.showToast(err.message, "err");
      } finally {
        state.loading.calendar = false;
        render();
      }
    } else if (p === "/tasks" || p.startsWith("/tasks/")) {
      state.loading.tasks = true;
      render();
      try {
        const qs = new URLSearchParams({
          filter: state.taskFilter || "all",
          sort: state.taskSort || "due_at",
          q: state.taskSearch || "",
        });
        const d = await apiJson("/api/tasks?" + qs.toString());
        state.tasks = d.tasks || [];
        if (p.startsWith("/tasks/")) {
          const tid = p.slice(7);
          const found = state.tasks.find(function (t) { return t.id === tid; });
          if (found) state.drawer = { type: "task", data: found };
        }
      } catch (err) {
        UI.showToast(err.message, "err");
      } finally {
        state.loading.tasks = false;
        render();
      }
    } else if (p === "/memory") {
      state.loading.memory = true;
      render();
      try {
        const qs = new URLSearchParams();
        if (state.memSearch) qs.set("q", state.memSearch);
        if (state.memKind) qs.set("context_kind", state.memKind);
        state.memory = await apiJson("/api/memory?" + qs.toString());
      } catch (err) {
        UI.showToast(err.message, "err");
      } finally {
        state.loading.memory = false;
        render();
      }
    } else if (p === "/artifacts" || p.startsWith("/artifacts/")) {
      state.loading.artifacts = true;
      render();
      try {
        const qs = new URLSearchParams();
        if (state.artifactType) qs.set("type", state.artifactType);
        if (state.artifactSearch) qs.set("q", state.artifactSearch);
        const d = await apiJson("/api/artifacts?" + qs.toString());
        state.artifacts = d.artifacts || [];
        if (p.startsWith("/artifacts/")) {
          openArtifactPreview(p.slice(11));
        }
      } catch (err) {
        UI.showToast(err.message, "err");
      } finally {
        state.loading.artifacts = false;
        render();
      }
    } else if (p.startsWith("/settings")) {
      try {
        const [setRes, calStatusRes, calsRes, memRes, sessRes] = await Promise.all([
          apiJson("/api/settings"),
          apiJson("/api/integrations/google/status"),
          apiJson("/api/calendar/calendars"),
          apiJson("/api/memory?limit=1"),
          apiJson("/api/auth/sessions").catch(function () { return { sessions: [] }; }),
        ]);
        state.settings = setRes.settings;
        state.calendarStatus = calStatusRes;
        state.calendars = calsRes.calendars || [];
        state.memory = memRes;
        state.sessionsList = sessRes.sessions || [];
        applyThemeSettings();
      } catch (err) {
        UI.showToast(err.message, "err");
      }
      render();
    }
  }

  function renderDrawerHtml() {
    if (!state.drawer) return "";
    const d = state.drawer;
    const tz = (state.session && state.session.user && state.session.user.timezone) || "UTC";
    if (d.type === "attention") {
      const items = (d.data && d.data.items) || [];
      const body = items.length
        ? '<div class="list-stack">' + items.map(function (item) {
            return '<div class="row-item">' +
              '<div class="row-main">' +
              '  <div class="row-title">' + esc(item.title) + "</div>" +
              '  <div class="row-meta"><span>' + esc(item.message || "") + "</span></div>" +
              "</div>" +
              '<div style="display:flex;gap:6px;flex-shrink:0;">' +
              (item.route ? '<button class="btn btn-primary btn-sm" type="button" data-nav="' + esc(item.route) + '">' + esc(item.action_label || "Open") + "</button>" : "") +
              (item.dismissible ? '<button class="btn btn-ghost btn-sm" type="button" data-dismiss-attention="' + esc(item.id) + '">Dismiss</button>' : "") +
              "</div>" +
              "</div>";
          }).join("") + "</div>"
        : UI.EmptyState("All clear", "No pending approvals, failed runs, or overdue items.");
      return UI.Drawer("Needs your attention", body);
    }

    if (d.type === "new_task" || d.type === "task") {
      const t = d.data || {};
      const isNew = d.type === "new_task";
      const body =
        '<div class="field"><label class="field-label">Title</label><input id="dr-task-title" class="input" value="' + esc(t.title || "") + '" /></div>' +
        '<div class="field"><label class="field-label">Notes</label><textarea id="dr-task-notes" class="textarea">' + esc(t.notes || "") + "</textarea></div>" +
        '<div class="grid-2">' +
        '  <div class="field"><label class="field-label">Due (ISO / YYYY-MM-DDTHH:MM)</label><input id="dr-task-due" class="input" placeholder="2026-12-26T09:00:00Z" value="' + esc(t.due_at || "") + '" /></div>' +
        '  <div class="field"><label class="field-label">Priority</label><select id="dr-task-prio" class="select">' +
        ["low", "medium", "high"].map(function (pr) {
          return '<option value="' + pr + '" ' + ((t.priority || "medium") === pr ? "selected" : "") + ">" + pr + "</option>";
        }).join("") +
        "</select></div>" +
        "</div>" +
        '<div class="field"><label class="field-label">Reminder time (optional)</label><input id="dr-task-rem" class="input" placeholder="2026-12-26T08:45:00Z" value="' + esc(t.reminder_at || "") + '" />' +
        '<span class="field-help">Timezone: ' + esc(t.timezone || tz) + "</span></div>" +
        '<div class="field"><label class="field-label">Repeat rule (optional)</label><input id="dr-task-rec" class="input" placeholder="e.g. FREQ=WEEKLY;BYDAY=MO" value="' + esc(t.recurrence_rule || "") + '" /></div>' +
        '<div style="display:flex;gap:8px;flex-wrap:wrap;">' +
        '  <button id="dr-task-save" class="btn btn-primary" type="button">' + (isNew ? "Create task" : "Save changes") + "</button>" +
        (!isNew ? '<button id="dr-task-snooze" class="btn btn-ghost btn-sm" type="button">Snooze 30m</button>' : "") +
        (!isNew && t.reminder_status === "failed" ? '<button id="dr-task-retry" class="btn btn-ghost btn-sm" type="button">Retry reminder</button>' : "") +
        (!isNew ? '<button id="dr-task-delete" class="btn btn-danger btn-sm" type="button">Delete</button>' : "") +
        "</div>" +
        (!isNew && t.source_chat_id ? '<a class="btn btn-ghost btn-sm" href="/chat/' + esc(t.source_chat_id) + '" data-nav="/chat/' + esc(t.source_chat_id) + '">Open source chat</a>' : "");
      return UI.Drawer(isNew ? "New task" : "Task details", body);
    }

    if (d.type === "new_event" || d.type === "event") {
      const ev = d.data || {};
      const isNew = d.type === "new_event";
      const calConnected = state.calendarStatus && state.calendarStatus.connected;
      const body =
        '<div class="field"><label class="field-label">Title</label><input id="dr-ev-title" class="input" value="' + esc(ev.title || "") + '" /></div>' +
        '<div class="field"><label class="field-label">Where to save</label><select id="dr-ev-target" class="select" ' + (!isNew ? "disabled" : "") + ">" +
        '  <option value="atlas" ' + (ev.source !== "google" ? "selected" : "") + ">Save in Atlas workspace</option>" +
        (calConnected ? '<option value="google" ' + (ev.source === "google" ? "selected" : "") + ">Create in Google Calendar</option>" : "") +
        "</select></div>" +
        '<div class="grid-2">' +
        '  <div class="field"><label class="field-label">Start (ISO)</label><input id="dr-ev-start" class="input" placeholder="2026-12-26T10:00:00Z" value="' + esc(ev.start || new Date().toISOString().slice(0, 16) + ":00Z") + '" /></div>' +
        '  <div class="field"><label class="field-label">End (ISO)</label><input id="dr-ev-end" class="input" placeholder="2026-12-26T11:00:00Z" value="' + esc(ev.end || new Date(Date.now() + 3600000).toISOString().slice(0, 16) + ":00Z") + '" /></div>' +
        "</div>" +
        '<label class="toggle"><input id="dr-ev-allday" type="checkbox" ' + (ev.all_day ? "checked" : "") + ' /><span>All-day event</span></label>' +
        '<div class="field"><label class="field-label">Location</label><input id="dr-ev-loc" class="input" value="' + esc(ev.location || "") + '" /></div>' +
        '<div class="field"><label class="field-label">Description</label><textarea id="dr-ev-desc" class="textarea">' + esc(ev.description || "") + "</textarea></div>" +
        '<div style="display:flex;gap:8px;flex-wrap:wrap;">' +
        '  <button id="dr-ev-save" class="btn btn-primary" type="button">' + (isNew ? "Create event" : "Save event") + "</button>" +
        (!isNew ? '<button id="dr-ev-delete" class="btn btn-danger btn-sm" type="button">Delete</button>' : "") +
        (!isNew && ev.html_link ? '<a class="btn btn-ghost btn-sm" href="' + esc(ev.html_link) + '" target="_blank" rel="noopener">Open in Google Calendar</a>' : "") +
        "</div>";
      return UI.Drawer(isNew ? "Create event" : "Event details", body);
    }

    if (d.type === "memory") {
      const m = d.data;
      const body =
        '<div style="font-size:12.5px;color:var(--muted);">Subject: <strong>' + esc(m.subject_name) + "</strong> · rev " + esc(m.revision) + "</div>" +
        '<div class="field"><label class="field-label">Remembered value</label><textarea id="dr-mem-val" class="textarea">' + esc(m.display_value || "") + "</textarea></div>" +
        (m.is_contact_masked
          ? '<button id="dr-mem-reveal" class="btn btn-ghost btn-sm" type="button">Reveal masked contact</button>'
          : "") +
        '<div style="display:flex;gap:8px;">' +
        '  <button id="dr-mem-save" class="btn btn-primary" type="button">Save edit</button>' +
        '  <button id="dr-mem-forget" class="btn btn-danger btn-sm" type="button">Forget</button>' +
        "</div>";
      return UI.Drawer("Memory details", body);
    }

    return "";
  }

  function render() {
    const root = document.getElementById("atlas-root");
    if (!root) return;
    const p = state.route;

    if (p === "/login") {
      root.innerHTML = Pages.renderLoginPage(state, false);
      return;
    }
    if (p === "/signup") {
      root.innerHTML = Pages.renderLoginPage(state, true);
      return;
    }
    if (p === "/privacy" && (!state.session || !state.session.authenticated)) {
      root.innerHTML = Pages.renderPrivacyPage(state);
      return;
    }
    if (state.session && !state.session.authenticated) {
      root.innerHTML = Pages.renderLoginPage(state, false);
      return;
    }
    if (state.session && state.session.authenticated && state.session.onboarding_completed === false) {
      root.innerHTML = Pages.renderOnboardingPage(state);
      return;
    }

    let activeNav = "home";
    let pageTitle = "Home";
    let contentHtml = "";
    let noPad = false;

    if (p === "/chat" || p.startsWith("/chat/")) {
      activeNav = "chat";
      pageTitle = "Chat";
      noPad = true;
      contentHtml = Pages.renderChatPage(state);
    } else if (p === "/calendar") {
      activeNav = "calendar";
      pageTitle = "Calendar";
      noPad = true;
      contentHtml = Pages.renderCalendarPage(state);
    } else if (p === "/tasks" || p.startsWith("/tasks/")) {
      activeNav = "tasks";
      pageTitle = "Tasks";
      contentHtml = Pages.renderTasksPage(state);
    } else if (p === "/memory" || p.startsWith("/memory/")) {
      activeNav = "memory";
      pageTitle = "Memory";
      contentHtml = Pages.renderMemoryPage(state);
    } else if (p === "/artifacts" || p.startsWith("/artifacts/")) {
      activeNav = "artifacts";
      pageTitle = "Artifacts";
      contentHtml = Pages.renderArtifactsPage(state);
    } else if (p === "/session-expired") {
      root.innerHTML = Pages.renderSessionExpiredPage();
      return;
    } else if (p.startsWith("/settings")) {
      activeNav = "settings";
      pageTitle = "Settings";
      const sub = p === "/settings/profile" ? "profile"
        : p === "/settings/integrations" ? "integrations"
        : p === "/settings/privacy" ? "privacy"
        : p === "/settings/notifications" ? "notifications"
        : p === "/settings/security" ? "security"
        : "appearance";
      contentHtml = Pages.renderSettingsPage(state, sub);
    } else if (p === "/privacy") {
      activeNav = "privacy";
      pageTitle = "Help & Privacy";
      contentHtml = Pages.renderPrivacyPage(state);
    } else {
      activeNav = "home";
      pageTitle = "Home";
      contentHtml = Pages.renderHomePage(state);
    }

    root.innerHTML = UI.AppShell({
      activeNav: activeNav,
      pageTitle: pageTitle,
      contentHtml: contentHtml,
      drawerHtml: renderDrawerHtml(),
      noPad: noPad,
      user: state.session && state.session.user,
      calendarStatus: state.calendarStatus,
      online: state.online,
      mobileMenuOpen: state.mobileMenuOpen,
      running: state.running,
      runningChatId: state.runningChatId,
      tokenUsage: state.liveTokenUsage,
      activeChatTokenUsage: state.activeChat && state.activeChat.token_usage,
      attentionCount: (state.attention && state.attention.count) || 0,
    });

    if (activeNav === "chat") {
      const stream = document.getElementById("chat-stream");
      if (stream) stream.scrollTop = stream.scrollHeight;
    }
  }

  function updateLiveTokenDom() {
    const activeTokens = state.activeChat ? state.activeChat.token_usage : null;
    const tip = UI.formatTokenTooltip(state.liveTokenUsage, activeTokens, state.running);
    document.querySelectorAll("[data-token-indicator]").forEach(function (node) {
      const variant = node.getAttribute("data-token-indicator");
      const isLive = variant === "topbar"
        ? !!state.running
        : !!(state.running && state.runningChatId === state.activeChatId);
      node.classList.toggle("live", isLive);
      node.setAttribute("title", tip);
      node.setAttribute("aria-label", tip);
      if (state.runningChatId) {
        node.setAttribute("data-running-chat-id", state.runningChatId);
      } else {
        node.removeAttribute("data-running-chat-id");
      }
      const dot = node.querySelector(".status-dot");
      if (dot) {
        dot.className = isLive ? "status-dot accent token-pulse" : "status-dot muted";
      }
      const txt = node.querySelector("[data-token-text]");
      if (txt) {
        txt.textContent = UI.formatTokenText({
          compact: variant === "topbar",
          running: isLive,
          turnTokens: state.liveTokenUsage,
          chatTokens: variant === "topbar" ? (activeTokens || state.liveTokenUsage) : activeTokens,
        });
      }
    });
    const liveMsgMeta = document.querySelector('[data-msg-token-meta="live"]');
    if (liveMsgMeta && state.liveTokenUsage) {
      const t = state.liveTokenUsage;
      liveMsgMeta.textContent =
        UI.formatTokenCount(t.total_tokens || 0) + " tok" +
        ((t.llm_calls || 0) > 0 ? " (" + t.llm_calls + " calls)" : "");
    }
  }

  async function sendChatMessage(overrideText) {
    const composer = document.getElementById("chat-composer");
    const text = overrideText !== undefined ? overrideText : (composer ? composer.value : "");
    if (!text.trim() && !state.pendingAttachments.length) return;
    if (composer && overrideText === undefined) composer.value = "";
    const targetId = state.activeChatId || "new";
    try {
      state.liveTokenUsage = { prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, total_tokens: 0, llm_calls: 0 };
      const res = await apiJson("/api/chats/" + encodeURIComponent(targetId) + "/messages", "POST", {
        content: text,
        attachments: state.pendingAttachments,
      });
      state.pendingAttachments = [];
      state.activeChatId = res.chat.chat_id;
      state.activeChat = res.chat;
      if (state.route !== "/chat/" + state.activeChatId) {
        global.history.replaceState({}, "", "/chat/" + state.activeChatId);
        state.route = "/chat/" + state.activeChatId;
      }
      render();
    } catch (err) {
      UI.showToast(err.message, "err");
    }
  }

  function setupEvents() {
    document.addEventListener("click", async function (e) {
      const navEl = e.target.closest("[data-nav]");
      if (navEl) {
        e.preventDefault();
        navigate(navEl.getAttribute("data-nav"));
        return;
      }

      if (e.target.closest("[data-toggle-mobile-menu]")) {
        state.mobileMenuOpen = !state.mobileMenuOpen;
        render();
        return;
      }
      if (e.target.closest("[data-toggle-chat-list]")) {
        state.mobileChatListOpen = !state.mobileChatListOpen;
        render();
        return;
      }
      if (e.target.closest("[data-close-drawer]")) {
        state.drawer = null;
        render();
        return;
      }
      if (e.target.closest("[data-open-command-palette]")) {
        openCommandPalette();
        return;
      }
      if (e.target.closest("[data-open-attention]")) {
        loadAttention().then(function () {
          state.drawer = { type: "attention", data: state.attention };
          render();
        });
        return;
      }
      const dismissAtt = e.target.closest("[data-dismiss-attention]");
      if (dismissAtt) {
        const aid = dismissAtt.getAttribute("data-dismiss-attention");
        await apiJson("/api/attention/dismiss", "POST", { id: aid });
        await loadAttention();
        render();
        return;
      }
      const prevArt = e.target.closest("[data-preview-artifact]");
      if (prevArt) {
        openArtifactPreview(prevArt.getAttribute("data-preview-artifact"));
        return;
      }
      const artTypeBtn = e.target.closest("[data-art-type]");
      if (artTypeBtn) {
        state.artifactType = artTypeBtn.getAttribute("data-art-type") || "";
        loadRouteData();
        return;
      }
      const toTaskBtn = e.target.closest("[data-chat-to-task]");
      if (toTaskBtn) {
        const cid = toTaskBtn.getAttribute("data-chat-to-task");
        const res = await apiJson("/api/chats/" + encodeURIComponent(cid) + "/to-task", "POST", {});
        UI.showToast("Task created: " + (res.task && res.task.title ? res.task.title : "Follow-up"), "ok");
        return;
      }
      const toEventBtn = e.target.closest("[data-chat-to-event]");
      if (toEventBtn) {
        const cid = toEventBtn.getAttribute("data-chat-to-event");
        const start = new Date(Date.now() + 3600000).toISOString();
        const end = new Date(Date.now() + 5400000).toISOString();
        await apiJson("/api/chats/" + encodeURIComponent(cid) + "/to-event", "POST", { start_at: start, end_at: end });
        UI.showToast("Calendar event created from chat", "ok");
        return;
      }
      const revSess = e.target.closest("[data-revoke-session]");
      if (revSess) {
        const sid = revSess.getAttribute("data-revoke-session");
        const res = await apiJson("/api/auth/sessions/" + encodeURIComponent(sid), "DELETE");
        UI.showToast("Session revoked", "ok");
        if (res.revoked_current) {
          navigate("/session-expired");
        } else {
          loadRouteData();
        }
        return;
      }
      const tokBtn = e.target.closest("[data-token-indicator]");
      if (tokBtn) {
        const rcid = tokBtn.getAttribute("data-running-chat-id");
        if (rcid && !state.route.startsWith("/chat")) {
          navigate("/chat/" + rcid);
        } else {
          UI.showToast(tokBtn.getAttribute("title") || "No tokens recorded yet", "ok", 5000);
        }
        return;
      }
      if (e.target.closest("[data-retry-connection]")) {
        state.online = navigator.onLine !== false;
        loadRouteData();
        return;
      }
      if (e.target.closest("[data-reload-page]")) {
        loadRouteData();
        return;
      }

      // Auth & Onboarding
      if (e.target.id === "btn-google-signin") {
        try {
          const res = await apiJson("/api/auth/google", "POST", {});
          if (res.auth_url) global.location.href = res.auth_url;
        } catch (err) {
          UI.showToast(err.message, "warn");
        }
        return;
      }
      if (e.target.id === "btn-local-signin") {
        try {
          const name = (document.getElementById("local-login-name") || {}).value || "Atlas User";
          const email = (document.getElementById("local-login-email") || {}).value || "local@atlas.workspace";
          const res = await apiJson("/api/auth/login", "POST", { display_name: name, email: email });
          state.session = res;
          navigate("/home");
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.id === "ob-next-1") {
        const name = document.getElementById("ob-name").value;
        const tz = document.getElementById("ob-tz").value;
        await apiJson("/api/auth/profile", "PATCH", { display_name: name, timezone: tz });
        state.onboardingStep = 2;
        render();
        return;
      }
      if (e.target.id === "ob-back-2") {
        state.onboardingStep = 1;
        render();
        return;
      }
      if (e.target.id === "ob-next-2") {
        const memOn = document.getElementById("ob-mem-enabled").checked;
        await apiJson("/api/memory/settings", "POST", { memory_enabled: memOn, capture_enabled: memOn, retrieval_enabled: memOn }).catch(function () {});
        state.onboardingStep = 3;
        render();
        return;
      }
      if (e.target.id === "ob-connect-cal") {
        try {
          const res = await apiJson("/api/integrations/google/connect", "POST", { write_access: true });
          if (res.auth_url) global.location.href = res.auth_url;
        } catch (err) {
          UI.showToast(err.message, "warn");
        }
        return;
      }
      if (e.target.id === "ob-finish") {
        const prof = await apiJson("/api/auth/profile", "PATCH", { onboarding_completed: true });
        state.session.onboarding_completed = true;
        state.session.user = prof.user;
        navigate("/home");
        return;
      }

      // New Chat / Chat Selection / Chat Actions
      if (e.target.closest("[data-new-chat]")) {
        try {
          const created = await apiJson("/api/chats", "POST", {});
          state.chats.unshift(created.chat);
          state.activeChatId = created.chat.chat_id;
          state.activeChat = created.chat;
          navigate("/chat/" + created.chat.chat_id);
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      const chatSel = e.target.closest("[data-chat-select]");
      if (chatSel && !e.target.closest("[data-chat-rename]") && !e.target.closest("[data-chat-delete]")) {
        const cid = chatSel.getAttribute("data-chat-select");
        state.activeChatId = cid;
        state.mobileChatListOpen = false;
        navigate("/chat/" + cid);
        return;
      }
      const chatRen = e.target.closest("[data-chat-rename]");
      if (chatRen) {
        const cid = chatRen.getAttribute("data-chat-rename");
        const title = global.prompt("Rename chat:");
        if (title && title.trim()) {
          await apiJson("/api/chats/" + encodeURIComponent(cid), "PATCH", { title: title.trim() });
          UI.showToast("Chat renamed");
        }
        return;
      }
      const chatDel = e.target.closest("[data-chat-delete]");
      if (chatDel) {
        const cid = chatDel.getAttribute("data-chat-delete");
        const ok = await UI.confirmDialog({ title: "Delete chat", message: "Delete this conversation permanently?", danger: true, confirmLabel: "Delete" });
        if (ok) {
          try {
            const out = await apiJson("/api/chats/" + encodeURIComponent(cid), "DELETE");
            state.chats = out.chats || [];
            if (state.activeChatId === cid) {
              state.activeChatId = null;
              state.activeChat = null;
            }
            UI.showToast("Chat deleted");
            render();
          } catch (err) {
            UI.showToast(err.message, "err");
          }
        }
        return;
      }
      if (e.target.id === "btn-send-chat") {
        sendChatMessage();
        return;
      }
      if (e.target.id === "btn-stop-chat" && state.activeChatId) {
        await apiJson("/api/chats/" + encodeURIComponent(state.activeChatId) + "/stop", "POST", {});
        return;
      }
      if (e.target.id === "btn-attach") {
        const inp = document.getElementById("chat-file-input");
        if (inp) inp.click();
        return;
      }
      const remAtt = e.target.closest("[data-remove-att]");
      if (remAtt) {
        state.pendingAttachments.splice(Number(remAtt.getAttribute("data-remove-att")), 1);
        render();
        return;
      }
      const quickPrompt = e.target.closest("[data-quick-prompt]");
      if (quickPrompt) {
        sendChatMessage(quickPrompt.getAttribute("data-quick-prompt"));
        return;
      }
      const hitlBtn = e.target.closest("[data-hitl-reply]");
      if (hitlBtn) {
        sendChatMessage(hitlBtn.getAttribute("data-hitl-reply"));
        return;
      }
      const actBtn = e.target.closest("[data-chat-action]");
      if (actBtn && state.activeChatId) {
        try {
          const res = await apiJson("/api/chats/" + encodeURIComponent(state.activeChatId) + "/actions", "POST", {
            action_id: actBtn.getAttribute("data-chat-action"),
            decision: actBtn.getAttribute("data-decision"),
          });
          state.activeChat = res.chat;
          UI.showToast(res.action.result_text || "Action updated");
          render();
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }

      // Tasks
      if (e.target.closest("[data-open-new-task]")) {
        state.drawer = { type: "new_task", data: {} };
        render();
        return;
      }
      const taskOpen = e.target.closest("[data-task-open]");
      if (taskOpen) {
        const tid = taskOpen.getAttribute("data-task-open");
        const d = await apiJson("/api/tasks/" + encodeURIComponent(tid));
        state.drawer = { type: "task", data: d.task };
        render();
        return;
      }
      const taskFilter = e.target.closest("[data-task-filter]");
      if (taskFilter) {
        state.taskFilter = taskFilter.getAttribute("data-task-filter");
        loadRouteData();
        return;
      }
      if (e.target.id === "dr-task-save") {
        const isNew = state.drawer.type === "new_task";
        const payload = {
          title: document.getElementById("dr-task-title").value,
          notes: document.getElementById("dr-task-notes").value,
          due_at: document.getElementById("dr-task-due").value || null,
          priority: document.getElementById("dr-task-prio").value,
          reminder_at: document.getElementById("dr-task-rem").value || null,
          recurrence_rule: document.getElementById("dr-task-rec").value || null,
          timezone: (state.session && state.session.user && state.session.user.timezone) || "UTC",
        };
        try {
          if (isNew) {
            await apiJson("/api/tasks", "POST", payload);
            UI.showToast("Task created");
          } else {
            await apiJson("/api/tasks/" + encodeURIComponent(state.drawer.data.id), "PATCH", payload);
            UI.showToast("Task updated");
          }
          state.drawer = null;
          loadRouteData();
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.id === "dr-task-snooze") {
        const res = await apiJson("/api/tasks/" + encodeURIComponent(state.drawer.data.id) + "/snooze", "POST", { minutes: 30 });
        state.drawer = { type: "task", data: res.task };
        UI.showToast("Reminder snoozed 30 minutes");
        loadRouteData();
        return;
      }
      if (e.target.id === "dr-task-retry") {
        const res = await apiJson("/api/tasks/" + encodeURIComponent(state.drawer.data.id) + "/retry-reminder", "POST", {});
        state.drawer = { type: "task", data: res.task };
        UI.showToast("Reminder rescheduled");
        loadRouteData();
        return;
      }
      if (e.target.id === "dr-task-delete") {
        const ok = await UI.confirmDialog({ title: "Delete task", message: "Delete this task permanently?", danger: true, confirmLabel: "Delete" });
        if (ok) {
          await apiJson("/api/tasks/" + encodeURIComponent(state.drawer.data.id), "DELETE");
          state.drawer = null;
          UI.showToast("Task deleted");
          loadRouteData();
        }
        return;
      }

      // Calendar
      if (e.target.closest("[data-open-new-event]")) {
        state.drawer = { type: "new_event", data: {} };
        render();
        return;
      }
      const evRow = e.target.closest("[data-event-id]");
      if (evRow) {
        const eid = evRow.getAttribute("data-event-id");
        const ev = (state.events || (state.dashboard && state.dashboard.today_events) || []).find(function (x) { return x.id === eid; });
        if (ev) {
          state.drawer = { type: "event", data: ev };
          render();
        }
        return;
      }
      if (e.target.id === "dr-ev-save") {
        const isNew = state.drawer.type === "new_event";
        const payload = {
          title: document.getElementById("dr-ev-title").value,
          target: document.getElementById("dr-ev-target").value,
          start: document.getElementById("dr-ev-start").value,
          end: document.getElementById("dr-ev-end").value,
          all_day: document.getElementById("dr-ev-allday").checked,
          location: document.getElementById("dr-ev-loc").value,
          description: document.getElementById("dr-ev-desc").value,
          timezone: (state.session && state.session.user && state.session.user.timezone) || "UTC",
        };
        try {
          if (isNew) {
            await apiJson("/api/calendar/events", "POST", payload);
            UI.showToast("Event created");
          } else {
            await apiJson("/api/calendar/events/" + encodeURIComponent(state.drawer.data.id), "PATCH", payload);
            UI.showToast("Event updated");
          }
          state.drawer = null;
          loadRouteData();
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.id === "dr-ev-delete") {
        const ok = await UI.confirmDialog({ title: "Delete event", message: "Delete this calendar event?", danger: true, confirmLabel: "Delete" });
        if (ok) {
          await apiJson("/api/calendar/events/" + encodeURIComponent(state.drawer.data.id), "DELETE");
          state.drawer = null;
          UI.showToast("Event deleted");
          loadRouteData();
        }
        return;
      }
      if (e.target.closest("[data-cal-sync]")) {
        try {
          const res = await apiJson("/api/calendar/sync", "POST", {});
          state.calendarStatus = res.status;
          UI.showToast(res.synced ? "Calendar synced" : "Connect Google Calendar to sync");
          loadRouteData();
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.closest("[data-connect-google-cal]")) {
        try {
          const res = await apiJson("/api/integrations/google/connect", "POST", { write_access: true });
          if (res.auth_url) global.location.href = res.auth_url;
        } catch (err) {
          UI.showToast(err.message, "warn");
        }
        return;
      }
      if (e.target.id === "btn-disconnect-gcal") {
        const ok = await UI.confirmDialog({ title: "Disconnect Google Calendar", message: "Disconnect Google Calendar? Local Atlas tasks and events will be kept.", danger: true, confirmLabel: "Disconnect" });
        if (ok) {
          state.calendarStatus = await apiJson("/api/integrations/google/disconnect", "POST", {});
          UI.showToast("Google Calendar disconnected");
          loadRouteData();
        }
        return;
      }
      const calViewBtn = e.target.closest("[data-cal-view]");
      if (calViewBtn) {
        state.calendarView = calViewBtn.getAttribute("data-cal-view");
        render();
        return;
      }
      const calNavBtn = e.target.closest("[data-cal-nav]");
      if (calNavBtn) {
        const dir = calNavBtn.getAttribute("data-cal-nav");
        const cur = state.calendarDate ? new Date(state.calendarDate) : new Date();
        if (dir === "today") {
          state.calendarDate = new Date().toISOString();
        } else {
          const delta = dir === "next" ? 1 : -1;
          if (state.calendarView === "month") cur.setMonth(cur.getMonth() + delta);
          else if (state.calendarView === "week") cur.setDate(cur.getDate() + delta * 7);
          else cur.setDate(cur.getDate() + delta);
          state.calendarDate = cur.toISOString();
        }
        render();
        return;
      }
      if (e.target.closest("[data-cal-toggle-tasks]")) {
        state.calendarShowTasks = !state.calendarShowTasks;
        render();
        return;
      }
      const calSlot = e.target.closest("[data-cal-slot]");
      if (calSlot && !e.target.closest("[data-event-id]")) {
        const isoStart = calSlot.getAttribute("data-cal-slot");
        const sd = new Date(isoStart);
        const ed = new Date(sd.getTime() + 3600000);
        state.drawer = {
          type: "new_event",
          data: {
            start: sd.toISOString().slice(0, 19) + "Z",
            end: ed.toISOString().slice(0, 19) + "Z",
          },
        };
        render();
        return;
      }
      const calDay = e.target.closest("[data-cal-day]");
      if (calDay && !e.target.closest("[data-event-id]") && !e.target.closest("[data-task-id]")) {
        const dayStr = calDay.getAttribute("data-cal-day");
        state.drawer = {
          type: "new_event",
          data: {
            start: dayStr + "T09:00:00Z",
            end: dayStr + "T10:00:00Z",
          },
        };
        render();
        return;
      }

      // Memory
      if (e.target.closest("[data-mem-refresh]")) {
        loadRouteData();
        return;
      }
      const memRow = e.target.closest("[data-memory-id]");
      if (memRow) {
        const mid = memRow.getAttribute("data-memory-id");
        const item = ((state.memory && state.memory.items) || []).find(function (x) { return x.memory_id === mid; });
        if (item) {
          state.drawer = { type: "memory", data: item };
          render();
        }
        return;
      }
      if (e.target.id === "dr-mem-save") {
        try {
          await apiJson("/api/memory/edit", "POST", {
            memory_id: state.drawer.data.memory_id,
            expected_revision: state.drawer.data.revision,
            new_value_text: document.getElementById("dr-mem-val").value,
          });
          state.drawer = null;
          UI.showToast("Memory updated");
          loadRouteData();
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.id === "dr-mem-reveal") {
        try {
          const res = await apiJson("/api/memory/reveal", "POST", { memory_id: state.drawer.data.memory_id });
          document.getElementById("dr-mem-val").value = res.revealed_value;
          UI.showToast("Contact value revealed");
        } catch (err) {
          UI.showToast(err.message, "err");
        }
        return;
      }
      if (e.target.id === "dr-mem-forget") {
        const ok = await UI.confirmDialog({ title: "Forget memory", message: "Remove this memory permanently?", danger: true, confirmLabel: "Forget" });
        if (ok) {
          await apiJson("/api/memory/forget", "POST", { memory_id: state.drawer.data.memory_id });
          state.drawer = null;
          UI.showToast("Memory forgotten");
          loadRouteData();
        }
        return;
      }
      if (e.target.closest("[data-mem-forget-all]")) {
        const ok = await UI.confirmDialog({
          title: "Forget all memories",
          message: "This permanently deletes all saved memories in this workspace.",
          danger: true,
          confirmLabel: "Forget all",
          requireText: "FORGET ALL",
        });
        if (ok) {
          await apiJson("/api/memory/forget", "POST", { forget_all: true, confirm_text: "FORGET ALL" });
          UI.showToast("All memories forgotten");
          loadRouteData();
        }
        return;
      }
      if (e.target.id === "btn-add-rule") {
        const inp = document.getElementById("new-rule-input");
        if (inp && inp.value.trim()) {
          await apiJson("/api/memory/rules", "POST", { action: "add", rule_text: inp.value.trim() });
          UI.showToast("Learning rule added");
          loadRouteData();
        }
        return;
      }
      const remRule = e.target.closest("[data-remove-rule]");
      if (remRule) {
        await apiJson("/api/memory/rules", "POST", { action: "remove", rule_text: remRule.getAttribute("data-remove-rule") });
        UI.showToast("Learning rule removed");
        loadRouteData();
        return;
      }

      // Settings
      if (e.target.id === "btn-save-profile") {
        const res = await apiJson("/api/auth/profile", "PATCH", {
          display_name: document.getElementById("prof-name").value,
          timezone: document.getElementById("prof-tz").value,
        });
        state.session.user = res.user;
        UI.showToast("Profile saved");
        render();
        return;
      }
      if (e.target.id === "btn-signout") {
        await apiJson("/api/auth/logout", "POST", {});
        state.session = { authenticated: false, user: null, oauth_configured: state.session && state.session.oauth_configured };
        UI.showToast("Signed out");
        navigate("/login");
        return;
      }
      if (e.target.id === "btn-delete-account") {
        const ok = await UI.confirmDialog({ title: "Reset account", message: "Reset your local profile and sign out?", danger: true, confirmLabel: "Reset" });
        if (ok) {
          await apiJson("/api/auth/account", "DELETE");
          state.session = { authenticated: false, user: null };
          navigate("/login");
        }
        return;
      }
      if (e.target.id === "btn-save-settings") {
        const browserNotif = document.getElementById("set-notif-browser").checked;
        if (browserNotif && "Notification" in global && Notification.permission === "default") {
          await Notification.requestPermission();
        }
        const res = await apiJson("/api/settings", "PATCH", {
          appearance: {
            theme: document.getElementById("set-theme").value,
            compact_mode: document.getElementById("set-compact").checked,
            reduced_motion: document.getElementById("set-motion").checked,
          },
          notifications: {
            task_reminders: document.getElementById("set-notif-rem").checked,
            browser_notifications: browserNotif,
          },
        });
        state.settings = res.settings;
        applyThemeSettings();
        UI.showToast("Preferences saved");
        render();
        return;
      }
    });

    document.addEventListener("change", async function (e) {
      const taskChk = e.target.closest("[data-task-complete]");
      if (taskChk) {
        const tid = taskChk.getAttribute("data-task-complete");
        await apiJson("/api/tasks/" + encodeURIComponent(tid) + "/complete", "POST", { completed: taskChk.checked });
        UI.showToast(taskChk.checked ? "Task completed" : "Task reopened");
        loadRouteData();
        return;
      }
      if (e.target.id === "task-sort-select") {
        state.taskSort = e.target.value;
        loadRouteData();
        return;
      }
      if (e.target.id === "cal-filter-select") {
        state.calendarFilterId = e.target.value;
        loadRouteData();
        return;
      }
      if (e.target.id === "mem-kind-filter") {
        state.memKind = e.target.value;
        loadRouteData();
        return;
      }
      const noSave = e.target.closest("[data-toggle-no-save]");
      if (noSave) {
        const cid = noSave.getAttribute("data-toggle-no-save");
        const res = await apiJson("/api/memory/no-save", "POST", { chat_id: cid, no_save: noSave.checked });
        state.activeChat = res.chat;
        UI.showToast(noSave.checked ? "Chat marked temporary (no-save)" : "Chat memory saving restored");
        render();
        return;
      }
      const calSel = e.target.closest("[data-cal-select]");
      if (calSel) {
        await apiJson("/api/calendar/calendars/" + encodeURIComponent(calSel.getAttribute("data-cal-select")), "PATCH", { selected: calSel.checked });
        UI.showToast("Calendar visibility updated");
        return;
      }
      const memSet = e.target.closest("[data-mem-setting]");
      if (memSet) {
        const patch = {};
        patch[memSet.getAttribute("data-mem-setting")] = memSet.checked;
        const res = await apiJson("/api/memory/settings", "POST", patch);
        if (state.memory) {
          state.memory.settings = res.settings;
        }
        UI.showToast("Memory setting updated");
        return;
      }
      if (e.target.id === "chat-file-input") {
        const files = Array.from(e.target.files || []);
        for (const f of files) {
          const targetId = state.activeChatId || "new";
          const res = await fetch("/api/chats/" + encodeURIComponent(targetId) + "/upload?filename=" + encodeURIComponent(f.name), {
            method: "POST",
            body: await f.arrayBuffer(),
          });
          const data = await res.json();
          if (res.ok) {
            state.activeChatId = data.chat_id;
            state.pendingAttachments.push(data);
          }
        }
        render();
      }
    });

    document.addEventListener("input", function (e) {
      if (e.target.id === "chat-search-input") {
        state.chatSearch = e.target.value;
        render();
        const inp = document.getElementById("chat-search-input");
        if (inp) { inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }
      } else if (e.target.id === "task-search-input") {
        state.taskSearch = e.target.value;
        loadRouteData();
      } else if (e.target.id === "mem-search-input") {
        state.memSearch = e.target.value;
        loadRouteData();
      }
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.drawer) {
        state.drawer = null;
        render();
        return;
      }
      if (e.key === "Enter" && !e.shiftKey && e.target.id === "chat-composer") {
        e.preventDefault();
        sendChatMessage();
      }
    });

    global.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openCommandPalette();
      }
    });
    document.addEventListener("input", function (e) {
      if (e.target.id === "art-search-input") {
        state.artifactSearch = e.target.value;
        loadRouteData();
      }
    });
    global.addEventListener("popstate", function () {
      function openCommandPalette() {
    const root = document.getElementById("dialog-root");
    if (!root) return;
    root.innerHTML =
      '<div id="cmd-backdrop" class="cmd-backdrop" role="dialog" aria-modal="true" aria-label="Search Atlas">' +
      '  <div class="cmd-palette">' +
      '    <input id="cmd-input" class="cmd-input" type="search" placeholder="Search chats, tasks, events, memories, artifacts…" autocomplete="off" />' +
      '    <div id="cmd-results" class="cmd-results">' +
      '      <div class="cmd-group-label">Quick Navigation</div>' +
      [
        ["Home", "/home"],
        ["New Chat", "/chat"],
        ["Calendar", "/calendar"],
        ["Tasks", "/tasks"],
        ["Memory", "/memory"],
        ["Artifacts", "/artifacts"],
        ["Settings", "/settings"],
      ].map(function (item) {
        return '<div class="row-item" data-cmd-nav="' + item[1] + '"><div class="row-main"><div class="row-title">' + item[0] + "</div></div></div>";
      }).join("") +
      "    </div>" +
      "  </div>" +
      "</div>";

    const backdrop = document.getElementById("cmd-backdrop");
    const input = document.getElementById("cmd-input");
    const resultsEl = document.getElementById("cmd-results");
    input.focus();

    function close() { root.innerHTML = ""; }
    backdrop.addEventListener("click", function (ev) {
      if (ev.target === backdrop) close();
      const navItem = ev.target.closest("[data-cmd-nav]");
      if (navItem) {
        const dest = navItem.getAttribute("data-cmd-nav");
        close();
        navigate(dest);
      }
    });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") close();
    });
    let timer = null;
    input.addEventListener("input", function () {
      const q = input.value.trim();
      clearTimeout(timer);
      if (!q) return;
      timer = setTimeout(async function () {
        try {
          const data = await apiJson("/api/search?q=" + encodeURIComponent(q));
          const groups = data.groups || {};
          let html = "";
          Object.keys(groups).forEach(function (g) {
            const list = groups[g] || [];
            if (!list.length) return;
            html += '<div class="cmd-group-label">' + esc(g) + "</div>";
            html += list.map(function (r) {
              return '<div class="row-item" data-cmd-nav="' + esc(r.route) + '">' +
                '<div class="row-main"><div class="row-title">' + esc(r.title) + '</div>' +
                '<div class="row-meta"><span>' + esc(r.subtitle || "") + "</span></div></div></div>";
            }).join("");
          });
          resultsEl.innerHTML = html || '<div style="padding:16px;text-align:center;color:var(--muted);">No matching results</div>';
        } catch (_) {}
      }, 150);
    });
  }

  parseRoute();
      loadRouteData();
      render();
    });
    global.addEventListener("online", function () { state.online = true; render(); });
    global.addEventListener("offline", function () { state.online = false; render(); });
  }

  function setupSSE() {
    const es = new EventSource("/api/events");
    es.onmessage = function (ev) {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "init") {
          state.chats = msg.chats || state.chats;
          state.running = !!msg.running;
          state.runningChatId = msg.running_chat_id || null;
          if (msg.token_usage) state.liveTokenUsage = msg.token_usage;
          updateLiveTokenDom();
          if (state.route.startsWith("/chat")) render();
        } else if (msg.type === "token_usage") {
          if (msg.turn_tokens) state.liveTokenUsage = msg.turn_tokens;
          if (msg.running !== undefined) state.running = !!msg.running;
          if (msg.chat_id && msg.chat_tokens) {
            if (state.activeChat && state.activeChat.chat_id === msg.chat_id) {
              state.activeChat.token_usage = msg.chat_tokens;
              const msgs = state.activeChat.messages || [];
              const lastMsg = msgs.length ? msgs[msgs.length - 1] : null;
              if (lastMsg && lastMsg.role === "assistant" && lastMsg.status === "RUNNING") {
                lastMsg.token_usage = msg.turn_tokens || lastMsg.token_usage;
              }
            }
            const cIdx = state.chats.findIndex(function (c) { return c.chat_id === msg.chat_id; });
            if (cIdx >= 0) state.chats[cIdx].token_usage = msg.chat_tokens;
          }
          updateLiveTokenDom();
        } else if (msg.type === "chat_updated" && msg.chat) {
          const idx = state.chats.findIndex(function (c) { return c.chat_id === msg.chat.chat_id; });
          if (idx >= 0) state.chats[idx] = msg.chat;
          else state.chats.unshift(msg.chat);
          if (state.activeChatId === msg.chat.chat_id) {
            state.activeChat = msg.chat;
          }
          if (msg.running !== undefined) state.running = !!msg.running;
          if (msg.running_chat_id !== undefined) state.runningChatId = msg.running_chat_id;
          if (msg.token_usage) state.liveTokenUsage = msg.token_usage;
          updateLiveTokenDom();
          if (state.route.startsWith("/chat")) render();
        } else if (msg.type === "task_reminder" && msg.task) {
          UI.showToast("Reminder: " + msg.task.title, "warn", 8000);
          const notif = state.settings && state.settings.notifications;
          if (notif && notif.browser_notifications && "Notification" in global && Notification.permission === "granted") {
            new Notification("Atlas Reminder", { body: msg.task.title });
          }
        }
      } catch (_) {}
    };
  }

  function openCommandPalette() {
    const root = document.getElementById("dialog-root");
    if (!root) return;
    root.innerHTML =
      '<div id="cmd-backdrop" class="cmd-backdrop" role="dialog" aria-modal="true" aria-label="Search Atlas">' +
      '  <div class="cmd-palette">' +
      '    <input id="cmd-input" class="cmd-input" type="search" placeholder="Search chats, tasks, events, memories, artifacts…" autocomplete="off" />' +
      '    <div id="cmd-results" class="cmd-results">' +
      '      <div class="cmd-group-label">Quick Navigation</div>' +
      [
        ["Home", "/home"],
        ["New Chat", "/chat"],
        ["Calendar", "/calendar"],
        ["Tasks", "/tasks"],
        ["Memory", "/memory"],
        ["Artifacts", "/artifacts"],
        ["Settings", "/settings"],
      ].map(function (item) {
        return '<div class="row-item" data-cmd-nav="' + item[1] + '"><div class="row-main"><div class="row-title">' + item[0] + "</div></div></div>";
      }).join("") +
      "    </div>" +
      "  </div>" +
      "</div>";

    const backdrop = document.getElementById("cmd-backdrop");
    const input = document.getElementById("cmd-input");
    const resultsEl = document.getElementById("cmd-results");
    input.focus();

    function close() { root.innerHTML = ""; }
    backdrop.addEventListener("click", function (ev) {
      if (ev.target === backdrop) close();
      const navItem = ev.target.closest("[data-cmd-nav]");
      if (navItem) {
        const dest = navItem.getAttribute("data-cmd-nav");
        close();
        navigate(dest);
      }
    });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") close();
    });
    let timer = null;
    input.addEventListener("input", function () {
      const q = input.value.trim();
      clearTimeout(timer);
      if (!q) return;
      timer = setTimeout(async function () {
        try {
          const data = await apiJson("/api/search?q=" + encodeURIComponent(q));
          const groups = data.groups || {};
          let html = "";
          Object.keys(groups).forEach(function (g) {
            const list = groups[g] || [];
            if (!list.length) return;
            html += '<div class="cmd-group-label">' + esc(g) + "</div>";
            html += list.map(function (r) {
              return '<div class="row-item" data-cmd-nav="' + esc(r.route) + '">' +
                '<div class="row-main"><div class="row-title">' + esc(r.title) + '</div>' +
                '<div class="row-meta"><span>' + esc(r.subtitle || "") + "</span></div></div></div>";
            }).join("");
          });
          resultsEl.innerHTML = html || '<div style="padding:16px;text-align:center;color:var(--muted);">No matching results</div>';
        } catch (_) {}
      }, 150);
    });
  }

  parseRoute();
  setupEvents();
  setupSSE();
  loadInitial();
})(window);
