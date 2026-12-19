// Excel import, eligibility review and progress for single-account Douyin DM batches.
const DOUYIN_DM_BATCH_PATH = "/api/douyin/dm-batches";
const DOUYIN_DM_TASK_LABELS = {
  pending: "待发送", doing: "发送中", done: "已发送",
  failed: "未发送", uncertain: "待确认", canceled: "已取消",
};
const DOUYIN_DM_BATCH_LABELS = {
  running: "进行中", paused: "暂停待核对", completed: "已结束", canceled: "已取消",
};
let douyinDmBatchView = null;
let douyinDmBatchTimer = null;

function currentDouyinDmBatchView(view) {
  return view && douyinDmBatchView === view && PLATFORM === "douyin" && String(HUB_ACC) === view.accountId;
}

function refreshDouyinDmBatchPanel() {
  const panel = $("dm-batch-panel");
  const enabled = PLATFORM === "douyin" && Boolean(HUB_ACC);
  panel.hidden = !enabled;
  clearTimeout(douyinDmBatchTimer);
  if (!enabled || String(HUB_ACC) !== douyinDmBatchView?.accountId) {
    douyinDmBatchView = enabled ? { accountId: String(HUB_ACC), batch: null, revision: 0 } : null;
    $("dm-batch-file").value = "";
    $("dm-batch-content").value = "";
    $("dm-batch-recipient-list").replaceChildren();
    $("dm-batch-recipients").hidden = true;
    $("dm-batch-import-status").textContent = "";
    $("dm-batch-progress-status").textContent = "";
    showDouyinDmProgress();
  }
  const account = ACCOUNTS.find(item => String(item.id) === String(HUB_ACC));
  if (enabled) {
    douyinDmBatchView.accountLabel = account?.nickname ? `${account.nickname}（#${HUB_ACC}）` : `账号 #${HUB_ACC}`;
    $("dm-batch-account").textContent = `发送账号：${douyinDmBatchView.accountLabel}`;
  }
  updateDouyinDmBatchSelection();
  if (enabled && panel.open && HUB_TAB === "dm") refreshDouyinDmProgress();
}

function selectedDouyinDmRecipients() {
  return [...$("dm-batch-recipient-list").querySelectorAll("input:checked")].map(item => ({
    sec_uid: item.value,
    nickname: item.dataset.nickname,
  }));
}

function selectAllReviewedDouyinDmRecipients() {
  if (!currentDouyinDmBatchView(douyinDmBatchView) || douyinDmBatchView.busy) return;
  for (const item of $("dm-batch-recipient-list").querySelectorAll('input[type="checkbox"]')) {
    item.checked = true;
  }
  updateDouyinDmBatchSelection();
}

function updateDouyinDmBatchSelection() {
  const view = douyinDmBatchView;
  const count = selectedDouyinDmRecipients().length;
  const activeBatch = ["running", "paused"].includes(view?.batch?.status);
  $("dm-batch-file").disabled = !view || Boolean(view.busy);
  $("dm-batch-content").disabled = !view || Boolean(view.busy);
  $("dm-batch-recipients").disabled = Boolean(view?.busy);
  $("dm-batch-select-reviewed").disabled = !view || Boolean(view.busy) ||
    !$("dm-batch-recipient-list").querySelector('input[type="checkbox"]:not(:checked)');
  $("dm-batch-submit").disabled = !view || view.busy || activeBatch || !count || !$("dm-batch-content").value.trim();
  $("dm-batch-selection-status").textContent = activeBatch
    ? "请先处理当前批次，再创建新批次"
    : count ? `已确认 ${count} 位收件人` : "";
}

async function importDouyinDmBatch(input) {
  const view = douyinDmBatchView;
  const file = input.files[0];
  if (!currentDouyinDmBatchView(view) || view.busy || !file) return;
  view.busy = true;
  updateDouyinDmBatchSelection();
  const status = $("dm-batch-import-status");
  status.textContent = "正在读取 Excel…";
  try {
    const data = new FormData();
    data.append("file", file);
    const result = await api(DOUYIN_DM_BATCH_PATH + "/import", { method: "POST", body: data });
    if (!currentDouyinDmBatchView(view)) return;
    $("dm-batch-recipient-list").innerHTML = result.recipients.map(recipient => {
      const uid = esc(recipient.sec_uid);
      const nickname = esc(recipient.nickname || "");
      return `<label class="dm-batch-recipient"><input type="checkbox" value="${uid}" data-nickname="${nickname}">
        <span>${nickname ? `${nickname} <small>${uid}</small>` : uid}</span></label>`;
    }).join("");
    $("dm-batch-recipients").hidden = result.recipients.length === 0;
    status.textContent = `${result.recipients.length} 位可识别用户，合并 ${result.duplicates} 条重复记录，跳过 ${result.skipped} 条无效记录。`;
  } catch (error) {
    if (currentDouyinDmBatchView(view)) {
      $("dm-batch-recipient-list").replaceChildren();
      $("dm-batch-recipients").hidden = true;
      status.textContent = error.message;
    }
  } finally {
    if (currentDouyinDmBatchView(view)) {
      view.busy = false;
      input.value = "";
      updateDouyinDmBatchSelection();
    }
  }
}

async function submitDouyinDmBatch(event) {
  event.preventDefault();
  const view = douyinDmBatchView;
  if (!currentDouyinDmBatchView(view) || $("dm-batch-submit").disabled) return;
  const recipients = selectedDouyinDmRecipients();
  const content = $("dm-batch-content").value.trim();
  view.busy = true;
  updateDouyinDmBatchSelection();
  try {
    const approved = await uiConfirm({
      title: "确认批量发送",
      message: `账号「${view.accountLabel}」将向 ${recipients.length} 位已选收件人逐条发送。请确认他们已同意由此账号联系。`,
      detail: content,
      okText: "确认入队",
    });
    if (!approved || !currentDouyinDmBatchView(view)) return;
    const batch = await api(DOUYIN_DM_BATCH_PATH, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account_id: Number(view.accountId), recipients, content, confirmed_eligible: true }),
    });
    if (!currentDouyinDmBatchView(view)) return;
    applyDouyinDmBatch(view, batch);
    $("dm-batch-recipient-list").replaceChildren();
    $("dm-batch-recipients").hidden = true;
    $("dm-batch-content").value = "";
    $("dm-batch-import-status").textContent = "";
    toast(`批次 #${batch.id} 已入队`, "ok");
  } catch (error) {
    if (currentDouyinDmBatchView(view)) toast(error.message, "err");
  } finally {
    if (currentDouyinDmBatchView(view)) {
      view.busy = false;
      updateDouyinDmBatchSelection();
      refreshDouyinDmProgress();
    }
  }
}

function applyDouyinDmBatch(view, batch) {
  view.revision++;
  view.batch = batch;
  showDouyinDmProgress();
}

async function refreshDouyinDmProgress() {
  const view = douyinDmBatchView;
  const panel = $("dm-batch-panel");
  clearTimeout(douyinDmBatchTimer);
  if (!panel.open || panel.hidden || HUB_TAB !== "dm" || !panel.getClientRects().length
      || !currentDouyinDmBatchView(view) || view.loading) return;
  view.loading = true;
  const revision = view.revision;
  const status = $("dm-batch-progress-status");
  if (!view.loaded) status.textContent = "正在读取发送进度…";
  try {
    const [batch] = await api(`${DOUYIN_DM_BATCH_PATH}?account_id=${encodeURIComponent(view.accountId)}&latest_only=true`);
    if (!currentDouyinDmBatchView(view) || view.revision !== revision) return;
    view.batch = batch || null;
    view.loaded = true;
    status.textContent = "";
    showDouyinDmProgress();
    updateDouyinDmBatchSelection();
  } catch (error) {
    if (currentDouyinDmBatchView(view) && view.revision === revision) {
      status.textContent = error.message;
      view.loaded = false;
    }
  } finally {
    view.loading = false;
    if (currentDouyinDmBatchView(view) && panel.open
        && (!view.loaded || view.revision !== revision || ["running", "paused"].includes(view.batch?.status))) {
      douyinDmBatchTimer = setTimeout(refreshDouyinDmProgress, view.batch?.status === "running" ? 1000 : 5000);
    }
  }
}

function douyinDmTaskProgress(task) {
  const p = task.progress;
  if (!p || task.status === "pending" || task.status === "canceled") return "";
  const stages = {
    open_page: "打开浏览器", navigation: "进入目标主页", entry: "等待主页私信按钮",
    entry_click: "打开私信", editor_lookup: "等待会话", no_panel: "等待私信窗口",
    shell_only: "等待聊天区域加载", list_waiting: "等待首位昵称匹配", list_opening: "等待目标会话打开",
    list_unverified: "等待收件人信息匹配",
    no_editor: "等待输入框", unknown_peer: "核对聊天标题", wrong_peer: "收件人不一致",
    switching_peer: "等待切换到目标会话",
    ready: "会话就绪", before_fill: "核对会话", fill: "填写私信", button_lookup: "等待发送按钮",
    before_submit: "提交前检查", receipt: "等待平台回执", accepted: "平台已确认",
    ambiguous: "存在多个候选", restricted: "页面限制发送", draft: "已有草稿",
    stale_panel: "检测到残留会话", changed: "会话已变化", frame_error: "页面检查异常",
  };
  if (task.status === "doing") return stages[p.stage] || "检查页面";
  if (task.status === "failed" && stages[p.stage]) return "停止于" + stages[p.stage];
  return "";
}

function showDouyinDmProgress() {
  const batch = douyinDmBatchView?.batch;
  const progress = $("dm-batch-progress");
  if (!batch) { setHtmlIfChanged(progress, ""); return; }
  const countText = Object.entries(DOUYIN_DM_TASK_LABELS)
    .map(([status, label]) => `${label} ${batch.counts[status] || 0}`).join(" · ");
  const canCancel = batch.counts.pending > 0;
  const batchId = Number(batch.id);
  const tasks = batch.tasks.map(task => {
    const taskId = Number(task.id);
    const progressText = douyinDmTaskProgress(task);
    const review = task.status === "uncertain" && String(task.error || "").startsWith("peer_review:");
    const error = String(task.error || "").replace(/^(write_uncertain|peer_review):/, "");
    const diagnostic = error.match(/。((?:opened_entry|state|stage)=[\s\S]*)$/)?.[1];
    const reason = diagnostic ? error.slice(0, -diagnostic.length) : error;
    return `<div class="dm-batch-task">
      <div><b>${esc(task.target_nick || task.target_sec_uid)}</b> · ${esc(DOUYIN_DM_TASK_LABELS[task.status] || task.status)}</div>
      ${progressText ? `<small>${esc(progressText)}</small>` : ""}
      ${reason ? `<small>${esc(reason)}</small>` : ""}
      ${diagnostic ? `<details><summary>诊断详情</summary><small>${esc(diagnostic)}</small></details>` : ""}
      ${review ? "<small>旧版任务尚未提交，可重试或跳过。</small>" : ""}
      ${review ? `<div class="dm-batch-actions">
        <button type="button" class="ghost sm" onclick="retryUnsubmittedDm(${batchId},${taskId})">重试这条未提交任务</button>
        <button type="button" class="ghost sm" onclick="resolveDouyinDmBatchTask(${batchId},${taskId},false)">核对后跳过此人并继续</button>
      </div>` : task.status === "uncertain" ? `<div class="dm-batch-actions">
        <button type="button" class="ghost sm" onclick="resolveDouyinDmBatchTask(${batchId},${taskId},true)">确认已发送</button>
        <button type="button" class="ghost sm" onclick="resolveDouyinDmBatchTask(${batchId},${taskId},false)">确认未发送</button>
      </div>` : ""}
    </div>`;
  }).join("");
  setHtmlIfChanged(progress, `<div class="dm-batch-actions"><b>${esc(DOUYIN_DM_BATCH_LABELS[batch.status] || batch.status)}</b>
    <span>${countText}</span>
    ${canCancel ? `<button type="button" class="ghost sm" onclick="cancelDouyinDmBatch(${batchId})">取消待发送</button>` : ""}
    </div>
    <div class="dm-batch-task-list">${tasks}</div>`);
}

async function updateDouyinDmBatch(view, path, options, confirmation) {
  if (!currentDouyinDmBatchView(view) || view.busy) return;
  view.busy = true;
  updateDouyinDmBatchSelection();
  try {
    if (!(await uiConfirm(confirmation)) || !currentDouyinDmBatchView(view)) return;
    const batch = await api(DOUYIN_DM_BATCH_PATH + path, options);
    if (currentDouyinDmBatchView(view)) applyDouyinDmBatch(view, batch);
  } catch (error) {
    if (currentDouyinDmBatchView(view)) toast(error.message, "err");
  } finally {
    if (currentDouyinDmBatchView(view)) {
      view.busy = false;
      updateDouyinDmBatchSelection();
      refreshDouyinDmProgress();
    }
  }
}

function cancelDouyinDmBatch(batchId) {
  return updateDouyinDmBatch(douyinDmBatchView, `/${batchId}/cancel`, { method: "POST" }, {
    title: "取消未发送任务", message: "取消这个批次中尚未开始发送的任务。", okText: "确认取消", danger: true,
  });
}

function retryUnsubmittedDm(batchId, taskId) {
  return updateDouyinDmBatch(douyinDmBatchView, `/${batchId}/resolve`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({task_id: taskId, confirmed_sent: false, retry_unsubmitted: true}),
  }, {
    title: "重新执行这条未提交的私信？",
    message: "请确认没有手动发送过。重新执行时将自动匹配收件人并发送。",
    okText: "重新执行",
  });
}

function resolveDouyinDmBatchTask(batchId, taskId, confirmedSent) {
  return updateDouyinDmBatch(douyinDmBatchView, `/${batchId}/resolve`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ task_id: taskId, confirmed_sent: confirmedSent }),
  }, {
    title: confirmedSent ? "确认这条私信已发送" : "确认这条私信未发送",
    message: "请先在抖音会话中核对结果。确认后，剩余任务按原队列继续执行。",
    okText: "保存核对结果",
  });
}
