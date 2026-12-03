# AI 视频工作台与服务配置

## 桌面端

在应用数据目录的 `config.yaml` 中设置：

```yaml
ai_video:
  mode: commercial
  optimizer: assistant
  assistant_vision: false
  template_path: video-prompt-templates.yaml
```

自定义配置位置由 `CREATORHUB_CONFIG_PATH` 指定。复制仓库根目录的 `video-prompt-templates.example.yaml` 到对应配置同级，命名为 `video-prompt-templates.yaml`。替换正式模板时更新 `version`。每次优化会读取当前文件，沿用 AI 助手配置的渠道。确认该渠道支持图像输入后可以开启 `assistant_vision`。提示词优化不消耗 AI 视频积分。

服务默认使用设备授权 HTTPS 域名。只有授权环境单独配置视频入口时，才在桌面设置 `AISPACE_VIDEO_SERVICE_URL` 指向另一 HTTPS 域名。终端用户继续正常激活，无需配置优云 Key。生成前在工作台选择 5、10 或 15 秒，默认 5 秒。每笔记录保留确认的报价与规格。

保存目录使用「设置 → 下载设置」的下载目录，留空使用应用媒体目录。桌面进程把优云视频先下载到本机的 `ai-video-private/incoming/`，完成解码和规格校验后原子保存到下载目录下的 `AiSpaceKit AI 视频/<客户编号>/`。原生对齐宽度 1088 按整帧缩放到 1080，输出 1080×1920、方形像素 H.264 MP4，保留画面 AIGC 水印、音轨和 FFmpeg 可映射的元数据。工作台的「下载视频」支持再下载一份，「打开文件位置」定位已保存文件，「前往发布」把已保存文件带入当前平台的发布表单。原来保存在本机、所属授权已关联该客户的一期记录以 720p、5 秒规格展示和下载。旧模拟积分仍在本机测试账本中。

## 云端部署配置

授权服务代码在 `license_service/`，基于现有授权部署源码 `8de6a9d`。公网应用仍是 `license_service.server:app`，管理应用仍是仅回环监听的 `license_service.admin_server:app`。部署目录沿用 `/opt/aispace-license`，Python 包依赖见 `license_service/requirements.txt`。数据目录由 `LICENSE_DATA` 指定，默认 `/var/lib/aispace-license`。在上线前备份现有授权 SQLite 和代码。新表随服务启动创建，原授权、签名密钥与管理密码沿用原数据。

由云端运维从 `license_service/ai-video.env.example` 准备受限的 `/etc/aispace-license/ai-video.env`（root 属主、600 权限）。在 `aispace-license.service` 的 systemd drop-in 中声明 `EnvironmentFile=/etc/aispace-license/ai-video.env`。注入 `COMPSHARE_VIDEO_API_KEY` 及各档独立的正式扣分 `AISPACE_VIDEO_POINTS_5S`、`AISPACE_VIDEO_POINTS_10S`、`AISPACE_VIDEO_POINTS_15S`。正式售价为 ¥0.50／秒，1 AiSpaceKit 积分 = ¥1，5／10／15 秒分别扣 2.5／5／7.5 积分。报价支持以半积分递增。联系渠道可填 `AISPACE_VIDEO_RECHARGE_CONTACT`。Key 缺失或任一档价格无效时禁止新生成。管理服务可沿用原管理员登录和 SSH 隧道，公网反代需转发 `/v1/ai-video/` 到 8088。

## 运营操作

1. 在「AI 视频积分」建立客户，保存后台生成的客户编号。按编号查找客户后关联其已有或新签发的授权。续期或解绑后换机继续使用同一编号。补发新的授权时也关联原客户，旧授权是否禁用按现有授权规则操作。
2. 核对客户、可用和冻结余额，填写操作人、积分和原因，确认充值。浏览器响应丢失时保留原操作编号和内容。冲正从原充值流水发起，填写原因并确认。已使用的误充积分也可冲正。若可用余额为负，余额补足前无法确认新生成。后台是现有单管理员账户，流水记录当班人员输入的姓名。
3. 运营可查看应用任务号、原上游编号、幂等键和优云用量。应用通过轮询获取上游状态。提交响应不明确时自动复用原幂等键，保守重试窗口为首尝试后 15 分钟。超过窗口仍无上游编号时，先在优云后台核对，找到任务后关联原编号。确认原成片确实无法取回后才能执行退回积分，客户可从失败记录恢复原输入重新生成。
4. AiSpaceKit 积分流水和优云用量分别记录。在成功且桌面保存回报时扣分，上游明确失败时解冻。下载、另存、查看流水和进入发布流程不扣积分。云端查询和返回结果地址，桌面直接取回成片。

[优云 MiniMax H3 视频任务 API](https://www.compshare.cn/docs/minimax-h3/api/minimax-h3-video-api) · [优云积分与计费](https://compshare.cn/docs/minimax-h3/billing)

## 本地验收

```powershell
npm run build:ui
.venv/Scripts/python.exe -m pytest -q tests/test_ai_video_managed.py tests/test_ai_video.py tests/test_ai_video_recovery.py
.venv/Scripts/python.exe -m pytest -q tests/ai_video_managed_browser.py tests/ai_video_browser.py
```

模拟验收使用隔离的授权库、测试客户、测试充值和供测试生成的 MP4。旧一期模拟可继续用 `mode: test`、`optimizer: mock`、`video_model: mock` 及 `test_initial_points` 开启，按一期 720p、5 秒规则运行。正式 Key、优云真实付费生成、生产授权后台部署和实际社媒发布需分别获准。真实端到端联调需量测成片地址免头直下条件、有效期、同任务重查能否刷新地址，以及优云实际用量和水印表现。
