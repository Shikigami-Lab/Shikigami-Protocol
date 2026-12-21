<div align="center">

<img src="assets/shikigami_protocol_icon.png" width="120" alt="Shikigami Protocol" />

# Shikigami Protocol

**陪你工作、学习和生活的本地 AI 桌面伙伴**

*记得上次聊到哪儿，陪你把手头的事做完，也会主动问起窗台上那颗小番茄。*

如果 Shikigami 已经成了你日常生活的一部分，欢迎点一颗 ⭐，这对我很有意义。

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](https://github.com/Shikigami-Lab/Shikigami-Protocol)

<a href="README.md">English</a>

<br>

[为什么做它](#cn-why-shikigami) · [快速开始](#cn-quick-start) · [功能详览](#cn-features) · [系统架构](#cn-architecture) · [文档](#cn-user-docs) · [讨论区](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) · [更新日志](CHANGELOG.md) · [协议](#cn-license-community)

</div>

最初的灵感来自 Lofi Girl：写代码、学习的时候，旁边安静地坐着一个人。Shikigami 让这份陪伴有了记忆。角色设定写下它第一天是什么样子，之后相处的时间会慢慢影响它对你的了解、它的状态，以及它接下来想做什么。它可以陪你专注做完手头的事，惦记你的长期目标，主动来问进展，也能帮你查资料、写文件、跑代码。

白天，和 Mira 一起整理博物馆的展签交接单。下班后，拿出昨天没看懂的收音机电路图，今晚只弄明白一个问题。

![和 Mira 一起学分压电路，它还记得昨天圈出的两个电阻](assets/readme/ui-themes-zh.png)

*以下截图均来自当前界面。Mira 是为演示创建的角色，对话、任务和状态均为虚构示例。*

<a id="cn-why-shikigami"></a>

## 为什么做 Shikigami

项目的大部分功能都围绕一个问题：怎样让昨天的经历，真正影响今天的它？

- **[记忆](#cn-memory)**：从聊天中整理事实和共同经历，有了新进展就更新，也能翻出当时的原话。
- **[状态](#cn-state)**：情绪、精力和好感度会延续下去，聊得开心或者很久没说话，都会影响下一次回复。
- **[自省](#cn-reflection)**：你不说话时，它可以在后台想一想，再决定开口、保持安静，或是去做一件你允许它做的事。
- **[成长](#cn-persona-evolution)**：长期积累的记忆会让性格发生小幅变化，每次改动都有记录，可以回滚。
- **[做事](#cn-tools)**：它可以联网搜索、查找以前的聊天、写文件、跑代码，在自己的工作区里完成，再把结果讲给你听。

### 陪你专注，也陪你走完长期目标

**陪伴式专注（Body Doubling）。** 有人坐在旁边时，开始做一件难事会容易一些。告诉它今晚想做什么，设个计时器，把主动发言调到**专注**模式，它就会安静陪着，很少打扰。桌宠可以留在屏幕上。时间到了，它会来叫你，聊聊刚才做得怎么样。

**长期目标与跟进。** 准备考试、学一门手艺、做完一个拖了很久的项目，这些事往往要花上几个月。它能记住你为什么开始、上次做到哪里，把要做的事放进待办，在截止时间提醒你。隔一阵子，它也可能主动问起进展。需要帮手时，它可以接着之前的笔记和文件，在工作区里继续做。

这些体验由记忆、待办、计时器、主动发言和工作区共同完成，可以按需要逐项开启。[看看怎么用](#cn-focus)

### 各项功能需要什么

| | 可以使用 | 需要准备 |
|:---|:---|:---|
| **配好模型就能用** | 聊天、记忆、情绪、精力和好感度、人格演化、群聊、`/todo`、`/timer`、`/search` | 一个聊天模型（云端 API 或本地模型） |
| **在设置中开启** | 自省、主动发言、图片与屏幕理解、天气、桌宠（Electron） | 部分功能需选择相应模型。后台功能会产生额外的模型调用 |
| **需要额外配置** | 用自然语言交代任务、处理文件、运行代码、自主任务 | 源码安装、同一台电脑上的 Docker，以及[一次镜像构建](docs/SETUP_FIRST_RUN.zh.md#harness-setup) |
| **需要安装组件** | 语音输入、本地语音合成、记忆语义检索 | [按需下载](docs/GETTING_STARTED.zh.md#可选增强) |

聊天记录、记忆和角色状态保存在本机。使用云端模型时，请求所需的对话、记忆或图片会发送给对应的服务商。在线语音、网页搜索和天气也会连接各自的服务。

<a id="cn-quick-start"></a>

## 快速开始

目前没有预编译安装包。想用桌面版和 AI 工具，请从**源码**运行；想在服务器或 NAS 上使用网页界面，可以选 **Docker**。

### 方式一：源码运行

**环境要求**

- **推荐 Python 3.12**（支持 3.10 及以上，部分可选 AI 依赖可能无法在 3.14 及更新版本上安装）
- Node.js 18+（仅桌面版需要）
- 一个 LLM API：Gemini / OpenAI / Ollama / 任意 OpenAI 兼容接口

以下命令使用默认分支 `main`。也可以[直接下载源码 ZIP](https://github.com/Shikigami-Lab/Shikigami-Protocol/archive/refs/heads/main.zip)，解压后打开项目目录，跳过 `git clone` 和 `cd`。

```bash
git clone https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
```

**Windows（PowerShell）**

```powershell
.\init.bat
.\launch.bat
```

**macOS / Linux**

```bash
bash init.sh
bash launch.sh
```

### 方式二：Docker（服务器 / NAS）

```bash
git clone https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
cp -n .env.example .env
cp -n config/app.yaml.example config/app.yaml
# 在宿主机编辑 config/app.yaml 的 llm_presets/default_llm 与 .env 密钥
docker compose up -d
# 访问 http://localhost:7788
```

以上命令使用 macOS/Linux shell 语法，会保留已有配置。在 PowerShell 中，请用 `Copy-Item` 复制尚不存在的文件。

`data/`、`profiles/`、`models/`、`Voices/`、`config/` 已挂载为 volume。此方式运行主应用和网页界面。主容器无法启动任务容器，因此 AI 工具需要用源码方式运行。GPU 支持和其他细节见[首次运行文档](docs/SETUP_FIRST_RUN.zh.md#docker服务器--nas--无-electron)。

### 开始聊天

1. **添加模型。** 源码运行时，打开**设置 → 模型**，保存一个预设，填写提供方、模型 ID、API Key 和 Base URL，再选为聊天模型。本地模型填写已运行的 OpenAI 兼容接口。
2. **选择角色。** <a id="cn-example-roles"></a>打开**设置 → 人格设置**，点击顶部的人格名称。可以先选安静的月白 Luna 或活泼的 Mochi，也可以描述一个角色，让 AI 角色向导帮你写出初稿。
3. 勾选**加载到聊天**，再到左侧栏选择该角色。

也可以手动配置模型：在 `config/app.yaml` 中修改 `llm_presets` / `default_llm`，再把密钥写入 `.env` 中对应的变量，例如预设 `Gemini` 对应 `GEMINI_API_KEY`。

**使用 Docker 时，请通过宿主机上的这两个文件修改模型**，再执行 `docker compose restart shikigami`。`.env` 是只读挂载，在界面中保存预设可能会失败。

### 启用 AI 工具（可选）

1. 保持 Docker Linux 容器引擎运行，按[首次运行文档](docs/SETUP_FIRST_RUN.zh.md#harness-setup)构建一次任务镜像。
2. 在**设置 → 模型 → 工具执行模型**中选择模型。
3. 在**设置 → 工具与权限**顶部选择**全局默认**，打开 AI 工具和所需权限。切换到具体角色后，可以单独调整。

建议先试一个小任务，例如找出以前的一条消息，并据此写一段笔记。

> **局域网访问**：示例配置会监听所有网络接口，方便手机和平板连接。应用没有登录验证，请只在可信网络中使用，或把 `config/app.yaml` 中的 `host` 改为 `"127.0.0.1"`。

<a id="cn-features"></a>

## 功能详览

<a id="cn-architecture"></a>

### 系统架构

![用户消息和后台自省都参考角色的人格、记忆和当前状态。聊天中的工具结果交回聊天模型。](assets/readme/architecture-zh.svg)

聊天、工具执行、自省、记忆提取、视觉和嵌入可以分别选择模型，后台任务可以交给更便宜的模型或本地模型。

<a id="cn-memory"></a>

### 记忆

还记得收音机修好后，第一句听清的是什么吗？在「经历」里展开原文证据，就能读到那句“明天有小雨”。

![在记忆中展开一段共同经历，回看当时的对话](assets/readme/memory-demo-zh.png)

- **事实与经历**：每隔几轮对话，语言模型会提取事实、计划和共同经历，情况有变时更新原来的记录。日期按消息发出的时间换算。计划的日子过了但还没有结果，会标为未确认，等你说了才算数。
- **用户画像**：角色会逐渐整理出你的偏好、近况，以及你们如何称呼彼此。画像可以编辑，也可以回滚。
- **召回**：用关键词检索与当前对话有关的记忆，也可以安装 ChromaDB，加入语义检索。
- **来源与核对**：打开侧栏的**记忆内容**，可以查找、编辑、置顶或删除记忆，查看修订记录。有关联消息的记忆还能对照聊天原文。
- **遗忘**：只在一段时间内有用的细节，到期后不再召回。整理建议可以先预览，再归档或恢复。归档的经历在聊到相关话题时仍可能被想起。定时整理可以按需开启。
- **日记**：开启每日摘要后，角色会用自己的口吻写下当天的随记。日记长期保留，普通聊天默认自动带入最近三份。当天对话较长时，系统会分批处理，每批调用一次模型，再按顺序合成一篇日记保存。
- **滚动摘要**：开启后，系统会压缩较早的对话，让长对话前后连贯。开启[记忆工具](integrations/deepseek-harness/README.md#memory-and-journals)后，角色还可以回查过去的日记和仍然有效的滚动摘要分段。

<a id="cn-state"></a>

### 情绪、精力与好感度

同一句天气预报，听了三个晚上的杂音之后再听，就有点不一样了。右侧「状态」里可以看到 Mira 此刻的情绪、能量和好感度。

![收音机终于响了，Mira 的状态里同时显示开心、兴奋和温柔](assets/readme/emotion-affinity-zh.png)

- **情绪**：随对话实时分类，影响角色的语气，也会影响部分语音引擎的朗读方式。你很久没说话时，情绪会回到平静。
- **精力**：聊天会消耗精力。后台运行时，安静一会儿就会慢慢恢复。
- **好感度**：从「陌生」开始，一步步走到「永恒羁绊」，影响角色的亲近程度和表达方式。相处得不好，好感度也会下降。

<a id="cn-reflection"></a>

### 自省与主动发言

忙了一天，想暂时把工作放下。Mira 想起了窗台上的小番茄。「感知与自省」显示它最近的想法、话题来源和主动发言的条件。

![Mira 聊起窗台上的小番茄，右侧展示主动发言条件和自省内容](assets/readme/autonomous-demo-zh.png)

- **自省**：你暂时离开时，角色会定期看看最近的对话、当前时间、自己的情绪和没做完的计划，写下一句心里话，并判断自己有多想开口。这些想法可以保存下来，参与形成角色自己的记忆。
- **主动发言**：能不能开口，还要看你安静了多久、冷却时间、每日上限，以及连续几次没有得到回应。应用会从聊天时间推测你平时的睡眠时段，提醒角色少打扰。它也可以决定什么都不说。
- **活跃度模式**：可以调整它主动找你的频率，从**专注**（极少打扰）到更健谈的模式。
- **话题**：它可能接着聊你说过的事，分享自己的想法，或问起一件旧待办。用 `/topic [回忆|生活|自己|随机]` 可以让它马上换个话题。

两项功能都在**设置 → 行为与自省**中开启，只在后台服务运行时对当前选中的角色生效。

<a id="cn-persona-evolution"></a>

### 人格演化

一个月后再来的角色，和第一天认识的那个已经不完全一样——这是设计，不是 Bug。

- **缓慢变化**：聊到一定数量后（默认是你发出 200 条消息），模型会对照新的记忆，审视角色设定是否需要调整。提示词要求每次最多改两处小地方，而且要有多次对话的依据，证据不足就不改。
- **保持本色**：*核心锚点*写明需要保留的特质，如「嘴硬心软；遇强则强；绝不承认在意」。每到第三次演化，会以原始设定为骨架重新整理，只留下有长期依据的变化。
- **由你决定**：你写的原始设定不会被覆盖。可以查看每次改动的理由，编辑当前版本，回滚到近期版本，也可以为某个角色关闭演化。

<a id="cn-tools"></a>

### 任务、工具与工作区

**在聊天中交代任务，边聊边看结果。** 用平常说话的方式提出要求，文件卡会出现在回复下方。点开交接单，就能在右侧核对分工、预览正文或下载文件。

![展签交接单的文件卡片与右侧 Markdown 预览](assets/readme/workspace-zh.png)

- **像平常一样说话**：聊天模型判断要不要使用工具。需要时，由单独的工具执行模型通过 [DeepSeek Harness](integrations/deepseek-harness/README.md) 完成任务，再由角色根据结果回复你。
- **能做什么**：搜索和阅读网页、查找以前的聊天原文、检索记忆、管理待办、计时器和提醒，以及处理文件和运行代码。目前不支持控制桌面或操作浏览器。
- **自己的工作区**：每个角色都有独立的文件夹，任务结束后文件仍会保留。打开**工作区**，可以预览、上传和下载文件，恢复保存过的版本，或查看**待办与计划**、**提醒**和**任务**。
- **停止与继续**：任务可以随时停止，已经完成的部分会保留。**继续**会根据已有记录启动新一轮执行。
- **自主任务**：单独授权后，自省可以发起任务，例如查一些资料，或整理自己的笔记。结果留在工作区和任务记录中。自主任务不能修改你的待办，也不能设置计时器，执行频率另有上限。
- **权限与隔离**：所有权限默认关闭，可以按角色设置。代码在不能直接联网的容器中运行，只能访问该角色的工作区。群聊不使用工具。

<a id="cn-focus"></a>

### 专注、待办与提醒

- **专注时段**：用 `/timer 25分钟` 开始计时，再到**设置 → 行为与自省 → 主动发言**，把活跃度模式设为**专注**。计时结束后，角色会发来消息。
- **待办**：在面板中添加，或输入 `/todo add`。开启 AI 工具后，直接说要做什么、什么时候做，或者已经做完了就行。到了截止时间，你会收到通知，角色也会来说一声。
- **提醒**：开启 AI 工具后，可以直接让角色帮你计时，或在具体日期和时间提醒你。具体日期的提醒在重启后仍会保留，倒计时则不会。
- **跟进长期目标**：开启自省、主动发言和待办权限后，角色可能会问起一件较早的待办，每次最多一件。你没有说明，它不会自行勾选或删除。
- **定时任务**：在**工作区 → 提醒 → 定时任务**中，可以为每个角色设置多个任务。每个任务都能从周一到周日任选几天，设置一个执行时间。你也可以在聊天里让角色管理任务。任务按后端本地时间执行，错过不补跑。
  - `report` 保留原有的每日汇报，根据本地任务数据生成汇报。
  - `agent` 通过已有的自主工具 Harness 执行任务，再由角色在聊天中汇报结果。执行受主动工具权限、冷却时间和预算限制，角色忙时会跳过本次任务。

### 时间、环境与视觉

- **时间与环境**：角色知道现在是什么时段、距离上次聊天过了多久、包括农历节日在内的节假日，以及你标记的特殊日子。天气可以按需开启。
- **图片与屏幕**：启用视觉模型后，角色可以查看你分享的图片，也可以在主动发言时参考屏幕内容。支持 Gemini 和 OpenAI 兼容的视觉模型。
- **设置 → 行为与自省 → 屏幕感知**。启用视觉模型后，全局可选**关闭**（默认不自动截图）、**仅主动发言时截图**（旧模式，可截取整屏或浏览器共享画面，不受智能感知的排除项和调用限额约束）或**自省时智能感知**（仅限 Windows 版 Electron）。智能感知会在当前单聊自省和主动发言时检查前台窗口。
  - 每个人格的「自动感知」可跟随全局、关闭（同时禁用自动截图和观察工具）或开启（沿用全局的旧模式或智能感知，全局关闭时使用智能感知）。仅智能感知支持 `observe_screen`，还需单独授权「允许 AI 主动观察」和相应的 AI 工具权限。
  - 切到该人格的单聊后，可在「运行状态」查看本机最近状态、调用次数，并展开已有描述。查看状态不会触发截图。
  - 智能感知在本地比较画面，默认最多复用 20 分钟的识别结果。首次查看、切换窗口、画面明显变化或缓存到期时，可能会把窗口截图发送给你配置的视觉模型服务商。默认两次调用至少间隔 5 分钟，每小时最多 8 次。
  - 可在 `vlm.screen_exclusions` 中填写敏感应用名或窗口标题关键词。匹配时、锁屏或息屏时跳过观察。手动截图走独立流程，可能截取整个显示器，包括已排除的应用。

### 语音

- **说给它听**：本地语音识别使用 SenseVoice。可以先修改识别结果，也可以直接发送，或开启连续对话，说话时打断播放。实时人声检测还需要 Silero VAD。
- **听它说话**：Edge TTS 无需下载，但要联网。KokoroTTS、GPT-SoVITS 和 Qwen3-TTS 需要另行配置。每个角色都可以选用自己的声音。
- **减少等待**：兼容 GPT-SoVITS API v2 的服务可以边合成边播放。声音断续时，可改用**整段合成**。可选的 FP16 仅适用于 Windows 本地 CUDA 整合包。

点击**测试识别和播放**，可以检查麦克风和音色，测试不会发送聊天消息。更多说明见[上手指南](docs/GETTING_STARTED.zh.md#可选增强)。

### 桌宠与网页界面

- **桌宠**：在桌面版中打开**设置 → 桌宠**，导入 PNG、分层 `.pet.json` 或 Live2D Cubism `.model3.json`。桌宠跟随当前单聊角色，可以在它的窗口里用文字、图片或语音回复。Cubism 模型需要自行下载官方 Core，详见[桌宠模型指南](docs/desktop-models.md)。
- **手机和平板**：连接同一局域网，即可打开响应式网页界面。在这些设备上使用麦克风需要 HTTPS。
- **界面操作**：单聊和群聊各自保留草稿。**互动**页显示你每天和角色聊了多少。主题可以在**设置**中更换，按 `Ctrl+K`（macOS 用 `⌘K`）可以查找设置项。

### 角色与社区格式

- **SillyTavern 导入**：支持 `.json` 角色卡（V1、V2、V3）和 `.png` 角色卡。
- **世界书**：添加世界设定或剧情规则，聊到关键词时出现，也可以一直生效。
- **AI 补全人设**：根据已有人设生成情绪描述、自省提示词和核心锚点。
- **群聊**：让几个角色加入同一场对话。
- **命令**：`/fact`、`/recall`、`/memory`、`/search`、`/todo`、`/timer`、`/topic` 和 `/help`。

想手动编写角色，可以参考 `profiles/example_luna.json` 或 `profiles/example_mochi.json`。全部字段见[人格字段说明](docs/profile_prompts.zh.md)。

<details>
<summary>核心配置（<code>config/app.yaml</code>）</summary>

以下默认值以 `config/app.yaml.example` 为准，大部分也可以在设置中修改。

| 字段 | 默认值 | 说明 |
|---|---|---|
| `default_llm` | `"Gemini"` | `llm_presets` 下的预设名 |
| `default_tts` | `"edge_tts"` | 默认 TTS |
| `engines.emotion.enabled` | `true` | 情绪引擎 |
| `engines.affinity.enabled` | `true` | 好感度引擎 |
| `memory.enabled` | `true` | 长期记忆 |
| `memory.vector_enabled` | `false` | 语义检索，需先安装 `chromadb` |
| `reflection.enabled` | `false` | 后台自省 |
| `ase.enabled` | `false` | 主动发言，需要开启自省 |
| `vlm.enabled` | `false` | 图片与屏幕理解 |

</details>

<details>
<summary>目录结构</summary>

```
shikigami-protocol/
├── server.py              # FastAPI 入口
├── main.js                # Electron 主进程
├── init.bat / init.sh
├── launch.bat / launch.sh
├── Dockerfile / docker-compose.yml
├── config/                # app.yaml.example、提示词
├── src/                   # agent, api, core, engines, memory, prompt, tts, tools
├── static/                # 前端（Vue 3 SPA）
├── desktop-pet/           # 桌宠窗口
├── integrations/          # DeepSeek Harness
├── profiles/              # example_luna.json, example_mochi.json（含英文版）
└── docs/
```

</details>

## 升级

- **先备份。** 退出应用并停止所有工具任务，备份旧源码、`.env` 及完整的 `config/`、`profiles/`（含工作区）、`data/`、`Voices/` 和 `models/` 目录。更新时保留这些内容，重新安装依赖，使用 Harness 时还需重建镜像。回退时，旧源码、依赖与数据需成套恢复。
- **旧 Docker 容器**可能将 `/app/data` 存在容器内，重建前须先迁出。详见[升级步骤](docs/SETUP_FIRST_RUN.zh.md#upgrade-v0110)。
- **桌宠**：还要备份 Electron 用户数据目录下的 `desktop-pet/`。
- **自定义记忆提示词**：各角色的 `extraction_prompt` 和 `day_summary_prompt` 已停用，保存时会被移除。请先把要保留的内容整合到**设置 → 记忆 → 全局默认 → 全局记忆提示词**。

## 常见问题

- **页面空白或无法连接 :7788**：后端可能还在启动。查看终端输出，待服务就绪后刷新页面。
- **API Key 无效 / 无法对话**：`.env` 中的变量名须与 `config/app.yaml` 里的预设名对应，如预设 `Gemini` 对应 `GEMINI_API_KEY`。
- **记忆未提取**：先到**设置 → 记忆 → 全局默认**启用记忆，再选择角色，检查提取模型和频率，并在**模型**中测试该预设。达到设定轮次后才会提取，不需要 ChromaDB。
- **角色从不主动说话**：自省和主动发言是两个开关，默认都关闭，而且需要后台服务保持运行。「感知与自省」会显示当前卡在哪个条件。
- **没有声音**：`edge_tts` 需要联网。本地引擎请在**设置 → 语音配置**中检查。
- **Windows 桌面版无法启动**：先运行 `init.bat`。若提示 `.venv` 无效，退出应用，将该文件夹改名，再运行一次 `init.bat`。

其他问题见[安装与排查文档](docs/SETUP_FIRST_RUN.zh.md#常见问题与排查)。

<a id="cn-user-docs"></a>

## 文档

| 文档 | 说明 |
|---|---|
| [上手指南](docs/GETTING_STARTED.zh.md) | **推荐首读**：设置、语音、记忆和角色行为 |
| [安装与首次运行](docs/SETUP_FIRST_RUN.zh.md) | 安装、Docker、AI 工具、升级和排查 |
| [人格字段](docs/profile_prompts.zh.md) | 人格 JSON 字段参考 |
| [AI 工具](integrations/deepseek-harness/README.md) | Harness 的权限、隔离和限制（英文） |
| [桌宠模型](docs/desktop-models.md) | 桌宠格式、导入方法与 Cubism Core 配置 |
| [架构参考](docs/ARCHITECTURE_REFERENCE.zh.md) | 模块边界 |

本地运行时，可直接在界面中打开 `/docs-viewer.html?doc=GETTING_STARTED.zh.md`。

<a id="cn-discussions"></a>

## 参与讨论

- [GitHub Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions)：提问、交流想法、分享自制角色
- [GitHub Issues](https://github.com/Shikigami-Lab/Shikigami-Protocol/issues)：反馈 Bug 和功能建议

欢迎提交 PR，包括演示 GIF、翻译和修复。提交前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)，并按 [DCO 1.1](DCO.md) 使用 `git commit -s`。安全漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。

<a id="cn-license-community"></a>

## 协议

本仓库以 [**AGPL-3.0**](LICENSE) 发布。在遵守协议的前提下，可以自由使用、修改和再分发。若通过网络向他人提供修改后的版本，也须提供对应源码。以上为摘要，不构成法律意见，以协议全文为准。

---

<div align="center">

Shikigami 是开源工具，不提供托管服务。回复内容取决于你配置的模型，相关条款和费用以服务商为准。

</div>
