# 微博网页版自动转评抽奖助手

面向 Linux 服务器部署（同时支持 Windows/macOS 本地测试）的微博自动转评抽奖工具。采用 **Playwright 无头扫码登录 + 微博网页版 HTTP 接口执行** 的混合架构，平时不常驻浏览器，低内存占用且自带轻量 Web 管理面板与 PushDeer 推送提醒。

## 核心特性

- **混合低耗架构**：仅在扫码登录时按需启动 Chromium，登录成功后自动保存 Cookie 并释放内存；日常搜索、转评、关注、取关、查中奖均走轻量 `httpx` 接口。
- **精准抽奖过滤**：
  - 强校验官方抽奖标识（`@微博抽奖平台`、`抽奖详情` 链接或抽奖卡片）。
  - 仅参与最近 24 小时内发布的微博，SQLite 按 `mid` 去重。
  - 自动排除黑名单关键词（默认排除 `晒单`、`拼单`、`下单` 等）。
  - 自动跳过需要 `@好友` 或复杂答题/写理由的帖子。
- **默认动作与防重文案**：默认执行 `转发 + 关注 + 评论`；从模板池随机抽取自然文案并附加随机表情，自动提取原帖 `#话题#`。
- **拟人化风控与告警**：活跃时段限制（默认 08:00-23:00）、随机间隔（30-120 秒）、每日上限（默认 40 条）；遇到验证码、风控或 Cookie 过期立即暂停任务并通过 **PushDeer** 推送提醒。
- **善后与中奖监测**：
  - 仅记录脚本自动关注的博主，超过设定天数（默认 14 天）自动分批清理取关，绝不误伤原本手动关注的人。
  - 定时轮询 `@我`、收到的评论与微博私信，命中 `中奖/恭喜/微博抽奖平台` 立即推送 PushDeer 提醒。
- **本地演练模式（Dry-Run）**：支持在后台勾选「演练模式」，真实抓取并验证筛选结果与拟发文案，但**不会实际发出转发/评论/关注**。

## Linux 一键部署（Docker Compose）

```bash
cp .env.example .env
# 编辑 .env，至少修改 ADMIN_PASSWORD 和可选的 PUSHDEER_KEY
nano .env

docker compose up -d --build
```

启动后在浏览器访问 `http://<你的服务器IP>:8080`，输入 `ADMIN_PASSWORD` 登录管理面板：
1. 在「扫码登录」页点击 **获取登录二维码**，用微博 App 扫码登录。
2. 在「规则与 PushDeer 配置」页填入 `PushDeer Key` 并点击 **发送 PushDeer 测试推送** 验证连通性。
3. 建议先勾选 **演练模式（Dry-Run）**，点击顶部 **立即扫描一次**，在「参与记录」中确认过滤效果符合预期后，再取消演练模式并开启 **启用定时自动扫描任务**。

## 本地运行与测试（Windows / macOS / Linux）

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium

uvicorn app.main:app --host 127.0.0.1 --port 8080 --reload
```

访问 `http://127.0.0.1:8080` 即可在本地体验完整功能（默认密码 `weibo123456`）。

运行单元测试：

```bash
pytest -v
```
