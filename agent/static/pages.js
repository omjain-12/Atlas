(function (global) {
  "use strict";

  const UI = global.AtlasUI;
  const esc = UI.escapeHtml;

  function renderLoginPage(state, isSignup) {
    const err = state.routeQuery.error;
    const oauthConfigured = state.session && state.session.oauth_configured;
    return '<div class="auth-page">' +
      '<div class="auth-card">' +
      '  <div style="display:flex;align-items:center;gap:10px;">' +
      '    <div class="brand-mark">A</div>' +
      '    <div><div style="font-weight:700;font-size:18px;">Atlas</div>' +
      '    <div style="font-size:12.5px;color:var(--muted);">Calm personal workspace</div></div>' +
      "  </div>" +
      '  <p style="margin:0;color:var(--text-2);font-size:14px;">' +
      (isSignup
        ? "Create your Atlas workspace to chat with your assistant, track tasks, and manage your schedule."
        : "One place to talk to your assistant, see what it remembers, and turn conversations into scheduled work.") +
      "  </p>" +
      (err
        ? '<div class="error-state" style="padding:12px;text-align:left;"><strong>Sign-in did not complete</strong><div style="font-size:12.5px;">' +
          esc(err === "access_denied" ? "Google consent was cancelled. You can try again below." : err) +
          "</div></div>"
        : "") +
      '  <button id="btn-google-signin" class="btn btn-primary" type="button" style="width:100%;padding:10px 14px;">' +
      "Continue with Google</button>" +
      (!oauthConfigured
        ? '<div style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">' +
          '<div style="font-size:12px;color:var(--muted);">Local workspace sign-in (Google OAuth env vars not configured):</div>' +
          '<input id="local-login-name" class="input" type="text" placeholder="Your name" value="Atlas User" />' +
          '<input id="local-login-email" class="input" type="email" placeholder="Email" value="local@atlas.workspace" />' +
          '<button id="btn-local-signin" class="btn btn-ghost" type="button">Continue to Local Workspace</button>' +
          "</div>"
        : "") +
      '  <div style="display:flex;justify-content:space-between;font-size:12.5px;color:var(--muted);">' +
      '    <a href="/privacy" data-nav="/privacy" style="color:var(--accent);text-decoration:none;">Privacy & data handling</a>' +
      (isSignup
        ? '<a href="/login" data-nav="/login" style="color:var(--accent);text-decoration:none;">Already have an account?</a>'
        : '<a href="/signup" data-nav="/signup" style="color:var(--accent);text-decoration:none;">Create account</a>') +
      "  </div>" +
      "</div>" +
      "</div>";
  }

  function renderPrivacyPage(state) {
    const authed = state.session && state.session.authenticated;
    const content =
      '<div class="page-container" style="max-width:760px;">' +
      UI.Card(
        "How Atlas handles your data",
        '<div style="display:flex;flex-direction:column;gap:12px;color:var(--text-2);font-size:13.5px;">' +
        "<p style=\"margin:0;\"><strong>Conversations:</strong> Chats are stored in your Atlas workspace so you can continue multi-turn work across reloads. You can mark any chat as temporary (no-save) from the Memory or Chat view.</p>" +
        "<p style=\"margin:0;\"><strong>Memory:</strong> Atlas stores structured facts only when memory capture is enabled. Disabling capture stops future saving without erasing existing memories; use Forget to remove stored items.</p>" +
        "<p style=\"margin:0;\"><strong>Google Calendar:</strong> Calendar access is requested separately via incremental authorization only when you choose to connect Google Calendar. OAuth client secrets and refresh tokens are kept strictly on the server and never sent to your browser.</p>" +
        "</div>",
        !authed ? '<a class="btn btn-primary btn-sm" href="/login" data-nav="/login">Back to Sign in</a>' : ""
      ) +
      "</div>";
    if (!authed) {
      return '<div class="auth-page"><div style="width:100%;max-width:760px;">' + content + "</div></div>";
    }
    return content;
  }

  function renderOnboardingPage(state) {
    const step = state.onboardingStep || 1;
    const user = (state.session && state.session.user) || {};
    const tz = user.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    let body = "";
    if (step === 1) {
      body =
        '<div class="field"><label class="field-label" for="ob-name">Display name</label>' +
        '<input id="ob-name" class="input" type="text" value="' + esc(user.display_name || "Atlas User") + '" /></div>' +
        '<div class="field"><label class="field-label" for="ob-tz">Timezone</label>' +
        '<input id="ob-tz" class="input" type="text" value="' + esc(tz) + '" />' +
        '<span class="field-help">Used for task reminders and calendar agenda grouping.</span></div>' +
        '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
        '<button id="ob-next-1" class="btn btn-primary" type="button">Continue</button></div>';
    } else if (step === 2) {
      body =
        '<p style="margin:0;color:var(--text-2);font-size:13.5px;">Choose whether Atlas should remember helpful facts and preferences across conversations by default.</p>' +
        '<label class="toggle"><input id="ob-mem-enabled" type="checkbox" checked /><span>Enable Atlas memory by default</span></label>' +
        '<div style="display:flex;justify-content:space-between;">' +
        '<button id="ob-back-2" class="btn btn-ghost" type="button">Back</button>' +
        '<button id="ob-next-2" class="btn btn-primary" type="button">Continue</button></div>';
    } else {
      body =
        '<p style="margin:0;color:var(--text-2);font-size:13.5px;">Connect Google Calendar to view your agenda and schedule events from Atlas, or skip and connect later in Settings.</p>' +
        '<div style="display:flex;flex-direction:column;gap:8px;">' +
        '<button id="ob-connect-cal" class="btn btn-primary" type="button">Connect Google Calendar</button>' +
        '<button id="ob-finish" class="btn btn-ghost" type="button">Skip for now & open Atlas</button>' +
        "</div>";
    }
    return '<div class="auth-page"><div class="auth-card">' +
      '<div style="display:flex;justify-content:space-between;align-items:center;">' +
      '  <strong style="font-size:16px;">Welcome to Atlas</strong>' +
      UI.Badge("Step " + step + " of 3", "accent") +
      "</div>" +
      body +
      "</div></div>";
  }

  function renderHomePage(state) {
    if (state.loading.dashboard && !state.dashboard) {
      return '<div class="page-container">' + UI.Skeleton(6) + "</div>";
    }
    if (state.errors.dashboard) {
      return '<div class="page-container">' + UI.ErrorState(state.errors.dashboard, 'data-reload-page="home"') + "</div>";
    }
    const dash = state.dashboard || {};
    const user = (state.session && state.session.user) || {};
    const calStatus = dash.calendar_status || state.calendarStatus || {};
    const todayEvents = dash.today_events || [];
    const tasksSummary = dash.tasks || { overdue: [], due_today: [], items: [], open_count: 0 };
    const recentChats = dash.recent_chats || [];
    const mem = dash.memory || {};
    const memSettings = mem.settings || {};

    const agendaHtml = todayEvents.length
      ? '<div class="list-stack">' + todayEvents.map(UI.CalendarEventRow).join("") + "</div>"
      : UI.EmptyState(
          "No events scheduled today",
          calStatus.connected ? "Your calendar is clear for today." : "Connect Google Calendar or add an Atlas event.",
          '<button class="btn btn-ghost btn-sm" type="button" data-nav="/calendar">Open Calendar</button>'
        );

    const openTasksList = (tasksSummary.items || []).slice(0, 5);
    const tasksHtml = openTasksList.length
      ? '<div class="list-stack">' + openTasksList.map(UI.TaskRow).join("") + "</div>"
      : UI.EmptyState(
          "No open tasks",
          "Turn a chat into a task or add one manually.",
          '<button class="btn btn-ghost btn-sm" type="button" data-nav="/tasks">Add task</button>'
        );

    const chatsHtml = recentChats.length
      ? '<div class="list-stack">' + recentChats.map(function (c) { return UI.ChatRow(c, null); }).join("") + "</div>"
      : UI.EmptyState(
          "No conversations yet",
          "Start a conversation with Atlas to plan or get work done.",
          '<button class="btn btn-primary btn-sm" type="button" data-new-chat>Ask Atlas</button>'
        );

    const gw = mem.front_door || state.front_doorStatus || {};
    const gwLabel = gw.shadow ? "Shadow" : (gw.enabled ? "On" : "Off");
    const memStatusLabel = memSettings.memory_enabled ? "Enabled" : "Paused";
    const memHtml =
      '<div style="display:flex;flex-direction:column;gap:10px;">' +
      '  <div style="display:flex;align-items:center;justify-content:space-between;">' +
      UI.StatusDot(memSettings.memory_enabled ? "ok" : "warn", "Memory " + memStatusLabel) +
      '<div style="display:flex;gap:6px;">' +
      UI.Badge((mem.count || 0) + " saved", "") +
      UI.Badge("FrontDoor: " + gwLabel, gw.enabled ? "accent" : "") +
      "</div>" +
      "  </div>" +
      '  <div style="font-size:12.5px;color:var(--muted);">Capture: ' +
      (memSettings.capture_enabled ? "On" : "Off") + " · Retrieval: " + (memSettings.retrieval_enabled ? "On" : "Off") +
      ((gw.planner_calls_avoided || 0) > 0 ? " · Fast-path saved: " + gw.planner_calls_avoided : "") +
      "  </div>" +
      '  <button class="btn btn-ghost btn-sm" type="button" data-nav="/memory">Review memory</button>' +
      "</div>";

    const calCallout = !calStatus.connected
      ? '<div class="card" style="display:flex;align-items:center;justify-content:space-between;gap:12px;border-color:var(--accent);">' +
        '  <div><strong>Connect Google Calendar</strong><div style="font-size:12.5px;color:var(--muted);">See today’s meetings alongside your Atlas tasks and chats.</div></div>' +
        '  <button class="btn btn-primary btn-sm" type="button" data-nav="/settings/integrations">Connect Calendar</button>' +
        "</div>"
      : "";

    return '<div class="page-container">' +
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">' +
      '  <div><h2 style="margin:0;font-size:20px;">Good day, ' + esc(user.display_name || "Atlas User") + "</h2>" +
      '  <div style="color:var(--muted);font-size:13px;">Here is what needs your attention today.</div></div>' +
      '  <div style="display:flex;gap:8px;flex-wrap:wrap;">' +
      '    <button class="btn btn-primary" type="button" data-new-chat>Ask Atlas</button>' +
      '    <button class="btn btn-ghost" type="button" data-open-new-task>New task</button>' +
      '    <button class="btn btn-ghost" type="button" data-nav="/calendar">Open calendar</button>' +
      "  </div>" +
      "</div>" +
      calCallout +
      '<div class="grid-2">' +
      UI.Card("Today’s agenda", agendaHtml, '<a class="btn btn-ghost btn-sm" href="/calendar" data-nav="/calendar">View all</a>') +
      UI.Card("Open tasks (" + (tasksSummary.open_count || 0) + ")", tasksHtml, '<a class="btn btn-ghost btn-sm" href="/tasks" data-nav="/tasks">View all</a>') +
      "</div>" +
      '<div class="grid-2">' +
      UI.Card("Recent chats", chatsHtml, '<a class="btn btn-ghost btn-sm" href="/chat" data-nav="/chat">Open chat</a>') +
      UI.Card("Memory status", memHtml) +
      "</div>" +
      "</div>";
  }

  function renderChatPage(state) {
    const chats = state.chats || [];
    const q = (state.chatSearch || "").toLowerCase();
    const filtered = q ? chats.filter(function (c) { return (c.title || "").toLowerCase().includes(q); }) : chats;
    const activeChat = state.activeChat;
    const activeId = activeChat ? activeChat.chat_id : state.activeChatId;

    const listPane =
      '<aside class="chat-list-pane ' + (state.mobileChatListOpen ? "mobile-open" : "") + '">' +
      '  <button class="btn btn-primary" type="button" data-new-chat style="width:100%;">New chat</button>' +
      '  <input id="chat-search-input" class="input" type="search" placeholder="Search chats…" value="' + esc(state.chatSearch || "") + '" aria-label="Search chats" />' +
      '  <div class="chat-list-scroll">' +
      (filtered.length
        ? filtered.map(function (c) {
            return '<div style="display:flex;align-items:center;gap:4px;">' +
              '<div style="flex:1;min-width:0;">' + UI.ChatRow(c, activeId) + "</div>" +
              '<button class="icon-btn" type="button" data-chat-rename="' + esc(c.chat_id) + '" title="Rename chat" aria-label="Rename chat">✎</button>' +
              '<button class="icon-btn" type="button" data-chat-delete="' + esc(c.chat_id) + '" title="Delete chat" aria-label="Delete chat">🗑</button>' +
              "</div>";
          }).join("")
        : '<div style="padding:16px;text-align:center;color:var(--muted);font-size:12.5px;">No matching chats</div>') +
      "  </div>" +
      "</aside>";

    let streamHtml = "";
    if (!activeChat) {
      streamHtml =
        '<div style="max-width:560px;margin:60px auto;text-align:center;display:flex;flex-direction:column;gap:12px;">' +
        '  <h2 style="margin:0;">Ask Atlas anything</h2>' +
        '  <p style="margin:0;color:var(--muted);">Start a new conversation, attach files, or turn requests into tasks and calendar events.</p>' +
        '  <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap;">' +
        '    <button class="btn btn-ghost btn-sm" type="button" data-quick-prompt="Summarize my schedule and open tasks for today.">Summarize today</button>' +
        '    <button class="btn btn-ghost btn-sm" type="button" data-quick-prompt="Create a task to review weekly priorities tomorrow at 9am.">Create a task</button>' +
        "  </div>" +
        "</div>";
    } else {
      const msgs = activeChat.messages || [];
      streamHtml = msgs.map(function (m) {
        const isUser = m.role === "user";
        const cls = "msg-row " + (isUser ? "user" : "assistant") + (m.kind === "error" ? " error" : "");
        const steps = m.steps || [];
        const stepsHtml = steps.length
          ? '<details style="margin-bottom:8px;font-size:12.5px;color:var(--text-2);"><summary style="cursor:pointer;font-weight:600;">Activity (' +
            steps.length + " steps)</summary><ul style=\"margin:6px 0 0;padding-left:18px;\">" +
            steps.map(function (s) {
              return "<li>" + esc(s.description || s.step_id) + " — <em>" + esc(s.status || "") + "</em></li>";
            }).join("") +
            "</ul></details>"
          : "";

        const hitlHtml = m.kind === "hitl_question" && m.hitl && !m.hitl.resolved && (m.hitl.options || []).length
          ? '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">' +
            m.hitl.options.map(function (opt) {
              return '<button class="btn btn-ghost btn-sm" type="button" data-hitl-reply="' + esc(opt) + '">' + esc(opt) + "</button>";
            }).join("") +
            "</div>"
          : "";

        const artifactsHtml = (m.artifacts || []).length
          ? '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">' +
            m.artifacts.map(function (a) {
              const url = "/api/artifact?chat_id=" + encodeURIComponent(activeChat.chat_id) + "&path=" + encodeURIComponent(a.path) + "&download=1";
              return '<a class="btn btn-ghost btn-sm" href="' + url + '" download>' + esc(a.name || "Download") + "</a>";
            }).join("") +
            "</div>"
          : "";

        const actionsHtml = (m.proposed_actions || []).map(function (act) {
          const done = act.status === "confirmed" || act.status === "dismissed";
          return '<div class="action-card">' +
            '<div><div style="font-weight:600;font-size:13px;">' + esc(act.title || act.kind) + "</div>" +
            (act.subtitle ? '<div style="font-size:12px;color:var(--muted);">' + esc(act.subtitle) + "</div>" : "") +
            (act.result_text ? '<div style="font-size:12px;color:var(--ok);">' + esc(act.result_text) + "</div>" : "") +
            "</div>" +
            (!done
              ? '<div style="display:flex;gap:6px;">' +
                '<button class="btn btn-primary btn-sm" type="button" data-chat-action="' + esc(act.id) + '" data-decision="confirm">Confirm</button>' +
                '<button class="btn btn-ghost btn-sm" type="button" data-chat-action="' + esc(act.id) + '" data-decision="dismiss">Dismiss</button>' +
                "</div>"
              : UI.Badge(act.status, act.status === "confirmed" ? "ok" : "")) +
            "</div>";
        }).join("");

        let msgMetaHtml = "";
        if (!isUser) {
          const mtu = m.token_usage || {};
          const gw = m.front_door || null;
          const isMsgLive = m.status === "RUNNING";
          const displayTu = isMsgLive && state.liveTokenUsage ? state.liveTokenUsage : mtu;
          const metaParts = [];
          if (m.duration_seconds != null) metaParts.push(m.duration_seconds + "s");
          if ((displayTu.total_tokens || 0) > 0 || isMsgLive) {
            metaParts.push(
              UI.formatTokenCount(displayTu.total_tokens || 0) + " tok" +
              ((displayTu.llm_calls || 0) > 0 ? " (" + displayTu.llm_calls + " calls)" : "")
            );
          }
          if (gw && gw.disposition) {
            const gwText = gw.disposition === "respond"
              ? (gw.fastpath ? "memory fast-path" : "memory answer")
              : (gw.disposition === "clarify" ? "memory clarify" : "main handoff");
            metaParts.push(gwText);
          }
          if (metaParts.length || isMsgLive) {
            msgMetaHtml = '<div class="msg-meta-line"' + (isMsgLive ? ' data-msg-token-meta="live"' : "") + ">" +
              esc(metaParts.join(" · ")) + "</div>";
          }
        }

        return '<div class="' + cls + '">' +
          '<div class="msg-bubble">' +
          stepsHtml +
          '<div>' + (m.content ? UI.renderMarkdown(m.content) : (m.phase_label ? "<em>" + esc(m.phase_label) + "</em>" : "…")) + "</div>" +
          hitlHtml +
          artifactsHtml +
          actionsHtml +
          msgMetaHtml +
          "</div>" +
          "</div>";
      }).join("");
    }

    const isRunning = state.running && state.runningChatId === activeId;
    const pendingAtts = state.pendingAttachments || [];
    const attHtml = pendingAtts.length
      ? '<div style="display:flex;gap:6px;flex-wrap:wrap;">' +
        pendingAtts.map(function (a, i) {
          return '<span class="badge">' + esc(a.name) +
            ' <button type="button" data-remove-att="' + i + '" style="border:none;background:none;cursor:pointer;color:inherit;" aria-label="Remove attachment">✕</button></span>';
        }).join("") +
        "</div>"
      : "";

    const gwStat = activeChat ? activeChat.front_door_status : null;
    const gwPillHtml = gwStat && gwStat.disposition
      ? (gwStat.disposition === "respond"
          ? UI.Badge(gwStat.fastpath ? "Memory fast-path" : "Memory answer", "ok")
          : (gwStat.disposition === "clarify"
              ? UI.Badge("Memory clarify", "warn")
              : (gwStat.shadow_disposition
                  ? UI.Badge("Shadow: " + gwStat.shadow_disposition, "")
                  : UI.Badge("MainAgent", "accent"))))
      : "";

    const headerBar = activeChat
      ? '<div style="padding:8px 20px;border-bottom:1px solid var(--border);background:var(--surface);display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">' +
        '  <div style="display:flex;align-items:center;gap:8px;min-width:0;">' +
        '    <button class="icon-btn mobile-menu-btn" type="button" data-toggle-chat-list aria-label="Show chats" title="Chats">☰</button>' +
        '    <strong style="font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + esc(activeChat.title || "New Chat") + "</strong>" +
        (activeChat.no_save ? UI.Badge("Temporary (no-save)", "warn") : "") +
        gwPillHtml +
        "  </div>" +
        '  <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">' +
        UI.TokenIndicator({
          variant: "chat",
          running: isRunning,
          turnTokens: isRunning ? state.liveTokenUsage : null,
          chatTokens: activeChat.token_usage,
          compact: false,
          runningChatId: isRunning ? activeId : null,
        }) +
        '  <label class="toggle" style="font-size:12px;color:var(--muted);">' +
        '    <input type="checkbox" data-toggle-no-save="' + esc(activeChat.chat_id) + '" ' + (activeChat.no_save ? "checked" : "") + ' />' +
        "    <span>Temporary chat</span>" +
        "  </label>" +
        "  </div>" +
        "</div>"
      : "";

    return '<div class="chat-layout">' +
      listPane +
      '<div class="chat-main-pane">' +
      headerBar +
      '<div id="chat-stream" class="chat-stream">' + streamHtml + "</div>" +
      '<div class="composer-wrap"><div class="composer-inner">' +
      attHtml +
      '<div class="composer-box">' +
      '  <input id="chat-file-input" type="file" style="display:none;" multiple />' +
      '  <button id="btn-attach" class="icon-btn" type="button" title="Attach file" aria-label="Attach file">📎</button>' +
      '  <textarea id="chat-composer" rows="1" placeholder="Message Atlas…" aria-label="Message Atlas"></textarea>' +
      (isRunning
        ? '<button id="btn-stop-chat" class="btn btn-danger btn-sm" type="button">Stop</button>'
        : '<button id="btn-send-chat" class="btn btn-primary btn-sm" type="button">Send</button>') +
      "</div>" +
      "</div></div>" +
      "</div>" +
      "</div>";
  }

  function renderCalendarPage(state) {
    if (state.loading.calendar && !state.events) {
      return '<div class="page-container">' + UI.Skeleton(5) + "</div>";
    }
    const calStatus = state.calendarStatus || {};
    const calendars = state.calendars || [];
    const events = state.events || [];
    const view = state.calendarView || "agenda";
    const reconnectBanner = calStatus.status === "needs_reconnect" || calStatus.status === "error"
      ? '<div class="error-state" style="text-align:left;align-items:flex-start;">' +
        '<strong>Google Calendar needs attention</strong>' +
        '<div style="font-size:13px;">' + esc(calStatus.error || "Please reconnect Google Calendar. Your local Atlas tasks and events remain safe.") + "</div>" +
        '<button class="btn btn-primary btn-sm" type="button" data-connect-google-cal>Reconnect Google Calendar</button>' +
        "</div>"
      : "";

    const controls =
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">' +
      '  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
      '    <div class="tabs">' +
      ["agenda", "week", "month"].map(function (v) {
        return '<button class="tab-btn ' + (view === v ? "active" : "") + '" type="button" data-cal-view="' + v + '">' +
          v.charAt(0).toUpperCase() + v.slice(1) + "</button>";
      }).join("") +
      "    </div>" +
      '    <select id="cal-filter-select" class="select" style="width:auto;" aria-label="Filter by calendar">' +
      '      <option value="">All selected calendars</option>' +
      calendars.map(function (c) {
        return '<option value="' + esc(c.id) + '" ' + (state.calendarFilterId === c.id ? "selected" : "") + ">" +
          esc(c.summary) + "</option>";
      }).join("") +
      "    </select>" +
      "  </div>" +
      '  <div style="display:flex;align-items:center;gap:8px;">' +
      '    <button class="btn btn-ghost btn-sm" type="button" data-cal-sync>Sync now</button>' +
      '    <button class="btn btn-primary btn-sm" type="button" data-open-new-event>Create event</button>' +
      "  </div>" +
      "</div>";

    let bodyHtml = "";
    if (!events.length) {
      bodyHtml = UI.EmptyState(
        "No events in this range",
        "Create an event in Atlas or Google Calendar, or ask Atlas to schedule something.",
        '<div style="display:flex;gap:8px;">' +
        '<button class="btn btn-primary btn-sm" type="button" data-open-new-event>Create event</button>' +
        '<button class="btn btn-ghost btn-sm" type="button" data-new-chat>Ask Atlas</button>' +
        "</div>"
      );
    } else {
      const groups = {};
      events.forEach(function (ev) {
        const key = UI.formatDateOnly(ev.start) || "Unscheduled";
        if (!groups[key]) groups[key] = { allDay: [], timed: [] };
        if (ev.all_day) groups[key].allDay.push(ev);
        else groups[key].timed.push(ev);
      });
      bodyHtml = Object.keys(groups).map(function (day) {
        const g = groups[day];
        return UI.Card(
          day,
          '<div class="list-stack">' +
          (g.allDay.length ? '<div style="font-size:11.5px;font-weight:600;color:var(--muted);">ALL DAY</div>' + g.allDay.map(UI.CalendarEventRow).join("") : "") +
          g.timed.map(UI.CalendarEventRow).join("") +
          "</div>"
        );
      }).join("");
    }

    return '<div class="page-container">' + reconnectBanner + controls + bodyHtml + "</div>";
  }

  function renderTasksPage(state) {
    if (state.loading.tasks && !state.tasks) {
      return '<div class="page-container">' + UI.Skeleton(5) + "</div>";
    }
    const tasks = state.tasks || [];
    const flt = state.taskFilter || "all";
    const sort = state.taskSort || "due_at";
    const controls =
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">' +
      '  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
      '    <div class="tabs">' +
      [["all", "All"], ["today", "Today"], ["upcoming", "Upcoming"], ["completed", "Completed"]].map(function (pair) {
        return '<button class="tab-btn ' + (flt === pair[0] ? "active" : "") + '" type="button" data-task-filter="' + pair[0] + '">' + pair[1] + "</button>";
      }).join("") +
      "    </div>" +
      '    <input id="task-search-input" class="input" style="width:200px;" type="search" placeholder="Search tasks…" value="' + esc(state.taskSearch || "") + '" aria-label="Search tasks" />' +
      '    <select id="task-sort-select" class="select" style="width:auto;" aria-label="Sort tasks">' +
      '      <option value="due_at" ' + (sort === "due_at" ? "selected" : "") + ">Sort: Due date</option>" +
      '      <option value="created_at" ' + (sort === "created_at" ? "selected" : "") + ">Sort: Recently created</option>" +
      "    </select>" +
      "  </div>" +
      '  <button class="btn btn-primary btn-sm" type="button" data-open-new-task>New task</button>' +
      "</div>";

    const listHtml = tasks.length
      ? '<div class="list-stack">' + tasks.map(UI.TaskRow).join("") + "</div>"
      : UI.EmptyState(
          "No tasks match this filter",
          "Create a task with an optional reminder in your timezone.",
          '<button class="btn btn-primary btn-sm" type="button" data-open-new-task>New task</button>'
        );

    return '<div class="page-container">' + controls + listHtml + "</div>";
  }

  function renderMemoryPage(state) {
    if (state.loading.memory && !state.memory) {
      return '<div class="page-container">' + UI.Skeleton(5) + "</div>";
    }
    const mem = state.memory || {};
    if (!mem.available) {
      return '<div class="page-container">' + UI.EmptyState("Memory service unavailable", "Memory storage is not active in this session.", "") + "</div>";
    }
    const settings = mem.settings || {};
    const gw = mem.front_door || state.front_doorStatus || {};
    const items = mem.items || [];
    const rules = mem.learning_rules || [];

    const headerCard = UI.Card(
      "Memory Overview",
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">' +
      '  <div style="display:flex;flex-direction:column;gap:4px;">' +
      '    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">' +
      UI.Badge((mem.count || 0) + " items", "accent") +
      UI.Badge("Capture: " + (settings.capture_enabled ? "On" : "Off"), settings.capture_enabled ? "ok" : "warn") +
      UI.Badge("Retrieval: " + (settings.retrieval_enabled ? "On" : "Off"), settings.retrieval_enabled ? "ok" : "warn") +
      UI.Badge("FrontDoor: " + (gw.shadow ? "Shadow" : (gw.enabled ? "On" : "Off")), gw.enabled ? "ok" : "") +
      ((gw.planner_calls_avoided || 0) > 0 ? UI.Badge("Saved calls: " + gw.planner_calls_avoided, "accent") : "") +
      "    </div>" +
      '    <div style="font-size:12.5px;color:var(--muted);">Disabling capture stops Atlas from saving new memories without deleting existing ones. FrontDoor metrics: ' +
      esc((gw.calls_total || 0) + " checks · " + (gw.fastpath_total || 0) + " fast-path · " + (gw.handoff_total || 0) + " handoffs") + ".</div>" +
      "  </div>" +
      '  <div style="display:flex;gap:8px;">' +
      '    <button class="btn btn-ghost btn-sm" type="button" data-mem-refresh>Refresh</button>' +
      '    <button class="btn btn-danger btn-sm" type="button" data-mem-forget-all>Forget all</button>' +
      "  </div>" +
      "</div>"
    );

    const filterBar =
      '<div style="display:flex;gap:8px;flex-wrap:wrap;">' +
      '  <input id="mem-search-input" class="input" style="flex:1;min-width:200px;" type="search" placeholder="Search memories…" value="' + esc(state.memSearch || "") + '" aria-label="Search memories" />' +
      '  <select id="mem-kind-filter" class="select" style="width:auto;" aria-label="Filter by type">' +
      '    <option value="">All types</option>' +
      ["person", "preference", "fact", "task", "note"].map(function (k) {
        return '<option value="' + k + '" ' + (state.memKind === k ? "selected" : "") + ">" + k + "</option>";
      }).join("") +
      "  </select>" +
      "</div>";

    const listHtml = items.length
      ? '<div class="list-stack">' + items.map(UI.MemoryRow).join("") + "</div>"
      : UI.EmptyState("No saved memories found", "Atlas will remember preferences and facts here as you chat.", "");

    const rulesHtml =
      '<div style="display:flex;flex-direction:column;gap:10px;">' +
      '  <div style="display:flex;gap:8px;">' +
      '    <input id="new-rule-input" class="input" type="text" placeholder="Add a learning rule (e.g., Always prefer morning meetings)" />' +
      '    <button id="btn-add-rule" class="btn btn-primary btn-sm" type="button">Add rule</button>' +
      "  </div>" +
      (rules.length
        ? '<div class="list-stack">' + rules.map(function (r) {
            const txt = r.target_selector_text || r.target_predicate || r.rule_text || r;
            return '<div class="row-item"><span>' + esc(txt) + '</span><button class="btn btn-ghost btn-sm" type="button" data-remove-rule="' + esc(txt) + '">Remove</button></div>';
          }).join("") + "</div>"
        : '<div style="font-size:12.5px;color:var(--muted);">No learning rules configured.</div>') +
      "</div>";

    return '<div class="page-container">' +
      headerCard +
      filterBar +
      listHtml +
      UI.Card("Learning rules", rulesHtml) +
      "</div>";
  }

  function renderSettingsPage(state, section) {
    const sub = section || "profile";
    const user = (state.session && state.session.user) || {};
    const settings = state.settings || { appearance: {}, notifications: {}, privacy: {} };
    const calStatus = state.calendarStatus || {};
    const calendars = state.calendars || [];
    const memSettings = (state.memory && state.memory.settings) || {};

    const subnav =
      '<nav class="settings-subnav" aria-label="Settings sections">' +
      [
        ["profile", "Profile", "/settings/profile"],
        ["appearance", "Appearance", "/settings"],
        ["integrations", "Integrations", "/settings/integrations"],
        ["privacy", "Privacy & Memory", "/settings/privacy"],
      ].map(function (item) {
        return '<a class="nav-item ' + (sub === item[0] ? "active" : "") + '" href="' + item[2] + '" data-nav="' + item[2] + '">' + item[1] + "</a>";
      }).join("") +
      "</nav>";

    let panel = "";
    if (sub === "profile") {
      panel = UI.Card(
        "Profile & Account",
        '<div style="display:flex;flex-direction:column;gap:14px;">' +
        '  <div class="field"><label class="field-label" for="prof-name">Display name</label><input id="prof-name" class="input" value="' + esc(user.display_name || "") + '" /></div>' +
        '  <div class="field"><label class="field-label">Email</label><input class="input" value="' + esc(user.email || "") + '" disabled /></div>' +
        '  <div class="field"><label class="field-label" for="prof-tz">Timezone</label><input id="prof-tz" class="input" value="' + esc(user.timezone || "UTC") + '" /></div>' +
        '  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">' +
        '    <button id="btn-save-profile" class="btn btn-primary" type="button">Save profile</button>' +
        '    <div style="display:flex;gap:8px;">' +
        '      <button id="btn-signout" class="btn btn-ghost" type="button">Sign out</button>' +
        '      <button id="btn-delete-account" class="btn btn-danger" type="button">Reset account</button>' +
        "    </div>" +
        "  </div>" +
        "</div>"
      );
    } else if (sub === "integrations") {
      panel = UI.Card(
        "Google Calendar",
        '<div style="display:flex;flex-direction:column;gap:14px;">' +
        '  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">' +
        '    <div><strong>' + (calStatus.connected ? "Connected" : "Not connected") + "</strong>" +
        '    <div class="field-help">' + esc(calStatus.account_email || "Connect Google Calendar to view and schedule events.") + "</div></div>" +
        (calStatus.connected
          ? '<div style="display:flex;gap:8px;"><button class="btn btn-ghost btn-sm" type="button" data-cal-sync>Sync now</button><button id="btn-disconnect-gcal" class="btn btn-danger btn-sm" type="button">Disconnect</button></div>'
          : '<button class="btn btn-primary btn-sm" type="button" data-connect-google-cal>Connect Google Calendar</button>') +
        "  </div>" +
        (calendars.length
          ? '<div style="border-top:1px solid var(--border);padding-top:12px;"><div class="field-label" style="margin-bottom:8px;">Visible calendars</div>' +
            '<div class="list-stack">' + calendars.map(function (c) {
              return '<label class="toggle"><input type="checkbox" data-cal-select="' + esc(c.id) + '" ' + (c.selected ? "checked" : "") + ' /><span>' + esc(c.summary) + "</span></label>";
            }).join("") + "</div></div>"
          : "") +
        "</div>"
      );
    } else if (sub === "privacy") {
      const gw = (state.memory && state.memory.front_door) || state.front_doorStatus || {};
      panel = UI.Card(
        "Privacy & Memory",
        '<div style="display:flex;flex-direction:column;gap:14px;">' +
        '  <label class="toggle"><input type="checkbox" data-mem-setting="memory_enabled" ' + (memSettings.memory_enabled ? "checked" : "") + ' /><span>Enable Atlas memory</span></label>' +
        '  <label class="toggle"><input type="checkbox" data-mem-setting="capture_enabled" ' + (memSettings.capture_enabled ? "checked" : "") + ' /><span>Capture new memories from chats</span></label>' +
        '  <label class="toggle"><input type="checkbox" data-mem-setting="retrieval_enabled" ' + (memSettings.retrieval_enabled ? "checked" : "") + ' /><span>Use saved memories in responses</span></label>' +
        '  <div style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">' +
        '    <strong style="font-size:13px;">Memory FrontDoor</strong>' +
        '    <label class="toggle"><input type="checkbox" data-mem-setting="front_door_enabled" ' + (gw.enabled ? "checked" : "") + ' /><span>Answer read-only memory questions directly (skip full task planner)</span></label>' +
        '    <label class="toggle"><input type="checkbox" data-mem-setting="front_door_shadow" ' + (gw.shadow ? "checked" : "") + ' /><span>Shadow mode (log front_door route without skipping planner)</span></label>' +
        '    <label class="toggle"><input type="checkbox" data-mem-setting="front_door_allow_drafts" ' + (gw.allow_drafts ? "checked" : "") + ' /><span>Allow front_door text-only drafts (no sending/external actions)</span></label>' +
        "  </div>" +
        '  <div style="border-top:1px solid var(--border);padding-top:12px;display:flex;gap:8px;flex-wrap:wrap;">' +
        '    <a class="btn btn-ghost btn-sm" href="/api/memory/export" download="atlas-export.json">Export all data (JSON)</a>' +
        '    <button class="btn btn-danger btn-sm" type="button" data-mem-forget-all>Forget all memories</button>' +
        "  </div>" +
        "</div>"
      );
    } else {
      const app = settings.appearance || {};
      const notif = settings.notifications || {};
      panel = UI.Card(
        "Appearance & Notifications",
        '<div style="display:flex;flex-direction:column;gap:14px;">' +
        '  <div class="field"><label class="field-label" for="set-theme">Theme</label>' +
        '  <select id="set-theme" class="select" style="max-width:220px;">' +
        ["system", "light", "dark"].map(function (t) {
          return '<option value="' + t + '" ' + (app.theme === t ? "selected" : "") + ">" + t.charAt(0).toUpperCase() + t.slice(1) + "</option>";
        }).join("") +
        "  </select></div>" +
        '  <label class="toggle"><input id="set-compact" type="checkbox" ' + (app.compact_mode ? "checked" : "") + ' /><span>Compact spacing</span></label>' +
        '  <label class="toggle"><input id="set-motion" type="checkbox" ' + (app.reduced_motion ? "checked" : "") + ' /><span>Reduced motion</span></label>' +
        '  <div style="border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px;">' +
        '    <strong style="font-size:13px;">Notifications</strong>' +
        '    <label class="toggle"><input id="set-notif-rem" type="checkbox" ' + (notif.task_reminders !== false ? "checked" : "") + ' /><span>In-app task reminders</span></label>' +
        '    <label class="toggle"><input id="set-notif-browser" type="checkbox" ' + (notif.browser_notifications ? "checked" : "") + ' /><span>Browser notifications</span></label>' +
        "  </div>" +
        '  <div><button id="btn-save-settings" class="btn btn-primary" type="button">Save preferences</button></div>' +
        "</div>"
      );
    }

    return '<div class="page-container"><div class="settings-layout">' + subnav + "<div>" + panel + "</div></div></div>";
  }

  global.AtlasPages = {
    renderLoginPage: renderLoginPage,
    renderPrivacyPage: renderPrivacyPage,
    renderOnboardingPage: renderOnboardingPage,
    renderHomePage: renderHomePage,
    renderChatPage: renderChatPage,
    renderCalendarPage: renderCalendarPage,
    renderTasksPage: renderTasksPage,
    renderMemoryPage: renderMemoryPage,
    renderSettingsPage: renderSettingsPage,
  };
})(window);
