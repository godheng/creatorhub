const AI_VIDEO_MODES = { text_to_video: "文生视频", image_to_video: "图生视频" };
const AI_VIDEO_JOB_LABEL = { queued: "排队中", generating: "生成中", delivery: "等待本机保存", review: "等待运营核对", ready: "已生成", failed: "生成失败", unavailable: "成片不可用", uncertain: "结果确认中" };
const AI_VIDEO_PILL = { queued: "pending", generating: "downloading", delivery: "downloading", review: "downloading", ready: "done", failed: "failed", unavailable: "failed", uncertain: "downloading" };
const AI_VIDEO_LEDGER = { credit: "积分入账", reversal: "冲正", freeze: "冻结", consume: "消耗", release: "解冻", refund: "返还" };

const AiVideo = (() => {
  const base = "/api/ai-video";
  const drafts = new Map();
  let platform = "", data = null, selected = "", loadSerial = 0, assetRequest = 0;
  let workbenchError = "";
  let recordRows = [], recordCursors = [""], nextRecordCursor = "", recordSerial = 0, recordsLoading = false;
  let statusLoading = false;
  const playbackErrors = new Set();
  let rechecking = false;
  const downloading = new Set();
  let pendingGeneration = false, pendingPublication = false, publication = null;
  const active = () => CURRENT_TAB === "ai-video" && !GLOBAL_MODE;
  const input = () => {
    if (!drafts.has(platform)) drafts.set(platform, {
      mode: "text_to_video", duration: 5, description: "", prompt: "", file: null, url: "", optimization: "", retryId: "",
      inputSerial: 0, restoring: false, editSerial: 0, optimizeSerial: 0, optimizing: false, optState: "", message: "",
    });
    return drafts.get(platform);
  };
  const findJob = id => data?.jobs.find(row => row.id === id) || recordRows.find(row => row.id === id);
  const job = () => findJob(selected);
  const recordsVisible = () => $("av-record-rows").closest('[role="tabpanel"]')?.hidden === false;
  const isPending = row => row.local_recovering || ["queued", "generating", "uncertain", "delivery", "review"].includes(row.status)
    || ["queued", "submitted", "reviewing", "uncertain"].includes(row.publication?.status);
  const quote = () => data?.quotes?.[input().duration] ?? data?.quote_points;
  function downloadLabel(row) {
    if (row && downloading.has(row.id)) return "正在取回…";
    return row?.downloadable && !row.local_saved ? "取回成片" : "下载视频";
  }
  const specText = spec => spec ? [spec.ratio, spec.duration + " 秒", spec.resolution, "MP4"].filter(Boolean).join(" · ") : "";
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
    text("av-message", workbenchError || draft.message || (data?.submission_pending ? "提交结果待确认，恢复联网后继续。" : data?.submission_error) || data?.reason || "");
    $("av-description").value = draft.description;
    $("av-prompt").value = draft.prompt;
    $("av-duration").value = String(draft.duration);
    $("av-duration").disabled = !data?.managed || pendingGeneration;
    text("av-spec", data?.test ? "9:16 竖屏 · 720p · MP4" : "9:16 竖屏 · 1080P · MP4");
    text("av-quote", quote() ? quote() + " 积分" : "—");
    text("av-price", quote() ? "(¥" + Number(quote()).toFixed(2) + ")" : "");
    for (const id of ["av-description", "av-prompt", "av-image", "av-mode-text", "av-mode-image"]) {
      $(id).disabled = draft.restoring;
    }
    $("av-optimize").disabled = !data?.enabled || draft.restoring;
    $("av-generate").disabled = !data?.generation_available || !quote() || data?.submission_pending || !draft.optimization || !draft.prompt.trim() || pendingGeneration || draft.restoring;
    $("av-new").disabled = pendingGeneration || draft.restoring;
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
      return `<tr><td><b>${esc(row.title)}</b><div class="mut">${esc(specText(row.spec))}</div></td><td>${AI_VIDEO_MODES[row.mode]}</td>
        <td><span class="pill ${AI_VIDEO_PILL[row.status]}">${AI_VIDEO_JOB_LABEL[row.status]}</span><div class="mut">${esc(row.error)}</div></td>
        <td>${amount}${Number(row.points)}</td><td><button type="button" class="ghost sm av-link" data-av-job="${esc(row.id)}">${row.status === "ready" ? "查看" : "查看进度"}</button>${row.downloadable ? `<button type="button" class="ghost sm" data-av-download="${esc(row.id)}" ${downloading.has(row.id) ? "disabled" : ""}>${downloadLabel(row)}</button>` : ""}${row.local_saved ? `<button type="button" class="ghost sm" data-av-reveal="${esc(row.id)}">打开文件位置</button>` : ""}${["failed", "unavailable"].includes(row.status) ? `<button type="button" class="ghost sm" data-av-regenerate="${esc(row.id)}">重新生成</button>` : ""}</td></tr>`;
    }).join("") || '<tr><td colspan="5" class="mut av-empty">暂无生成记录</td></tr>');
  }

  function render() {
    text("av-balance", data?.enabled ? data.available + " 积分" : "—");
    $("av-test").hidden = !data?.test;
    $("av-ledger-open").disabled = !data?.enabled;
    $("av-recharge").disabled = !data?.enabled;
    showForm();
    const rows = data?.jobs || [];
    renderJobs(rows.slice(0, 3), "av-recent-rows");
    renderJobs(recordRows, "av-record-rows");
    $("av-record-prev").disabled = recordsLoading || recordCursors.length <= 1;
    $("av-record-next").disabled = recordsLoading || !nextRecordCursor;
    const row = job(), publication = row?.publication;
    const status = $("av-publish-status");
    status.className = "pill " + (publication ? pubStatusPill(publication) : "pending");
    status.textContent = publication ? pubStatusLabel(publication) : "未发布";
    text("av-preview-title", row?.title || "暂无成片");
    text("av-preview-spec", specText(row?.spec));
    text("av-local-status", row && downloading.has(row.id) ? "正在取回原任务成片，校验通过后会保存到本机。" : row?.local_saved ? "已保存到本机" : "");
    text("av-download", downloadLabel(row));
    $("av-download").disabled = !row?.downloadable || downloading.has(row.id);
    $("av-save-as").hidden = !row?.local_saved;
    $("av-reveal").hidden = !row?.local_saved;
    text("av-empty-preview", row ? (row.error || AI_VIDEO_JOB_LABEL[row.status]) : "生成完成后可在这里预览");
    const ready = Boolean(row?.preview_url);
    $("av-empty-preview").hidden = ready;
    $("av-player").hidden = !ready;
    const previewSource = ready ? row.preview_url + "?v=" + encodeURIComponent(row.updated_at) : "";
    const previewLoaded = ready && player.getAttribute("src") === previewSource && player.readyState >= 2;
    $("av-publish-open").disabled = !previewLoaded || playbackErrors.has(row?.id) || !data?.publish_available;
    $("av-retry-play").hidden = !(row && (row.status === "uncertain" || row.status === "ready" && playbackErrors.has(row.id)));
    $("av-retry-play").disabled = rechecking;
    text("av-publish-label", publication?.status === "failed" ? "重试发布" : publication ? "查看发布" : data?.managed ? "前往发布" : "一键发布");
    if (ready && player.getAttribute("src") !== previewSource) {
      player.src = previewSource;
    } else if (!ready && player.hasAttribute("src")) {
      player.pause();
      player.removeAttribute("src");
      player.load();
    }
    showPlay();
  }

  async function refresh({ showError = false } = {}) {
    if (!active()) return;
    const serial = ++loadSerial, pf = platform;
    try {
      const query = new URLSearchParams({ platform: pf, selected });
      const response = await apiFetch(base + "/workbench?" + query);
      if (!response.ok) throw new Error("暂时无法读取 AI 视频状态，请重试");
      const snapshot = await response.json();
      if (!active() || serial !== loadSerial || platform !== pf) return;
      const changedCustomer = Boolean(data?.customer_id && data.customer_id !== snapshot.customer_id);
      if (changedCustomer) {
        selected = "";
        recordSerial++;
        recordRows = [];
        recordCursors = [""];
        nextRecordCursor = "";
        recordsLoading = false;
      }
      data = snapshot;
      workbenchError = "";
      if (!selected) selected = data.jobs[0]?.id || "";
      if (data.test) {
        const states = new Map(data.jobs.map(row => [row.id, row]));
        recordRows = recordRows.map(row => states.get(row.id) || row);
      }
      render();
      if (recordsVisible() && data.enabled && (changedCustomer || !recordSerial)) loadRecords([""]);
      return true;
    } catch (err) {
      if (showError && active() && serial === loadSerial) {
        workbenchError = err.message;
        showForm();
      }
    }
  }

  async function refreshPage() {
    if (await refresh({ showError: true }) && recordsVisible()) {
      await loadRecords(recordCursors);
    }
  }

  async function loadRecords(cursors) {
    if (!active() || !data?.enabled) return;
    const serial = ++recordSerial, pf = platform, owner = data.customer_id;
    recordsLoading = true;
    text("av-record-status", "正在读取记录…");
    render();
    try {
      const query = new URLSearchParams({ platform: pf, before: cursors.at(-1) });
      const page = await api(base + "/records?" + query);
      if (!active() || platform !== pf || serial !== recordSerial || data?.customer_id !== owner) return;
      recordRows = page.jobs;
      recordCursors = cursors;
      nextRecordCursor = page.next_cursor;
      text("av-record-status", "第 " + cursors.length + " 页");
    } catch (err) {
      if (serial === recordSerial) text("av-record-status", err.message);
    } finally {
      if (serial === recordSerial) {
        recordsLoading = false;
        if (active()) render();
      }
    }
  }

  async function pollStatus() {
    if (statusLoading) return;
    const view = data, pf = platform;
    const rows = [...view.jobs, ...(recordsVisible() ? recordRows : []), job()].filter(Boolean);
    const ids = [...new Set(rows.filter(row => !row.legacy && isPending(row)).map(row => row.id))];
    if (!view.submission_pending && !ids.length) return;
    const query = new URLSearchParams({ platform: pf });
    for (const id of ids) query.append("id", id);
    statusLoading = true;
    try {
      const state = await api(base + "/status?" + query);
      if (!active() || platform !== pf || data !== view) return;
      if (state.customer_id !== view.customer_id || view.submission_pending && !state.submission_pending) {
        await refresh();
        return;
      }
      const updates = new Map(state.jobs.map(row => [row.id, row]));
      const update = row => updates.has(row.id) ? { ...row, ...updates.get(row.id) } : row;
      data = { ...view, available: state.available, frozen: state.frozen,
        submission_pending: state.submission_pending, jobs: view.jobs.map(update) };
      recordRows = recordRows.map(update);
      render();
    } catch (_) {
      // The next poll can recover after a transient read failure.
    } finally { statusLoading = false; }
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
      workbenchError = "";
      recordSerial++;
      recordRows = [];
      recordCursors = [""];
      nextRecordCursor = "";
      recordsLoading = false;
      $("av-image").value = "";
      render();
    }
    refresh({ showError: true }).then(() => { if (recordsVisible()) loadRecords([""]); });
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

  $("av-duration").onchange = event => {
    input().duration = Number(event.target.value);
    showForm();
    refresh({showError: true});
  };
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
    if (file.size > 25 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      message("请选择 25 MiB 以内的 JPG、PNG 或 WebP 静态图片");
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
    if (pendingGeneration || data?.submission_pending || !draft.optimization || !data?.generation_available || !quote() || !draft.prompt.trim()) return;
    pendingGeneration = true;
    message("");
    showForm();
    try {
      const result = await jsonPost("/jobs", {
        platform: pf, optimization_id: draft.optimization, prompt: draft.prompt, quote_points: quote(), duration: draft.duration, retry_id: draft.retryId,
      });
      if (result.id && platform === pf) selected = result.id;
      draft.retryId = "";
      if (data?.managed) draft.optimization = "";
      draft.message = result.id ? "已加入生成队列。" : "";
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
    if (!job()) refresh({ showError: true });
  }

  $("av-all").onclick = () => window.CreatorHubWorkbench?.showSection("ai-video", "records");
  document.addEventListener("ai-video-section", event => {
    if (event.detail === "records") loadRecords([""]);
  });
  $("av-record-prev").onclick = () => loadRecords(recordCursors.slice(0, -1));
  $("av-record-next").onclick = () => loadRecords([...recordCursors, nextRecordCursor]);
  for (const id of ["av-recent-rows", "av-record-rows"]) {
    $(id).onclick = event => {
      const button = event.target.closest("[data-av-job]");
      if (button) openJob(button.dataset.avJob);
      const download = event.target.closest("[data-av-download]");
      if (download) downloadVideo(download.dataset.avDownload);
      const reveal = event.target.closest("[data-av-reveal]");
      if (reveal) revealVideo(reveal.dataset.avReveal);
      const retry = event.target.closest("[data-av-regenerate]");
      if (retry) restoreInputs(retry.dataset.avRegenerate).catch(err => message(err.message));
    };
  }

  async function restoreInputs(id) {
    const pf = platform, draft = input(), serial = ++draft.inputSerial;
    draft.restoring = true;
    showForm();
    try {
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
        prompt: original.prompt, duration: original.duration || 5, optimization: original.optimization_id, retryId: id,
        file, url: file ? URL.createObjectURL(file) : "", optimizing: false,
        optState: "已恢复原任务输入", message: "请核对输入和当前报价，点击确认重新生成后创建新任务。" });
      draft.editSerial++;
      openJob(id);
      await refresh();
    } finally {
      if (draft.inputSerial === serial) draft.restoring = false;
      if (active() && platform === pf) showForm();
    }
  }

  async function recheckPlayback() {
    const row = job(), pf = platform;
    if (!row || rechecking) return;
    rechecking = true;
    render();
    try {
      const result = await api(base + "/jobs/" + row.id + "/recheck", { method: "POST" });
      if (platform !== pf || selected !== row.id) return;
      if ((result.status === "ready" || result.local_saved) && player.hasAttribute("src")) player.load();
      message(result.local_saved || result.status === "ready" ? "成片已复查，可以重新播放。" : result.error || "");
      await refresh();
    } catch (err) { if (platform === pf) message(err.message); }
    finally { rechecking = false; if (active()) render(); }
  }

  async function downloadVideo(id) {
    const row = findJob(id);
    if (!row?.downloadable || downloading.has(id)) return;
    if (row.local_saved) {
      const link = document.createElement("a");
      link.href = base + "/jobs/" + encodeURIComponent(id) + "/download";
      link.download = "AiSpaceKit-" + id + ".mp4";
      document.body.append(link);
      link.click();
      link.remove();
      return;
    }
    const pf = platform;
    downloading.add(id);
    render();
    try {
      const result = await api(base + "/jobs/" + id + "/recheck", {method: "POST"});
      if (active() && platform === pf) message(result.local_saved ? "已保存到本机" : result.error || "正在取回成片");
    } catch (error) { if (active() && platform === pf) message(error.message); }
    finally { downloading.delete(id); if (active()) refresh(); }
  }
  async function revealVideo(id) {
    try {
      await api(base + "/jobs/" + id + "/reveal", {
        method: "POST", headers: {"X-CreatorHub-Local-Action": "reveal"},
      });
    }
    catch (error) { message(error.message); }
  }
  $("av-download").onclick = () => { if (selected) downloadVideo(selected); };
  $("av-save-as").onclick = async () => {
    const row = job();
    if (!row?.local_saved) return;
    if (!window.showSaveFilePicker) return downloadVideo(row.id);
    try {
      const file = await window.showSaveFilePicker({
        suggestedName: "AiSpaceKit-" + row.id + ".mp4",
        types: [{description: "MP4 视频", accept: {"video/mp4": [".mp4"]}}],
      });
      const response = await apiFetch(base + "/jobs/" + row.id + "/download");
      if (!response.ok || !response.body) throw new Error("本机成片不可用，请重试下载");
      await response.body.pipeTo(await file.createWritable());
      message("已另存视频");
    } catch (error) {
      if (error.name !== "AbortError") message(error.message);
    }
  };
  $("av-reveal").onclick = () => { if (selected) revealVideo(selected); };

  const player = $("av-video"), play = $("av-play");
  $("av-stage").addEventListener("contextmenu", event => event.preventDefault());
  $("av-retry-play").onclick = recheckPlayback;
  player.onloadeddata = () => {
    const row = job();
    const source = row?.preview_url ? row.preview_url + "?v=" + encodeURIComponent(row.updated_at) : "";
    if (!row?.local_saved || player.getAttribute("src") !== source || player.readyState < 2) return;
    playbackErrors.delete(row.id);
    render();
  };
  player.onerror = () => {
    if (!job()?.preview_url) return;
    playbackErrors.add(selected);
    message("播放失败，请重试播放。本机将复查原任务成片。");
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
    const duration = job()?.spec?.duration || 5;
    const remaining = player.currentTime && !player.ended ? Math.max(0, Math.ceil(duration - player.currentTime)) : duration;
    text("av-time", "00:" + String(remaining).padStart(2, "0"));
  };
  for (const event of ["play", "pause", "ended", "timeupdate", "emptied"]) player.addEventListener(event, showPlay);

  for (const button of document.querySelectorAll("[data-av-close]")) {
    button.onclick = () => button.closest("dialog").close();
  }

  $("av-recharge").onclick = () => {
    text("av-contact", data?.contact || "请联系授权运营，并提供客户编号办理积分充值。");
    text("av-customer", data?.customer_id || "—");
    text("av-copy-status", "");
    $("av-copy-customer").disabled = !data?.customer_id;
    $("av-contact-dialog").showModal();
  };
  $("av-copy-customer").onclick = async () => {
    try {
      await navigator.clipboard.writeText(data.customer_id);
      text("av-copy-status", "已复制客户编号");
    } catch (_) { text("av-copy-status", "请手动选择并复制客户编号"); }
  };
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
    if (data?.managed) {
      switchTab("publish", true);
      window.CreatorHubWorkbench?.showSection("publish", "editor");
      useAiVideoForPublish(row, pf);
      return;
    }
    const dialog = $("av-publish-dialog");
    const serial = ++assetRequest;
    publication = { id: row.id, platform: pf, retry: row.publication?.status === "failed" ? row.publication.id : "" };
    text("av-publish-title", row.title);
    text("av-publish-spec", specText(row.spec));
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
    if (!active() || !data?.enabled) return;
    if (data.managed) pollStatus();
    else if (data.jobs.some(isPending)) refresh();
  }, 2000);

  window.addEventListener("focus", () => { if (active()) refresh({ showError: true }); });

  return { navigate, openJob, refreshPage };
})();
