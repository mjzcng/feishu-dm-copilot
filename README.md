# Feishu DM Copilot

一个**本地运行、人工确认（Human-in-the-Loop）**的飞书智能回复助手，支持：

- **私聊 + 群聊 `@我` 统一扫描**：固定节拍轮询（支持工作时段/非工作时段区分）、多会话并发处理、防抖合并连发消息、自动归档你已手动回复或对方已收尾的旧草稿。
- **两级 AI 分诊与只读调研（Antigravity CLI）**：
  - 第一级快速分诊：自动过滤纯寒暄/无需回复消息；简单问答秒出精简口语草稿；命中复杂研发/运维需求直接走快速分流。
  - 第二级只读深度调研：自动结合飞书上下文、团队知识库与只读工具查证事实，生成带调研依据和文档链接的回复草稿。
- **团队轻量文档知识库（Team KB）**：定期同步你与核心同事的飞书文档与 Wiki 空间，自动脱敏凭据后建本地索引，优先命中精准文档并在回复中附链接。
- **T3 Code 复杂任务闭环**：对照你配置的负责应用清单（`owned_apps.toml`），判断复杂 Bug/需求归属并优先续接近期相关 T3 会话（支持增量补充与监听合并）；你点击确认后提交给本地 T3 Code，后台监听分析完成后自动总结结论并生成正式回复草稿。
- **飞书单人单活卡片 + 会话维度 Web 控制台（桌面 & 手机端响应式）**：
  - 飞书端：同一联系人/群聊自动原地更新同一张活卡，避免多轮补充刷屏；支持卡片内编辑、AI 重写、一键确认发送、贴 `Get`/`OK` 表情或忽略。
  - Web 控制台（默认 `:8795`）：按人/群聚合所有草稿与多轮历史，手机端适配单行顶栏、四列分栏、底部常驻拇指区操作栏、AI 重写快捷抽屉与内嵌知识库一键插链。
- **严格安全边界**：AI **绝不**自动替你发消息或自动提交 T3 任务；发送前实时二次冲突检测（若你已在飞书手动回复则自动中止代发）。

---

## 个性化配置与通用代码解耦

所有与个人身份、企业域名、同事列表、负责系统、回复风格及运行时状态相关的文件均已列入 `.gitignore`，仓库中只保留通用示例模板：

| 本地真实文件（已 `.gitignore`，仅存本机） | 仓库示例模板 | 用途 |
| :--- | :--- | :--- |
| `config.toml` | [`config.example.toml`](config.example.toml) | 飞书 `open_id`、机器人 profile、轮询计划、知识库作者/Wiki ID、Web 端口与地址 |
| `owned_apps.toml` | [`owned_apps.example.toml`](owned_apps.example.toml) | 你负责的应用/代码仓库清单（用于 T3 Code 复杂任务路由） |
| `style.md` | [`style.example.md`](style.example.md) | 你的个人飞书说话语气与回复风格设定 |
| `data/` | — | 本地 SQLite 状态库（`state.db`）与临时下载附件 |

---

## 环境依赖

- Python `>= 3.11`（需 `fastapi`、`uvicorn`，测试需 `pytest`、`httpx`）
- [`lark-cli`](https://github.com/larksuite/cli)：用于以用户身份读取/发送飞书消息，以及以独立机器人身份推送卡片与监听回调
- `agy`（Antigravity CLI）：用于 AI 分诊、只读调研与草稿生成
- 可选：`t3`（T3 Code CLI），用于复杂研发/运维任务交接与自动监听结论

---

## 快速开始

### 1. 安装依赖并复制配置模板

```bash
git clone https://github.com/mjzcng/feishu-dm-copilot.git
cd feishu-dm-copilot

pip install -e ".[dev]"

cp config.example.toml config.toml
cp owned_apps.example.toml owned_apps.toml
cp style.example.md style.md
```

### 2. 配置飞书身份与机器人（推荐独立机器人 `card_callback` 模式）

1. 登录主用户身份（用于读取消息和经你确认后以你的身份发送回复）：
   ```bash
   lark-cli auth login --domain im --domain docs
   lark-cli whoami   # 记录你的 user open_id，填入 config.toml 的 [user].open_id
   ```
2. 在飞书开放平台创建一个专属个人通知机器人应用（避免与现有机器人争抢 WebSocket 长连接）：
   - 开启 **机器人能力**
   - 开通权限：`im:message:send_as_bot`、`im:message:update`、`im:message.pins:write_only`、`cardkit:card:write`
   - 在 **事件与回调** 中选择 **使用长连接接收回调**，添加回调 **`card.action.trigger`**（卡片回传交互）
   - 可选：在 **机器人 → 机器人自定义菜单** 中开启 **悬浮菜单**，添加「会话控制台」跳转至你的 Web 控制台地址，发布版本后即可常驻在机器人输入框上方
3. 用独立 profile 录入该机器人凭证：
   ```bash
   lark-cli config init --profile my-copilot-bot
   ```
4. 按需编辑 `config.toml`、`owned_apps.toml`、`style.md`（若独立机器人的 `open_id` 与主应用不同，一并填入 `[user].bot_open_id`）。

### 3. 本地验证与启动

```bash
# 查看配置与状态
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml status

# 干跑一次扫描（只分诊不推送）
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml scan --dry-run

# 同步团队知识库（若启用 [knowledge_base]）
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml kb-sync

# 前台运行守护进程（扫描器 + 卡片回调 + T3 监听器 + 知识库同步 + Web 控制台）
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml run
```

启动后访问会话控制台：
- 本机桌面端：`http://127.0.0.1:8795/`
- 手机/局域网/Tailscale：在 `config.toml` 的 `[web].public_base_url` 配置你的私网地址（可选设置 `access_token` 开启非本机访问口令校验）

### 4. 配置为 Linux / WSL `systemd --user` 常驻服务

```bash
./scripts/install_service.sh
systemctl --user start feishu-dm-copilot
journalctl --user -u feishu-dm-copilot -f
```

---

## 常用 CLI 命令

```bash
# 运行全部单元测试
pytest -v

# 手动触发一次扫描
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml scan

# 手动检索本地团队知识库
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml kb-search "关键词"

# 查看最近草稿与服务健康状态
PYTHONPATH=src python3 -m feishu_dm_copilot.cli -c config.toml status
```

---

## 目录结构

```text
├── config.example.toml             # 通用主配置示例（真实 config.toml 已忽略）
├── owned_apps.example.toml         # 负责应用清单示例（真实 owned_apps.toml 已忽略）
├── style.example.md                # 个人回复风格示例（真实 style.md 已忽略）
├── schemas/                        # Antigravity 分诊与草稿 JSON Schema
├── scripts/install_service.sh      # 通用 systemd --user 安装脚本
├── systemd/                        # systemd unit 模板
├── src/feishu_dm_copilot/
│   ├── scanner.py                  # 私聊 & 群聊 @我扫描器、并发与防抖
│   ├── agy_engine.py               # Antigravity 两级分诊、深度调研、重写与 T3 结论总结
│   ├── kb.py                       # 团队文档知识库同步、脱敏与检索
│   ├── t3_client.py                # 本地 T3 Code CLI 封装
│   ├── t3_watcher.py               # T3 Code 任务完成监听与结论回流闭环
│   ├── card_builder.py             # 飞书 Card 2.0 交互卡片与单人活卡构建
│   ├── card_listener.py            # 卡片回调长连接消费
│   ├── sender.py                   # 幂等代发、表情回复与冲突保护
│   ├── web_server.py               # FastAPI 会话控制台后端 API
│   ├── web_ui.html                 # 桌面 + 移动端响应式会话控制台 SPA
│   ├── db.py                       # SQLite 状态持久化
│   ├── daemon.py                   # 固定节拍守护进程与工作线程自愈
│   └── cli.py                      # 命令行入口
└── tests/                          # 单元测试套件
```
