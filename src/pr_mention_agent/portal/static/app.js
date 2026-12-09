/* PR Mention Agent Portal Frontend (Vanilla ES6, zero external dependencies) */

const state = {
  view: "dashboard",
  status: null,
  configPayload: null,
  drafts: [],
  selectedDraftId: null,
  draftEditMode: false,
  history: [],
  logs: [],
  lastLogSeq: 0,
  authToken: sessionStorage.getItem("pma_portal_token") || "",
};

const VIEW_META = {
  dashboard: ["总览与快速评审", "监控 GitHub PR @mention 并调度多用户多 Agent 评审"],
  drafts: ["草稿箱", "审阅、微调并一键提交 Pending Review 或本地草稿（绝不自动 Approve）"],
  users: ["多用户路由", "为不同评审人或虚拟角色分配独立 Agent、发布策略和偏好"],
  agents: ["Agent 引擎", "管理本地 CLI（agy / claude / codex / gemini）与 HTTP / 自定义适配器"],
  sources: ["仓库与监听", "管理监听仓库、轮询间隔、Notifications、Webhook 与只读 Worktree 策略"],
  ops: ["历史 · 日志 · 诊断", "查看历史运行记录、实时日志、环境自检和开机守护进程配置"],
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderMarkdownSafe(md) {
  const raw = String(md || "");
  const lines = raw.split(/\r?\n/);
  let html = "";
  let inCode = false;
  let codeBuf = [];
  let inList = false;

  const flushList = () => {
    if (inList) {
      html += "</ul>";
      inList = false;
    }
  };

  const inlineFmt = (line) => {
    let s = esc(line);
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return s;
  };

  for (const line of lines) {
    if (line.trim().startsWith("```")) {
      flushList();
      if (!inCode) {
        inCode = true;
        codeBuf = [];
      } else {
        html += `<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`;
        inCode = false;
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(line);
      continue;
    }
    if (/^<!--.*-->$/.test(line.trim())) continue;
    if (/^###\s+/.test(line)) {
      flushList();
      html += `<h3>${inlineFmt(line.replace(/^###\s+/, ""))}</h3>`;
    } else if (/^##\s+/.test(line)) {
      flushList();
      html += `<h2>${inlineFmt(line.replace(/^##\s+/, ""))}</h2>`;
    } else if (/^#\s+/.test(line)) {
      flushList();
      html += `<h1>${inlineFmt(line.replace(/^#\s+/, ""))}</h1>`;
    } else if (/^>\s?/.test(line)) {
      flushList();
      html += `<blockquote>${inlineFmt(line.replace(/^>\s?/, ""))}</blockquote>`;
    } else if (/^\s*[-*]\s+/.test(line)) {
      if (!inList) {
        html += "<ul>";
        inList = true;
      }
      html += `<li>${inlineFmt(line.replace(/^\s*[-*]\s+/, ""))}</li>`;
    } else if (/^\s*\d+\.\s+/.test(line)) {
      flushList();
      html += `<p>${inlineFmt(line)}</p>`;
    } else if (line.trim() === "") {
      flushList();
    } else {
      flushList();
      html += `<p>${inlineFmt(line)}</p>`;
    }
  }
  flushList();
  if (inCode) html += `<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`;
  return html || '<p class="muted">（无正文内容）</p>';
}

function toast(msg, kind = "") {
  const box = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function api(path, { method = "GET", body = null } = {}) {
  const headers = {};
  if (state.authToken) headers["Authorization"] = `Bearer ${state.authToken}`;
  if (method !== "GET") {
    headers["X-PMA-CSRF"] = "1";
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(path, {
    method,
    headers,
    body: body !== null ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = { error: `HTTP ${resp.status}` };
  }
  if (resp.status === 401 && data && data.auth_required) {
    promptAuthToken();
    throw new Error("需要 Portal 访问令牌");
  }
  if (!resp.ok) {
    throw new Error((data && data.error) || `HTTP ${resp.status}`);
  }
  return data;
}

function promptAuthToken() {
  openModal({
    title: "输入 Portal 访问令牌",
    bodyHtml: `
      <p class="muted">服务端已启用 <code>PMA_PORTAL_TOKEN</code> 认证。</p>
      <div class="field">
        <label>Bearer Token</label>
        <input type="password" id="auth-token-input" value="${esc(state.authToken)}" placeholder="粘贴令牌" />
      </div>
    `,
    footerHtml: `<button class="btn btn-primary" id="btn-save-token">确认</button>`,
    onMount: () => {
      document.getElementById("btn-save-token").onclick = async () => {
        state.authToken = document.getElementById("auth-token-input").value.trim();
        sessionStorage.setItem("pma_portal_token", state.authToken);
        closeModal();
        await refreshAll();
      };
    },
  });
}

/* Modal helpers */
function openModal({ title, bodyHtml, footerHtml, onMount }) {
  document.getElementById("modal-title").textContent = title;
  document.getElementById("modal-body").innerHTML = bodyHtml;
  document.getElementById("modal-footer").innerHTML = footerHtml;
  document.getElementById("modal-backdrop").style.display = "flex";
  if (onMount) onMount();
}
function closeModal() {
  document.getElementById("modal-backdrop").style.display = "none";
}

/* Navigation */
function setView(viewName) {
  if (!VIEW_META[viewName]) return;
  state.view = viewName;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `view-${viewName}`);
  });
  const [title, sub] = VIEW_META[viewName];
  document.getElementById("page-title").textContent = title;
  document.getElementById("page-sub").textContent = sub;

  if (viewName === "drafts") loadDrafts();
  if (viewName === "ops") {
    loadHistory();
    loadLogs();
    loadDaemon();
  }
}

/* Rendering */
function renderStatus() {
  const s = state.status;
  if (!s) return;

  document.getElementById("brand-version").textContent = `v${s.version} · Multi-Agent`;
  const dot = document.getElementById("watcher-dot");
  const wLabel = document.getElementById("watcher-label");
  const toggleBtn = document.getElementById("btn-toggle-watcher");

  if (s.github_error) {
    dot.className = "dot error";
    wLabel.textContent = "GitHub 未认证";
  } else if (s.watcher.running) {
    dot.className = "dot running";
    wLabel.textContent = `自动监听中 (${s.watcher.interval_seconds}s)`;
    toggleBtn.textContent = "暂停自动监听";
    toggleBtn.className = "btn btn-secondary";
  } else {
    dot.className = "dot";
    wLabel.textContent = "待机（未开启自动轮询）";
    toggleBtn.textContent = "启动自动监听";
    toggleBtn.className = "btn btn-primary";
  }

  document.getElementById("github-identity").textContent = s.github_login
    ? `GitHub: @${s.github_login}`
    : `GitHub: ${s.github_error || "未登录"}`;
  document.getElementById("last-poll-meta").textContent = s.watcher.last_poll_at
    ? `最近轮询: ${s.watcher.last_poll_at.replace("T", " ").replace("Z", " UTC")}`
    : "最近轮询: 尚未执行";

  const cfgPathEl = document.getElementById("sidebar-config-path");
  cfgPathEl.textContent = s.config_path;
  cfgPathEl.title = s.config_path;

  const pending = s.counts.drafts_pending || 0;
  const badge = document.getElementById("nav-draft-badge");
  badge.textContent = String(pending);
  badge.className = pending > 0 ? "badge has-items" : "badge";

  document.getElementById("kpi-drafts").textContent = String(pending);
  document.getElementById("kpi-published").textContent = String(s.counts.published || 0);
  document.getElementById("kpi-users-agents").textContent = `${s.users_count} / ${s.agents_count}`;
  document.getElementById("kpi-skip-fail").textContent = `${s.counts.skipped || 0} / ${s.counts.failed || 0}`;

  // Active jobs
  const jobsWrap = document.getElementById("active-jobs-section");
  const jobsList = document.getElementById("active-jobs-list");
  const clearBtn = document.getElementById("btn-clear-jobs");
  if (s.jobs && s.jobs.length > 0) {
    jobsWrap.style.display = "block";
    const hasFinished = s.jobs.some((j) => j.status !== "running");
    if (clearBtn) clearBtn.style.display = hasFinished ? "inline-flex" : "none";
    jobsList.innerHTML = s.jobs
      .slice(0, 6)
      .map((j) => {
        const res = j.result || {};
        const detail = j.error
          ? `<span style="color:var(--danger)">${esc(j.error)}</span>`
          : res.detail
          ? esc(res.detail)
          : "Agent 正在只读分析 PR diff 与上下文...";
        const actions = [];
        if (j.status === "completed" && res.status && ["drafted", "dry_run", "draft_saved_locally"].includes(res.status)) {
          actions.push(`<button class="btn btn-sm btn-primary" onclick="jumpToDrafts()">去草稿箱查看</button>`);
        }
        if (j.status === "completed" && res.html_url) {
          actions.push(`<a class="btn btn-sm btn-secondary" href="${esc(res.html_url)}" target="_blank" rel="noopener">查看结果 ↗</a>`);
        }
        const timeNote = j.finished_at
          ? ` · 完成于 ${esc(j.finished_at.slice(11, 19))} UTC`
          : ` · 开始于 ${esc((j.created_at || "").slice(11, 19))} UTC`;
        return `
          <div class="job-item">
            <div class="job-top">
              <strong>${esc(j.repo)}#${j.pr_number}</strong>
              <span class="pill pill-${esc(j.status)}">${esc(j.status)}</span>
            </div>
            <div class="muted" style="font-size:12px;">Profile: ${esc(j.user)} · 模式: ${esc(j.publish_mode)}${timeNote}</div>
            <div class="activity-preview">${detail}</div>
            ${actions.length ? `<div class="inline-controls" style="margin-top:6px;">${actions.join("")}</div>` : ""}
          </div>`;
      })
      .join("");
  } else {
    jobsWrap.style.display = "none";
  }
}

function renderManualReviewSelectors() {
  const payload = state.configPayload;
  if (!payload) return;
  const cfg = payload.config;
  const dl = document.getElementById("repo-datalist");
  dl.innerHTML = (cfg.source.repos || []).map((r) => `<option value="${esc(r)}"></option>`).join("");
  const repoInput = document.getElementById("mr-repo");
  if (!repoInput.value && cfg.source.repos && cfg.source.repos.length > 0) {
    repoInput.value = cfg.source.repos[0];
  }
  const userSel = document.getElementById("mr-user");
  const prevUser = userSel.value;
  userSel.innerHTML = Object.keys(cfg.users || {})
    .map((u) => `<option value="${esc(u)}">${esc(u)} (${esc(cfg.users[u].agent)})</option>`)
    .join("");
  if (prevUser && cfg.users[prevUser]) userSel.value = prevUser;
}

function renderDashboardRecent() {
  const el = document.getElementById("dashboard-recent-list");
  if (!state.history.length) {
    el.innerHTML = '<div class="empty-state">暂无记录。可在左侧手动触发一次 PR dry-run，或在 PR 评论区 @ 对应用户。</div>';
    return;
  }
  el.innerHTML = state.history
    .slice(0, 8)
    .map((r) => {
      const isDraft = ["drafted", "dry_run", "draft_saved_locally"].includes(r.status);
      return `
        <div class="activity-item">
          <div class="activity-top">
            <div>
              <strong>${esc(r.repo)}#${r.pr_number}</strong>
              <span class="muted"> · @${esc(r.requester)} → ${esc(r.target_user)}</span>
            </div>
            <span class="pill pill-${esc(r.status)}">${esc(r.status)}</span>
          </div>
          <div class="activity-preview">${esc(r.summary_preview || r.detail || "无摘要")}</div>
          <div style="display:flex;justify-content:space-between;align-items:center;font-size:11.5px;" class="muted">
            <span>${esc(r.agent_name)} · ${esc(r.created_at)}</span>
            <div>
              ${isDraft ? `<a href="#" onclick="openDraftById(${r.id});return false;">查看草稿</a>` : ""}
              ${r.html_url ? ` · <a href="${esc(r.html_url)}" target="_blank" rel="noopener">GitHub</a>` : ""}
            </div>
          </div>
        </div>`;
    })
    .join("");
}

/* Drafts View */
function renderDraftsList() {
  const listEl = document.getElementById("drafts-list");
  if (!state.drafts.length) {
    listEl.innerHTML = '<div class="empty-state">当前没有待处理草稿。</div>';
    document.getElementById("draft-detail-panel").innerHTML =
      '<div class="empty-state">草稿箱为空。可以在「总览」里选一个 PR 跑一次 <code>dry-run</code> 或 <code>draft</code> 模式。</div>';
    return;
  }
  if (!state.selectedDraftId || !state.drafts.some((d) => d.id === state.selectedDraftId)) {
    state.selectedDraftId = state.drafts[0].id;
  }
  listEl.innerHTML = state.drafts
    .map((d) => {
      const active = d.id === state.selectedDraftId ? "active" : "";
      const inlineCount = (d.draft && d.draft.inline_comments ? d.draft.inline_comments.length : 0);
      return `
        <button class="draft-row ${active}" onclick="selectDraft(${d.id})">
          <div class="draft-row-meta">
            <span>${esc(d.repo)}#${d.pr_number}</span>
            <span class="pill pill-${esc(d.status)}">${esc(d.status)}</span>
          </div>
          <div class="draft-row-title">${esc((d.draft && d.draft.pr_title) || d.summary_preview || `PR #${d.pr_number}`)}</div>
          <div class="draft-row-meta">
            <span>→ ${esc(d.target_user)} (${esc(d.agent_name)})</span>
            <span>${inlineCount} 条行间 · ${esc(d.created_at.slice(5, 16).replace("T", " "))}</span>
          </div>
        </button>`;
    })
    .join("");
  renderSelectedDraft();
}

function renderSelectedDraft() {
  const panel = document.getElementById("draft-detail-panel");
  const item = state.drafts.find((d) => d.id === state.selectedDraftId);
  if (!item) {
    panel.innerHTML = '<div class="empty-state">请选择左侧草稿查看详情</div>';
    return;
  }
  const d = item.draft || {};
  const inlineList = d.inline_comments || [];
  const submitLabel = item.status === "drafted" ? "提交 Pending Review（COMMENT）" : "发布到 PR（COMMENT）";
  const bodyContent = d.review_body || d.summary_markdown || "";

  panel.innerHTML = `
    <div class="draft-header">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <h2 style="margin:0;">${esc(item.repo)}#${item.pr_number}</h2>
          <span class="pill pill-${esc(item.status)}">${esc(item.status)}</span>
          <span class="pill pill-skipped">${esc(d.response_mode || item.response_mode || "pr_review")}</span>
        </div>
        <div class="muted" style="margin-top:4px;font-size:12.5px;">
          ${esc(d.pr_title || "")} · 触发人 <code>@${esc(item.requester)}</code> → <code>${esc(item.target_user)}</code>
          · Agent <code>${esc(item.agent_name)}</code> · Commit <code>${esc((item.head_sha || "").slice(0, 12))}</code>
        </div>
      </div>
      <div class="draft-actions">
        ${d.pr_url ? `<a class="btn btn-secondary btn-sm" href="${esc(d.pr_url)}" target="_blank" rel="noopener">打开 PR ↗</a>` : ""}
        <button class="btn btn-secondary btn-sm" id="btn-toggle-draft-edit">${state.draftEditMode ? "预览效果" : "编辑正文"}</button>
        <button class="btn btn-ok btn-sm" id="btn-submit-draft">${submitLabel}</button>
        <button class="btn btn-danger btn-sm" id="btn-discard-draft">丢弃</button>
      </div>
    </div>

    ${
      state.draftEditMode
        ? `<div class="field">
             <label>评审总评正文（支持 Markdown；提交时会自动拦截 /approve 等敏感命令）</label>
             <textarea id="draft-edit-textarea" rows="14">${esc(bodyContent)}</textarea>
           </div>`
        : `<div class="md-preview">${renderMarkdownSafe(bodyContent)}</div>`
    }

    <div class="sub-section">
      <h3>行间检视评论（${inlineList.length} 条）</h3>
      ${
        inlineList.length
          ? inlineList
              .map((c) => {
                const loc = c.start_line ? `${c.path}:${c.start_line}-${c.line}` : `${c.path}:${c.line}`;
                return `
                  <div class="inline-comment-card">
                    <div class="inline-comment-head">
                      <code>${esc(loc)}</code>
                      <span class="pill pill-skipped">${esc(c.side || "RIGHT")}</span>
                    </div>
                    <div class="md-preview" style="border:none;padding:4px 0;background:transparent;">${renderMarkdownSafe(c.body)}</div>
                  </div>`;
              })
              .join("")
          : '<p class="muted">无行间评论（所有内容均在上方总评中）。</p>'
      }
    </div>

    ${item.local_draft_path ? `<p class="muted" style="font-size:12px;margin-top:12px;">本地草稿路径：<code>${esc(item.local_draft_path)}</code></p>` : ""}
  `;

  document.getElementById("btn-toggle-draft-edit").onclick = () => {
    if (state.draftEditMode) {
      const ta = document.getElementById("draft-edit-textarea");
      if (ta && item.draft) item.draft.review_body = ta.value;
    }
    state.draftEditMode = !state.draftEditMode;
    renderSelectedDraft();
  };

  document.getElementById("btn-submit-draft").onclick = () => {
    const edited = state.draftEditMode
      ? document.getElementById("draft-edit-textarea").value
      : d.review_body;
    openModal({
      title: "确认发布到 GitHub",
      bodyHtml: `<p>即将以 <strong>COMMENT</strong>（非 Approve）模式发布 <code>${esc(item.repo)}#${item.pr_number}</code> 的评审意见到 GitHub。确定继续？</p>`,
      footerHtml: `
        <button class="btn btn-secondary" onclick="closeModal()">取消</button>
        <button class="btn btn-ok" id="btn-confirm-submit">确认发布</button>
      `,
      onMount: () => {
        document.getElementById("btn-confirm-submit").onclick = async () => {
          const btn = document.getElementById("btn-confirm-submit");
          btn.disabled = true;
          try {
            const res = await api(`/api/drafts/${item.id}/submit`, {
              method: "POST",
              body: { body: edited },
            });
            closeModal();
            toast(`已发布：${res.detail}`, "ok");
            state.draftEditMode = false;
            await refreshAll();
          } catch (err) {
            toast(`发布失败：${err.message}`, "error");
            btn.disabled = false;
          }
        };
      },
    });
  };

  document.getElementById("btn-discard-draft").onclick = async () => {
    if (!confirm(`确定丢弃 ${item.repo}#${item.pr_number} 的草稿吗？`)) return;
    try {
      const res = await api(`/api/drafts/${item.id}/discard`, { method: "POST", body: {} });
      toast(res.detail || "草稿已丢弃", "ok");
      await refreshAll();
    } catch (err) {
      toast(`丢弃失败：${err.message}`, "error");
    }
  };
}

window.selectDraft = (id) => {
  state.selectedDraftId = id;
  state.draftEditMode = false;
  renderDraftsList();
};
window.openDraftById = (id) => {
  state.selectedDraftId = id;
  state.draftEditMode = false;
  setView("drafts");
};
window.jumpToDrafts = () => setView("drafts");

/* Users View */
function renderUsers() {
  const container = document.getElementById("users-cards");
  const cfg = state.configPayload && state.configPayload.config;
  if (!cfg) return;
  const entries = Object.entries(cfg.users || {});
  container.innerHTML = entries
    .map(([name, u]) => {
      const mentions = (u.mentions || []).map((m) => `<code>@${esc(m)}</code>`).join(" ");
      const kw = u.trigger_keywords && u.trigger_keywords.length ? u.trigger_keywords.join(", ") : "不限（Agent 自动过滤闲聊）";
      return `
        <div class="entity-card">
          <div class="entity-head">
            <div>
              <div class="entity-title">${esc(name)}</div>
              <div style="margin-top:4px;">${mentions}</div>
            </div>
            <span class="pill pill-${esc(u.publish_mode)}">${esc(u.publish_mode)}</span>
          </div>
          <div class="entity-kv">
            <span class="k">绑定 Agent</span><span><code>${esc(u.agent)}</code></span>
            <span class="k">触发关键词</span><span>${esc(kw)}</span>
            <span class="k">桌面通知</span><span>${u.notify_desktop ? "开启" : "关闭"}</span>
            <span class="k">Bot 代发</span><span>${u.post_as_bot ? esc(u.bot_label || "是") : "个人身份"}</span>
            <span class="k">语言 / 沙箱</span><span>${esc(u.language)} / ${esc(u.workspace_mode || "跟随全局")}</span>
          </div>
          <div class="entity-foot">
            <button class="btn btn-secondary btn-sm" onclick="editUserModal('${esc(name)}')">编辑</button>
            ${entries.length > 1 ? `<button class="btn btn-danger btn-sm" onclick="deleteUser('${esc(name)}')">删除</button>` : ""}
          </div>
        </div>`;
    })
    .join("");
}

window.editUserModal = (existingName = null) => {
  const cfg = state.configPayload.config;
  const u = existingName
    ? cfg.users[existingName]
    : {
        mentions: [""],
        agent: Object.keys(cfg.agents)[0] || "",
        publish_mode: "draft",
        repos: [],
        github_token_env: "",
        post_as_bot: false,
        bot_label: "",
        notify_desktop: true,
        notify_webhook_url_env: "",
        allow_casual_skip: true,
        trigger_keywords: [],
        allowed_author_associations: ["OWNER", "MEMBER", "COLLABORATOR"],
        allowed_requesters: [],
        allow_pr_author: true,
        allow_self_mention: false,
        review_draft_prs: false,
        workspace_mode: "",
        language: "zh-CN",
        extra_instructions: "",
        replace_existing_tool_draft: true,
      };

  const agentOpts = Object.keys(cfg.agents)
    .map((a) => `<option value="${esc(a)}" ${a === u.agent ? "selected" : ""}>${esc(a)} (${esc(cfg.agents[a].type)})</option>`)
    .join("");

  openModal({
    title: existingName ? `编辑用户：${existingName}` : "新增用户路由配置",
    bodyHtml: `
      <div class="form-grid">
        <div class="field">
          <label>配置名 (Profile Key)</label>
          <input type="text" id="u-name" value="${esc(existingName || "")}" ${existingName ? "disabled" : ""} placeholder="例如 Alice 或 ai-perf" />
        </div>
        <div class="field">
          <label>监听的 @handle（逗号分隔）</label>
          <input type="text" id="u-mentions" value="${esc((u.mentions || []).join(", "))}" placeholder="Alice, alice-dev" />
        </div>
        <div class="field">
          <label>绑定 Agent</label>
          <select id="u-agent">${agentOpts}</select>
        </div>
        <div class="field">
          <label>发布模式</label>
          <select id="u-publish-mode">
            <option value="draft" ${u.publish_mode === "draft" ? "selected" : ""}>draft（GitHub Pending 草稿）</option>
            <option value="auto" ${u.publish_mode === "auto" ? "selected" : ""}>auto（自动发 COMMENT）</option>
            <option value="dry-run" ${u.publish_mode === "dry-run" ? "selected" : ""}>dry-run（仅本地保存）</option>
          </select>
        </div>
        <div class="field">
          <label>触发关键词（可选，逗号分隔）</label>
          <input type="text" id="u-keywords" value="${esc((u.trigger_keywords || []).join(", "))}" placeholder="留空表示所有 @ 都由 Agent 判断" />
        </div>
        <div class="field">
          <label>限定仓库（可选，逗号分隔）</label>
          <input type="text" id="u-repos" value="${esc((u.repos || []).join(", "))}" placeholder="留空表示监听全局所有仓库" />
        </div>
        <div class="field">
          <label>独立 Token 环境变量名（可选）</label>
          <input type="text" id="u-token-env" value="${esc(u.github_token_env || "")}" placeholder="留空使用默认 gh/全局 Token" />
        </div>
        <div class="field">
          <label>输出语言</label>
          <input type="text" id="u-lang" value="${esc(u.language || "zh-CN")}" />
        </div>
        <div class="field checkbox-row"><label><input type="checkbox" id="u-casual-skip" ${u.allow_casual_skip ? "checked" : ""}/> 允许 Agent 跳过纯闲聊</label></div>
        <div class="field checkbox-row"><label><input type="checkbox" id="u-desktop" ${u.notify_desktop ? "checked" : ""}/> 桌面弹窗通知</label></div>
        <div class="field checkbox-row"><label><input type="checkbox" id="u-pr-author" ${u.allow_pr_author ? "checked" : ""}/> 允许 PR 作者触发</label></div>
        <div class="field checkbox-row"><label><input type="checkbox" id="u-self-mention" ${u.allow_self_mention ? "checked" : ""}/> 允许自己 @自己（召唤助手/自测）</label></div>
        <div class="field checkbox-row"><label><input type="checkbox" id="u-bot" ${u.post_as_bot ? "checked" : ""}/> Bot 代发标注模式</label></div>
        <div class="field full">
          <label>Bot 代发抬头（可选）</label>
          <input type="text" id="u-bot-label" value="${esc(u.bot_label || "")}" placeholder="例如：代表 @Alice 的 AI 预审助手" />
        </div>
        <div class="field full">
          <label>附加评审偏好 (extra_instructions)</label>
          <textarea id="u-extra" rows="3" placeholder="例如：重点关注内存安全、并发竞态与测试分层">${esc(u.extra_instructions || "")}</textarea>
        </div>
      </div>
    `,
    footerHtml: `
      <button class="btn btn-secondary" onclick="closeModal()">取消</button>
      <button class="btn btn-primary" id="btn-save-user">保存并热重载</button>
    `,
    onMount: () => {
      document.getElementById("btn-save-user").onclick = async () => {
        const name = (existingName || document.getElementById("u-name").value).trim();
        if (!name) return toast("请输入配置名", "error");
        const splitCsv = (id) =>
          document.getElementById(id).value.split(",").map((s) => s.trim()).filter(Boolean);
        const updatedCfg = structuredClone(state.configPayload.config);
        updatedCfg.users[name] = {
          ...u,
          mentions: splitCsv("u-mentions").length ? splitCsv("u-mentions") : [name],
          agent: document.getElementById("u-agent").value,
          publish_mode: document.getElementById("u-publish-mode").value,
          trigger_keywords: splitCsv("u-keywords"),
          repos: splitCsv("u-repos"),
          github_token_env: document.getElementById("u-token-env").value.trim(),
          language: document.getElementById("u-lang").value.trim() || "zh-CN",
          allow_casual_skip: document.getElementById("u-casual-skip").checked,
          notify_desktop: document.getElementById("u-desktop").checked,
          allow_pr_author: document.getElementById("u-pr-author").checked,
          allow_self_mention: document.getElementById("u-self-mention").checked,
          post_as_bot: document.getElementById("u-bot").checked,
          bot_label: document.getElementById("u-bot-label").value.trim(),
          extra_instructions: document.getElementById("u-extra").value.trim(),
        };
        try {
          state.configPayload = await api("/api/config", { method: "PUT", body: updatedCfg });
          closeModal();
          toast(`已保存用户 ${name}`, "ok");
          await refreshAll();
        } catch (err) {
          toast(`保存失败：${err.message}`, "error");
        }
      };
    },
  });
};

window.deleteUser = async (name) => {
  if (!confirm(`确定删除用户配置 "${name}" 吗？`)) return;
  const updatedCfg = structuredClone(state.configPayload.config);
  delete updatedCfg.users[name];
  try {
    state.configPayload = await api("/api/config", { method: "PUT", body: updatedCfg });
    toast(`已删除用户 ${name}`, "ok");
    await refreshAll();
  } catch (err) {
    toast(`删除失败：${err.message}`, "error");
  }
};

/* Agents View */
function renderAgents() {
  const container = document.getElementById("agents-cards");
  const payload = state.configPayload;
  if (!payload) return;
  const cfg = payload.config;
  const stMap = payload.agents_status || {};
  const entries = Object.entries(cfg.agents || {});
  container.innerHTML = entries
    .map(([name, a]) => {
      const st = stMap[name] || { available: false, info: "", used_by: [] };
      const inUse = st.used_by && st.used_by.length > 0;
      return `
        <div class="entity-card">
          <div class="entity-head">
            <div>
              <div class="entity-title">${esc(name)}</div>
              <div class="muted" style="font-size:12px;">类型：<code>${esc(a.type)}</code></div>
            </div>
            <span class="pill ${st.available ? "pill-ok" : "pill-danger"}">${st.available ? "可用" : "未就绪"}</span>
          </div>
          <div class="entity-kv">
            <span class="k">状态详情</span><span style="overflow-wrap:anywhere;">${esc(st.info || "--")}</span>
            <span class="k">模型</span><span>${esc(a.model || "默认")}</span>
            <span class="k">超时 / 沙箱</span><span>${a.timeout_seconds}s / ${esc(String(a.sandbox))}</span>
            <span class="k">绑定用户</span><span>${inUse ? st.used_by.map((u) => `<code>${esc(u)}</code>`).join(" ") : '<span class="muted">暂无</span>'}</span>
          </div>
          <div class="entity-foot">
            <button class="btn btn-secondary btn-sm" onclick="editAgentModal('${esc(name)}')">编辑</button>
            ${!inUse && entries.length > 1 ? `<button class="btn btn-danger btn-sm" onclick="deleteAgent('${esc(name)}')">删除</button>` : ""}
          </div>
        </div>`;
    })
    .join("");
}

window.editAgentModal = (existingName = null) => {
  const cfg = state.configPayload.config;
  const a = existingName
    ? cfg.agents[existingName]
    : {
        type: "agy",
        binary: "",
        model: "",
        effort: "high",
        timeout_seconds: 300,
        sandbox: true,
        restricted: true,
        tools: ["Read", "Grep", "Glob"],
        extra_args: [],
        env: {},
        command: [],
        base_url: "",
        api_key_env: "",
        max_tokens: 4096,
      };

  const types = ["agy", "claude", "codex", "gemini", "http_openai", "http_anthropic", "custom"];
  openModal({
    title: existingName ? `编辑 Agent：${existingName}` : "新增 Agent 引擎",
    bodyHtml: `
      <div class="form-grid">
        <div class="field">
          <label>Agent 名称</label>
          <input type="text" id="a-name" value="${esc(existingName || "")}" ${existingName ? "disabled" : ""} placeholder="例如 deepseek_api" />
        </div>
        <div class="field">
          <label>适配器类型</label>
          <select id="a-type">
            ${types.map((t) => `<option value="${t}" ${t === a.type ? "selected" : ""}>${t}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label>模型名（留空用 CLI 默认）</label>
          <input type="text" id="a-model" value="${esc(a.model || "")}" placeholder="例如 sonnet / deepseek-reasoner" />
        </div>
        <div class="field">
          <label>超时（秒）</label>
          <input type="number" id="a-timeout" min="15" max="1800" value="${a.timeout_seconds || 300}" />
        </div>
        <div class="field">
          <label>Effort（agy 可选：low/medium/high）</label>
          <input type="text" id="a-effort" value="${esc(a.effort || "")}" />
        </div>
        <div class="field">
          <label>自定义二进制路径（可选）</label>
          <input type="text" id="a-binary" value="${esc(a.binary || "")}" placeholder="默认从 PATH 查找" />
        </div>
        <div class="field">
          <label>HTTP Base URL（http_* 类型填写）</label>
          <input type="text" id="a-base-url" value="${esc(a.base_url || "")}" placeholder="https://api.deepseek.com/v1" />
        </div>
        <div class="field">
          <label>API Key 环境变量名（http_* 类型填写）</label>
          <input type="text" id="a-key-env" value="${esc(a.api_key_env || "")}" placeholder="DEEPSEEK_API_KEY" />
        </div>
        <div class="field full">
          <label>自定义命令参数（仅 custom 类型，空格分隔，支持 {prompt_file} {output_file}）</label>
          <input type="text" id="a-cmd" value="${esc((a.command || []).join(" "))}" placeholder="opencode run --file {prompt_file}" />
        </div>
        <div class="field checkbox-row"><label><input type="checkbox" id="a-sandbox" ${a.sandbox ? "checked" : ""}/> 启用只读沙箱</label></div>
        <div class="field checkbox-row"><label><input type="checkbox" id="a-restricted" ${a.restricted ? "checked" : ""}/> Claude Restricted 模式</label></div>
      </div>
    `,
    footerHtml: `
      <button class="btn btn-secondary" onclick="closeModal()">取消</button>
      <button class="btn btn-primary" id="btn-save-agent">保存并热重载</button>
    `,
    onMount: () => {
      document.getElementById("btn-save-agent").onclick = async () => {
        const name = (existingName || document.getElementById("a-name").value).trim();
        if (!name) return toast("请输入 Agent 名称", "error");
        const type = document.getElementById("a-type").value;
        const cmdStr = document.getElementById("a-cmd").value.trim();
        const sandboxChecked = document.getElementById("a-sandbox").checked;
        const updatedCfg = structuredClone(state.configPayload.config);
        updatedCfg.agents[name] = {
          ...a,
          type,
          binary: document.getElementById("a-binary").value.trim(),
          model: document.getElementById("a-model").value.trim(),
          effort: document.getElementById("a-effort").value.trim(),
          timeout_seconds: Number(document.getElementById("a-timeout").value) || 300,
          sandbox: type === "codex" ? (sandboxChecked ? "read-only" : "workspace-write") : sandboxChecked,
          restricted: document.getElementById("a-restricted").checked,
          base_url: document.getElementById("a-base-url").value.trim(),
          api_key_env: document.getElementById("a-key-env").value.trim(),
          command: cmdStr ? cmdStr.split(/\s+/) : [],
        };
        try {
          state.configPayload = await api("/api/config", { method: "PUT", body: updatedCfg });
          closeModal();
          toast(`已保存 Agent ${name}`, "ok");
          await refreshAll();
        } catch (err) {
          toast(`保存失败：${err.message}`, "error");
        }
      };
    },
  });
};

window.deleteAgent = async (name) => {
  if (!confirm(`确定删除 Agent "${name}" 吗？`)) return;
  const updatedCfg = structuredClone(state.configPayload.config);
  delete updatedCfg.agents[name];
  try {
    state.configPayload = await api("/api/config", { method: "PUT", body: updatedCfg });
    toast(`已删除 Agent ${name}`, "ok");
    await refreshAll();
  } catch (err) {
    toast(`删除失败：${err.message}`, "error");
  }
};

/* Sources View */
function renderSourcesForm() {
  const cfg = state.configPayload && state.configPayload.config;
  if (!cfg) return;
  document.getElementById("src-mode").value = cfg.source.mode;
  document.getElementById("gen-poll-interval").value = cfg.general.poll_interval_seconds;
  document.getElementById("src-repos").value = (cfg.source.repos || []).join("\n");
  document.getElementById("gen-ws-mode").value = cfg.general.default_workspace_mode;
  document.getElementById("gen-concurrency").value = cfg.general.max_concurrency;
  document.getElementById("src-token-env").value = cfg.source.github_token_env || "";
  document.getElementById("gen-max-diff").value = cfg.general.max_diff_bytes;
  document.getElementById("gen-rule-files").value = (cfg.general.rule_files || []).join(", ");
  document.getElementById("gen-local-map").value = Object.entries(cfg.general.local_repo_map || {})
    .map(([k, v]) => `${k}=${v}`)
    .join("\n");
  document.getElementById("src-notifications").checked = !!cfg.source.use_notifications;
  document.getElementById("src-watch-pr-body").checked = !!cfg.source.watch_pr_body;
  document.getElementById("src-wh-host").value = cfg.source.webhook_host;
  document.getElementById("src-wh-port").value = cfg.source.webhook_port;
  document.getElementById("src-wh-path").value = cfg.source.webhook_path;
  document.getElementById("src-wh-secret-env").value = cfg.source.webhook_secret_env || "";
}

async function saveSourcesForm() {
  const updatedCfg = structuredClone(state.configPayload.config);
  updatedCfg.source.mode = document.getElementById("src-mode").value;
  updatedCfg.general.poll_interval_seconds = Number(document.getElementById("gen-poll-interval").value) || 30;
  updatedCfg.source.repos = document.getElementById("src-repos").value
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
  updatedCfg.general.default_workspace_mode = document.getElementById("gen-ws-mode").value;
  updatedCfg.general.max_concurrency = Number(document.getElementById("gen-concurrency").value) || 2;
  updatedCfg.source.github_token_env = document.getElementById("src-token-env").value.trim();
  updatedCfg.general.max_diff_bytes = Number(document.getElementById("gen-max-diff").value) || 90000;
  updatedCfg.general.rule_files = document.getElementById("gen-rule-files").value
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const localMap = {};
  for (const line of document.getElementById("gen-local-map").value.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || !trimmed.includes("=")) continue;
    const idx = trimmed.indexOf("=");
    localMap[trimmed.slice(0, idx).trim()] = trimmed.slice(idx + 1).trim();
  }
  updatedCfg.general.local_repo_map = localMap;
  updatedCfg.source.use_notifications = document.getElementById("src-notifications").checked;
  updatedCfg.source.watch_pr_body = document.getElementById("src-watch-pr-body").checked;
  updatedCfg.source.webhook_host = document.getElementById("src-wh-host").value.trim() || "127.0.0.1";
  updatedCfg.source.webhook_port = Number(document.getElementById("src-wh-port").value) || 8787;
  updatedCfg.source.webhook_path = document.getElementById("src-wh-path").value.trim() || "/webhook/github";
  updatedCfg.source.webhook_secret_env = document.getElementById("src-wh-secret-env").value.trim();

  try {
    state.configPayload = await api("/api/config", { method: "PUT", body: updatedCfg });
    toast("配置已保存并热重载", "ok");
    await refreshAll();
  } catch (err) {
    toast(`保存失败：${err.message}`, "error");
  }
}

/* Ops View: History, Doctor, Daemon, Logs */
function renderHistory() {
  const tbody = document.getElementById("history-tbody");
  if (!state.history.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty-state">暂无历史记录</td></tr>';
    return;
  }
  tbody.innerHTML = state.history
    .map((r) => {
      const isDraft = ["drafted", "dry_run", "draft_saved_locally"].includes(r.status);
      return `
        <tr>
          <td>#${r.id}</td>
          <td><span class="pill pill-${esc(r.status)}">${esc(r.status)}</span></td>
          <td>
            ${r.html_url ? `<a href="${esc(r.html_url)}" target="_blank" rel="noopener">${esc(r.repo)}#${r.pr_number}</a>` : `${esc(r.repo)}#${r.pr_number}`}
            ${r.detail ? `<div class="muted" style="font-size:11.5px;max-width:260px;">${esc(r.detail)}</div>` : ""}
          </td>
          <td>@${esc(r.requester)} → <strong>${esc(r.target_user)}</strong></td>
          <td><code>${esc(r.agent_name)}</code> / ${esc(r.publish_mode)}</td>
          <td class="muted">${esc(r.created_at.replace("T", " ").replace("Z", ""))}</td>
          <td>
            <div class="inline-controls">
              ${isDraft ? `<button class="btn btn-sm btn-secondary" onclick="openDraftById(${r.id})">草稿</button>` : ""}
              <button class="btn btn-sm btn-ghost" onclick="rerunHistory(${r.id})">重跑(dry-run)</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");
}

window.rerunHistory = async (runId) => {
  try {
    await api(`/api/history/${runId}/rerun`, { method: "POST", body: { publish_mode: "dry-run" } });
    toast(`已触发 #${runId} 后台重跑（dry-run）`, "ok");
    await loadStatus();
  } catch (err) {
    toast(`重跑失败：${err.message}`, "error");
  }
};

async function runDoctor() {
  const el = document.getElementById("doctor-results");
  el.innerHTML = '<div class="muted">正在检测环境...</div>';
  try {
    const res = await api("/api/doctor");
    el.innerHTML = res.checks
      .map((c) => {
        const pillClass = c.ok ? "pill-ok" : c.warning ? "pill-warn" : "pill-danger";
        const pillText = c.ok ? "OK" : c.warning ? "WARN" : "FAIL";
        return `
          <div class="check-item">
            <div class="check-top">
              <strong>${esc(c.name)}</strong>
              <span class="pill ${pillClass}">${pillText}</span>
            </div>
            <div class="muted" style="font-size:12px;overflow-wrap:anywhere;">${esc(c.detail)}</div>
          </div>`;
      })
      .join("");
  } catch (err) {
    el.innerHTML = `<div class="muted" style="color:var(--danger)">检测失败：${esc(err.message)}</div>`;
  }
}

async function loadDaemon() {
  const target = document.getElementById("daemon-target").value;
  const el = document.getElementById("daemon-info");
  try {
    const info = await api(`/api/daemon?target=${encodeURIComponent(target)}`);
    el.innerHTML = `
      <div class="muted" style="font-size:12.5px;">
        路径：<code>${esc(info.unit_path)}</code> · 状态：
        <span class="pill ${info.installed ? "pill-ok" : "pill-skipped"}">${info.installed ? "已写入" : "未安装"}</span>
      </div>
      <pre class="code-block">${esc(info.content)}</pre>
      <div class="muted" style="font-size:12px;margin-bottom:4px;">启用命令：</div>
      <pre class="code-block">${esc(info.commands.join("\n"))}</pre>
    `;
  } catch (err) {
    el.innerHTML = `<div class="muted" style="color:var(--danger)">${esc(err.message)}</div>`;
  }
}

async function loadLogs() {
  try {
    const res = await api(`/api/logs?after=${state.lastLogSeq}`);
    if (res.logs && res.logs.length) {
      state.logs.push(...res.logs);
      if (state.logs.length > 400) state.logs = state.logs.slice(-400);
      state.lastLogSeq = state.logs[state.logs.length - 1].seq;
    }
    const box = document.getElementById("live-logs");
    box.textContent = state.logs.length
      ? state.logs.map((l) => `${l.time} [${l.level}] ${l.logger}: ${l.message}`).join("\n")
      : "暂无日志。";
    box.scrollTop = box.scrollHeight;
  } catch {
    // ignore transient poll errors
  }
}

/* Data loaders */
async function loadStatus() {
  state.status = await api("/api/status");
  renderStatus();
}
async function loadConfig() {
  state.configPayload = await api("/api/config");
  renderManualReviewSelectors();
  renderUsers();
  renderAgents();
  renderSourcesForm();
}
async function loadDrafts() {
  const res = await api("/api/drafts");
  state.drafts = res.drafts || [];
  renderDraftsList();
}
async function loadHistory() {
  const statusF = document.getElementById("hist-filter-status").value;
  const qs = statusF ? `?status=${encodeURIComponent(statusF)}` : "";
  const res = await api(`/api/history${qs}`);
  state.history = res.runs || [];
  renderDashboardRecent();
  renderHistory();
}

async function refreshAll() {
  try {
    await Promise.all([loadStatus(), loadConfig(), loadDrafts(), loadHistory()]);
  } catch (err) {
    toast(err.message, "error");
  }
}

/* Event wiring */
function initTheme() {
  const saved = localStorage.getItem("pma_theme") || "light";
  document.documentElement.setAttribute("data-theme", saved);
  document.getElementById("btn-theme-toggle").onclick = () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("pma_theme", next);
  };
}

function wireEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.onclick = () => setView(btn.dataset.view);
  });
  document.querySelectorAll("[data-goto]").forEach((el) => {
    el.onclick = () => setView(el.dataset.goto);
  });
  document.getElementById("modal-close").onclick = closeModal;
  document.getElementById("modal-backdrop").onclick = (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  };

  document.getElementById("btn-poll-now").onclick = async () => {
    const btn = document.getElementById("btn-poll-now");
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "轮询中...";
    try {
      const res = await api("/api/watcher/poll-now", { method: "POST", body: {} });
      const extra = res.matched_mentions > 0 ? "（已派发至后台评审，见下方任务进度）" : "";
      toast(`轮询完成：发现 ${res.candidate_events} 条候选评论，命中 ${res.matched_mentions} 条 @mention${extra}`, "ok");
      await refreshAll();
    } catch (err) {
      toast(`轮询失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  };

  document.getElementById("btn-toggle-watcher").onclick = async () => {
    const running = state.status && state.status.watcher && state.status.watcher.running;
    try {
      await api(running ? "/api/watcher/stop" : "/api/watcher/start", { method: "POST", body: {} });
      toast(running ? "已暂停自动监听" : "已启动自动监听", "ok");
      await loadStatus();
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("btn-load-open-prs").onclick = async () => {
    const repo = document.getElementById("mr-repo").value.trim();
    if (!repo) return toast("请先填写仓库 owner/repo", "error");
    const btn = document.getElementById("btn-load-open-prs");
    btn.disabled = true;
    try {
      const res = await api(`/api/repos/${repo}/prs`);
      const wrap = document.getElementById("open-prs-picker-wrap");
      const list = document.getElementById("open-prs-list");
      wrap.style.display = "block";
      if (!res.prs || !res.prs.length) {
        list.innerHTML = '<div class="muted" style="padding:8px;">该仓库暂无开放 PR</div>';
      } else {
        list.innerHTML = res.prs
          .map(
            (p) => `
            <button type="button" class="pr-pick-btn" onclick="pickOpenPR(${p.number})">
              <span><strong>#${p.number}</strong> ${esc(p.title)}</span>
              <span class="muted">@${esc(p.author)}${p.draft ? " · Draft" : ""}</span>
            </button>`
          )
          .join("");
      }
    } catch (err) {
      toast(`拉取开放 PR 失败：${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  };

  window.pickOpenPR = (num) => {
    document.getElementById("mr-pr-number").value = String(num);
    toast(`已选中 PR #${num}`);
  };

  document.getElementById("form-manual-review").onsubmit = async (e) => {
    e.preventDefault();
    const repo = document.getElementById("mr-repo").value.trim();
    const prNumber = Number(document.getElementById("mr-pr-number").value);
    const user = document.getElementById("mr-user").value;
    const publishMode = document.getElementById("mr-publish-mode").value;
    const question = document.getElementById("mr-question").value.trim();
    try {
      await api("/api/review-pr", {
        method: "POST",
        body: { repo, pr_number: prNumber, user, publish_mode: publishMode, question },
      });
      toast(`已提交 ${repo}#${prNumber} 评审任务（${publishMode}）`, "ok");
      await loadStatus();
    } catch (err) {
      toast(`提交失败：${err.message}`, "error");
    }
  };

  document.getElementById("btn-refresh-drafts").onclick = loadDrafts;
  document.getElementById("btn-clear-jobs").onclick = async () => {
    try {
      await api("/api/jobs/clear", { method: "POST", body: {} });
      await loadStatus();
    } catch (err) {
      toast(`清除失败：${err.message}`, "error");
    }
  };
  document.getElementById("btn-add-user").onclick = () => window.editUserModal(null);
  document.getElementById("btn-add-agent").onclick = () => window.editAgentModal(null);
  document.getElementById("btn-save-sources").onclick = saveSourcesForm;
  document.getElementById("btn-refresh-history").onclick = loadHistory;
  document.getElementById("hist-filter-status").onchange = loadHistory;
  document.getElementById("btn-run-doctor").onclick = runDoctor;
  document.getElementById("daemon-target").onchange = loadDaemon;
  document.getElementById("btn-install-daemon").onclick = async () => {
    const target = document.getElementById("daemon-target").value;
    try {
      await api("/api/daemon/install", { method: "POST", body: { target } });
      toast(`已写入 ${target} 服务定义文件`, "ok");
      await loadDaemon();
    } catch (err) {
      toast(err.message, "error");
    }
  };
  document.getElementById("btn-refresh-logs").onclick = loadLogs;
}

/* Boot */
initTheme();
wireEvents();
refreshAll().then(() => {
  runDoctor();
  loadLogs();
});

// Background auto-refresh (status + jobs every 5s; logs when on ops tab)
setInterval(async () => {
  try {
    const prevRunning =
      state.status && state.status.jobs ? state.status.jobs.some((j) => j.status === "running") : false;
    await loadStatus();
    const nowRunning =
      state.status && state.status.jobs ? state.status.jobs.some((j) => j.status === "running") : false;
    if (prevRunning && !nowRunning) {
      await Promise.all([loadDrafts(), loadHistory()]);
    }
    if (state.view === "ops" && document.getElementById("chk-auto-logs").checked) {
      await loadLogs();
    }
  } catch {
    // quiet retry
  }
}, 5000);
