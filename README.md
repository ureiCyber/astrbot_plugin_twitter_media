# 推特 / X 图文视频直发（`astrbot_plugin_twitter_media`）

一个为 [AstrBot](https://docs.astrbot.app/)（`>=4.0.0`）开发的**免登录**推特（X）内容转发插件。自动识别群消息中的推特链接或 QQ 分享卡片，抓取推文正文、引用推文与高清媒体，按媒体类型直接发送，无需配置账号 Cookie，也不依赖 Playwright 浏览器。

## 功能特点

- **免登录获取**：优先请求 FxTwitter 公共接口，失败时自动回退至 VxTwitter 接口。
- **自动识别 + 手动指令**：
  - 群消息自动识别 `x.com`、`twitter.com`、`mobile.twitter.com`、`fxtwitter.com`、`fixupx.com`、`vxtwitter.com`、`fixvx.com` 等推文链接及 QQ 分享卡片。
  - 支持 `/tw <推文链接>` 与 `/twitter <推文链接>` 手动触发（群聊/私聊均可）。
- **分场景发送策略**：
  - **纯文本推文**：引用原消息直接发送推文正文与来源链接。
  - **单图推文**：引用原消息，将**正文与图片在同一条消息中一起发送**。
  - **多图推文（≥2 张）**：自动拆分为**合并转发消息**（首条为正文，后续每张图片独立一个转发节点），避免刷屏。
  - **视频 / GIF 推文**：发送推文正文/图片后，尝试下载 MP4 并直接发送视频；若视频超过体积上限或下载失败，自动回退为封面图与原链提示。
- **安全与稳定**：
  - 仅允许访问白名单 HTTPS 域名，逐跳校验重定向与公网 IP（防 SSRF）。
  - 图片发送前自动按 QQ 安全上限（最长边 16384 px、总像素 20,000,000、体积 10 MiB）规范化为 JPEG 字节，不产生临时图片文件。
  - 临时下载的视频文件支持定时清理与插件卸载自动清理。
  - 支持群内按推文 ID 去重、并发限制、引用推文开关与 NSFW 敏感内容开关。

## 安装

1. 打开 AstrBot WebUI，进入 **插件管理** → **安装插件** → **通过链接安装**。
2. 粘贴以下仓库地址并安装启用：

```text
https://github.com/ureiCyber/astrbot_plugin_twitter_media
```

如部署环境无法直连外网，请在插件设置中填写 `proxy_url`（例如 `http://127.0.0.1:7890`）。

## 依赖

仅需两个轻量依赖（无需浏览器内核）：

```text
aiohttp>=3.9
Pillow>=10.0.0
```

## 配置项说明

可在 AstrBot WebUI 插件设置中调整：

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `auto_detect_enabled` | `true` | 自动识别群消息中的推特链接与分享卡片 |
| `max_links_per_message` | `1` | 单条群消息最多处理的推文链接数（1–3） |
| `dedupe_seconds` | `60` | 同一群内相同推文 ID 的防重复秒数（0 为关闭） |
| `proxy_enabled` | `true` | 启用代理开关；开启时优先用 `proxy_url`，留空自动读取 AstrBot 全局 `http_proxy` / 环境变量 / 系统代理；关闭则强制直连 |
| `proxy_url` | `""` | 可选自定义 HTTP/HTTPS 代理（如 `http://127.0.0.1:7890`），优先级高于全局与系统代理 |
| `request_timeout_seconds` | `25` | 推文接口与图片下载超时（秒） |
| `send_video_enabled` | `true` | 包含视频 / GIF 时尝试下载并发送视频 |
| `video_download_timeout_seconds` | `60` | 单个视频 / GIF 下载超时（秒） |
| `max_video_mb` | `30` | 单个视频 / GIF 最大下载体积（MiB，超限自动回退封面图） |
| `include_quote_tweet` | `true` | 一并附带引用推文（Quote Tweet）的正文与媒体 |
| `allow_nsfw` | `false` | 是否允许发送标记为敏感（NSFW）推文的媒体 |
| `forward_sender_uin` | `""` | 多图合并转发节点 QQ 号（留空自动使用机器人自身 ID） |
| `forward_sender_name` | `""` | 多图合并转发节点昵称（留空自动使用推文作者昵称） |
| `max_concurrency` | `2` | 最大并发处理推文数量（1–4） |

## 本地测试

在 `astrbot_plugin_twitter_media` 目录中运行单元测试：

```bash
python -m unittest discover -s tests -v
```

## 许可证

本项目采用 [MIT License](LICENSE)。

© 2026 キツネの嫁入り。
