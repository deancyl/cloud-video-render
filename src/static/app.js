(() => {
  "use strict";

  const state = {
    presets: [],
    activePresetId: "fast_free",
    accounts: [],
    runtimes: [],
    jobs: [],
    formDirty: false,
    logSeq: 0,
    logMode: "human", // "human" | "raw"
    autoScroll: true,
    logEntries: [],
    pendingFlowId: "",
    driveGuideAccount: "",
    confirmCallback: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeHttpsUrl(url) {
    const s = String(url || "").trim();
    return /^https:\/\//i.test(s) ? s : "";
  }

  function extractErrorMessage(data, fallback = "操作失败，请查看运行日志。") {
    if (!data || typeof data !== "object") return fallback;
    if (typeof data.message === "string" && data.message) return data.message;
    if (data.detail && typeof data.detail === "object" && data.detail.message) return String(data.detail.message);
    if (typeof data.detail === "string" && data.detail) return data.detail;
    return fallback;
  }

  function showError(msg) {
    $("errorBannerMsg").textContent = String(msg || "操作失败");
    $("errorBanner").classList.remove("hidden");
  }

  function clearError() {
    $("errorBanner").classList.add("hidden");
  }

  async function withButtonBusy(btn, busyText, fn) {
    if (!btn) return fn();
    const prevText = btn.textContent;
    btn.disabled = true;
    btn.textContent = busyText;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.textContent = prevText;
    }
  }

  async function api(path, opts = {}) {
    try {
      const resp = await fetch(path, {
        headers: { "Content-Type": "application/json" },
        ...opts,
      });
      const data = await resp.json().catch(() => ({}));
      return { status: resp.status, ok: resp.ok, data };
    } catch (err) {
      return { status: 0, ok: false, data: { message: `网络请求失败：${err.message || err}` } };
    }
  }

  function markDirty() {
    state.formDirty = true;
    $("dirtyBadge").classList.remove("hidden");
    renderSummaryBar();
  }

  function clearDirty() {
    state.formDirty = false;
    $("dirtyBadge").classList.add("hidden");
  }

  function hasSelectionInside(el) {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) return false;
    return el.contains(sel.anchorNode) || el.contains(sel.focusNode);
  }

  function isNearBottom(el) {
    return el.scrollHeight - el.scrollTop - el.clientHeight < 28;
  }

  function appendLogEntries(items) {
    if (!items || !items.length) return;
    const box = $("logBox");
    const stick = state.autoScroll && !hasSelectionInside(box) && isNearBottom(box);
    const frag = document.createDocumentFragment();
    for (const item of items) {
      state.logEntries.push(item);
      const div = document.createElement("div");
      div.className = `log-line ${item.level === "warn" ? "log-warn" : item.level === "error" ? "log-error" : ""}`;
      div.dataset.seq = String(item.seq);
      const ts = document.createElement("span");
      ts.className = "log-ts";
      ts.textContent = `[${item.ts}]`;
      const body = document.createElement("span");
      body.className = "log-body";
      body.textContent = state.logMode === "raw" ? (item.raw || item.human) : item.human;
      div.appendChild(ts);
      div.appendChild(body);
      frag.appendChild(div);
    }
    box.appendChild(frag);
    if (stick) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function rerenderLogTexts() {
    const box = $("logBox");
    const bySeq = new Map(state.logEntries.map((e) => [String(e.seq), e]));
    for (const node of box.children) {
      const e = bySeq.get(node.dataset.seq);
      if (!e) continue;
      const body = node.querySelector(".log-body");
      if (body) body.textContent = state.logMode === "raw" ? (e.raw || e.human) : e.human;
    }
  }

  function renderPresetCards() {
    const grid = $("presetCards");
    grid.innerHTML = "";
    for (const p of state.presets) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `preset-card ${p.id === state.activePresetId ? "active" : ""}`;
      btn.innerHTML = `
        <div class="preset-title"><span>${escapeHtml(p.icon)}</span><span>${escapeHtml(p.title)}</span></div>
        <div class="preset-sub">${escapeHtml(p.subtitle)}</div>
        <div class="badge-row">
          ${(p.badges || []).map((b) => `<span class="pill pill-${escapeHtml(b.tone || "slate")}">${escapeHtml(b.text)}</span>`).join("")}
        </div>
      `;
      btn.addEventListener("click", () => applyPreset(p.id, true));
      grid.appendChild(btn);
    }
  }

  function applyPreset(presetId, userTriggered = false) {
    const p = state.presets.find((x) => x.id === presetId) || state.presets[0];
    if (!p) return;
    state.activePresetId = p.id;
    $("gpuSelect").value = p.params.gpu || "T4";
    $("upscaleSelect").value = p.params.upscale || "none";
    $("lipsyncSelect").value = p.params.lipsync || "2d";
    $("cpuFallbackChk").checked = Boolean(p.params.allow_cpu_fallback);
    $("waitGpuInput").value = String(p.params.wait_for_gpu_sec || 0);
    $("encoderInput").value = p.params.encoder || "";
    $("selfDestructSelect").value = p.params.self_destruct === true ? "true" : (p.params.self_destruct === false ? "false" : "auto");
    renderPresetCards();
    if (userTriggered) markDirty();
    else renderSummaryBar();
  }

  function renderSummaryBar() {
    const gpu = $("gpuSelect").value;
    const upscale = $("upscaleSelect").value;
    const lipsync = $("lipsyncSelect").value;
    const acc = $("accountSelect").value || "自动 cost_aware";
    const waitSec = Number($("waitGpuInput").value || 0);
    const cpuFb = $("cpuFallbackChk").checked && upscale === "none" && lipsync === "2d";
    const sd = $("selfDestructSelect").value;
    const sdText = sd === "true" ? "强制完片自毁" : (sd === "false" ? "保留实例" : "Pro 自动自毁 / Free 保留");
    $("summaryBar").textContent =
      `当前策略：账号=${acc} · 硬件=${gpu} · 超分=${upscale} · 口型=${lipsync} · ` +
      `${cpuFb ? "允许降级 Free CPU" : (waitSec > 0 ? `0-CCU 排卡 ${waitSec}s` : "仅 GPU 运行")} · ${sdText}`;
  }

  function syncAccountDropdown() {
    const sel = $("accountSelect");
    const prev = sel.value;
    sel.innerHTML = `<option value="">自动路由 (cost_aware)</option>`;
    for (const a of state.accounts) {
      const opt = document.createElement("option");
      opt.value = a.account;
      const tier = (a.tier || "free").toUpperCase();
      const ccu = a.ccu_balance != null ? ` · ${Number(a.ccu_balance).toFixed(1)} CCU` : "";
      opt.textContent = `${a.account} (${tier}${ccu})`;
      sel.appendChild(opt);
    }
    if (prev) sel.value = prev;
  }

  function renderAccountsModal() {
    const wrap = $("accountsTable");
    wrap.innerHTML = "";
    if (!state.accounts.length) {
      wrap.innerHTML = `<div class="job-meta">尚未绑定任何 Google Colab 账号，请在下方完成 OAuth 授权。</div>`;
      return;
    }
    for (const a of state.accounts) {
      const row = document.createElement("div");
      row.className = "acc-row";
      const tierTone = a.tier === "pro" ? "amber" : "green";
      const safeAcc = escapeHtml(a.account);
      const safePath = escapeHtml(a.drive_root_path || "Antigravity_Cloud_Video_Renders");
      const safeTier = escapeHtml((a.tier || "free").toUpperCase());
      row.innerHTML = `
        <div>
          <div><strong>${safeAcc}</strong> <span class="pill pill-${tierTone}">${safeTier}</span></div>
          <div class="job-meta">Drive 隔离目录：<code>${safePath}</code>${a.ccu_balance != null ? ` · 余额 ${Number(a.ccu_balance).toFixed(2)} CCU` : ""}</div>
        </div>
        <div class="job-actions">
          <button class="btn btn-ghost btn-xs" data-act="preflight">Drive 体检</button>
          <button class="btn btn-danger-soft btn-xs" data-act="remove">解绑</button>
        </div>
      `;
      const btnPre = row.querySelector('[data-act="preflight"]');
      btnPre.addEventListener("click", () => runDrivePreflight(a.account, btnPre));
      row.querySelector('[data-act="remove"]').addEventListener("click", () => removeAccount(a.account));
      wrap.appendChild(row);
    }
  }

  function showModalFeedback(kind, title, message, actionRequired = null, folderUrl = "") {
    const box = $("modalDriveFeedback");
    box.className = `modal-feedback modal-feedback-${kind}`;
    box.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = title;
    const p = document.createElement("div");
    p.textContent = message;
    box.appendChild(strong);
    box.appendChild(p);
    const actions = document.createElement("div");
    actions.className = "banner-actions";
    if (actionRequired) {
      const targetUrl = safeHttpsUrl(actionRequired.url || actionRequired.enable_url);
      if (targetUrl) {
        const a = document.createElement("a");
        a.className = "btn btn-primary btn-xs";
        a.href = targetUrl;
        a.target = "_blank";
        a.rel = "noopener";
        a.textContent = actionRequired.button_label || "打开浏览器处理";
        actions.appendChild(a);
      }
      const recheck = document.createElement("button");
      recheck.type = "button";
      recheck.className = "btn btn-ghost btn-xs";
      recheck.textContent = "重新检测";
      recheck.addEventListener("click", () => runDrivePreflight(actionRequired.account || state.driveGuideAccount, recheck));
      actions.appendChild(recheck);
    } else if (safeHttpsUrl(folderUrl)) {
      const a = document.createElement("a");
      a.className = "btn btn-ghost btn-xs";
      a.href = safeHttpsUrl(folderUrl);
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = "打开 Drive 隔离目录";
      actions.appendChild(a);
    }
    if (actions.children.length) box.appendChild(actions);
    box.classList.remove("hidden");
  }

  function showDriveGuide(actionRequired, account) {
    if (!actionRequired) {
      $("driveGuideBanner").classList.add("hidden");
      return;
    }
    state.driveGuideAccount = account || actionRequired.account || "";
    $("driveGuideTitle").textContent = `Google Drive 前置操作（${actionRequired.code}）`;
    $("driveGuideMsg").textContent = actionRequired.message || "";
    const link = $("driveGuideLink");
    link.href = safeHttpsUrl(actionRequired.url || actionRequired.enable_url) || "#";
    link.textContent = actionRequired.button_label || "打开浏览器处理";
    $("driveGuideBanner").classList.remove("hidden");
  }

  async function runDrivePreflight(account, btnEl = null) {
    await withButtonBusy(btnEl, "体检中…", async () => {
      const res = await api("/api/drive/preflight", {
        method: "POST",
        body: JSON.stringify({ account, auto_enable: true, init_drive_folder: true }),
      });
      if (res.data && res.data.ok) {
        showDriveGuide(null);
        clearError();
        showModalFeedback(
          "ok",
          `账号 ${account} Google Drive 体检通过`,
          `邮箱：${res.data.user || "-"} · 配额项目：${res.data.quota_project || "-"} · 目录：${res.data.drive_root_path || "-"}`,
          null,
          res.data.drive_folder_url || "",
        );
      } else if (res.data && res.data.action_required) {
        showDriveGuide(res.data.action_required, account);
        showModalFeedback(
          "warn",
          `Google Drive 前置操作（${res.data.action_required.code}）`,
          res.data.action_required.message || res.data.message || "",
          res.data.action_required,
        );
      } else {
        const msg = extractErrorMessage(res.data, `账号 ${account} Google Drive 体检失败`);
        showModalFeedback("error", `账号 ${account} 体检失败`, msg);
        showError(msg);
      }
      await pollLogs();
    });
  }

  async function removeAccount(account) {
    openConfirm(
      `解绑账号 ${account}`,
      `确认解绑 Google 账号 ${account} 并删除其本地 OAuth 凭据吗？`,
      async () => {
        const res = await api("/api/accounts/remove", { method: "POST", body: JSON.stringify({ account }) });
        if (!res.ok) {
          showError(extractErrorMessage(res.data, `解绑账号 ${account} 失败`));
        } else {
          clearError();
        }
        await refreshBootstrap(false);
        renderAccountsModal();
        await pollLogs();
      },
    );
  }

  function renderJobs() {
    const list = $("jobsList");
    list.innerHTML = "";
    if (!state.jobs.length) {
      list.innerHTML = `<div class="job-meta">暂无提交记录。选好清单与预设即可点击「提交离线云端渲染」。</div>`;
      return;
    }
    for (const j of state.jobs) {
      const rs = j.remote_status || {};
      const pct = Number(rs.progress_pct ?? (j.status === "completed" ? 100 : 0));
      const eta = rs.eta_sec != null && j.status === "running" ? ` · 预计剩余 ${Math.round(rs.eta_sec)}s` : "";
      const segs = rs.total_segments ? ` · 分镜 ${rs.completed_segments || 0}/${rs.total_segments}` : "";
      const tone = j.status === "completed" ? "green" : (j.status === "failed" ? "danger" : "blue");
      const driveUrl = safeHttpsUrl(j.drive_folder_url);
      const card = document.createElement("div");
      card.className = "job-card";
      card.innerHTML = `
        <div class="job-top">
          <span class="job-id">${escapeHtml(j.job_id)}</span>
          <span class="pill pill-${tone}">${escapeHtml(j.status || "unknown")} ${pct.toFixed(0)}%</span>
        </div>
        <div class="job-meta">
          账号 ${escapeHtml(j.account)} · ${escapeHtml(j.gpu || "?")} · ${escapeHtml(j.upscale)}/${escapeHtml(j.lipsync)}${escapeHtml(segs)}${escapeHtml(eta)}
        </div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.min(100, Math.max(0, pct))}%"></div></div>
        <div class="job-actions">
          <button class="btn btn-ghost btn-xs" data-act="status">查询 Drive 进度</button>
          <button class="btn btn-primary btn-xs" data-act="pull" ${j.status === "completed" ? "" : "disabled"}>拉回本地 MP4</button>
          <button class="btn btn-ghost btn-xs" data-act="open-out">打开本地目录</button>
          ${driveUrl ? `<a class="btn btn-ghost btn-xs" href="${escapeHtml(driveUrl)}" target="_blank" rel="noopener">Drive 目录</a>` : ""}
          <button class="btn btn-danger-soft btn-xs" data-act="stop">停止云端实例</button>
        </div>
      `;
      const btnStatus = card.querySelector('[data-act="status"]');
      btnStatus.addEventListener("click", () => withButtonBusy(btnStatus, "同步中…", async () => {
        const res = await api(`/api/jobs/${encodeURIComponent(j.job_id)}/status`);
        if (!res.ok) showError(extractErrorMessage(res.data, "查询 Drive 进度失败"));
        else clearError();
        await refreshJobsOnly(false);
        await pollLogs();
      }));
      const btnPull = card.querySelector('[data-act="pull"]');
      btnPull.addEventListener("click", () => withButtonBusy(btnPull, "下载中…", async () => {
        const res = await api(`/api/jobs/${encodeURIComponent(j.job_id)}/pull`, { method: "POST" });
        if (!res.ok) showError(extractErrorMessage(res.data, "拉回本地 MP4 失败"));
        else clearError();
        await refreshJobsOnly(false);
        await pollLogs();
      }));
      card.querySelector('[data-act="open-out"]').addEventListener("click", async () => {
        const res = await api(`/api/jobs/${encodeURIComponent(j.job_id)}/open-output`, { method: "POST" });
        if (!res.ok) showError(extractErrorMessage(res.data, "打开本地目录失败"));
      });
      const btnStop = card.querySelector('[data-act="stop"]');
      btnStop.addEventListener("click", () => withButtonBusy(btnStop, "停止中…", async () => {
        const res = await api(`/api/jobs/${encodeURIComponent(j.job_id)}/stop`, { method: "POST" });
        if (!res.ok) showError(extractErrorMessage(res.data, "停止云端实例失败"));
        else clearError();
        await pollLogs();
      }));
      list.appendChild(card);
    }
  }

  function openConfirm(title, message, onConfirm) {
    $("confirmTitle").textContent = title;
    $("confirmMsg").textContent = message;
    state.confirmCallback = onConfirm;
    $("confirmModal").classList.remove("hidden");
    $("btnConfirmCancel").focus(); // Default focus strictly on Cancel
  }

  function closeConfirm() {
    $("confirmModal").classList.add("hidden");
    state.confirmCallback = null;
  }

  async function submitJob({ allowConcurrent = false, forceReplace = false } = {}) {
    const manifest = $("manifestInput").value.trim();
    if (!manifest) {
      alert("请先选择或生成分镜 manifest.json");
      return;
    }
    const sdRaw = $("selfDestructSelect").value;
    const payload = {
      manifest,
      account: $("accountSelect").value || null,
      gpu: $("gpuSelect").value,
      upscale: $("upscaleSelect").value,
      lipsync: $("lipsyncSelect").value,
      allow_cpu_fallback: $("cpuFallbackChk").checked,
      wait_for_gpu_sec: Number($("waitGpuInput").value || 0),
      reuse_bundle: $("reuseBundleInput").value.trim() || null,
      encoder: $("encoderInput").value.trim() || null,
      self_destruct: sdRaw === "true" ? true : (sdRaw === "false" ? false : null),
      force_replace: forceReplace,
      allow_concurrent: allowConcurrent,
    };

    const btn = $("btnSubmit");
    btn.disabled = true;
    btn.textContent = "提交中…";
    try {
      const res = await api("/api/jobs/submit", { method: "POST", body: JSON.stringify(payload) });
      if (res.status === 409 && res.data.code === "ACTIVE_JOB_CONFLICT") {
        openConfirm("检测到进行中任务", res.data.message, () => submitJob({ allowConcurrent: true, forceReplace }));
        return;
      }
      if (res.status === 409 && res.data.code === "RUNTIME_CONFLICT") {
        openConfirm(
          "检测到异构并行会话冲突",
          `${res.data.message}\n\n是否强制终止原会话并接管算力？`,
          () => submitJob({ allowConcurrent: true, forceReplace: true }),
        );
        return;
      }
      if (!res.data.ok && res.data.action_required) {
        showDriveGuide(res.data.action_required, payload.account || "");
        return;
      }
      if (res.data.ok) {
        clearError();
        clearDirty();
        await refreshJobsOnly(false);
      } else {
        showError(extractErrorMessage(res.data, "提交渲染任务失败"));
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "提交离线云端渲染";
      await pollLogs();
    }
  }

  async function refreshJobsOnly(syncRunning = false) {
    const query = syncRunning ? "?sync_running=true" : "";
    const res = await api(`/api/jobs${query}`);
    if (res.data && res.data.ok) {
      state.jobs = res.data.jobs || [];
      renderJobs();
    }
  }

  async function pollHealth() {
    const res = await api("/api/health");
    if (res.data && res.data.buildStale) {
      $("restartBanner").classList.remove("hidden");
    }
  }

  async function pollLogs() {
    const res = await api(`/api/logs?since=${state.logSeq}`);
    if (res.data && res.data.ok) {
      state.logSeq = res.data.last_seq || state.logSeq;
      appendLogEntries(res.data.items || []);
    }
  }

  async function refreshBootstrap(initial = false) {
    const res = await api("/api/bootstrap");
    if (!res.data || !res.data.ok) return;
    state.presets = res.data.presets || [];
    state.accounts = res.data.accounts || [];
    state.runtimes = res.data.runtimes || [];
    state.jobs = res.data.jobs || [];

    const cli = res.data.colab_cli || {};
    const badge = $("cliVerBadge");
    badge.textContent = `colab-cli ${cli.colab_cli_version || "unknown"}`;
    badge.className = `pill ${cli.colab_cli_outdated ? "pill-danger" : "pill-green"}`;
    if (cli.colab_cli_outdated) {
      $("cliOutdatedBanner").classList.remove("hidden");
    }

    syncAccountDropdown();
    if (initial && !state.formDirty) {
      applyPreset(state.activePresetId, false);
    }
    renderJobs();
  }

  function bindEvents() {
    for (const id of [
      "manifestInput", "accountSelect", "gpuSelect", "upscaleSelect",
      "lipsyncSelect", "waitGpuInput", "reuseBundleInput", "encoderInput",
      "selfDestructSelect", "cpuFallbackChk",
    ]) {
      $(id).addEventListener("change", markDirty);
      if ($(id).tagName === "INPUT") $(id).addEventListener("input", markDirty);
    }

    $("btnDismissError").addEventListener("click", clearError);

    $("btnPickManifest").addEventListener("click", () => withButtonBusy($("btnPickManifest"), "选择中…", async () => {
      const res = await api("/api/manifests/pick", { method: "POST" });
      if (!res.ok) {
        showError(extractErrorMessage(res.data, "打开文件选择框失败"));
      } else if (res.data && res.data.manifest_path) {
        clearError();
        $("manifestInput").value = res.data.manifest_path;
        markDirty();
      }
    }));

    $("btnInitMini").addEventListener("click", () => withButtonBusy($("btnInitMini"), "生成中…", async () => {
      const res = await api("/api/manifests/init-v14", { method: "POST", body: JSON.stringify({ mini: true }) });
      if (res.ok && res.data && res.data.manifest_path) {
        clearError();
        $("manifestInput").value = res.data.manifest_path;
        markDirty();
      } else {
        showError(extractErrorMessage(res.data, "生成 V14 冒烟清单失败"));
      }
      await pollLogs();
    }));

    $("btnInitFull").addEventListener("click", () => withButtonBusy($("btnInitFull"), "生成中…", async () => {
      const res = await api("/api/manifests/init-v14", { method: "POST", body: JSON.stringify({ mini: false }) });
      if (res.ok && res.data && res.data.manifest_path) {
        clearError();
        $("manifestInput").value = res.data.manifest_path;
        markDirty();
      } else {
        showError(extractErrorMessage(res.data, "生成 V14 完整清单失败"));
      }
      await pollLogs();
    }));

    $("btnSubmit").addEventListener("click", () => submitJob());
    $("btnRefreshJobs").addEventListener("click", () => withButtonBusy($("btnRefreshJobs"), "刷新中…", () => refreshJobsOnly(true)));

    $("btnAccounts").addEventListener("click", async () => {
      await refreshBootstrap(false);
      renderAccountsModal();
      $("modalDriveFeedback").classList.add("hidden");
      $("accountsModal").classList.remove("hidden");
    });
    $("btnCloseAccounts").addEventListener("click", () => $("accountsModal").classList.add("hidden"));

    $("btnLoginStart").addEventListener("click", () => withButtonBusy($("btnLoginStart"), "拉起授权…", async () => {
      const hint = $("loginHintInput").value.trim() || null;
      const res = await api("/api/accounts/login/start", {
        method: "POST",
        body: JSON.stringify({ account_hint: hint, open_browser: true }),
      });
      if (res.ok && res.data && res.data.flow_id) {
        clearError();
        state.pendingFlowId = res.data.flow_id;
        $("loginFinishRow").classList.remove("hidden");
        showModalFeedback("warn", "已发起 OAuth 授权", "请在弹出的浏览器中完成 Google 登录，然后将回调链接或授权码粘贴到下方。");
      } else {
        const msg = extractErrorMessage(res.data, "发起 OAuth 授权失败");
        showModalFeedback("error", "发起 OAuth 授权失败", msg);
        showError(msg);
      }
      await pollLogs();
    }));

    $("btnLoginFinish").addEventListener("click", () => withButtonBusy($("btnLoginFinish"), "绑定中…", async () => {
      const code = $("loginCodeInput").value.trim();
      if (!code || !state.pendingFlowId) {
        showModalFeedback("error", "缺少授权码", "请先粘贴浏览器返回的授权码或完整回调链接。");
        return;
      }
      const res = await api("/api/accounts/login/finish", {
        method: "POST",
        body: JSON.stringify({ flow_id: state.pendingFlowId, code }),
      });
      if (res.ok && res.data && res.data.ok) {
        clearError();
        $("loginCodeInput").value = "";
        $("loginFinishRow").classList.add("hidden");
        showModalFeedback("ok", "账号绑定成功", `已成功绑定账号：${res.data.account || ""}`);
        await refreshBootstrap(false);
        renderAccountsModal();
      } else {
        const msg = extractErrorMessage(res.data, "完成账号绑定失败");
        showModalFeedback("error", "账号绑定失败", msg);
        showError(msg);
      }
      await pollLogs();
    }));

    $("btnStopAllGpu").addEventListener("click", () => {
      openConfirm(
        "释放全部云端 GPU 算力",
        "确认停止全部已绑定 Colab 账号上的活跃云端运行时吗？",
        async () => {
          const res = await api("/api/runtimes/stop-all", { method: "POST" });
          if (!res.ok) showError(extractErrorMessage(res.data, "释放云端算力失败"));
          else clearError();
          await pollLogs();
        },
      );
    });

    $("btnDriveRecheck").addEventListener("click", () => {
      if (state.driveGuideAccount) runDrivePreflight(state.driveGuideAccount);
    });

    $("btnConfirmCancel").addEventListener("click", closeConfirm);
    $("btnConfirmProceed").addEventListener("click", async () => {
      const cb = state.confirmCallback;
      closeConfirm();
      if (cb) await cb();
    });

    $("btnLogMode").addEventListener("click", () => {
      state.logMode = state.logMode === "human" ? "raw" : "human";
      $("btnLogMode").textContent = state.logMode === "human" ? "当前：大白话" : "当前：原始日志";
      rerenderLogTexts();
    });

    $("btnPauseScroll").addEventListener("click", () => {
      state.autoScroll = !state.autoScroll;
      $("btnPauseScroll").textContent = state.autoScroll ? "自动滚底：开" : "自动滚底：暂停";
    });

    $("btnCopyLogs").addEventListener("click", async () => {
      const text = state.logEntries
        .map((e) => `[${e.ts}] ${state.logMode === "raw" ? (e.raw || e.human) : e.human}`)
        .join("\n");
      try {
        await navigator.clipboard.writeText(text);
        $("btnCopyLogs").textContent = "已复制";
        setTimeout(() => { $("btnCopyLogs").textContent = "复制全部日志"; }, 1200);
      } catch (_err) {
        /* ignore */
      }
    });
  }

  async function init() {
    bindEvents();
    await refreshBootstrap(true);
    if (state.jobs.some((j) => j.status === "running")) {
      await refreshJobsOnly(true);
    }
    await pollLogs();
    await pollHealth();
    setInterval(pollLogs, 2500);
    setInterval(pollHealth, 10000);
    setInterval(() => {
      const hasRunning = state.jobs.some((j) => j.status === "running");
      refreshJobsOnly(hasRunning);
    }, 15000);
  }

  init();
})();
