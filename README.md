# QQ 机器人「哈基米」（OneBot v11 + cc-connect + Gemini / Vertex AI & Antigravity ACP）

> 基于 **OneBot v11（NapCatQQ / SnowLuma）+ cc-connect（本地补丁版）+ Vertex AI / Gemini API 直连（同时支持一键与到额自动切换本地 Antigravity CLI `agy acp`）** 的高拟真 QQ 群聊与个人陪伴机器人，内置 SQLite v2 分层长期记忆、21 个可热重载模块化插件、实时 API 计费与预算守卫、AI 发言欲望调节与定时休眠、自主拉黑私信/群临时会话、主动陪伴与每日日记、B 站只读逛站与足迹查询、细粒度 QQ 动作权限、双层沙箱隔离与全配置覆盖的本地可视化 Web 控制台，支持 **Windows 10/11** 与 **macOS**。
>
> *致谢：本项目基于上游 [hlulu123/qq-bot-hakimi](https://github.com/hlulu123/qq-bot-hakimi) 深度二次开发与功能增强。*

## 核心增强亮点

- **双模型后端 & 300 美元限额自动切换 Antigravity CLI（`agy`）**：原生支持 **Google Cloud Vertex AI（ADC / 服务账号 JSON）**、**Google AI Studio API Key** 直连与 **本地官方 `agy acp`** 协议无缝切换（支持群聊与管理员私聊分流模型）；支持 WebUI「用量与计费」一键切换、管理员私聊 0-Token `/后端` `/切换agy` `/切换api`，以及到达累计总预算上限或触发 Vertex `HTTP 403 Spend cap breached` 时自动切换 `agy` CLI 并重启续跑。
- **API 实时计费与多级预算守卫**：精确核算输入 / 缓存命中 / 输出与思考 Token 费用（支持 USD / CNY / JPY、GCP 300 美元试用金追踪与累计总预算/日/月上限），超预算支持「自动切换 `agy` CLI / 自动降级省钱模型 / 暂停群聊 / 暂停全部非管理员 / 仅提醒」5 种策略，管理员私聊支持 0-Token `/账单`、`/总预算`、`/预算`、`/月预算` 与每晚日报。
- **AI 发言欲望总调节、主人必回与定时休眠**：
  - 新增 **`BOT_TALKATIVENESS`（0~100 统一发言欲望旋钮）**，一键联动网关唤醒间隔、冒泡配额、续聊余温时长与模型主观接话意愿，支持 WebUI 与私聊 `/发言欲望 75` 实时热生效；
  - 新增 **`ADMIN_GROUP_ALWAYS_REPLY`**（群聊中主人发言必回，仅针对 `ADMIN_QQ_IDS` 本人，热生效）；
  - 新增 **`quiet_sleep_hours`（定时休眠 / 夜间降频）**插件，支持自定义北京时间休眠时段（如 `01:00~07:30`）、**深度休眠（0 Token 完全静默）**与**浅度休眠（大幅降频 + 困倦语气提示）**，支持主人免休眠与 `/休眠状态` `/立即休眠` `/唤醒`。
- **AI 自主冷落 & 主动拉黑私信 / 群临时会话**：`ai_ignore_user` 插件支持双作用域拦截——AI 可输出 `[[BLOCK_DM:QQ号 mins=1440 reason="..."]]` 仅拉黑骚扰者的私信与**群临时会话**（不影响群聊），或 `[[IGNORE:...]]` 全屏蔽，全程在 `ws-guard` 网关层 0 Token 丢弃；内置管理员/机器人免疫、入站指令防伪造、可选一键拒收所有非管理员群临时会话（`block_temp_dm`），并支持私聊 `/拉黑列表` `/拉黑私信` `/解除拉黑`。
- **高拟真群聊节流与气泡分段**：内置 4–5.5s 消息合批防刷屏、每分钟/每小时滚动限流与积压汇总、长回复自然拆气泡发送、管理员在线发言意愿加权、以及中文句号硬过滤与自然对话收尾。
- **主动陪伴、每日日记与群聊黑话词典**：WebUI「陪伴与 B 站」面板支持定时早晚安问候（含 3 小时补发宽限）、主动向主人分享/惦记（含勿扰时段与每日上限）、每晚心情小日记、以及 0 额外开销按需注入的群聊黑话词典。
- **B 站摸鱼、视频解析与评论足迹追踪**：纯国内直连，支持群聊 BV/`b23.tv` 自动解析、低成本定时逛 B 站记笔记、收到的 B 站评论同步与草稿、可选开启（默认关闭、严格每日上限与冷却）的主动视频评论/网友回复，所有已发评论永久记录精确 `#reply` 楼层直达链接并支持 `/查评论` 与 WebUI 一键查询。
- **21 个热重载模块化插件 & 全覆盖 WebUI 配置**：在原有 15 项核心插件基础上新增 `quiet_sleep_hours`（定时休眠/夜间降频）、`ai_ignore_user`（AI 自主冷落与主动拉黑私信）、`hakimi_memes`（表情包支持）、`billing_guard`（计费预算守卫与后端切换）、`bili_surf`（B 站摸鱼/视频解析/评论足迹）、`owner_companion`（主动陪伴/日记/黑话）；WebUI「配置」与「陪伴与 B 站」页面实现 100% 参数覆盖，低频复杂项自动收纳进可折叠「高级选项」。

## Web 控制台实机预览

内置本地可视化控制台（纯 Python 标准库，仅监听 `127.0.0.1:8765`），支持一站式管理运行状态、插件省流、权限沙盒、Token 与 API 实时计费（含 `agy` CLI 切换）、长期记忆、主动陪伴与 B 站足迹及人设编辑（*注：下方 6 张图暂沿用上游界面参考图，本分支实际已包含 21 项插件、API 实时计费与后端切换、高级折叠配置与「陪伴与 B 站」新页面，点击可查看大图*）：

<table>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-overview.png" alt="控制台总览" />
      <br />
      <sub><b>控制台总览</b> · 服务链路状态、配置体检与运行指标一览</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-plugins.png" alt="模块化插件与省流预设" />
      <br />
      <sub><b>插件管理与省流预设</b> · 一键切换场景模式，实时预估 Token 节省</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-permissions.png" alt="细粒度 QQ 动作权限与沙盒" />
      <br />
      <sub><b>权限与沙盒</b> · 按身份分级授权与高危操作二次确认</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-tokens.png" alt="分群 Token 用量统计" />
      <br />
      <sub><b>Token 用量统计</b> · 24 小时消耗趋势、沉默监听占比与分群明细</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-memory.png" alt="长期记忆与群友画像" />
      <br />
      <sub><b>长期记忆档案</b> · 群友画像、私聊隔离、客观事实与 Sleep 整理</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-persona.png" alt="人设与角色卡分栏编辑器" />
      <br />
      <sub><b>人设与指令编辑</b> · 实时 Markdown 分栏预览、历史回滚与沙盒同步</sub>
    </td>
  </tr>
</table>

## 快速开始

### 方式一：从本仓库源码部署（推荐）

1. 克隆本仓库并安装基础环境（Python 3.9+、OneBot v11 协议端如 NapCat / SnowLuma；支持 **Vertex AI / Gemini API 直连**，无需强制安装 `agy`）：
   ```bash
   git clone https://github.com/YSTLZ114514/qq-bot-hakimi.git
   cd qq-bot-hakimi
   ```
2. 按下方「构建与升级 cc-connect」将 `patches/cc-connect-local.patch` 应用到上游 `cc-connect`（基于 commit `8f442161`）并编译到 `.tools/cc-connect`（Windows 为 `.tools/cc-connect.exe`），或直接前往本仓库 **[Releases](https://github.com/YSTLZ114514/qq-bot-hakimi/releases)**（打包发布后可用）获取预编译懒人包。
3. 运行配置向导自动生成 `bot.env` 与 `config.toml`（也可复制 `bot.env.example` / `config.toml.example` 手动配置；Windows 用户可直接双击 `0-登录Google云凭证(ADC).bat` 或 `0-输入Gemini_API_Key.bat`）：
   ```bash
   python3 setup_wizard.py
   ```
4. 启动 OneBot v11 协议端（NapCat / SnowLuma）并扫码登录，随后启动机器人与 Web 控制台（Windows 可直接双击 `一键启动全部.bat`）：
   ```bash
   python3 bot_runner.py start-bg
   python3 bot_runner.py webui open
   ```

### 方式二：打包 / 下载一键懒人包

- 可前往本仓库 **[Releases](https://github.com/YSTLZ114514/qq-bot-hakimi/releases)** 页面下载（如尚未上传预编译包，可在本地运行 `python3 build_packages.py` 一键生成脱敏后的 macOS / Windows 懒人包）。
- 详细部署说明见 [installer/windows/部署指南-Windows.md](./installer/windows/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-Windows.md) 与 [installer/macos/部署指南-macOS.md](./installer/macos/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-macOS.md)。

## 系统架构

```text
QQ ⇄ NapCat（Docker 容器或 Windows 原生版，端口只绑 127.0.0.1：3000 HTTP / 3001 WS / 6099 WebUI）
        ⇅ OneBot v11 WebSocket
     onebot-ws-guard.py（127.0.0.1:3002）  单群防并发死锁、白名单/静音过滤、连续复读、长回复合并转发、出站 CQ 权限硬拦截
        ⇅
     cc-connect（补丁版 .tools/cc-connect；管理 API 只监听 127.0.0.1:9820）
        ⇅ ACP（每个聊天会话独立进程）
     agy-acp-wrapper.py → agy acp
        ├─ user_memory.py + memory_engine/ → SQLite v2 分层长期记忆（L0/L1/L2、三通道召回、群共享记忆、夜间 Sleep、管理员私聊跨群近况回溯）
        ├─ chat_history.py → 本地聊天归档 + NapCat 分页回溯（自主翻查历史记录）
        ├─ bot_permissions.py + qq_actions.py → 细粒度 QQ 动作权限策略与 NapCat 执行器
        └─ bot_plugins.py + plugins/ → 模块化可选功能插件热重载与 Token 省流

统一守护与运维入口：bot_runner.py（跨平台启停/锁保护/配置校验/日志自动轮转/自检）
本地可视化 Web 控制台：webui/（纯 Python 标准库，仅监听 127.0.0.1:8765）
```

## 文件结构

| 路径 | 作用 |
| --- | --- |
| `bot.env.example` | **共享配置模板**（运行向导生成本地 `bot.env`）：QQ 号、管理员、NapCat Token、点名词、群白名单、记忆/历史及节流参数 |
| `bot_env.py` | 共享配置解析、TOML 解析、一致性校验、原子写入与跨平台路径工具 |
| `bot_runner.py` | 跨平台进程守护、启停锁保护、日志自动轮转（10MB×3）、配置一致性校验与 `doctor` 体检 CLI；根目录 `start.sh` / `stop.sh` / `webui.sh` / `.command` 均为转发到它的轻量入口 |
| `setup_wizard.py` | 交互式/非交互式配置向导（重跑时自动保留现有 `config.toml` 自定义项） |
| `file_lock.py` | 跨平台文件锁（POSIX/Windows 带超时）、原子替换与 PID 存活检测（过滤僵尸进程） |
| `memory_engine/` | SQLite v2 长期记忆引擎（`data/memory.db`）：L0/L1/L2 分层存储、三通道混合召回、群聊/私聊严格隔离、群聊共享记忆、夜间 Sleep 整理与管理员私聊跨群近况回溯 |
| `user_memory.py` | 长期记忆门面层，衔接 `agy-acp-wrapper.py` 与 `memory_engine/` |
| `chat_history.py` | 本地聊天记录归档与机器人自主翻查模块（支持本地检索 + NapCat 分页回溯） |
| `group_requests.py` | 入群申请监控与自动化审批引擎 |
| `token_usage.py` | Token 用量统计与分析模块 |
| `bot_permissions.py` | 机器人细粒度能力权限策略引擎（`data/bot_permissions.json`，支持热重载、身份分级与按群独立覆写） |
| `bot_plugins.py` | 模块化插件管理器与热重载引擎（`data/bot_plugins.json`），自动发现 `plugins/*.py`，支持 Token 预算估算、沙盒指令动态精简与自定义扩展钩子 |
| `plugins/` | 内置 21 个非核心可选功能插件与后续扩展模板（`_template.py.example`、`README.md`） |
| `gemini_api_client.py` & `gemini_acp_backend.py` | 纯标准库 Vertex AI / Gemini API 直连客户端、自动代理探测与 ACP 协议适配器 |
| `billing.py` | API 实时计费核算、GCP 赠金追踪、预算守卫与管理员账单日报引擎 |
| `companion.py` & `bili_surf.py` | 主动早晚安/分享/日记/群黑话陪伴引擎与 B 站只读摸鱼/视频解析/回复草稿模块 |
| `qq_actions.py` | QQ 动作指令解析、NapCat HTTP 执行器（撤回/@人/发图/戳一戳/贴表情/群管）与 ws-guard 出站 CQ 硬拦截器 |
| `config.toml.example` | `cc-connect` 主配置模板（运行向导生成本地 `config.toml`，启动时自动校验与 `bot.env` 一致） |
| `docker-compose.napcat.yml.example` | NapCat 容器编排模板（端口默认仅绑定 `127.0.0.1`） |
| `workspace/GEMINI.md` | **线上生效的人设与规则（唯一来源）**。每个聊天会话启动时按插件配置编译同步到 `chat-sandbox/` |
| `docs/CHARACTER_CARD.md` | 人设设计理念与调教经验文档，给人看，模型读不到 |
| `patches/cc-connect-local.patch` | 对 `cc-connect` 源码的全部本地改动（基于上游 commit `8f442161`） |
| `webui/` | 本地可视化 Web UI 控制台（纯 Python 3.9 标准库，只监听 `127.0.0.1:8765`） |
| `installer/` & `build_packages.py` | macOS / Windows 一键懒人安装包脚本、公开脱敏模板与打包审计工具 |
| `tests/` | 单元测试套件（权限安全、记忆引擎、插件系统、Token 省流、入群审批、ws-guard 与 WebUI） |

## 安全与权限模型

| 会话 | 工作目录 | 本地文件 / 命令 | 工具权限确认 |
| --- | --- | --- | --- |
| 管理员自己的私聊 | `workspace/` | 可以 | 默认 Turbo：包装脚本直接放行，不弹确认（`bot.env` 里 `ADMIN_DM_TURBO=0` 改回逐条发给管理员确认） |
| 群聊（管理员在群里也算） | `chat-sandbox/` | 不可以：一旦调用本地工具立即取消本轮，回一句“这个不行” | 包装脚本直接处理：只放行只读联网搜索，其余拒绝，群里看不到确认提示 |
| 其他人私聊 | `chat-sandbox/` | 不可以（同上） | 同上 |

管理员要让机器人干本地的活（改文件、写代码、跑脚本），请私聊它。所有本地服务端口（`3000` / `3001` / `3002` / `6099` / `8765` / `9820`）默认只绑定 `127.0.0.1`。

### 插件化管理与 Token 省流（热生效）

在本地 Web UI（`http://127.0.0.1:8765` →「插件管理」）中可按需开关全部 **21 项内置非核心功能插件**以及后续放入 `plugins/` 目录的自定义扩展插件，状态保存在 `data/bot_plugins.json`，修改保存后由 `agy-acp-wrapper.py`、`onebot-ws-guard.py`、`qq_actions.py`、`user_memory.py` 与 `chat_history.py` 自动热重载（≤0.8 秒生效），并同步精简 `chat-sandbox/GEMINI.md`（不修改 `workspace/GEMINI.md` 原稿）：

- **四大分类**：群聊触发与互动（主动潜水冒泡 / 模糊昵称唤醒 / 跟风复读 / QQ 互动与群管动作）、记忆与历史检索（长期记忆检索注入 / 跨会话对话续接 / 后台记忆自动提炼 / 夜间记忆整理 Sleep / 聊天记录自助翻查）、多模态与联网能力（图片与表情包视觉理解 / 只读联网搜索）、提示词与体验增强（每轮风格强化与口癖防重 / 扩展群聊上下文窗口 / 人设少样本对话示例 / 长回复合并转发卡片）。
- **一键场景预设**：内置「极简省流模式」「日常省流均衡」「活跃群聊均衡」「全功能完整模式」，可直观查看单轮提示词、沙盒指令与后台模型调用的预计 Token 节省量。
- **后续扩展规范**：新增非必要功能只需复制 `plugins/_template.py.example` 到 `plugins/<插件名>.py` 并继承 `bot_plugins.BotPlugin`（详见 `plugins/README.md`），无需改动核心文件，在「插件管理」点击「重新扫描插件目录」即可直接管理开关与参数。

### 细粒度 QQ 动作权限管理（热生效）

在本地 Web UI（`http://127.0.0.1:8765` →「权限管理」）中可直接管理机器人的 QQ 能力，策略保存在 `data/bot_permissions.json`，修改保存后由 `agy-acp-wrapper.py` 和 `onebot-ws-guard.py` 自动热重载，无需重启：

- **覆盖能力**：消息撤回（撤回自己 / 群管撤回他人）、@提及（@指定群友 / @全体成员）、图片与表情包（网络图片 / 工作区本地图片 / 群内表情包跟图）、QQ 互动（引用回复 / 戳一戳 / 消息贴表情回应）、群管高危操作（禁言 / 踢人 / 改群名片 / 设群精华，默认全部关闭）、入群审批、历史记录翻查、以及已有能力收口（复读 / 合并转发 / 只读联网搜索 / 管理员私聊本地工具）。
- **控制粒度**：全局默认总开关 + 按触发者身份分级（管理员 / 普通群友 / 机器人自主）+ 按单个 QQ 群独立覆写（未覆写自动继承全局），并内置单轮动作上限、单条 @ 上限、单轮发图上限、禁言时长上限、戳一戳冷却与本地发图目录白名单。
- **纵深防越权**：模型层仅注入本轮允许的 `[[QQ:...]]` 动作说明；包装层执行前二次校验权限、跨群/跨私聊消息归属、管理员/自身免禁言踢人保护与 SSRF/路径越界校验；`onebot-ws-guard.py` 网关层对所有出站消息执行 CQ 码/消息段硬拦截。

## 启动与停止

根目录的 `.sh` 与 `.command` 快捷脚本均统一转发至 `bot_runner.py`（自动探测 `.venv`、内置启停锁保护、配置一致性校验与 10MB×3 日志自动轮转）：

- **后台运行（推荐）**：在 Finder 里双击 `start-background.command`，或在终端执行 `python3 bot_runner.py start-bg`。日志写到 `data/cc-connect.log`。
- **前台运行**：在 Terminal.app / iTerm 里执行 `./start.sh`（等价于 `python3 bot_runner.py start`），`Ctrl+C` 停止。
- **停止全部**：`./stop.sh`（停机器人与 WebUI；加 `--keep-webui` 仅停机器人、保留 WebUI）。
- **只重启 ws-guard**：双击 `restart-ws-guard.command` 或运行 `python3 bot_runner.py restart-ws-guard`（cc-connect 不动，十几秒内自动重连）。
- **状态与体检**：`python3 bot_runner.py status` 查看进程与端口，`python3 bot_runner.py doctor` 运行完整自检。
- **可视化 Web UI**：双击 `start-webui.command`，或执行 `./webui.sh start`（支持 `start | stop | restart | status | fg | open`），浏览器访问 `http://127.0.0.1:8765`。
- ⚠️ 不要从 Claude 桌面应用（含其内置终端）中直接启动：受沙箱网络限制可能无法连接 `127.0.0.1`。

## 构建与升级 cc-connect

本地补丁（`patches/cc-connect-local.patch`）基于上游 commit `8f442161`，包含：不往群里发“消息已排队”提示（`CC_SILENT_QUEUE_NOTICE`）、自动压缩上下文时不发提示（`CC_SILENT_AUTO_COMPRESS`）、冷场空闲自动开启新会话时不发提示（`CC_SILENT_IDLE_RESET`）、排队消息处理死锁修复、QQ 消息异步分发、管理 API 仅监听本机、以及自动压缩硬上限（`hard_max_tokens` / `hard_min_gap_mins`）。

```bash
# 克隆上游 cc-connect 并应用本地补丁
git clone https://github.com/chenhg5/cc-connect.git .tools/cc-connect-src
cd .tools/cc-connect-src
git checkout 8f442161
git apply ../../patches/cc-connect-local.patch
go build -trimpath -buildvcs=false -tags no_web -ldflags "-s -w -X main.version=1.5.3-qqfix" -o ../cc-connect ./cmd/cc-connect
```

如需构建脱敏后的 macOS 通用版（`.zip` / `.dmg`）与 Windows x64 懒人包：

```bash
python3 build_packages.py
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
