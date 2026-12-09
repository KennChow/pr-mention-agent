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
