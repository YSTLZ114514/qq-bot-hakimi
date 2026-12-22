# QQ 机器人「哈基米」（OneBot v11 + cc-connect + Gemini / Vertex AI & Antigravity ACP）

> 基于 **OneBot v11（NapCatQQ / SnowLuma）+ cc-connect（本地补丁版）+ Vertex AI / Gemini API 直连 & 本地 Antigravity CLI（`agy acp`）双后端**的高拟真 QQ 群聊与个人陪伴机器人。
>
> 内置 **SQLite v2 分层长期记忆**、**21 个热重载模块化插件**、**API 实时计费与多级预算守卫（支持 300 美元额度耗尽自动切换 `agy` CLI）**、**AI 发言欲望调节与定时休眠**、**自主拉黑私信/群临时会话**、**主动陪伴/每日日记/群黑话词典**、**B 站摸鱼与评论足迹追踪**、**细粒度 QQ 动作权限与双层沙箱隔离**，以及全配置覆盖的本地可视化 Web 控制台，完整支持 **Windows 10/11** 与 **macOS / Linux**。
>
> *致谢：本项目基于上游 [hlulu123/qq-bot-hakimi](https://github.com/hlulu123/qq-bot-hakimi)（v1.0.0）深度二次开发与功能增强。*

---

## 相较于原项目增加了哪些功能？

相较于上游 `hlulu123/qq-bot-hakimi`（v1.0.0），本分支在**模型架构、成本控制、拟人互动、陪伴与 B 站生态、安全防骚扰、稳定性**六大方向做了大量新增与重构：

### 能力对比总览

| 维度 | 原项目（v1.0.0） | 本分支增强版 |
| --- | --- | --- |
| **模型来源** | 仅支持本地 `agy acp` | **双后端无缝切换**：支持 Vertex AI（消耗 GCP 300 美元赠金）、AI Studio API Key 直连与本地官方 `agy acp`；支持**群聊与管理员私聊分流不同模型**，并支持到额/爆额**自动切换 `agy` 续跑** |
| **成本核算与预算控制** | 仅统计 Token 数量 | **完整 API 实时计费引擎**：精确核算输入/缓存命中/输出与思考 Token 费用（USD / CNY / JPY），支持 Gemini 4 全系与 3.8 Flash（含 2027-01-01 调价适配）；`agy` 订阅用量自动标记 0 美元不扣 API 赠金；支持日/月/累计总预算 5 种超额策略与每晚账单日报 |
| **群聊发言控制** | 需手动调多个底层间隔参数 | 新增 **0~100「AI 发言欲望」总旋钮**（`/发言欲望 75` 热生效）、**群聊中主人发言必回**（`ADMIN_GROUP_ALWAYS_REPLY`）、**定时休眠 / 夜间降频插件**（深度 0-Token 静默 / 浅度降频 + 困倦语气） |
| **反骚扰与私信防刷** | 仅支持群聊白名单与忽略其他 Bot | 新增 **AI 自主冷落 & 主动拉黑私信/群临时会话**（`[[BLOCK_DM:...]]` / `[[IGNORE:...]]`），网关层 0 Token 拦截；可选一键拒收非管理员群临时会话；防入站伪造与管理员免疫 |
| **主动陪伴与生活感** | 被动回复消息 | 新增 **主动早晚安问候**（含 3 小时补发宽限）、**主动向主人分享/惦记**、**每晚心情小日记**、**0 额外开销群聊黑话词典** |
| **B 站生态联动** | 无 | 新增 **B 站摸鱼逛站与评论足迹**：纯国内直连、群聊 BV/`b23.tv` 自动解析、定时低成本刷 B 站记笔记、同步收到回复与生成草稿、可选主动视频评论/回复网友并永久记录 `#reply` 精确楼层直达链接 |
| **拟人回复与防刷屏** | 基础单群并发锁 | 新增 **4~5.5s 消息合批**、每分钟/每小时滚动限流与积压汇总、**长回复自然拆气泡**、只 `@` 不说话自动唤醒、管理员在场活跃加权、中文句号过滤 |
| **内置插件与 WebUI** | 15 个内置插件、基础设置页 | **21 个热重载插件** + **100% 配置覆盖的 Web 控制台**（新增「陪伴与 B 站」页面、API 计费与后端一键切换横幅、低频高级参数折叠收纳） |
| **记忆引擎与 Windows 稳定** | 偶发记忆解析卡死、受系统代理影响 | 修复 `flash-lite` 严格 Schema 复读死循环烧钱、新增**坏批次熔断器**、夜间 Sleep 防饥饿、错误文案防污染记忆库、**本地回环自动绕过 Clash/v2rayN 系统代理**、**150 项自动化单元测试全覆盖** |

### 十大核心新增功能详述

1. **双模型后端 & 300 美元限额自动无缝切换 `agy` CLI**
   - 无需强制安装 `agy` 即可用 **Vertex AI（ADC / 服务账号 JSON / API Key）** 或 **Google AI Studio** 直接开跑，同时也完整保留本地官方 **`agy acp`** 通道。
   - 支持**群聊与管理员私聊分流模型**（例如群聊用低成本 Flash，管理员私聊自动切高阶 `gemini-4-hydrogen` / `gemini-4-neon`）。
   - 支持 WebUI「用量与计费」一键切换、管理员私聊 0-Token `/后端` `/切换agy` `/切换api`，以及**到达累计总预算上限 / 300 美元试用金耗尽 / 实时触发 Vertex `HTTP 403 Spend cap breached` 时自动切到 `agy` CLI 并重启续跑**。
   - 切到 `agy` 模式后，后台记忆提取、夜间整理、B 站巡逻与主动陪伴会自动将 API 专用模型（如 `gemini-3.5-flash-lite`、`gemini-3.8-flash`）映射为 `agy` 可用的 `gemini-4-hydrogen`，零报错平滑运行。
2. **API 实时计费与多级预算守卫（`billing_guard`）**
   - 精确区分新输入、缓存命中读（90% 折扣）与输出+思考 Token，内置 Gemini 4 全系（Carbon / Argon / Neon / Hydrogen）、3.8 Flash（2026 推广价与 2027-01-01 标准价自动衔接）、3.5 Flash-Lite 单价表，可在 WebUI 随时自定义汇率与单价。
   - 通过 `agy` CLI 订阅产生的对话会自动标注为 `agy 订阅`，统计 Token 但 API 费用计为 **0 美元**，绝不误扣 Vertex 300 美元赠金或误触 API 超额暂停。
   - 支持 5 种超额策略：**自动切换 `agy` CLI / 自动降级省钱模型（含二级降智） / 暂停群聊 / 暂停全部非管理员 / 仅私聊提醒**，并支持每晚定时私聊账单日报。
3. **AI 发言欲望总旋钮、主人必回与定时休眠（`quiet_sleep_hours`）**
   - **`BOT_TALKATIVENESS`（0~100）**：一个滑块同时联动网关冷却间隔、每小时冒泡配额、续聊余温窗口与提示词接话倾向；支持 WebUI 与私聊 `/发言欲望 75` 秒级热生效。
   - **`ADMIN_GROUP_ALWAYS_REPLY`**：开启后，只要你在群聊里发言（严格匹配 `ADMIN_QQ_IDS`），机器人必定回复不无视。
   - **`quiet_sleep_hours`（定时休眠/夜间降频）**：支持跨午夜北京时间区间（如 `01:00~07:30`）、**深度休眠（0 Token 静默丢弃）**与**浅度休眠（大幅降低回复概率 + 困倦打瞌睡语气）**，支持主人免休眠与 `/休眠状态` `/立即休眠 [分钟]` `/唤醒`。
4. **AI 自主冷落 & 主动拉黑私信 / 群临时会话（`ai_ignore_user`）**
   - 支持双作用域拦截：AI 遇到骚扰私信时可自主输出 `[[BLOCK_DM:QQ号 mins=1440 reason="..."]]` **仅拉黑对方私信与群临时会话（不影响正常群聊）**，或 `[[IGNORE:...]]` 全屏蔽；网关层 0 Token 直接丢弃。
   - 可选开启 `block_temp_dm` 一键拒收所有非管理员群临时会话；内置管理员/Bot 免疫、入站指令防伪造，支持 `/拉黑列表` `/拉黑私信` `/解除拉黑` `/解除拉黑私信`。
5. **主动陪伴、每日日记与群聊黑话词典（`owner_companion`）**
   - 定时早晚安问候（支持离线/重启后 3 小时内补发）、主动向主人分享刷到的好视频或发消息惦记（带勿扰时段与每日上限）、每晚自动写心情小日记。
   - 内置群聊黑话词典，按需 0 额外成本注入提示词，让机器人真正听懂你们群里的梗。
6. **B 站摸鱼、视频解析与评论足迹追踪（`bili_surf`）**
   - 纯国内直连不走代理：群聊发送 BV 号或 `b23.tv` 自动解析标题、UP 主、播放量与简介；后台定时低成本刷 B 站首页/热门记观后感笔记，偶尔主动分享到白名单群。
   - 支持同步收到的 B 站评论并自动拟回复草稿；可选开启（默认关闭、带每日条数上限与冷却）的主动发视频评论和回复网友，每条已发评论永久记录精确 `#reply` 楼层直达链接，支持 `/查评论` 与 WebUI 一键直达。
7. **高拟真群聊节流与气泡分段**
   - 群聊回复 4~5.5s 自动合批防刷屏、每分钟/每小时滚动限流与积压汇总、长回复自动拆成 2 条自然气泡依次发出、只 `@` 机器人不打字也能结合上下文回应、管理员刚发过言时主动提升活跃度。
8. **21 个热重载插件 & 全覆盖 Web 控制台**
   - 在原 15 个插件基础上新增 6 个重量级插件：`quiet_sleep_hours`、`ai_ignore_user`、`hakimi_memes`、`billing_guard`、`bili_surf`、`owner_companion`。
   - WebUI 新增「陪伴与 B 站」管理页、API 计费与后端切换面板，并把所有 `bot.env` 参数 100% 接入可视化配置（低频复杂项默认折叠在「高级选项」中）。
9. **记忆引擎降本与防污染加固**
   - 修复 `gemini-3.5-flash-lite` 严格 JSON Schema 下的复读死循环烧钱问题；新增坏批次连续失败熔断器；修复夜间 Sleep 窗口饥饿；阻断 API 错误提示与限流汇总污染长期记忆库。
10. **Windows 与代理环境深度适配**
    - WebUI / OneBot 本地回环请求（`127.0.0.1` / `localhost`）自动绕过 Clash / v2rayN 等系统代理；Windows 下自动区分无头 `agy.exe` CLI 与桌面端 `Antigravity.exe`；配备完整一键 `.bat` 运维脚本与 150 项自动化单元测试。

---

## Web 控制台预览

内置本地可视化控制台（纯 Python 标准库，仅监听 `127.0.0.1:8765`），支持一站式管理运行状态、21 项插件省流、权限沙盒、Token 与 API 实时计费（含 `agy` CLI 切换）、长期记忆、主动陪伴与 B 站足迹及人设编辑（*注：下方 6 张为上游基础界面预览，本分支已额外新增 API 计费/后端切换横幅、高级折叠配置与「陪伴与 B 站」页面*）：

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
      <sub><b>插件管理与省流预设</b> · 21 项热重载插件与一键场景模式</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-permissions.png" alt="细粒度 QQ 动作权限与沙盒" />
      <br />
      <sub><b>权限与沙盒</b> · 按身份分级授权与高危操作二次确认</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-tokens.png" alt="Token 用量与 API 实时计费" />
      <br />
      <sub><b>用量与计费</b> · 实时 USD/CNY 账单、300 美元赠金监控与一键切 agy</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-memory.png" alt="长期记忆与群友画像" />
      <br />
      <sub><b>长期记忆档案</b> · 群友画像、私聊隔离、客观事实与夜间 Sleep 整理</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/webui-persona.png" alt="人设与角色卡分栏编辑器" />
      <br />
      <sub><b>人设与指令编辑</b> · 实时 Markdown 分栏预览、历史回滚与沙盒同步</sub>
    </td>
  </tr>
</table>

---

## 从零部署保姆级教程

### 前置准备

1. **Python 3.9+**（推荐 Python 3.11 / 3.12，Windows 安装时勾选 `Add Python to PATH`）。
2. **OneBot v11 协议端**（任选其一，只需监听本机 `127.0.0.1`）：
   - **NapCatQQ**（支持 Docker 或 Windows/macOS 原生版）
   - **SnowLuma**（Windows 轻量原生客户端，直接复用本机 `3000` HTTP / `3001` WebSocket 即可）
3. **大模型来源（二选一，也可同时配齐实现到额自动切换）**：
   - **方案 A · Gemini API / Vertex AI（推荐新手）**：准备 Google Cloud Vertex AI（新账号可领 300 美元赠金，支持服务账号 JSON / ADC / API Key）或 Google AI Studio API Key。
   - **方案 B · Antigravity CLI（`agy`，零 API 账单）**：安装官方 Antigravity CLI，在终端执行 `agy` 完成 Google AI Pro/Ultra 账号登录即可。

---

### 第 1 步：获取代码并准备 `cc-connect`

1. 克隆本仓库：
   ```bash
   git clone https://github.com/YSTLZ114514/qq-bot-hakimi.git
   cd qq-bot-hakimi
   ```
2. 准备本地补丁版 `cc-connect`（二选一）：
   - **从 Releases 下载**：前往本仓库 [Releases](https://github.com/YSTLZ114514/qq-bot-hakimi/releases) 查看是否已有预编译懒人包。若暂无发布包，请按下方步骤自行构建。
   - **自行 1 分钟编译**（需要 Go 1.21+）：
     ```bash
     git clone https://github.com/chenhg5/cc-connect.git .tools/cc-connect-src
     cd .tools/cc-connect-src
     git checkout 8f442161
     git apply ../../patches/cc-connect-local.patch
     go build -trimpath -buildvcs=false -tags no_web -ldflags "-s -w -X main.version=1.5.3-qqfix" -o ../cc-connect ./cmd/cc-connect
     # Windows 请把输出路径改为 -o ../cc-connect.exe
     ```

---

### 第 2 步：运行配置向导 & 填入模型凭证

#### Windows 用户（最省心）

1. 双击 **`1-一键安装与配置.bat`**，按提示创建 `.venv` 虚拟环境，并依次填写：
   - 机器人 QQ 号（`BOT_QQ_ID`）与你的管理员 QQ 号（`ADMIN_QQ_IDS`）
   - OneBot 协议端的 HTTP / WS Token（与 NapCat / SnowLuma 设置保持一致）
   - 允许机器人发言的群白名单（`GROUP_WHITELIST_IDS`，强烈建议开启）
2. 配置模型来源（任选其一或两者都配）：
   - **使用 Gemini API / Vertex AI**：双击 **`0-输入Gemini_API_Key.bat`**（支持粘贴 API Key 或直接拖入 Vertex 服务账号 JSON），或双击 **`0-登录Google云凭证(ADC).bat`** 完成 Google Cloud 登录。
   - **使用本地 `agy` CLI**：确认终端运行 `agy --version` 正常并已完成登录，然后在 `bot.env`（或 Web 控制台）将 `LLM_BACKEND` 设为 `agy`（若 `agy` 不在默认 PATH，可填 `AGY_BIN` 绝对路径）。
3. 双击 **`6-环境体检(Doctor).bat`** 确认所有绿灯通过。

#### macOS / Linux 用户

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 setup_wizard.py
python3 bot_runner.py doctor
```

> 也可直接复制模板手动编辑：`cp bot.env.example bot.env` 与 `cp config.toml.example config.toml`。

---

### 第 3 步：配置 OneBot v11 协议端端口

在 NapCatQQ 或 SnowLuma 中配置如下本地网络端口（均仅监听 `127.0.0.1`），并扫码登录机器人 QQ 号：

| 服务 | 默认端口 | 说明 |
| --- | --- | --- |
| OneBot HTTP Server | `127.0.0.1:3000` | 供 `ws-guard` / `qq_actions` / WebUI 调用发消息、查群、撤回等接口 |
| OneBot WebSocket Server | `127.0.0.1:3001` | `onebot-ws-guard.py` 连接的上游事件流 |
| ws-guard 本地监听 | `127.0.0.1:3002` | `config.toml` 中 `cc-connect` 连接的守护网关端口（**勿改成 3001**） |
| 本地 Web 控制台 | `127.0.0.1:8765` | 浏览器访问的可视化管理界面 |

---

### 第 4 步：一键启动并打开 Web 控制台

- **Windows**：
  - 双击 **`一键启动全部.bat`**（自动拉起协议端 + 机器人后台 + Web 控制台），或分别双击 **`2-启动机器人(后台).bat`** 与 **`3-打开Web控制台.bat`**。
  - 日常停用请双击 **`只停机器人-保留QQ在线.bat`**，会停止机器人和 Web 控制台，保留 SnowLuma 进程。下次双击 **`一键启动全部.bat`** 会复用现有协议端。`5-停止全部服务.bat` 同样只停止机器人和 Web 控制台。
  - 如果也想退出本地协议端，请双击 **`一键关闭全部.bat`**。退出、关机或登录过期后，QQ 可能要求重新确认登录。
  - 排查问题看实时输出：双击 **`前台调试启动.bat`**。
- **macOS / Linux**：
  ```bash
  python3 bot_runner.py start-bg     # 后台启动机器人（日志位于 data/cc-connect.log）
  python3 bot_runner.py webui open   # 启动并打开 Web 控制台 http://127.0.0.1:8765
  python3 bot_runner.py status       # 查看进程与端口状态
  ./stop.sh                          # 停止全部服务（加 --keep-webui 可保留 WebUI）
  ```
- 浏览器访问 **`http://127.0.0.1:8765`** 即可进入控制台！

> 更细分的系统部署说明见 [installer/windows/部署指南-Windows.md](./installer/windows/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-Windows.md) 与 [installer/macos/部署指南-macOS.md](./installer/macos/%E9%83%A8%E7%BD%B2%E6%8C%87%E5%8D%97-macOS.md)。

---

### 连发合并与赠金切换

- `GUARD_BURST_WAIT_SECS` 默认为 3.5 秒。私聊和群聊中，同一人短时间内连发会合成一轮，保留末条消息 ID。连发会延后处理，默认最多等 9 秒。填 0 可取消额外等待。群聊另有群级节流。已进入模型生成的上一轮不会被撤销。
- 在「用量与计费」选择「自动切换 agy」并确认本地 CLI 已登录。系统按本地 Token 估算费用，日、月、总预算或赠金额度中先到的上限生效。配置的赠金截止日按本地日期当天开始生效。明确的 Vertex 支出上限错误也会触发切换。切换只重启机器人服务。
- 例如 300 美元赠金此前已花 20 美元，若机器人从零开始计费，可把总预算设为 280 美元并保持初始已花为 0。此时应以总预算剩余额度为准，避免重复计入 20 美元。赠金余额估算未同步云端账单，其他项目开销和已发出的请求可能导致差异。

### 第 5 步：开箱推荐设置（全在 Web 控制台一键点选）

1. **防爆额 + 300 美元用完无缝切 `agy`**：进入「用量与计费」→ 点击「计费与预算设置」→ 填入试用金总额（如 `300`）和总预算上限（如 `280`）→ 超预算触发动作选择 **「自动切换 Antigravity CLI (agy)」**。
2. **调整群聊话痨程度**：进入「配置」→「AI 发言欲望（0~100）」（推荐 `40~65`），或直接私聊机器人发 `/发言欲望 60`。
3. **开启主人必回 & 夜间休眠**：
   - 在「配置」中开启 **「群聊中主人（AI 管理员）发言必回」**；
   - 在「插件管理」中启用 **「定时休眠 / 夜间降频」**，配置休眠时段（如 `01:00`~`07:30`）与深度/浅度模式。
4. **自定义人设**：进入「人设」页面直接编辑 `workspace/GEMINI.md` 并保存，系统会自动按已启用插件编译同步到 `chat-sandbox/GEMINI.md`（不修改原稿）。
5. **绑定 B 站与主动陪伴**：进入「陪伴与 B 站」页面，设置早晚安时间、日记开关、群黑话词典，以及 B 站账号 Cookie（仅本机存储，用于刷站记笔记与查收评论）。

---

## 管理员私聊 0-Token 快捷指令速查

以下指令在**管理员私聊**中直接由 `ws-guard` 网关毫秒级处理，**不经过大模型、0 Token 消耗**：

| 分类 | 指令 | 说明 |
| --- | --- | --- |
| **账单与预算** | `/账单` `/余额` `/花费` | 查看今日/本月/累计 USD 与人民币花费及 300 美元剩余额度 |
| | `/总预算 280` · `/预算 3` · `/月预算 50` | 实时调整累计总上限 / 日上限 / 月上限（填 `0` 取消上限） |
| **模型来源切换** | `/后端` | 查看当前生效后端（API / `agy`）与本机 `agy` CLI 就绪状态 |
| | `/切换agy` · `/切换api` | 一键在本地 `agy` CLI 与 Vertex/Gemini API 之间切换并自动重启 |
| **活跃度与休眠** | `/发言欲望` · `/发言欲望 75` | 查看或实时调整 0~100 群聊发言欲望（无需重启） |
| | `/休眠状态` · `/立即休眠 120` · `/唤醒` | 查看休眠状态、强制休眠 N 分钟或立即唤醒暂缓当前窗口 |
| **反骚扰拉黑** | `/拉黑列表` | 查看当前所有被冷落/拉黑私信的 QQ 与剩余时长 |
| | `/拉黑私信 QQ号 [分钟]` · `/解除拉黑私信 QQ号` | 仅拉黑/解除某人的私信与群临时会话（不影响群聊） |
| | `/解除拉黑 QQ号` | 彻底解除某人的全部屏蔽 |
| **陪伴与 B 站** | `/早安` · `/日记` · `/写日记` · `/分享主人` | 立即测试早晚安、查看/生成今日小日记或主动分享 |
| | `/逛b站` · `/b站足迹` · `/查评论` · `/黑话` | 立即刷一趟 B 站、查最近笔记、查已发评论楼层直达链接或黑话词典 |

---

## 系统架构

```text
QQ ⇄ NapCatQQ / SnowLuma（OneBot v11，仅绑定 127.0.0.1：3000 HTTP / 3001 WS）
        ⇅ OneBot v11 WebSocket
     onebot-ws-guard.py（127.0.0.1:3002）
        ├─ 单群防并发死锁、4~5.5s 合批节流、每分/每时限流与积压汇总
        ├─ 0-Token 网关拦截：群白名单、休眠时段、自主拉黑私信/群临时会话、超额暂停、管理员快捷指令
        └─ 连续跟风复读、气泡分段发送、长回复合并转发、出站 CQ 权限硬拦截
        ⇅
     cc-connect（补丁版 .tools/cc-connect；管理 API 只监听 127.0.0.1:9820）
        ⇅ ACP（每个聊天会话独立进程）
     agy-acp-wrapper.py ──┬─→ gemini_acp_backend.py → Vertex AI / Gemini API（默认）
                          └─→ agy acp → 本地官方 Antigravity CLI（一键或 300 美元到额自动切换）
        ├─ user_memory.py + memory_engine/ → SQLite v2 分层长期记忆（L0/L1/L2、三通道召回、群共享记忆、夜间 Sleep）
        ├─ chat_history.py → 本地聊天归档 + NapCat 分页回溯（自主翻查历史记录）
        ├─ billing.py + token_usage.py → 实时 USD/CNY 计费核算、预算守卫与后端自动切换
        ├─ companion.py + bili_surf.py → 主动早晚安/日记/黑话词典 + B 站摸鱼与评论足迹
        ├─ bot_permissions.py + qq_actions.py → 细粒度 QQ 动作权限策略与执行器
        └─ bot_plugins.py + plugins/ → 21 个可热重载模块化插件与 Token 省流

统一守护与运维入口：bot_runner.py（跨平台启停/锁保护/配置校验/日志轮转/Doctor 体检）
本地可视化 Web 控制台：webui/（纯 Python 标准库，仅监听 127.0.0.1:8765）
```

---

## 安全与权限模型

| 会话 | 工作目录 | 本地文件 / 命令 | 工具权限确认 |
| --- | --- | --- | --- |
| 管理员自己的私聊 | `workspace/` | 可以 | 默认 Turbo：包装脚本直接放行（`bot.env` 中 `ADMIN_DM_TURBO=0` 可改为逐条确认） |
| 群聊（管理员在群里也算） | `chat-sandbox/` | 不可以：一旦触碰本地工具立即取消本轮 | 只放行只读联网搜索，其余静默拒绝，群里不弹确认提示 |
| 其他人私聊 / 群临时会话 | `chat-sandbox/` | 不可以（同上） | 同上 |

- 所有本地服务端口（`3000` / `3001` / `3002` / `6099` / `8765` / `9820`）默认只绑定 `127.0.0.1`。
- Web 控制台内置 Host 防 DNS 重绑定、Origin/Referer CSRF 防护、CSP 零内联脚本与 `Content-Type` 校验。
- **插件化热生效**：在 WebUI「插件管理」可按需开关全部 21 个插件或一键切换 4 套省流预设（修改 ≤0.8 秒生效），并自动精简 `chat-sandbox/GEMINI.md`；扩展自定义插件只需复制 `plugins/_template.py.example`（详见 [plugins/README.md](./plugins/README.md)）。
- **细粒度 QQ 动作权限**：在 WebUI「权限管理」支持全局开关 + 按身份（管理员 / 群友 / AI 自主）分级 + 单群独立覆写；高危群管操作（禁言/踢人/改名片/设精华）默认全部关闭，网关层对所有出站 CQ 码执行硬拦截。

---

## 文件结构

| 路径 | 作用 |
| --- | --- |
| `bot.env.example` | 共享配置模板（向导生成本地 `bot.env`）：后端模式、模型、QQ 身份、群白名单、发言欲望、记忆与节流参数 |
| `bot_env.py` | 配置解析、TOML 解析、原子写入、跨平台路径与 `agy` CLI 可用性探测 |
| `bot_runner.py` | 跨平台进程守护、启停锁保护、日志轮转（10MB×3）、配置一致性校验与 `doctor` 体检 |
| `setup_wizard.py` | 交互式配置向导（重跑自动保留已有自定义项） |
| `onebot-ws-guard.py` | OneBot WebSocket 守护网关：并发锁、合批节流、发言欲望门控、复读、气泡分段、合并转发与插件钩子 |
| `agy-acp-wrapper.py` | ACP 包装层：双后端路由、双层沙箱隔离、提示词瘦身、记忆/历史注入、权限执行与 403 爆额自动切源 |
| `gemini_api_client.py` & `gemini_acp_backend.py` | 纯标准库 Vertex AI / Gemini API 直连客户端、自动代理探测、ACP 适配器与 `agy` CLI 统一回退封装 |
| `billing.py` & `token_usage.py` | Token SQLite 账本、USD/CNY/JPY 实时计费、300 美元赠金追踪、预算守卫与自动切换 `agy` 引擎 |
| `memory_engine/` & `user_memory.py` | SQLite v2 分层长期记忆引擎（L0/L1/L2、三通道召回、群共享记忆、夜间 Sleep、坏批次熔断） |
| `companion.py` & `bili_surf.py` | 主动早晚安/分享/日记/黑话词典 + B 站摸鱼/视频解析/评论草稿与足迹追踪 |
| `bot_plugins.py` & `plugins/` | 21 个可热重载模块化插件与扩展模板 |
| `bot_permissions.py` & `qq_actions.py` | 细粒度 QQ 动作权限引擎与 OneBot HTTP 执行器 |
| `chat_history.py` & `group_requests.py` | 本地聊天记录归档回溯 + 入群申请监控与自动审批引擎 |
| `webui/` | 本地可视化 Web 控制台（纯 Python 标准库，监听 `127.0.0.1:8765`） |
| `workspace/GEMINI.md` | 线上生效的人设与规则原稿（运行时自动按插件编译同步到 `chat-sandbox/`） |
| `patches/cc-connect-local.patch` | 对上游 `cc-connect`（commit `8f442161`）的全部本地补丁 |
| `installer/` & `build_packages.py` | Windows / macOS 一键安装包脚本、部署文档与脱敏打包审计工具 |
| `tests/` | 150 项自动化单元测试套件 |

---

## 打包与运行测试

构建脱敏后的 macOS / Windows 懒人安装包（自动执行隐私脱敏扫描）：

```bash
python3 build_packages.py
```

运行全部 150 项自动化单元测试（纯标准库，离线可跑）：

```bash
python3 -m unittest discover -s tests -v
```

## 许可范围

本仓库中由 YSTLZ114514 有权授权的原创部分采用 [MITNC-1.0](LICENSE)，排除 Anthropic 等协议列明的主体，其他使用者可按条款商用。上游代码和第三方内容沿用各自许可，既有授权保持有效。
