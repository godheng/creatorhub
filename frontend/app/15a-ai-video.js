const AI_VIDEO_MODES = { text_to_video: "文生视频", image_to_video: "图生视频" };
const AI_VIDEO_JOB_LABEL = { queued: "排队中", generating: "生成中", ready: "已生成", failed: "生成失败", unavailable: "成片不可用", uncertain: "结果确认中" };
const AI_VIDEO_PILL = { queued: "pending", generating: "downloading", ready: "done", failed: "failed", unavailable: "failed", uncertain: "downloading" };
const AI_VIDEO_LEDGER = { credit: "测试入账", freeze: "冻结", consume: "消耗", release: "解冻", refund: "返还" };

const AiVideo = (() => {
  const base = "/api/ai-video";
  const drafts = new Map();
  let platform = "", data = null, selected = "", loadSerial = 0, assetRequest = 0;
  const playbackErrors = new Set();
  let rechecking = false;
  let pendingGeneration = false, pendingPublication = false, publication = null;
  const active = () => CURRENT_TAB === "ai-video" && !GLOBAL_MODE;
  const input = () => {
    if (!drafts.has(platform)) drafts.set(platform, {
      mode: "text_to_video", description: "", prompt: "", file: null, url: "", optimization: "", retryId: "",
      inputSerial: 0, editSerial: 0, optimizeSerial: 0, optimizing: false, optState: "", message: "",
    });
    return drafts.get(platform);
  };
  const job = () => data?.jobs.find(row => row.id === selected);
  const text = (id, value) => { $(id).textContent = value; };
  const message = value => {
    input().message = value;
    text("av-message", value);
  };
  function showForm() {
    const draft = input(), isImage = draft.mode === "image_to_video";
    $("av-mode-text").setAttribute("aria-pressed", String(!isImage));
    $("av-mode-image").setAttribute("aria-pressed", String(isImage));
    $("av-image-field").hidden = !isImage;
    text("av-description-label", isImage ? "视频描述（选填）" : "视频描述");
    text("av-description-hint", isImage ? "有想要的镜头或动作，可以补充在这里。" : "用自己的话描述想要的画面。");
    text("av-optimize", draft.optimizing ? "优化中…" : isImage ? "提交素材" : "提交描述");
    text("av-opt-state", draft.optState);
    text("av-message", draft.message || data?.reason || "");
    $("av-description").value = draft.description;
    $("av-prompt").value = draft.prompt;
    $("av-optimize").disabled = !data?.enabled;
    $("av-generate").disabled = !data?.generation_available || !draft.optimization || !draft.prompt.trim() || pendingGeneration;
    $("av-new").disabled = pendingGeneration;
    text("av-generate", draft.retryId ? "确认重新生成" : "生成视频");
    const crop = $("av-crop");
    if (draft.url) {
      if (crop.getAttribute("src") !== draft.url) crop.src = draft.url;
    } else crop.removeAttribute("src");
    crop.hidden = !draft.url;
    $("av-crop-note").hidden = !draft.url;
    text("av-file-name", draft.file?.name || "选择一张参考图片");
  }

  function renderJobs(rows, id) {
    setHtmlIfChanged($(id), rows.map(row => {
      const amount = { consume: "已扣 ", release: "已解冻 ", refunded: "已返还 ", frozen: "冻结 " }[row.billing] || "冻结 ";
      return `<tr><td><b>${esc(row.title)}</b></td><td>${AI_VIDEO_MODES[row.mode]}</td>
        <td><span class="pill ${AI_VIDEO_PILL[row.status]}">${AI_VIDEO_JOB_LABEL[row.status]}</span><div class="mut">${esc(row.error)}</div></td>
        <td>${amount}${Number(row.points)}</td><td><button type="button" class="ghost sm av-link" data-av-job="${esc(row.id)}">${row.status === "ready" ? "查看" : "查看进度"}</button>${["failed", "unavailable"].includes(row.status) ? `<button type="button" class="ghost sm" data-av-regenerate="${esc(row.id)}">重新生成</button>` : ""}</td></tr>`;
    }).join("") || '<tr><td colspan="5" class="mut av-empty">暂无生成记录</td></tr>');
  }

  function render() {
    text("av-balance", data?.enabled ? data.available + " 积分" : "—");
    text("av-quote", data?.enabled ? data.quote_points + " 积分" : "—");
    text("av-price", data?.enabled ? "(¥" + Number(data.quote_points).toFixed(2) + ")" : "");
    $("av-test").hidden = !data?.test;
    $("av-ledger-open").disabled = !data?.enabled;
    showForm();
    const rows = data?.jobs || [];
    renderJobs(rows.slice(0, 3), "av-recent-rows");
    renderJobs(rows, "av-record-rows");
    const row = job(), publication = row?.publication;
    const status = $("av-publish-status");
    status.className = "pill " + (publication ? pubStatusPill(publication) : "pending");
    status.textContent = publication ? pubStatusLabel(publication) : "未发布";
    text("av-preview-title", row?.title || "暂无成片");
    text("av-empty-preview", row ? (row.error || AI_VIDEO_JOB_LABEL[row.status]) : "生成完成后可在这里预览");
    const ready = Boolean(row?.preview_url);
    $("av-empty-preview").hidden = ready;
    $("av-player").hidden = !ready;
    const previewSource = ready ? row.preview_url + "?v=" + encodeURIComponent(row.updated_at) : "";
    const previewLoaded = ready && player.getAttribute("src") === previewSource && player.readyState >= 2;
    $("av-publish-open").disabled = !previewLoaded || playbackErrors.has(row?.id) || !data?.publish_available;
    $("av-retry-play").hidden = !(row && (row.status === "uncertain" || row.status === "ready" && playbackErrors.has(row.id)));
    $("av-retry-play").disabled = rechecking;
    text("av-publish-label", publication?.status === "failed" ? "重试发布" : publication ? "查看发布" : "一键发布");
    if (ready && player.getAttribute("src") !== previewSource) {
      player.src = previewSource;
    } else if (!ready && player.hasAttribute("src")) {
      player.pause();
      player.removeAttribute("src");
      player.load();
    }
  }

  async function refresh({ showError = false } = {}) {
    if (!active()) return;
    const serial = ++loadSerial, pf = platform;
    try {
      const response = await apiFetch(base + "/workbench?platform=" + pf);
      if (!response.ok) throw new Error("暂时无法读取 AI 视频状态，请重试");
      const snapshot = await response.json();
      if (!active() || serial !== loadSerial || platform !== pf) return;
      data = snapshot;
      if (!selected) selected = data.jobs[0]?.id || "";
      render();
    } catch (err) {
      if (showError && active() && serial === loadSerial) message(err.message);
    }
  }

  function navigate() {
    $("av-points").hidden = !active();
    if (!active() || platform !== PLATFORM) {
      for (const dialog of document.querySelectorAll(".av-dialog[open]")) dialog.close();
      $("av-video").pause();
      assetRequest++;
    }
    if (!active()) return;
    if (platform !== PLATFORM) {
      platform = PLATFORM;
      data = null;
      selected = "";
      $("av-image").value = "";
      render();
    }
    refresh({ showError: true });
  }

  function changeSource(draft) {
    draft.inputSerial++;
    draft.optimization = "";
    draft.optState = "";
    draft.optimizing = false;
  }

  function setMode(mode) {
    const draft = input();
    if (draft.mode === mode) return;
    draft.mode = mode;
    changeSource(draft);
    message("");
    showForm();
  }

  $("av-mode-text").onclick = () => setMode("text_to_video");
  $("av-mode-image").onclick = () => setMode("image_to_video");
  $("av-new").onclick = () => {
    const draft = input();
    changeSource(draft);
    if (draft.url) URL.revokeObjectURL(draft.url);
    drafts.delete(platform);
    $("av-image").value = "";
    showForm();
  };
  $("av-description").oninput = event => {
    const draft = input();
    draft.description = event.target.value;
    changeSource(draft);
    showForm();
  };
  $("av-prompt").oninput = event => {
    const draft = input();
    draft.prompt = event.target.value;
    draft.editSerial++;
    showForm();
  };
  $("av-image").onchange = event => {
    const draft = input(), file = event.target.files[0];
    if (!file) return;
    if (file.size > 10 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      message("请选择 10 MiB 以内的 JPG、PNG 或 WebP 静态图片");
      event.target.value = "";
      return;
    }
    if (draft.url) URL.revokeObjectURL(draft.url);
    draft.file = file;
    draft.url = URL.createObjectURL(file);
    changeSource(draft);
    message("");
    showForm();
  };
  $("av-crop").onerror = () => {
    if (!$("av-crop").getAttribute("src")) return;
    const draft = input();
    URL.revokeObjectURL(draft.url);
    draft.file = null;
    draft.url = "";
    changeSource(draft);
    message("参考图无法预览，请重新选择");
    showForm();
  };

  $("av-optimize").onclick = async () => {
    const draft = input(), pf = platform;
    if (draft.mode === "text_to_video" && !draft.description.trim()) return message("请填写视频描述");
    if (draft.mode === "image_to_video" && !draft.file) return message("请选择一张参考图片");
    const serial = ++draft.optimizeSerial, source = draft.inputSerial, edit = draft.editSerial;
    const current = () => draft.optimizeSerial === serial && draft.inputSerial === source;
    const form = new FormData();
    form.set("platform", pf);
    form.set("mode", draft.mode);
    form.set("description", draft.description.trim());
    if (draft.mode === "image_to_video") form.set("image", draft.file);
    draft.optimizing = true;
    message("");
    showForm();
    try {
      const result = await api(base + "/optimize", { method: "POST", body: form });
      if (!current()) return;
      const edited = draft.editSerial !== edit;
      if (!edited) draft.prompt = result.prompt;
      draft.optimization = result.id;
      draft.optState = edited ? "已保留编辑" : "● 已优化";
    } catch (err) {
      if (current()) draft.message = err.message;
    } finally {
      if (current()) {
        draft.optimizing = false;
        if (active() && platform === pf) showForm();
      }
    }
  };

  function jsonPost(path, body) {
    return api(base + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }

  $("av-generate").onclick = async event => {
    if (event.detail > 1) return;
    const draft = input(), pf = platform;
    if (pendingGeneration || !draft.optimization || !data?.generation_available || !draft.prompt.trim()) return;
    pendingGeneration = true;
    message("");
    showForm();
    try {
      const result = await jsonPost("/jobs", {
        platform: pf, optimization_id: draft.optimization, prompt: draft.prompt, quote_points: data.quote_points, retry_id: draft.retryId,
      });
      if (platform === pf) selected = result.id;
      draft.retryId = "";
      draft.message = "已加入生成队列。";
    } catch (err) {
      draft.message = err.message;
    } finally {
      pendingGeneration = false;
      if (active()) {
        showForm();
        refresh();
      }
    }
  };

  function openJob(id) {
    selected = id;
    window.CreatorHubWorkbench?.showSection("ai-video", "generate");
    render();
  }

  $("av-all").onclick = () => window.CreatorHubWorkbench?.showSection("ai-video", "records");
  for (const id of ["av-recent-rows", "av-record-rows"]) {
    $(id).onclick = event => {
      const button = event.target.closest("[data-av-job]");
      if (button) openJob(button.dataset.avJob);
      const retry = event.target.closest("[data-av-regenerate]");
      if (retry) restoreInputs(retry.dataset.avRegenerate).catch(err => message(err.message));
    };
  }

  async function restoreInputs(id) {
    const pf = platform, draft = input(), serial = ++draft.inputSerial;
    const original = await api(base + "/jobs/" + id + "/inputs");
    let file = null;
    if (original.reference_url) {
      const response = await apiFetch(original.reference_url);
      if (!response.ok) throw new Error("原参考图读取失败，请重试");
      file = new File([await response.blob()], "原任务参考图.jpg", { type: "image/jpeg" });
    }
    if (platform !== pf || draft.inputSerial !== serial) return;
    if (draft.url) URL.revokeObjectURL(draft.url);
    Object.assign(draft, { mode: original.mode, description: original.description,
      prompt: original.prompt, optimization: original.optimization_id, retryId: id,
      file, url: file ? URL.createObjectURL(file) : "", optimizing: false,
      optState: "已恢复原任务输入", message: "请核对输入和当前报价，点击确认重新生成后创建新任务。" });
    draft.editSerial++;
    await refresh();
    openJob(id);
  }

  async function recheckPlayback() {
    const row = job(), pf = platform;
    if (!row || rechecking) return;
    rechecking = true;
    render();
    try {
      const result = await api(base + "/jobs/" + row.id + "/recheck", { method: "POST" });
      if (platform !== pf || selected !== row.id) return;
      if (result.status === "ready") {
        player.load();
      }
      message(result.status === "ready" ? "成片复查通过，请重试播放。" : "");
      await refresh();
    } catch (err) { if (platform === pf) message(err.message); }
    finally { rechecking = false; if (active()) render(); }
  }

  const player = $("av-video"), play = $("av-play");
  $("av-stage").addEventListener("contextmenu", event => event.preventDefault());
  $("av-retry-play").onclick = recheckPlayback;
  player.onloadeddata = () => {
    const row = job();
    const source = row?.preview_url ? row.preview_url + "?v=" + encodeURIComponent(row.updated_at) : "";
    if (row?.status !== "ready" || player.getAttribute("src") !== source || player.readyState < 2) return;
    playbackErrors.delete(row.id);
    render();
  };
  player.onerror = () => {
    if (!job()?.preview_url) return;
    playbackErrors.add(selected);
    message("播放失败，请重试播放。服务端将复查原任务成片。");
    render();
  };
  play.onclick = async () => {
    if (!player.paused) return player.pause();
    try { await player.play(); } catch (_) { playbackErrors.add(selected); message("播放失败，请重试播放。"); render(); }
  };
  const showPlay = () => {
    play.setAttribute("aria-label", player.paused ? "播放" : "暂停");
    play.innerHTML = ic(player.paused ? "i-play" : "i-pause");
    play.classList.toggle("is-playing", !player.paused);
    const remaining = player.currentTime && !player.ended ? Math.max(0, Math.ceil(5 - player.currentTime)) : 5;
    text("av-time", "00:0" + remaining);
  };
  for (const event of ["play", "pause", "ended", "timeupdate", "emptied"]) player.addEventListener(event, showPlay);

  for (const button of document.querySelectorAll("[data-av-close]")) {
    button.onclick = () => button.closest("dialog").close();
  }

  $("av-ledger-open").onclick = async () => {
    const dialog = $("av-ledger-dialog");
    dialog.showModal();
    text("av-ledger-total", "可用 " + data.available + " 积分 · 冻结 " + data.frozen + " 积分");
    $("av-ledger-rows").innerHTML = "";
    try {
      const entries = await api(base + "/ledger");
      if (!dialog.open) return;
      $("av-ledger-rows").innerHTML = entries.map(entry => `<tr>
        <td>${esc(new Date(entry.created_at).toLocaleString())}</td><td>${AI_VIDEO_LEDGER[entry.kind]}</td>
        <td>${Number(entry.points)}</td><td>${esc(entry.task_id.slice(0, 8) || "—")}</td></tr>`).join("");
    } catch (err) {
      if (dialog.open) text("av-ledger-total", err.message);
    }
  };

  $("av-publish-open").onclick = async () => {
    const row = job(), pf = platform;
    if (!row?.preview_url || pendingPublication) return;
    const dialog = $("av-publish-dialog");
    const serial = ++assetRequest;
    publication = { id: row.id, platform: pf, retry: row.publication?.status === "failed" ? row.publication.id : "" };
    text("av-publish-title", row.title);
    $("av-publish-form").reset();
    $("av-account").replaceChildren(new Option("请选择发布账号", ""));
    $("av-publish-submit").disabled = true;
    text("av-publish-message", "正在检查发布权限…");
    dialog.showModal();
    if (row.publication && !publication.retry) {
      text("av-publish-message", "模拟发布 · " + pubStatusLabel(row.publication) + (row.publication.error ? " · " + row.publication.error : ""));
      return;
    }
    try {
      const options = await api(base + "/publish-options?platform=" + pf);
      if (!dialog.open || assetRequest !== serial) return;
      for (const account of options.accounts) $("av-account").add(new Option(account.name, account.id));
      $("av-publish-submit").disabled = !options.accounts.length;
      text("av-publish-message", options.reason || "模拟发布回执");
    } catch (err) {
      if (dialog.open && assetRequest === serial) text("av-publish-message", err.message);
    }
  };

  $("av-publish-form").onsubmit = async event => {
    event.preventDefault();
    if (!publication || pendingPublication || $("av-publish-submit").disabled) return;
    const dialog = $("av-publish-dialog"), current = publication;
    pendingPublication = true;
    $("av-publish-submit").disabled = true;
    try {
      await jsonPost("/jobs/" + current.id + "/publish", {
        platform: current.platform, account_id: $("av-account").value, caption: $("av-caption").value.trim(),
        visibility: $("av-visibility").value, confirmed: true, retry_id: current.retry,
      });
      if (dialog.open) dialog.close();
      if (active() && platform === current.platform) message("已加入模拟发布队列，可在「发布记录」查看进度。");
    } catch (err) {
      if (dialog.open) text("av-publish-message", err.message);
    } finally {
      pendingPublication = false;
      if (dialog.open) $("av-publish-submit").disabled = false;
      if (active()) refresh();
    }
  };

  $("av-publish-records").onclick = () => {
    $("av-publish-dialog").close();
    switchTab("publish", true);
    window.CreatorHubWorkbench?.showSection("publish", "records");
    refreshPublish();
  };

  setInterval(() => {
    if (active() && data?.jobs.some(row => ["queued", "generating", "uncertain"].includes(row.status)
        || ["queued", "submitted", "reviewing", "uncertain"].includes(row.publication?.status))) refresh();
  }, 2000);

  return { navigate, openJob };
})();
