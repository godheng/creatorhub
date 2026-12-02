# AI 视频一期本地联调

一期默认关闭 AI 视频后端。所有单平台仍显示入口，服务未开通时页面显示原因。真实商用客户积分服务、视频供应商和社媒官方发布尚待联调。

## 配置模板与测试服务

复制仓库根目录的 `video-prompt-templates.example.yaml` 到当前应用配置（`config.yaml`）同级，命名为 `video-prompt-templates.yaml`。桌面版使用用户数据目录中的 `config.yaml`，自定义位置由 `CREATORHUB_CONFIG_PATH` 指定。相对 `template_path` 从配置文件所在目录解析。用正式模板替换示例内容时，同时更新 `version`。每次优化都会重新读取配置与当前模式模板，优化记录保留模板版本。

使用独立测试数据库及工作目录，并保留正常商用设备授权校验。开发人员也可以运行自动验收测试使用专属测试授权与模拟服务。向本地测试配置加入以下内容：

```yaml
ai_video:
  mode: test
  optimizer: mock
  assistant_vision: false
  video_model: mock
  template_path: video-prompt-templates.yaml
  quote_points: 8
  test_initial_points: 24
  test_generation_result: success
  test_publish_result: success
  test_douyin_account:
    id: qa-douyin
    name: 抖音 · 模拟自有账号
    authorized: true
```

- 测试积分在该测试授权首次访问或生成时按配置一次性入账。11 个单平台共用一笔余额，按测试设备授权的许可证标识归属。测试账本、优化记录、任务和回执保存在当前 SQLite 数据库中，成片保存在数据库同级的 `ai-video-private/`。
- 默认模拟优化和视频生成无需外部调用。文本生成用最终提示词派生测试画面，图生使用处理后的参考图。FFmpeg 生成 720 × 1280、5 秒的 H.264 MP4。测试抖音账号由配置指定，仅产生模拟回执。
- `test_generation_result` 和 `test_publish_result` 可设为 `success`、`failed` 或 `uncertain`。待核对时保持冻结或阻止发布重试，改为明确结果后后台更新。已明确失败的成片发布可在工作台重新确认。供应商回执没有公开写入路由。
- 获得另行授权后可设 `optimizer: assistant`，沿用 AI 助手当前渠道配置并实际消耗该渠道的推理用量。确认当前模型支持图像输入后，再设 `assistant_vision: true`。纯文本渠道仅接收模板、描述和参考图可用性。AI 视频积分在优化阶段保持不变。
- 关闭测试服务可设 `mode: off`。工作台会显示尚未开通，持久化的测试记录保留供重新启用后核对。

## 真实联调

需要商用服务提供可信的稳定客户标识与积分账本，确认实际报价、模型协议、任务查询与回执验签，再接入真实视频生成。需要验通抖音官方授权、自有账号验证、可见范围、AI 内容声明与审核回查，再启用真实直发。现有发布页的浏览器渠道继续使用原有逻辑。

## 本地验收

```sh
npm run build:ui
python -m pytest -q tests
python -m pytest -q tests/ai_video_browser.py
```

桌面验收使用本机 Chrome、隔离授权与测试数据库，截图写入 `artifacts/ai-video-acceptance/`。
