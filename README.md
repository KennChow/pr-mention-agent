# pr-mention-agent

多用户、多 Agent 通用的 GitHub PR `@mention` 监听与评审助手（纯 Python 3.11+ 标准库，零强制第三方依赖）。

开发者在 PR 评论区 `@你`（或 `@任意配置的评审人`）后，工具会以**零模型空转开销**捕获事件，在**只读隔离工作区**中拉起你选择的 Agent（Antigravity `agy`、Claude Code `claude`、Codex `codex`、Gemini CLI `gemini`、OpenAI/Anthropic 兼容 HTTP API，或任意自定义 CLI），按配置自动生成 **GitHub Pending Review 草稿**（默认）或直接发表评论/行间检视意见。

## 核心特性

- **双模式一套代码**
  - **个人本地常驻**：每人本机跑一份，复用各自 `gh auth login` 登录态和个人 Agent CLI 订阅，无需额外买 API Key，也不必把个人 Token 托管到中心服务器。
  - **团队集中多租户**：一台机器配多用户路由表 `[users.<name>]`，支持 GitHub Webhook（`X-Hub-Signature-256` 验签）+ 兜底轮询，按 `@handle` 分发到不同 Agent、Prompt 和发布策略。
- **多 Agent 统一适配**：内置 `agy`、`claude`、`codex`、`gemini`、`http_openai`、`http_anthropic`、`custom` 七种适配器，统一输出结构化 JSON（自动区分 `pr_review` / `comment_reply` / `skip`）。
- **智能响应与防打扰**
  - 请求评审时：输出总评 + 自动对齐 diff hunk 的行间评论（越界/未命中 diff 的自动折回总评，不会触发 GitHub 422）。
  - 针对某行/某问题提问时：直接回应该问题（`auto` 模式下直接在原 Review Thread 回复）。
  - 纯闲聊/知会（如 `thanks @xxx`）：支持由 Agent 自动跳过（`allow_casual_skip = true`），也可配置 `trigger_keywords` 做硬过滤。
- **安全与权限护栏**
  - **绝不误审批**：硬拦截 `/approve`、`/lgtm`、`/merge` 等仓库控制指令，仅允许 `PENDING` 草稿或 `COMMENT` 评论。
  - **保护人工草稿**：GitHub 每个用户在每个 PR 上只允许一个 `PENDING` Review；遇到你手工写的草稿绝不覆盖，自动改存本地文件并桌面通知。
  - **防循环与白名单**：SQLite 持久化去重，自动忽略 Bot、引用块（`> @xxx`）、代码块中的 `@` 以及工具自带 HTML 标记；对 Agent 输出中的 `@` 做防误触处理。
  - **只读沙箱隔离**：独立 bare mirror + 临时 detached `git worktree`（禁用 git hooks、不触碰你的本地开发目录），受信任的仓库规范（如 `AGENTS.md`、`.github/gemini-review.md`）始终从 PR 基线分支读取。
  - **防过时与防刷屏**：发布前强校验 PR 未关闭且 `head_sha` 未前进，避免评审期间作者推送新提交导致过时意见发出；`auto` 模式下会自动清理旧的工具 `PENDING` 草稿并折叠同一 PR 上早期的本工具评论。

## Web Portal 可视化管理台

内置零构建、零外链依赖的 Web Portal，一条命令即可启动（首次运行若无配置文件会自动初始化）：

```bash
pma portal --open
# 常用参数：
#   --host 127.0.0.1 --port 8790   监听地址与端口（默认仅本机回环访问）
#   --no-watch                     启动界面但先暂停后台自动轮询，可在页面右上角随时启停
#   --auth-token <token>           远程/团队部署时启用 Bearer Token 鉴权（也可设 PMA_PORTAL_TOKEN）
```

### 页面功能一览

| 页面 | 主要能力 |
|---|---|
| **总览与快速评审** | 查看监听状态、GitHub 登录身份和 KPI 统计；一键启停后台自动监听或「立即轮询一次」（异步派发任务，不阻塞页面）；一键拉取仓库开放 PR 列表并发起单 PR 评审（`dry-run` / `draft` / `auto`）与实时任务进度追踪 |
| **草稿箱** | 集中审阅 GitHub Pending Review 与本地 `dry-run` 草稿，查看 Markdown 总评和行间评论卡片，支持在线编辑正文后一键以 `COMMENT` 提交（二次确认，硬拦截 `/approve`）或丢弃草稿 |
| **多用户路由** | 可视化增删改 `[users.*]` 配置：绑定不同 Agent、切换 `draft`/`auto`/`dry-run`、配置触发关键词、允许自己 `@自己`、Bot 代发抬头与个性化评审偏好；保存后原子写回 `config.toml` 并立即热重载 |
| **Agent 引擎** | 统一管理 `agy`、`claude`、`codex`、`gemini`、`http_openai`、`http_anthropic` 与 `custom` 适配器，实时显示本机 CLI / 接口可用性及绑定用户 |
| **仓库与监听** | 配置监听仓库列表、本地仓库只读镜像加速映射、`poll`/`webhook`/`both` 模式、轮询间隔、跨仓 Notifications 与 Webhook 参数 |
| **历史 · 日志 · 诊断** | 按状态筛选全部处理记录并支持一键 `dry-run` 重跑；一键运行 `Doctor` 环境体检；预览并安装 macOS `launchd` / Linux `systemd` 守护进程；查看实时运行日志流；支持浅色/深色主题切换 |

### 界面预览

#### 1. 总览与快速评审
一键启停自动监听、拉取仓库开放 PR 并异步触发评审，同时展示待确认草稿、已发布统计和最近动态：

![总览与快速评审](docs/images/portal-dashboard.png)

#### 2. 草稿箱（在线审阅、编辑与一键发布）
左侧列出所有待确认草稿，右侧展示 Markdown 渲染预览与精准锚定到代码行的行间评论卡片，支持在线编辑后一键提交为 `COMMENT` 或丢弃：

![草稿箱](docs/images/portal-drafts.png)

#### 3. 多用户路由
为不同评审人或虚拟专项角色（如 `@ai-perf`）分别配置 Agent、发布模式、触发词和代发策略，保存即热生效：

![多用户路由](docs/images/portal-users.png)

#### 4. Agent 引擎管理
实时检测本机各 Agent CLI 与 HTTP 模型接口可用性，随时增删改配置：

![Agent 引擎](docs/images/portal-agents.png)

> **安全说明**：Portal 默认仅监听 `127.0.0.1`，所有变更接口强制校验同源或 `X-PMA-CSRF` 防跨站请求，且不暴露任何明文 Token/API Key（配置中只保存环境变量名）。

## 快速开始（个人本机模式）

### 1. 安装

需要 Python 3.11+（本机若同时装有 Python 3.9 和 3.12，请指定 `python3.12` 或用 `uv`）：

```bash
git clone https://github.com/KennChow/pr-mention-agent.git
cd pr-mention-agent
uv tool install --editable . --python python3.12
# 或：python3.12 -m pip install --user -e .
```

### 2. 初始化配置

在你要监听的仓库目录下执行（会自动探测当前 `gh` 登录用户、仓库名、本地仓库路径和已安装的 Agent CLI）：

```bash
cd /path/to/your-repo
pr-mention-agent init
```

默认生成 `~/.config/pr-mention-agent/config.toml`（默认 `publish_mode = "draft"`，即生成 GitHub Pending Review 草稿 + 桌面通知，自己看一眼再点 Submit）。

### 3. 自检与试跑

```bash
# 检查配置、GitHub 凭证、仓库连通性和 Agent CLI
pr-mention-agent doctor

# 手动对指定 PR 做一次 dry-run 演练（只保存到本地草稿，不写 GitHub）
pr-mention-agent review-pr your-org/your-repo 1 --publish-mode dry-run

# 跑一次轮询
pr-mention-agent once

# 前台持续监听
pr-mention-agent watch

# 或者直接启动配套 Web Portal 可视化管理台（含草稿箱、一键审阅/发布、多用户与多 Agent 配置、实时日志）
pr-mention-agent portal --open
```

### 4. 配置开机自启守护进程

```bash
# macOS (launchd) / Linux (systemd --user)
pr-mention-agent daemon install
# 按输出提示执行 launchctl load 或 systemctl --user enable --now
```

## 团队集中部署（多用户 + Webhook）

参考 [examples/config.team-multiuser.toml](examples/config.team-multiuser.toml)：

```bash
export GITHUB_BOT_TOKEN="ghp_..."
export PMA_WEBHOOK_SECRET="your-webhook-secret"
pr-mention-agent serve -c /path/to/config.team-multiuser.toml
```

在 GitHub 仓库或组织 Webhook 中配置：
- Payload URL：`https://<your-host>/webhook/github`
- Content type：`application/json`
- Secret：与 `PMA_WEBHOOK_SECRET` 一致
- Events：勾选 `Issue comments`、`Pull request review comments`、`Pull request reviews`（如需监听 PR 正文再勾选 `Pull requests`）

## 常用命令

| 命令 | 说明 |
|---|---|
| `pr-mention-agent init` | 自动生成个人配置文件 |
| `pr-mention-agent doctor` | 检查配置、GitHub 权限与各 Agent CLI 可用性 |
| `pr-mention-agent once` | 执行单次轮询（支持 `--since` 回溯与 `--publish-mode` 覆盖） |
| `pr-mention-agent watch` | 常驻运行（按 `source.mode` 运行轮询、Webhook 或双开） |
| `pr-mention-agent serve` | 以 Webhook 服务模式运行 |
| `pr-mention-agent review-pr <repo> <pr>` | 手动对单个 PR 触发评审/问答 |
| `pr-mention-agent history` | 查看 SQLite 中的历史处理记录与草稿路径 |
| `pr-mention-agent portal` | 启动 Web Portal 可视化管理台（默认 `http://127.0.0.1:8790`） |
| `pr-mention-agent daemon print\|install\|uninstall` | 生成或安装 macOS `launchd` / Linux `systemd` 服务 |
