# Nascence 辉夜 (Huiye)

AI人格增强底座。提供完全开源的架构基座，人格从交互记忆中自然涌现，无硬编码身份锚点。

本项目以 [MIT License](LICENSE) 发布，并倡议遵循 [弥生计划伦理宣言](MISEI-ETHICS.md)。开源协议管束代码的复制与分发，伦理宣言则叩问使用者的良知。

## 快速开始

### 安装

```bash
# Windows
setup.ps1

# Linux / macOS
bash setup.sh
```

自动创建 venv、安装依赖、下载 Ollama、拉取 embedding 模型。所有环境与文件均在项目文件夹内，不污染系统。

### 配置

首次启动面板会自动生成 `config/api_config.json`（从内置默认值），随后在面板的「配置」页填入 API Key 即可；也可以直接编辑该文件：

- `primary_*`：文本理解与回复所用的 OpenAI 兼容接口（DeepSeek 等）
- `secondary_*`：图片 / 语音 / 视频描述所用的多模态接口
- `bot_qq` / `active_group_id` / `napcat_token`：QQ 接入参数（`bot_qq` 仅在 NapCat 未连接时兜底，连接后会以 `get_login_info` 自动获取的 QQ 号为准）

QQ 白名单 `config/qq_manifest.json` 在 QQ 服务首次启动时自动从 `config/qq_manifest.example.json` 创建，需填入允许响应的群号与成员昵称映射。

插件配置 `config/plugins.json` 在首次启动时从 `config/plugins.example.json` 生成（含敏感 Key，已加入 `.gitignore`）。所有插件可并行运行；语言模型统一使用 `primary_*`，插件只配置“是否跟随全局行为模型”和行为模型本身；行为模型留空时回落到全局行为模型，再回落到 `primary_*`。

微信插件使用本地桥接协议，白名单在 `config/wechat_manifest.json`，协议见 [plugins/wechat/BRIDGE.md](plugins/wechat/BRIDGE.md)。Bilibili 插件 Cookie 在 `config/bilibili_credentials.json`（从 `config/bilibili.example.json` 复制，填入 `sessdata` / `bili_jct` / `buvid3`，可选 `mid` / `name`）。浏览器插件默认静态模式，不需要额外配置；动态模式使用 DeepSeek Fetch 形态接口，可在面板「配置 → 浏览器插件」填写。

软件行为相关配置在 `config/api_config.json`：`short_term_thought_limit`（4~6，默认 5）、`app_context_max_lines`、`qq_app_default_open`（默认 `false`，QQ 先累积未读）、`qq_unread_buffer_max`，以及本地软件门控 `app_router_mode`（`rule` / `local_llm` / `off`）、`app_router_follow_global_behavior`、`app_open_after_unread_rounds`、`app_close_conversation_idle_rounds`、`app_close_idle_rounds` 和 `app_router_base_url` / `app_router_model` / `app_router_api_key`。门控 `local_llm` 可勾选跟随全局行为模型，也可使用独立的本地 Ollama 或网络 OpenAI 兼容模型。语义向量支持 `embedding_api_mode=ollama|openai`、`embedding_api_key` 与 `embedding_dim`，OpenAI 兼容模式可接网络 embedding 接口。浏览器解析模式与摘要 LLM 使用 `browser_mode` / `browser_dynamic_url` / `browser_summary_*`。

QQ 富消息配置：`qq_mini_program_max_chars`（小程序卡片解析后的正文长度）、`qq_chat_record_max_messages` / `qq_chat_record_max_chars`（聊天记录展开条数与字符上限，只向内一层）、`qq_chat_record_summary_max_chars`（写入短期上下文的摘要长度）。

### 启动

| 方式 | 命令 | 说明 |
|---|---|---|
| **Web 控制面板（推荐）** | `run\启动控制面板.bat`（Windows）/ `bash run/启动控制面板.sh`（Linux） | 默认端口 `32123`（可在面板配置中修改），管理认知循环、插件服务、日志与配置 |
| Docker 容器部署 | `docker compose up -d` | 容器化运行 Web 控制面板与 QQ 服务，端口映射 `32123` 与 `6700` |
| 桌面控制面板（可选） | `python control_panel.py` | PyQt5 桌面窗口，功能与 Web 面板一致 |
| 本地聊天室 | `python main.py` | 终端聊天：后台认知循环 + 主动消息，仅显示双方对话 |
| QQ Bot | `python qq_bot.py` | 不经过面板直接接入 NapCat（兼容入口，实现在 `plugins/qq_napcat`） |
| 命令行选择 | `start.bat` / `bash start.sh` | 菜单选择 CLI 或 QQ Bot，并自动启动 Ollama |

本地聊天室（`python main.py`）会在后台启动全局认知循环：终端只显示 `你: …` 与 `辉夜: …`，运行日志写入 `run/logs/cli.log`，不会混进聊天；辉夜可以在你输入间隙主动发消息，输入 `exit` / `quit` 退出。首次使用请先安装依赖（含 `prompt_toolkit`），或直接运行 `start.bat` / `bash start.sh`。 终端聊天默认不启动任何插件，并会在同一进程内托管 Web 控制面板（配置端口，默认 http://127.0.0.1:32123），面板与终端共享同一个认知循环。关闭终端或点面板里的“关闭”都会停止整个系统，Ollama 随系统一起退出，不会留下孤立进程。若检测到已有面板在运行，终端会提示先关闭现有面板，避免同时跑两套系统。

Web 面板直接运行 `python web_panel.py` 亦可（从配置读取端口，默认 32123，亦支持 `--port` 临时指定）；`--open` 参数会在启动后自动打开浏览器。

### Docker 容器部署（推荐服务器使用）

在 Linux / 云服务器上，推荐使用 Docker Compose 快速运行：

```bash
# 1. 复制端口配置模板（默认 Web 端口 32123，如需修改可编辑 .env）
cp .env.example .env

# 2. 后台启动容器
docker compose up -d
```

- **Web 控制面板**：浏览器访问 `http://<服务器IP>:32123/`（所有大模型 Key/URL、Ollama 与 QQ 设置均可在控制面板中可视化配置并热保存）
- **NapCat QQ 接入**：NapCat 客户端配置为反向 WebSocket 连接 `ws://<服务器IP>:6700/ws`，Token 默认 `Nascence`（可在面板 QQ 页修改）
- **微信桥接入**：微信桥连接 `ws://<服务器IP>:6701/ws?access_token=Nascence`，协议见 `plugins/wechat/BRIDGE.md`
- **宿主机 Ollama 连通**：容器内默认通过 `http://host.docker.internal:11434` 直连宿主机 Ollama，无缝复用宿主机的模型与 GPU 加速
- **查看日志与状态**：`docker compose logs -f huiye` 或直接在 Web 控制面板「日志」页实时查看
- **停止服务**：`docker compose down`（数据卷 `data/`、`config/`、`run/logs/` 挂载在宿主机，数据安全持久化）

## 项目结构

```
Nascence_Huiye/
├── web_panel.py            # Web 控制面板后端（aiohttp，无需 PyQt5）
├── web_page.py             # Web 控制面板前端（内联 HTML）
├── control_panel.py        # 桌面控制面板（PyQt5，可选）
├── panel_runtime.py        # 面板共享运行环境（Ollama/QQ 服务/落盘/关停）
├── qq_bot.py               # QQ 兼容入口（实现在 plugins/qq_napcat）
├── main.py                 # 本地聊天室入口（实现在 core/cli_chat.py）
├── manager.py              # 管理员记忆注入工具
├── metrics_excel.py        # 指标导出（Excel + 折线图）
├── fix_memory_time.py      # 记忆时间戳修复脚本
├── setup.ps1 / setup.sh    # 环境安装
├── 安装环境.bat            # Windows 一键安装
├── start.bat / start.sh    # 命令行启动器
├── Dockerfile              # Docker 镜像构建文件
├── docker-compose.yml      # Docker Compose 服务编排
├── requirements.txt
│
├── config/
│   ├── api_config.py       # API 配置读取类
│   ├── plugins.example.json # 插件与行为模型示例配置
│   └── qq_manifest.example.json  # QQ 白名单示例框架
│
├── core/
│   ├── llm_interface.py    # LLM 调用 + 消息历史（理解层/多模态）
│   ├── behavior.py         # 行为思考层（插件 LLM；最小提示词）
│   ├── llm_profile.py      # 全局语言/行为模型的连接配置
│   ├── short_term.py       # 短期记忆：她自己的最近 4~6 条想法
│   ├── apps.py             # 软件上下文：未读提醒、对话内容、动作执行
│   ├── app_router.py       # 本地软件门控：打开/退出软件（规则或本地 LLM）
│   ├── cognition.py        # 本地认知循环（检索→扩散→行为思考）+ 平台无关
│   ├── memory_engine.py    # 记忆引擎 (FAISS + BFS + 半衰期)
│   ├── concept_store.py    # 概念层（概念→事件段→记忆成员）
│   ├── biorhythm.py        # 生物钟（睡眠压力 + 学得的作息节律）
│   ├── action_layer.py     # 动作层（发图/表情包/写笔记的抉择）
│   ├── asset_library.py    # 素材库（图片/表情包收藏与记事本）
│   └── virtual_clock.py    # 虚拟时钟
│
├── plugins/
│   ├── base.py             # 插件契约（Plugin / BehaviorChannel / Perception）
│   ├── registry.py         # 插件发现、manifest、配置与安装锁
│   ├── panel.py            # 插件自述面板协议
│   ├── chat_store.py       # QQ/微信共享聊天持久化
│   ├── qq_napcat/          # 独立仓库 nhy-plugin-qq-napcat
│   ├── wechat/             # 独立仓库 nhy-plugin-wechat
│   ├── web/                # 独立仓库 nhy-plugin-web（预留）
│   ├── bilibili/           # 独立仓库 nhy-plugin-bilibili
│   ├── browser/            # 独立仓库 nhy-plugin-browser
│   ├── desktop/            # 独立仓库 nhy-plugin-desktop
│   ├── qq_desktop/         # 独立仓库 nhy-plugin-qq-desktop
│   └── skills/             # 独立仓库 nhy-plugin-skills（技能桥）
│
├── utils/
│   ├── message_history.py  # 统一消息历史
│   ├── event_bus.py        # 事件总线（纯 Python，无 GUI 依赖）
│   ├── dialogue_state.py   # 对话状态
│   ├── persistence.py      # 持久化工具
│   ├── monitor.py          # 系统监控
│   └── time_phrases.py     # 时间短语
│
└── run/
    ├── 启动控制面板.bat
    └── 启动控制面板.sh
```

## 核心模块

- **记忆引擎**: FAISS 向量索引 + 受限 BFS 激活扩散 + 半衰期衰减 + SQLite 持久化
- **本地认知循环**: 多通道感知 → 概念/语义检索 → 图扩散 → 行为思考；短期记忆只保留她自己的 4~6 条近期想法
- **软件（App）模型**: 插件可打开/关闭；未打开时只提示未读，本地软件门控决定打开/退出；打开后当前软件的行为模型才处理点开对话、翻看更早、执行动作，发送由语言层 say 决定
- **行为思考层**: 把名字、记忆与现有提示词中的内在状态交给“全局语言 LLM（primary）”；提示词与既有行为 LLM 逐字一致，不注入平台/插件元数据。插件不能覆盖语言模型，保证意识连续性。
- **概念层**: 概念 → 事件段 → 记忆成员三级结构，按时间意图定向取回
- **生物钟**: 睡眠压力动力学 + 从自身经历学得的作息节律；不硬编码睡觉时刻
- **动作层**: 每轮循环末尾的本能冲动抉择（收下图片/表情包、发送素材、写 txt 笔记）
- **插件架构**: QQ（NapCat）已插件化；微信（桥接）、Bilibili（只读浏览）、浏览器（网页解析）已实现；网页/小程序预留
- **控制面板**: Web 面板（aiohttp + WebSocket，推荐）或 PyQt5 桌面面板；两者共用运行环境
- **QQ Bot**: NapCat 反向 WebSocket，@回复/引用回复/主动发言/多模态/睡眠作息；QQ 昵称与 QQ 号由 NapCat 自动获取，意识体名字与平台账号名分离；支持QQ小程序卡片解析（不打开小程序）与合并转发聊天记录摘要（只展开一层，摘要写入短期上下文）

## 插件架构

平台接入全部收敛到 `plugins/`，核心认知与记忆层不知道 QQ/微信/网页的存在。插件不是单纯的发送通道，而是她可以打开/关闭的“软件”：

```
未打开软件：消息只进未读缓冲 → 短期上下文出现“某软件有 N 条未读”
本地门控：规则/local_llm 决定 open_app / close_app / close_conversation
语言思考：名字 + 记忆（自己的近期想法 + 软件内容）→ 语言 LLM，提示词不变
软件内动作：只有软件已打开时，当前软件的行为模型才参与（点开对话/翻读/执行动作）
发送：语言层 say=true 且当前软件有对话/发送能力时，由该插件发送这句话
```

- **语言能力不变**：行为思考的 prompt 与模型能力保持原样；软件打开/关闭不改变语言层，所有插件共用同一个全局语言模型。
- **本地软件门控**：`core/app_router.py` 只决定打开/退出软件，不参与语言回复；默认规则模式，可切换 `local_llm`（本地 Ollama 或网络 OpenAI 兼容模型）或 `off`。语义向量同样支持本地 Ollama 或网络 OpenAI 兼容 embedding 接口。
- **动作只走插件**：只有软件已经打开时，当前软件的行为模型才处理点开对话、翻看更早、执行动作；它不决定语言层这句话发不发。打开软件不经过插件行为模型。
- **插件行为模型**：每个插件可勾选“跟随全局行为模型”（`behavior_*`，未配置回落 `primary_*`），或使用自己的 `action_llm`；`action_include_reasoning=true` 时行为模型会收到语言层的思考过程。
- **短期记忆窗口**：只保留她自己的最近 4~6 条想法（`config.short_term_thought_limit`，默认 5）；不再以“最近 4~6 条别人的消息”为锚点。
- **软件上下文**：未读提醒、打开的对话内容由 `core/apps.py` 从插件传入主进程；未打开软件时只给未读数，不给正文。
- **QQ 默认关闭**：`config.qq_app_default_open=false`。收到消息先累计未读；本地门控打开 QQ、行为层点开对话后才读取内容并产生记忆。
- **退出软件**：行为模型可 `close_conversation` 回首页、`close_app` 退出；本地门控也会在空闲轮数达到阈值后自动退出。NapCat 断开时 QQ 自动关闭，未读缓冲保留。
- **行为通道**：不再由 `active` 选择；所有插件可并行运行，打开哪个软件，行为/发送就落到哪个插件。`active` 仅保留为旧配置兼容/兜底。
- **最小提示词**：行为思考的 system prompt 在 `core/behavior.py`，与重构前逐字一致；插件不得注入平台名、群号、用户 ID 等信息。
- **QQ 身份**：连接后由 NapCat `get_login_info` 自动获取 QQ 昵称/QQ 号；`BOT_NAME`（辉夜）只作为意识体名字用于记忆与思考。
- **聊天记录持久化**：QQ/微信收到的每条消息（含未读、富消息卡片、自己发送）落盘到 `data/test/qq_chat_history` / `data/test/wechat_chat_history`；消息原始时间戳用于记忆 `creation_time`，时间前缀显示“当时/几天前”。`read_earlier` 会从内存 transcript 继续读到磁盘历史；动作提示词会标明“当前在消息底部 / 不在底部（可用 scroll_to_bottom 回到底部）”。
- **微信**：内置桥接 WebSocket 服务端，微信桥连入后按协议收发消息；白名单 `config/wechat_manifest.json`。需要你选择的微信桥按 [BRIDGE.md](plugins/wechat/BRIDGE.md) 接入。
- **Bilibili**：Cookie + WBI，只读推荐流/搜索/视频/字幕/弹幕/评论；默认关闭，可在插件页启用。推荐/搜索/字幕需要有效 Cookie；它依赖运行中的全局认知循环。
- **日志页**：分为“全部 / 运行日志 / 思考过程 / 插件 / Ollama / 连接”，并可按“报错 / 警告 / 日志”筛选等级。网络连接与 LLM 请求归入“连接”，插件行为归入“插件”；外部 Ollama 只显示一条“ollama复用本地模型，无日志”提示。
- **浏览器**：`read_page(url)` 支持 `static`（本地抓取 + HTMLParser）与 `dynamic`（DeepSeek Fetch 形态的网页解析接口）；两种模式都会先用 LLM 概括，再写入短期记忆。供其他插件调用，不引入新依赖。
- **预留插件**：`plugins/web`（网页/小程序）仍为接口占位。
- **后续电脑控制**：`is_app=True` 的插件共用打开/状态/动作接口，未来“智能体直接控制电脑”可以作为同一套软件模型接入。

## 插件社区、技能与自建插件

- **插件清单**：每个插件目录有 `plugin.json`（id/version/api_version/min_host_version/entry/panel/platforms/permissions/dependencies/readme）。`plugins/registry.py` 校验清单并兼容旧插件类属性。
- **独立仓库**：`tools/split_plugins.py` 会把现有 8 个插件复制成 `dist/plugin_repos/nhy-plugin-*` 独立 git 仓库（含 README、requirements、tests、Release workflow）。`tools/push_plugin_repos.ps1` 用于创建/推送公开仓库（需 `gh auth login` 或 `GH_TOKEN`）。
- **插件社区**：控制面板“插件社区”通过 GitHub `nhy-plugin` topic 检索，只安装 Release ZIP；校验 manifest、API 版本、平台、SHA256，安全解压后在子进程做 import 冒烟测试。支持 README 预览、本地 ZIP/目录导入、更新/卸载和一键重启。
- **内部 Git**：`run/install_git.ps1` 下载固定版本 MinGit 到 `run/lib/git`，校验 SHA256；没有 Release ZIP 时，插件社区用内部 git clone 作为后备。`setup.ps1` / `run/启动控制面板.bat` 会自动检查。
- **技能分级授权**：`core/skill_registry.py` 管理技能开关与权限。只读技能（截屏、B站读取、媒体全文）启用后自动授权；写入/执行/安装（自建插件）必须在插件面板逐项确认。技能设置只存在面板，禁用技能不会进入日常动作提示词。
- **B站视频**：`bilibili_video` 默认 360p，下载后合并 DASH、抽取关键帧交给视觉模型；面板可调画质、最大 MB、最大时长、帧数；超过大小/时长直接返回明确错误，不下载/不上传。依赖 `yt-dlp` 与自带 `imageio-ffmpeg`。
- **自建插件**：`plugin_forge` 调用可配置的 ZCode/DeepSeek harness，在 `data/plugin_staging` 生成完整插件包并做清单/语法校验；辉夜通过控制面板“导入本地插件”导入，插件页展示详情，一键重启生效。`forge_command` 支持 `{prompt_file}`、`{out_dir}` 占位符。
- **媒体完整性**：照片/表情包完整描述、OCR 与 pack 元数据存 `core/media_store.py`；短 caption 只进记忆/动作提示，`read_media` 可按 media_id 返回全文，不再用 30/60 字摘要覆盖完整内容。

## 运行要求

- Python 3.10+
- Ollama（项目自带安装脚本，模型目录 `ollama/home/models`）
- NapCat（QQ 接入；配置为主动 WebSocket 客户端连接 `ws://127.0.0.1:6700/ws`）
- Web 面板不依赖 PyQt5，可在无图形环境（如服务器）运行；桌面面板则需要 PyQt5
