(function (global) {
  "use strict";

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatDateTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function formatDateOnly(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  }

  function renderMarkdown(text) {
    let html = escapeHtml(text || "");
    html = html.replace(/```([\s\S]*?)```/g, function (_, code) {
      return '<pre style="background:var(--code-bg);color:var(--code-text);padding:10px;border-radius:8px;overflow:auto;"><code>' + code.trim() + "</code></pre>";
    });
    html = html.replace(/`([^`]+)`/g, '<code style="background:var(--surface-2);padding:1px 5px;border-radius:4px;">$1</code>');
    html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/\n/g, "<br>");
    return html;
  }

  function showToast(message, kind, durationMs) {
    const region = document.getElementById("toast-region");
    if (!region) return;
    const el = document.createElement("div");
    el.className = "toast " + (kind || "ok");
    el.setAttribute("role", "status");
    el.innerHTML =
      "<span>" + escapeHtml(message) + "</span>" +
      '<button class="icon-btn" type="button" aria-label="Dismiss notification" title="Dismiss">✕</button>';
    el.querySelector("button").addEventListener("click", function () {
      el.remove();
    });
    region.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) el.remove();
    }, durationMs || 4000);
  }

  function confirmDialog(opts) {
    return new Promise(function (resolve) {
      const root = document.getElementById("dialog-root");
      if (!root) {
        resolve(false);
        return;
      }
      const requireText = opts.requireText || "";
      root.innerHTML =
        '<div class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="dlg-title">' +
        '  <div class="modal-card">' +
        '    <h3 id="dlg-title" style="margin:0;font-size:16px;">' + escapeHtml(opts.title || "Confirm action") + "</h3>" +
        '    <p style="margin:0;color:var(--text-2);font-size:13.5px;">' + escapeHtml(opts.message || "Are you sure?") + "</p>" +
        (requireText
          ? '<div class="field"><label class="field-label">Type "' + escapeHtml(requireText) + '" to confirm</label>' +
            '<input id="dlg-confirm-input" class="input" type="text" autocomplete="off" /></div>'
          : "") +
        '    <div style="display:flex;justify-content:flex-end;gap:8px;">' +
        '      <button id="dlg-cancel" class="btn btn-ghost" type="button">' + escapeHtml(opts.cancelLabel || "Cancel") + "</button>" +
        '      <button id="dlg-ok" class="btn ' + (opts.danger ? "btn-danger" : "btn-primary") + '" type="button" ' +
        (requireText ? "disabled" : "") + ">" + escapeHtml(opts.confirmLabel || "Confirm") + "</button>" +
        "    </div>" +
        "  </div>" +
        "</div>";

      const okBtn = document.getElementById("dlg-ok");
      const cancelBtn = document.getElementById("dlg-cancel");
      const input = document.getElementById("dlg-confirm-input");

      function close(val) {
        root.innerHTML = "";
        resolve(val);
      }

      if (input) {
        input.focus();
        input.addEventListener("input", function () {
          okBtn.disabled = input.value.trim().toUpperCase() !== requireText.toUpperCase();
        });
      } else {
        okBtn.focus();
      }
      cancelBtn.addEventListener("click", function () { close(false); });
      okBtn.addEventListener("click", function () { close(true); });
    });
  }

  function StatusDot(kind, label) {
    return '<span style="display:inline-flex;align-items:center;gap:6px;"><span class="status-dot ' +
      escapeHtml(kind || "muted") + '" aria-hidden="true"></span>' +
      (label ? "<span>" + escapeHtml(label) + "</span>" : "") + "</span>";
  }

  function formatTokenCount(count) {
    const n = Math.max(0, Number(count || 0));
    if (n >= 1000000) return (n / 1000000).toFixed(2) + "M";
    if (n >= 100000) return (n / 1000).toFixed(1) + "k";
    return n.toLocaleString();
  }

  function formatTokenTooltip(turnTokens, chatTokens, running) {
    const t = turnTokens || {};
    const c = chatTokens || {};
    const parts = [];
    if (running || (t.total_tokens || 0) > 0) {
      parts.push(
        "Turn: " + formatTokenCount(t.total_tokens || 0) + " tok (" +
        formatTokenCount(t.prompt_tokens || 0) + " in / " +
        formatTokenCount(t.completion_tokens || 0) + " out" +
        ((t.cached_tokens || 0) ? " / " + formatTokenCount(t.cached_tokens) + " cached" : "") +
        " · " + (t.llm_calls || 0) + " calls)"
      );
    }
    if ((c.total_tokens || 0) > 0) {
      parts.push(
        "Chat total: " + formatTokenCount(c.total_tokens || 0) + " tok (" +
        (c.llm_calls || 0) + " calls" +
        ((c.planner_avoided || 0) ? " · " + c.planner_avoided + " fast-path" : "") + ")"
      );
    }
    return parts.join(" | ") || "Live token meter (0 tokens used yet)";
  }

  function formatTokenText(opts) {
    const running = !!opts.running;
    const t = opts.turnTokens || {};
    const c = opts.chatTokens || {};
    const turnTot = Number(t.total_tokens || 0);
    const chatTot = Number(c.total_tokens || 0);
    const showCount = running ? (turnTot || chatTot) : (chatTot || turnTot);
    const calls = running ? Number(t.llm_calls || 0) : Number(c.llm_calls || t.llm_calls || 0);
    if (opts.compact) {
      return (running ? "Live · " : "Tokens: ") + formatTokenCount(showCount);
    }
    const base = running
      ? ("Live · " + formatTokenCount(turnTot) + " tok")
      : (formatTokenCount(chatTot) + " tok");
    const extra = running && chatTot > turnTot
      ? (" · Chat " + formatTokenCount(chatTot))
      : (calls > 0 ? (" · " + calls + " call" + (calls === 1 ? "" : "s")) : "");
    return base + extra;
  }

  function TokenIndicator(opts) {
    const o = opts || {};
    const variant = o.variant || (o.compact ? "topbar" : "chat");
    const running = !!o.running;
    const tip = formatTokenTooltip(o.turnTokens, o.chatTokens, running);
    const text = formatTokenText(o);
    const dotCls = running ? "status-dot accent token-pulse" : "status-dot muted";
    return '<button class="token-pill' + (running ? " live" : "") + '" type="button" ' +
      'data-token-indicator="' + escapeHtml(variant) + '" ' +
      (o.runningChatId ? 'data-running-chat-id="' + escapeHtml(o.runningChatId) + '" ' : "") +
      'title="' + escapeHtml(tip) + '" aria-label="' + escapeHtml(tip) + '">' +
      '<span class="' + dotCls + '" aria-hidden="true"></span>' +
      '<span data-token-text>' + escapeHtml(text) + "</span>" +
      "</button>";
  }

  function Badge(text, variant) {
    const cls = variant ? "badge badge-" + variant : "badge";
    return '<span class="' + cls + '">' + escapeHtml(text) + "</span>";
  }

  function SyncStatus(calendarStatus, online) {
    if (!online) {
      return Badge("Offline", "warn");
    }
    if (!calendarStatus || !calendarStatus.connected) {
      return Badge("Calendar not connected", "");
    }
    if (calendarStatus.status === "needs_reconnect" || calendarStatus.status === "error") {
      return Badge("Reconnect Calendar", "err");
    }
    return Badge("Synced" + (calendarStatus.last_synced_at ? " · " + formatDateTime(calendarStatus.last_synced_at) : ""), "ok");
  }

  function EmptyState(title, description, actionHtml) {
    return '<div class="empty-state">' +
      '<div style="font-weight:650;color:var(--text);">' + escapeHtml(title) + "</div>" +
      (description ? '<div style="font-size:13px;max-width:400px;">' + escapeHtml(description) + "</div>" : "") +
      (actionHtml || "") +
      "</div>";
  }

  function ErrorState(message, retryAttr) {
    return '<div class="error-state" role="alert">' +
      '<div style="font-weight:650;">Something went wrong</div>' +
      '<div style="font-size:13px;">' + escapeHtml(message) + "</div>" +
      (retryAttr ? '<button class="btn btn-ghost btn-sm" type="button" ' + retryAttr + ">Retry</button>" : "") +
      "</div>";
  }

  function Skeleton(lines) {
    const count = lines || 3;
    let out = '<div class="list-stack" aria-busy="true">';
    for (let i = 0; i < count; i++) {
      out += '<div class="skeleton" style="width:' + (i === count - 1 ? "68%" : "100%") + ';height:18px;"></div>';
    }
    return out + "</div>";
  }

  function Card(title, bodyHtml, headerRightHtml) {
    return '<section class="card">' +
      (title
        ? '<div class="card-header"><h2 class="card-title">' + escapeHtml(title) + "</h2>" +
          (headerRightHtml || "") + "</div>"
        : "") +
      bodyHtml +
      "</section>";
  }

  function TaskRow(t) {
    const isDone = t.status === "completed";
    const now = new Date();
    const due = t.due_at ? new Date(t.due_at) : null;
    const overdue = !isDone && due && due < now;
    const sourceLabel = t.source === "chat" ? "Chat" : t.source === "calendar" ? "Calendar" : "Manual";
    return '<div class="row-item" data-task-id="' + escapeHtml(t.id) + '">' +
      '<input type="checkbox" class="task-check" data-task-complete="' + escapeHtml(t.id) + '" ' +
      (isDone ? "checked" : "") + ' aria-label="Mark ' + escapeHtml(t.title) + ' complete" />' +
      '<div class="row-main">' +
      '  <div class="row-title" style="' + (isDone ? "text-decoration:line-through;color:var(--muted);" : "") + '">' +
      escapeHtml(t.title) + "</div>" +
      '  <div class="row-meta">' +
      (t.due_at ? '<span style="' + (overdue ? "color:var(--err);font-weight:600;" : "") + '">' +
        (overdue ? "Overdue · " : "Due ") + escapeHtml(formatDateTime(t.due_at)) + "</span>" : "<span>No due date</span>") +
      (t.reminder_status === "scheduled" ? Badge("Reminder set", "accent") : "") +
      (t.reminder_status === "failed" ? Badge("Reminder failed", "err") : "") +
      Badge(sourceLabel, "") +
      "  </div>" +
      "</div>" +
      '<button class="btn btn-ghost btn-sm" type="button" data-task-open="' + escapeHtml(t.id) + '">Details</button>' +
      "</div>";
  }

  function CalendarEventRow(ev) {
    const timeLabel = ev.all_day ? "All day" : formatDateTime(ev.start);
    const sourceBadge = ev.source === "google" ? Badge("Google", "accent") : Badge("Atlas", "");
    return '<div class="row-item" data-event-id="' + escapeHtml(ev.id) + '">' +
      '<span class="status-dot ' + (ev.source === "google" ? "accent" : "ok") + '" aria-hidden="true"></span>' +
      '<div class="row-main">' +
      '  <div class="row-title">' + escapeHtml(ev.title) + "</div>" +
      '  <div class="row-meta"><span>' + escapeHtml(timeLabel) + "</span>" +
      (ev.location ? "<span>· " + escapeHtml(ev.location) + "</span>" : "") +
      sourceBadge +
      "  </div>" +
      "</div>" +
      "</div>";
  }

  function MemoryRow(item) {
    return '<div class="row-item" data-memory-id="' + escapeHtml(item.memory_id) + '">' +
      '<div class="row-main">' +
      '  <div class="row-title">' + escapeHtml(item.subject_name || "Memory") +
      (item.predicate ? ' <span style="color:var(--muted);font-weight:400;">' + escapeHtml(item.predicate) + "</span>" : "") +
      "</div>" +
      '  <div class="row-meta">' +
      "<span>" + escapeHtml(item.display_value) + "</span>" +
      Badge(item.context_kind || "fact", "") +
      "<span>rev " + escapeHtml(item.revision) + "</span>" +
      "  </div>" +
      "</div>" +
      "</div>";
  }

  function ChatRow(chat, activeId) {
    const status = chat.status || "IDLE";
    const dotKind = status === "RUNNING" ? "accent" : status === "WAITING_FOR_HUMAN" ? "warn" : status === "COMPLETED" ? "ok" : "muted";
    const active = chat.chat_id === activeId;
    return '<div class="row-item" data-chat-select="' + escapeHtml(chat.chat_id) + '" style="' +
      (active ? "border-color:var(--accent);background:var(--accent-soft);" : "") + '">' +
      StatusDot(dotKind, "") +
      '<div class="row-main">' +
      '  <div class="row-title">' + escapeHtml(chat.title || "New Chat") + "</div>" +
      '  <div class="row-meta"><span>' + escapeHtml(status.toLowerCase().replace(/_/g, " ")) + "</span>" +
      (chat.no_save ? Badge("Temporary", "warn") : "") +
      "  </div>" +
      "</div>" +
      "</div>";
  }

  function ArtifactTile(art) {
    const ext = (art.extension || "").replace(/^\./, "").toUpperCase() || (art.kind || "FILE").toUpperCase();
    return '<div class="artifact-tile">' +
      '<div class="row-main">' +
      '  <div class="row-title">' + escapeHtml(art.name || "Artifact") + "</div>" +
      '  <div class="row-meta">' +
      Badge(ext, "accent") +
      (art.verified ? Badge("Verified", "ok") : "") +
      (art.chat_title ? "<span>" + escapeHtml(art.chat_title) + "</span>" : "") +
      (art.created_at ? "<span>" + escapeHtml(formatDateTime(art.created_at)) + "</span>" : "") +
      "  </div>" +
      "</div>" +
      '<div style="display:flex;gap:6px;flex-shrink:0;">' +
      (art.artifact_id
        ? '<button class="btn btn-ghost btn-sm" type="button" data-preview-artifact="' + escapeHtml(art.artifact_id) + '">Preview</button>'
        : "") +
      (art.download_url
        ? '<a class="btn btn-ghost btn-sm" href="' + escapeHtml(art.download_url) + '" download>Download</a>'
        : "") +
      "</div>" +
      "</div>";
  }

  function RunTimeline(steps, expanded) {
    if (!steps || !steps.length) return "";
    return '<div class="timeline-v">' +
      steps.map(function (st) {
        const rawStatus = String(st.status || "pending").toLowerCase();
        const cls = rawStatus === "completed" || rawStatus === "done" ? "done"
          : rawStatus === "running" || rawStatus === "in_progress" ? "running"
          : rawStatus === "waiting" || rawStatus === "waiting_for_human" ? "waiting"
          : rawStatus === "failed" ? "failed" : "";
        const worker = st.agent_type ? Badge(st.agent_type, "") : "";
        return '<div class="timeline-step ' + cls + '">' +
          '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">' +
          '<span style="font-size:13px;font-weight:500;">' + escapeHtml(st.label || st.description || "Step") + "</span>" +
          (expanded ? worker : "") +
          "</div>" +
          (expanded && st.detail ? '<div style="font-size:12px;color:var(--muted);margin-top:2px;">' + escapeHtml(st.detail) + "</div>" : "") +
          "</div>";
      }).join("") +
      "</div>";
  }

  function Drawer(title, bodyHtml) {
    return '<aside class="detail-drawer" aria-label="' + escapeHtml(title) + '">' +
      '<div class="drawer-header">' +
      '  <strong style="font-size:14px;">' + escapeHtml(title) + "</strong>" +
      '  <button class="icon-btn" type="button" data-close-drawer aria-label="Close details" title="Close">✕</button>' +
      "</div>" +
      '<div class="drawer-body">' + bodyHtml + "</div>" +
      "</aside>";
  }

  function AppShell(opts) {
    const navItems = [
      { id: "home", label: "Home", href: "/home", icon: "⌂" },
      { id: "chat", label: "Chat", href: "/chat", icon: "💬" },
      { id: "calendar", label: "Calendar", href: "/calendar", icon: "📅" },
      { id: "tasks", label: "Tasks", href: "/tasks", icon: "✓" },
      { id: "memory", label: "Memory", href: "/memory", icon: "🧠" },
      { id: "artifacts", label: "Artifacts", href: "/artifacts", icon: "📄" },
    ];
    const user = opts.user || { display_name: "Atlas User", email: "" };
    const initials = (user.display_name || "A").slice(0, 1).toUpperCase();

    const sidebarHtml =
      '<aside class="sidebar ' + (opts.mobileMenuOpen ? "mobile-open" : "") + '" aria-label="Primary navigation">' +
      '  <div class="sidebar-header">' +
      '    <div class="brand-row">' +
      '      <a class="brand" href="/home" data-nav="/home"><span class="brand-mark">A</span><span>Atlas</span></a>' +
      '      <button class="icon-btn mobile-menu-btn" type="button" data-toggle-mobile-menu aria-label="Close menu" title="Close menu">✕</button>' +
      "    </div>" +
      '    <select class="workspace-select" aria-label="Workspace switcher"><option value="default">Personal Workspace</option></select>' +
      "  </div>" +
      '  <nav class="nav-primary">' +
      navItems.map(function (n) {
        const active = opts.activeNav === n.id;
        return '<a class="nav-item ' + (active ? "active" : "") + '" href="' + n.href + '" data-nav="' + n.href + '">' +
          '<span aria-hidden="true">' + n.icon + "</span><span>" + n.label + "</span></a>";
      }).join("") +
      "  </nav>" +
      '  <div class="nav-footer">' +
      '    <a class="nav-item ' + (opts.activeNav === "settings" ? "active" : "") + '" href="/settings" data-nav="/settings"><span aria-hidden="true">⚙</span><span>Settings</span></a>' +
      '    <a class="nav-item ' + (opts.activeNav === "privacy" ? "active" : "") + '" href="/privacy" data-nav="/privacy"><span aria-hidden="true">?</span><span>Help & Privacy</span></a>' +
      '    <button class="user-pill" type="button" data-nav="/settings/profile" title="Profile & account">' +
      '      <span class="avatar">' + (user.avatar_url ? '<img src="' + escapeHtml(user.avatar_url) + '" alt="" />' : escapeHtml(initials)) + "</span>" +
      '      <span class="row-main"><span class="row-title" style="font-size:12.5px;">' + escapeHtml(user.display_name) + '</span>' +
      '      <span class="row-meta" style="font-size:11px;">' + escapeHtml(user.email || "Local workspace") + "</span></span>" +
      "    </button>" +
      "  </div>" +
      "</aside>";

    const topbarHtml =
      '<header class="topbar">' +
      '  <div class="topbar-left">' +
      '    <button class="icon-btn mobile-menu-btn" type="button" data-toggle-mobile-menu aria-label="Open menu" title="Menu">☰</button>' +
      '    <h1 class="topbar-title">' + escapeHtml(opts.pageTitle || "Atlas") + "</h1>" +
      "  </div>" +
      '  <div class="topbar-right">' +
      '<button class="topbar-search" type="button" data-open-command-palette title="Search &amp; commands (Ctrl+K)">' +
      '  <span aria-hidden="true">⌕</span><span>Search Atlas…</span><kbd>Ctrl K</kbd>' +
      "</button>" +
      '<button class="btn btn-ghost btn-sm attention-btn" type="button" data-open-attention title="Needs your attention">' +
      '  <span>Attention</span>' +
      (opts.attentionCount > 0 ? '<span class="attention-count">' + escapeHtml(opts.attentionCount) + "</span>" : "") +
      "</button>" +
      TokenIndicator({
        variant: "topbar",
        running: !!opts.running,
        turnTokens: opts.tokenUsage,
        chatTokens: opts.activeChatTokenUsage,
        compact: true,
        runningChatId: opts.runningChatId,
      }) +
      SyncStatus(opts.calendarStatus, opts.online) +
      (opts.topbarActionHtml || "") +
      "  </div>" +
      "</header>";

    const offlineBanner = !opts.online
      ? '<div class="offline-banner" role="status"><span>You appear to be offline or disconnected from Atlas.</span><button class="btn btn-ghost btn-sm" type="button" data-retry-connection>Retry</button></div>'
      : "";

    const mobileNavHtml =
      '<nav class="mobile-nav" aria-label="Mobile navigation">' +
      navItems.map(function (n) {
        const active = opts.activeNav === n.id;
        return '<a class="nav-item ' + (active ? "active" : "") + '" style="justify-content:center;width:auto;padding:6px 10px;" href="' +
          n.href + '" data-nav="' + n.href + '" aria-label="' + n.label + '">' + n.icon + "</a>";
      }).join("") +
      "</nav>";

    return '<div class="app-shell">' +
      sidebarHtml +
      '<div class="main-area">' +
      topbarHtml +
      offlineBanner +
      '<div class="workspace-body">' +
      '<main class="page-scroll ' + (opts.noPad ? "no-pad" : "") + '">' + opts.contentHtml + "</main>" +
      (opts.drawerHtml || "") +
      "</div>" +
      mobileNavHtml +
      "</div>" +
      "</div>";
  }

  global.AtlasUI = {
    escapeHtml: escapeHtml,
    formatDateTime: formatDateTime,
    formatDateOnly: formatDateOnly,
    formatTokenCount: formatTokenCount,
    formatTokenText: formatTokenText,
    formatTokenTooltip: formatTokenTooltip,
    renderMarkdown: renderMarkdown,
    showToast: showToast,
    confirmDialog: confirmDialog,
    StatusDot: StatusDot,
    Badge: Badge,
    TokenIndicator: TokenIndicator,
    SyncStatus: SyncStatus,
    EmptyState: EmptyState,
    ErrorState: ErrorState,
    Skeleton: Skeleton,
    Card: Card,
    TaskRow: TaskRow,
    CalendarEventRow: CalendarEventRow,
    MemoryRow: MemoryRow,
    ChatRow: ChatRow,
    ArtifactTile: ArtifactTile,
    RunTimeline: RunTimeline,
    Drawer: Drawer,
    AppShell: AppShell,
  };
})(window);
