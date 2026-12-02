import React, { useState } from "react";
import brand from "../../app/brand.json";
import "./updates.css";

const PRODUCT_NAME = brand.name;
const DOWNLOAD_STATUSES = ["available", "development", "download_error", "cancelled", "install_error"];
const BUSY_STATUSES = ["checking", "downloading", "verifying", "preparing", "installing"];
const RETRY_STATUSES = ["download_error", "cancelled", "install_error"];
const DEFER_STATUSES = ["available", "downloaded", ...RETRY_STATUSES];
const megabytes = bytes => `${((Number(bytes) || 0) / (1024 * 1024)).toFixed(1)} MB`;

export default function Updates({ state, disabled, act, Modal, Button, Icon, showSettings = true }) {
  const [dialog, setDialog] = useState(null);
  const update = state.updates || { status: "idle", message: "可手动检查新版本。" };
  const { status, tag, version } = update;
  const checking = status === "checking";
  const downloading = status === "downloading";
  const verifying = status === "verifying";
  const installing = status === "preparing" || status === "installing";
  const busy = BUSY_STATUSES.includes(status);
  const progress = Math.max(0, Math.min(100, Number(update.progress) || 0));
  const ready = status === "downloaded" || (status === "install_error" && progress === 100);
  const canInstall = !!tag && ready && state.update_install_supported;
  const canOpenDownloadFolder = !!tag && ready && !state.update_install_supported;
  const canDownload = !!tag && !!update.download_url && DOWNLOAD_STATUSES.includes(status) && !ready;
  const canDownloadInApp = update.verified_download;
  const size = Number(update.size ?? update.download_size) || 0;
  const downloadDetail = size > 0 ? `${megabytes(update.downloaded_bytes)} / ${megabytes(size)}` : megabytes(update.downloaded_bytes);
  const progressTitle = ready ? "已通过 SHA-256 校验"
    : installing ? "正在准备安装"
    : verifying ? "正在验证安装包"
    : "正在下载安装包";
  const show = mode => setDialog({ mode, tag });
  const close = () => setDialog(null);
  const stale = dialog && dialog.tag !== tag;

  async function confirmDownload() {
    if (disabled || stale || !canDownload) return;
    const inApp = dialog.mode === "download";
    if (inApp && !canDownloadInApp) return;
    const action = inApp ? "prepare_update" : "download_update";
    if (await act(action, { confirmed: true, tag: dialog.tag })) close();
  }

  async function confirmInstall() {
    if (disabled || stale || !canInstall) return;
    if (await act("install_update", { confirmed: true, tag: dialog.tag })) close();
  }

  const updateButton = () => canInstall
    ? <Button variant="primary" disabled={disabled} icon="refresh-cw" onClick={() => show("install")}>安装并重启</Button>
    : canOpenDownloadFolder
      ? <Button variant="primary" disabled={disabled} icon="folder-open" onClick={() => act("open_update_folder", { tag })}>
        打开下载目录
      </Button>
      : canDownload
        ? <Button variant="primary" disabled={disabled || busy} icon="download" onClick={() => show(canDownloadInApp ? "download" : "manual")}>
          {RETRY_STATUSES.includes(status) ? "重试下载" : "下载新版"}
        </Button>
        : null;

  const cancelButton = () => <Button variant="ghost" disabled={disabled} onClick={() => act("cancel_update")}>取消下载</Button>;
  const deferButton = () => <Button variant="ghost" disabled={disabled} onClick={() => act("defer_update", { tag })}>稍后提醒</Button>;
  const skipButton = () => <Button variant="ghost" disabled={disabled} onClick={() => act("skip_update", { tag })}>忽略此版本</Button>;
  const notesTitle = `${PRODUCT_NAME}${version ? ` ${version}` : ""} 更新说明`;

  let dialogTitle = notesTitle;
  let dialogDescription = "查看此版本的改进和修复。";
  if (dialog?.mode === "install") {
    dialogTitle = "安装新版并重启？";
    dialogDescription = "安装前将备份配置与数据库。";
  } else if (dialog?.mode === "download" || dialog?.mode === "manual") {
    dialogTitle = "确认下载新版";
    dialogDescription = dialog.mode === "download" ? "下载完整安装包，可继续使用工作台。" : "使用默认浏览器下载完整安装包。";
  }

  return <>
    {!showSettings && update.notification && <section className="update-banner" aria-label="版本更新提醒">
      <Icon name={ready ? "shield-check" : "download"} size={22} />
      <div className="update-banner-copy">
        <b role="status">{ready ? `${PRODUCT_NAME} ${version} 已准备好`
          : downloading || verifying || installing ? progressTitle : `发现 ${PRODUCT_NAME} ${version}`}</b>
        <p>{downloading ? `${downloadDetail} · 支持断点续传`
          : canOpenDownloadFolder ? "安装包校验已完成。请先停止并退出当前版本，再手动安装新版。" : update.message}</p>
        {(downloading || verifying || installing) && <progress aria-label="安装包下载进度" max={100} value={progress} />}
        <div className="update-actions">
          {updateButton()}
          <Button variant="ghost" disabled={installing} icon="file-text" onClick={() => show("notes")}>更新说明</Button>
          {(downloading || verifying) && cancelButton()}
          {DEFER_STATUSES.includes(status) && deferButton()}
          {status === "available" && skipButton()}
        </div>
      </div>
    </section>}

    {showSettings && <section className="settings-group desktop-updates" aria-labelledby="updates-title">
      <h2 id="updates-title">版本与更新</h2>
      <div className="setting-row">
        <div><b>{PRODUCT_NAME} {state.version}</b></div>
        <Button disabled={disabled || busy || ready} icon={checking ? "loader-circle" : "refresh-cw"} onClick={() => act("check_updates")}>
          {checking ? "正在检查…" : "检查更新"}
        </Button>
      </div>
      <div className="setting-row">
        <label htmlFor="auto-check-updates"><b>自动检查新版本</b><span>每天最多检查一次。发现新版时提醒确认下载。</span></label>
        <input id="auto-check-updates" className="switch" type="checkbox" role="switch" checked={update.auto_check !== false}
          disabled={disabled} onChange={event => act("update_preferences", { auto_check: event.target.checked })} />
      </div>
      <div className={`update-status ${["error", "download_error", "install_error"].includes(status) ? "update-error" : ""}`}
        role="status" aria-live="polite" aria-busy={checking}>
        <span>{update.message}</span>
        {update.checked_at && <small>上次检查：{new Date(update.checked_at * 1000).toLocaleString("zh-CN", { hour12: false })}</small>}
      </div>
      {(canDownload || downloading || verifying || ready || installing) && size > 0 &&
        <p className="update-help update-plan"><b>完整安装包</b> · {megabytes(size)}</p>}
      {(downloading || verifying || ready || installing) && <div className="update-progress">
        <div className="update-progress-caption"><b>{progressTitle}</b><span>{downloadDetail}</span></div>
        <progress aria-label="安装包下载进度" max={100} value={progress} />
        {(downloading || verifying) && <div className="update-actions">
          <span className="subtle">{update.resumed_bytes > 0 ? `已续传 ${megabytes(update.resumed_bytes)}。` : "下载支持断点续传。"}取消后保留下载进度。</span>
          {cancelButton()}
        </div>}
      </div>}
      <div className="update-actions">
        {updateButton()}
        {version && <Button disabled={installing} onClick={() => show("notes")} icon="file-text">查看更新说明</Button>}
        {tag && DEFER_STATUSES.includes(status) && deferButton()}
        {tag && status === "available" && skipButton()}
      </div>
      {canOpenDownloadFolder && <p className="update-help">安装包校验已完成。请先停止并退出当前版本，再手动安装新版。</p>}
    </section>}

    <Modal open={!!dialog} onOpenChange={open => { if (!open) close(); }} title={dialogTitle} description={dialogDescription}>
      <div className="update-detail">
        {stale ? <>
          <p>可用版本已变化，请关闭此窗口并重新确认。</p>
          <div className="update-actions"><Button onClick={close}>关闭</Button></div>
        </> : dialog?.mode === "install" ? <>
          <div className="update-warning"><Icon name="triangle-alert" />
            <p>{state.can_stop ? "安装会停止本地服务并中断正在运行的任务。请在任务结束后确认。" : "安装时启动中心会退出，安装完成后会重新打开。"}</p>
          </div>
          {state.install_dir && <p className="subtle update-target-dir">目标安装目录：<code>{state.install_dir}</code></p>}
          <div className="update-actions">
            <Button onClick={close}>暂不安装</Button>
            <Button variant="primary" disabled={disabled || !canInstall} icon="refresh-cw" onClick={confirmInstall}>确认安装并重启</Button>
          </div>
        </> : dialog?.mode === "download" || dialog?.mode === "manual" ? <>
          {update.asset_name && <code>{update.asset_name}</code>}
          {size > 0 && <p className="subtle">完整安装包 · {megabytes(size)}</p>}
          {dialog.mode === "manual"
            ? <p>下载完成后，先停止并退出当前版本，再手动安装新版。</p>
            : <p>下载支持断点续传。下载完成后会验证安装包。
              {state.update_install_supported ? "确认后才会开始安装。" : "校验通过后可打开下载目录，手动安装新版。"}</p>}
          <div className="update-actions">
            <Button onClick={() => show("notes")}>查看更新说明</Button>
            <Button variant="primary" disabled={disabled || !canDownload || (dialog.mode === "download" && !canDownloadInApp)}
              icon="download" onClick={confirmDownload}>确认并下载</Button>
          </div>
        </> : <>
          {update.published_at && <p className="subtle">发布时间：{update.published_at.slice(0, 10)}</p>}
          <div className="release-notes" tabIndex={0} aria-label="更新说明内容">{update.notes || "暂无更新说明。"}</div>
          <div className="update-actions"><Button variant="ghost" onClick={close}>关闭</Button>{updateButton()}</div>
        </>}
      </div>
    </Modal>
  </>;
}
