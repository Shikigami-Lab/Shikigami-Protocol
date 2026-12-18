<div align="center">

<img src="assets/shikigami_protocol_icon.png" width="120" alt="Shikigami Protocol" />

# Shikigami Protocol

**陪你工作与学习的本地 AI 桌面伙伴**

*跨会话的长期记忆，闲时后台推理，基于内部状态主动联系——而非固定计时器。*

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](https://github.com/Shikigami-Lab/Shikigami-Protocol)
[![Release](https://img.shields.io/github/v/release/Shikigami-Lab/Shikigami-Protocol)](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/latest)

<a href="README.md">English</a>

<br>

[快速开始](#cn-quick-start) · [示例角色](#cn-example-roles) · [功能详览](#cn-features) · [讨论区](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) · [协议](#cn-license-community) · [文档](#cn-user-docs)

</div>

> ⚠️ **当前发布版** — [v0.12.0 Public Beta](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/tag/v0.12.0)。欢迎在 [Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) 中反馈问题。
>
> 本文按 `dev` 最新源码介绍。下文的桌宠、新界面、流式语音和记忆改进尚未包含在 v0.12.0 下载包中。

Shikigami Protocol 是陪你工作、学习的桌面伙伴，想带来像 Lofi Girl 一样的在场感，也能和你聊天、积累共同经历的记忆。后台服务运行且启用自省与主动发言后，角色会结合语境与内部状态，在满足触发条件时主动开口；你也可以和它聊图片、用语音交流，或在对话里查资料、记待办、设提醒。完全开源，AGPL-3.0 — **聊天记录、记忆提取与状态机数据保存在你的设备上**；**大模型推理与向量嵌入**可选用云端 API、完全本地（如 Ollama）或混合部署，由你在 `config/app.yaml` 与引导页里决定。

- **数据本地优先** — 对话、事实库、向量与引擎状态落在本机磁盘。
- **自省 + 主动发言 (ASE)** — 安静一段时间后，角色会回想最近聊过的事，挑合适的时机主动开口。
- **群聊** — 多人格同一会话，流式输出、发言归属清晰。

![Shikigami Protocol UI: 多套内置主题随意切换](assets/readme/ui-themes.png)

*文中的界面截图来自旧版，展示的是示例角色 Mochi。下文按新版布局介绍各功能入口。*

在 `dev` 中，左栏切换单聊和群聊，切回来时各自的草稿都还在。单聊右栏可查看角色状态、打开**工作区**，群聊右栏可查看成员。**互动**页显示你的每日发言量，以及你在该角色单聊和相关群聊中分别发了多少条消息。

在**设置**中可以更换主题，点击顶部的人格名称可搜索并切换角色。按 `Ctrl+K`（macOS 用 `⌘K`）可查找设置项。

<a id="cn-example-roles"></a>

## 示例角色

完成安装与模型配置后，就可以选择内置角色开始聊天，无需先写人设。

### 月白 Luna — 静水流深 · 她一直都在看着你

话不多，但你说话时，她一直在认真听。

> 「你还好吗，今天比平时安静。」
>
> 「有点累，没什么。」
>
> 「嗯，我在。要说吗，还是就这样待一会儿也行。」
>
> *（三小时后，她主动说）* 「你今天比平时晚了两个小时。」

---

### Mochi — 电子猫又 · 骄傲 · 极度黏人但绝不承认

一只因式神协议觉醒的猫灵，单方面宣布你是她的投喂者。

> 「你回来了。」
>
> 「你有没有想我？」
>
> 「……随便。本喵才没在等。」
>
> *用尾巴扫了你一下*

完整人格文件：`profiles/example_luna.json` / `profiles/example_luna_en.json`，`profiles/example_mochi.json` / `profiles/example_mochi_en.json`。

---

### ✨ 核心亮点

- **桌面端 + Web UI**：从[源码运行](#cn-quick-start)桌面版，或使用 Docker + 网页界面。
- **跨设备 Web UI**：内置响应式网页界面，手机/平板连同一局域网即可直接访问，无需单独 App。
- **桌宠**（`dev`，Electron 桌面端）— 在**设置 → 桌宠**启用桌宠，顶部选好人格，导入 PNG 或分层 `.pet.json`。桌宠跟随当前单聊角色。点**回复**可连续发消息、粘贴一张图片或用语音填入文字，主窗口的草稿会保留。
  - 表情和口型联动取决于模型。也可导入只含一个模型的 ZIP。Cubism `.model3.json` 需另行配置官方 Core，详见[桌宠模型指南](docs/desktop-models.md)。
- **语音交流** — 说完可以先改一改识别出的文字，也可以直接发送，再听角色用选好的音色回复。
- **AI 角色向导**：一句话描述角色，向导帮你补全人设与相关设置。

---

## 💡 核心差异：为什么你需要 Shikigami？

Shikigami 押的是**状态机、自省、主动性、记忆管线**的一体化（**骨**）：让工作、学习时的陪伴有延续，让查资料、记事与提醒自然融在角色对话里。

| 维度 | 陪伴中的用途 | Shikigami Protocol |
|:---|:---|:---|
| **情绪与状态** | 让角色的语气与关系随相处变化。 | **情绪 × 能量 × 好感度状态机**，与对话流耦合；状态可持续、可衰减，不是单轮重置的「假脾气」。 |
| **沉默与主动性** | 安静工作或学习时，也有角色主动搭话。 | **Reflection + urgency + ASE**：后台自省与紧迫度积累，在沉默达标时**主动破冰**，而非简单定时骚扰。 |
| **记忆与认知** | 为后续聊天提供此前的经历与话题。 | **事实提取 + 向量检索 + 按日摘要** 等 pipeline **内置**，与 prompt 段优先级、检索策略对齐。 |
| **人格成长** | 让共同经历参与塑造角色。 | **人格演化**：积累的记忆驱动人格渐进式重构。*核心锚点* 用于约束演化，保留原有性格；演化日志 + 一键回滚内置。 |
| **环境与感知** | 围绕当下时间、环境或屏幕内容聊天。 | 可注入**时间、农历节气和天气**。可选 **VLM** 截屏为对话和主动发言提供上下文。 |
| **陪伴性工具** | 随聊查资料、记下待办、设置到期提醒。 | **待办 / 计时器 / 网页搜索**（如 `/todo`、`/timer`、`/search`）与对话流一体，服务**记事、到期提醒、随聊查资料**。 |
| **多人格同场** | 让不同性格的角色一起参与对话。 | **群聊** — 多人格同一会话、流式输出、发言归属清晰。 |
| **数据与主权** | 自己保存对话与角色状态，选择模型提供商。 | **日志与状态本地优先**，数据在自管介质；**AGPL**，无平台替你托管对话与人格。推理/嵌入走哪类提供商由你决定。 |

*更细的技术说明见下方 [功能详览](#cn-features)。*

## ❌ 这不是什么

- **工具在明确权限内行动**：可选 Harness 任务能查资料、回看原始聊天，在角色工作区中分步处理文件与代码；启用后也可由自省发起任务。目前不含桌面控制与浏览器自动化，详见 [功能详览](#cn-features)。
- **角色陪伴是核心**：情绪与好感度会影响角色的表达，让工作、学习间隙的交流保留各自的性格；查资料、记事与提醒也融在这种陪伴里。
- **不是开箱即用的云端 APP**：这是一个需要自备 API Key 或本地模型，以及基础 Python 环境或 Docker 的硬核框架。

<a id="cn-quick-start"></a>

## 快速开始

> **说明**：GitHub Releases **不提供**预编译桌面安装包，请使用下方 **源码** 或 **Docker**。

### 方式一：源码运行

**环境要求**

- **推荐 Python 3.12**（源码安装测试基准；不保证 3.14/3.15 的重型可选 AI 依赖兼容）
- Node.js 18+（仅 Electron 桌面版需要）
- 一个 LLM API：Gemini / OpenAI / Ollama / 任意 OpenAI 兼容接口

**推荐：下载 v0.12.0 源码包**

前往 [v0.12.0 Release](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/tag/v0.12.0)，下载已验收的 **`source.zip`** 附件。**`manifest.json`** 可选，仅用于校验下载完整性。解压后，在解压目录执行下方对应系统的启动命令。

**或克隆 `dev` 分支体验最新开发版**

```bash
git clone --branch dev https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
```

如果已有 `dev` 分支源码，直接在项目根目录继续下面的启动步骤。也可以将克隆命令中的 `--branch dev` 换成 `--branch main`，使用 `main` 分支。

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

---

### 方式二：Docker（服务器 / NAS）

```bash
git clone --branch main https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
cp -n .env.example .env
cp -n config/app.yaml.example config/app.yaml
# 在宿主机编辑 config/app.yaml 的 llm_presets/default_llm 与 .env 密钥
docker compose up -d
# 访问 http://localhost:7788
```

上方使用 macOS/Linux shell 语法，并保留已有配置。PowerShell 改用 `Copy-Item .env.example .env` 和 `Copy-Item config/app.yaml.example config/app.yaml`，CMD 使用对应 `copy` 命令，**仅复制尚不存在的目标文件**。

`data/`、`profiles/`、`models/`、`Voices/`、`config/` 已挂载为 volume。`.env` 为只读挂载，密钥需在宿主机编辑。此方式启动的是**主应用与 Web UI**；现有镜像未含 Docker CLI，Compose 也未挂载 Docker 套接字，不能据此直接启用 Harness。使用 Harness 请按[首次运行文档](docs/SETUP_FIRST_RUN.zh.md)在宿主机运行源码。GPU 可选：取消注释 `docker-compose.yml` 中 `deploy.resources`。

---

### 配置 API Key

在 `.env` 中至少配置一个 LLM，例如：

```env
GEMINI_API_KEY=你的密钥
# 或本地 Ollama：OLLAMA_LOCAL_API_KEY=ollama
```

源码运行时，在 **设置 → 模型** 中保存预设的提供方、模型 ID、API Key 和 Base URL（本地模型填写已运行的 OpenAI 兼容接口），再选择用于聊天的预设。手动配置时，对应修改 `config/app.yaml` 的 `llm_presets` / `default_llm` 与 `.env` 的密钥，如 `Gemini` → `GEMINI_API_KEY`。源码基础聊天无需 Docker 或 Harness。

**Docker**：在宿主机 `config/app.yaml` 配置 `llm_presets` / `default_llm`，并在宿主机 `.env` 填密钥；仅当 `app.yaml` 不存在时从 `config/app.yaml.example` 复制。UI 创建或保存预设也会联动写入 `.env`，只读挂载可能使整次保存失败。请通过宿主文件修改预设，保存后执行 `docker compose restart shikigami`。

### 选择角色开始对话

在 v0.12.0 中，前往**设置 → 人格**打开 `月白 Luna` 或 `Mochi`。在 `dev` 中，打开**设置 → 人格设置**，点击顶部的人格名称搜索并选择角色。两个版本都要勾选**加载到聊天**，再到左侧栏选择该角色开始对话。

### 启用工具（可选）

AI 工具、各项可选能力与自省发起任务均**默认关闭**。Harness 额外需要运行中的 **Docker Linux 容器引擎**，并按[首次运行文档](docs/SETUP_FIRST_RUN.zh.md)构建镜像。在**设置 → 模型 → 工具执行模型**选好预设。在 `dev` 的**设置 → 工具与权限**顶部选择**全局默认**，打开 AI 工具总开关及所需权限。切换到具体人格后，可逐项继承、开启或关闭。v0.12.0 的入口为**设置 → 工具**和**人格 → 工具配置**。先检查本地运行状态，另行测试模型连接，再试一个小任务。

### 升级与兼容性

- **升级前先备份** — 退出应用并停止所有工具任务，备份配套的旧源码、`.env` 及完整的 `config/`、`profiles/`（含工作区）、`data/`、`Voices/` 和 `models/` 目录。更新时保留这些内容，重新安装依赖，使用 Harness 时还需重建镜像。旧 Docker 容器可能将 `/app/data` 存在容器内，重建前须先迁出。详见[从 v0.11.0 升级的步骤](docs/SETUP_FIRST_RUN.zh.md#upgrade-v0110)。
- 已使用桌宠时，还要备份 Electron 用户数据目录下 `desktop-pet/` 里的模型副本和设置。回退时，旧源码、依赖与数据需成套恢复。
- **升级到 `dev` 前检查记忆提示词** — 旧人格配置中 `memory_config` 下的 `extraction_prompt` 和 `day_summary_prompt` 在读取时会被忽略，保存时会被移除，系统不会自动迁移。请先备份人格配置，再将需要保留的内容手动整合到**设置 → 记忆 → 全局默认 → 全局记忆提示词**。所有角色共享这些提示词，记忆模型和频率仍可按人格单独设置。

### 常见问题

> 遇到复杂问题建议直接查阅 [完整安装文档](docs/SETUP_FIRST_RUN.zh.md)。

- **启动后浏览器显示空白或无法连接**：后端可能尚未启动完成，查看终端输出，待服务就绪后刷新页面。若仍失败，查看具体报错信息。
- **API Key 无效 / 无法对话**：`.env` 中的变量名须与 `config/app.yaml` 里 `llm_presets` 的预设名对应（如预设名为 `Gemini`，则变量名为 `GEMINI_API_KEY`）。
- **记忆未提取** — 在 `dev` 中，先到**设置 → 记忆 → 全局默认**启用记忆，再在顶部选择人格，核对事实提取模型与提取轮次，到**模型**测试该预设的连接。v0.12.0 的页面名称为**记忆设置**。事实提取在达到配置轮次后执行，不需要 ChromaDB。如需改善语义检索，可在**设置 → 新手引导**安装 `chromadb`、配置嵌入，再到记忆页面启用向量。
- **TTS 没声音**：默认使用 `edge_tts`，需要网络连接；本地 TTS 引擎（KokoroTTS / GPT-SoVITS）需在新手引导中单独安装配置。
- **Windows Electron 闪退 / 启动失败**：先运行 `init.bat`；若提示 `.venv` 无效或过旧，退出应用后先备份或重命名旧环境（如 `.venv-old`），再运行 `init.bat` 新建环境，保留旧环境以便回退。
- **服务器 / NAS 部署**：使用 Docker 方式运行 Web UI。升级需保留挂载的数据和配置；旧容器内尚未迁出的 `/app/data` 要先复制出来再重建。

<a id="cn-features"></a>

## 功能详览

![Shikigami Protocol 核心架构图 (手绘风格示意)](assets/readme/shikigami_architecture_excalidraw.png)

### 🧠 记忆系统 (Memory System)

![Shikigami Protocol 记忆系统：事实提取、向量检索与权重衰减](assets/readme/memory-demo.png)

- **长期事实** — 滚动摘要帮助长聊衔接，语言模型另行定期提取事实并保存为 JSON。在 `dev` 中，一段共同经历还可以保留起止日期。
- **向量检索**：可选 ChromaDB 语义检索，可与 BM25 关键词检索结合，从已提取的事实中查找与当前对话相关的记忆。
- **来源与核对** — 打开侧栏的**记忆内容**，可查找、编辑记忆，查看修订记录。有关联消息的记忆还可以对照聊天原文核实。
- **自省与记忆提取**（`dev`）— 在**设置 → 记忆**顶部选好人格，可开启**记忆提取参考自省**。角色的自省会保存在本地，并以「角色自省」单独标明来源，随提取请求发给记忆模型。
- **日摘要与记忆整理**：
  - **记下今天**：启用后，按记忆日任务时间（示例为 00:05），结合完整人格与当天对话生成随记；这与后台自省是独立流程。
  - **可选整理**：先预览建议，再审阅、归档或恢复；定时整理有独立开关和周期，日摘要不等于每天自动合并所有事实。
  - **到期与召回**：到期安排退出召回，关键词与可选向量索引随记忆变更同步；归档记录仍可审阅，不把权重衰减等同于删除。

### ❤️ 情绪与好感度 (Emotion & Affinity)

![Shikigami Protocol 情绪与好感度：能量、情绪层与关系阶梯](assets/readme/emotion-affinity.png)

- **情绪引擎**：基于对话实时分类，直接影响 AI 的回复语气与 TTS 情感。
- **能量系统**：
  - **随聊随耗**：AI 也会感到疲惫，需要休息。
  - **休息恢复**：后台服务运行、你暂时不聊天时，它的精力会缓慢回升。
- **关系阶梯**：从陌生到羁绊，共 8 段阶梯，解锁不同的对话深度。

### 💭 自主驱动 (Autonomous Drive)

![Shikigami Protocol 主动驱动：自省状态与主动破冰发言](assets/readme/autonomous-demo.png)

自省与主动发言在示例配置中默认关闭；启用后，需要后台服务持续运行，才能在你暂离或安静时继续。服务停止后，这些后台活动也会停止。

- **后台自省 (Reflection)**：
  - **内心独白**：在你不说话时，AI 也在静静思考或发呆。
  - **社交冲动**：它会根据自省内容决定“想不想找你说话”。
- **主动破冰 (ASE)**：
  - **打破寂静**：觉得话够多或你消失太久，它会主动发起话题。
  - **活的伙伴**：它会吐槽、分享念头或确认你还在不在。

### 👁️ 视觉与环境感知

AI 不应住在黑盒里，它正与你共处同一时空。

- **时空共鸣**：
  - **感知时间**：它知道凌晨三点的静谧或午后黄昏。
  - **感知环境**：了解窗外的雨雪、季节与农历节气。
  - **记得你们的日子**：周年纪念、生日、自定义特殊日期——它会记得，并在合适的时候自然带入对话。
- **视觉共享 (VLM)**：
  - **图片与截图** — 在 `dev` 上，使用 Gemini 原生视觉功能，角色可以查看你上传的图片或分享的截图。
  - **屏幕感知** — 可按需开启屏幕感知，让角色结合屏幕内容理解你正在做的事。使用云端视觉服务时，相关图片会发送至云端。

### 🔧 陪伴工具

不做全能的打工人，只做最懂你的生活伴侣。

- **不再遗忘的约定**：
  - **随口叮嘱**：通过 `/todo` 或 `/timer` 交代小事。
  - **老友提醒**：在对话中温馨提醒，而非冷冰冰的系统弹窗。
- **随聊随查**：
  - **信息互通**：使用 `/search` 指令实时抓取全网信息。
  - **无需跳出**：资料直接带回对话，聊天不再被打断。

- **角色任务与工作区** — 在单聊中启用 Harness 后，可请角色整理带来源的资料、查找聊天原文或处理文件与代码。聊天模型决定是否委派给工具执行模型，并根据结果撰写回复。在 `dev` 中，从侧栏打开**工作区**，可预览和下载文件、查看**待办与计划**、**提醒**和**任务**记录。**停止**保留已完成的操作，**继续**基于已有记录启动新一轮执行。群聊不启用 Harness。
- **提醒与汇报**：具体日期的提醒重启后仍保留；在**提醒 → 每日汇报**按角色配置汇报，后端运行且角色已加载时，按服务端本地时间执行。

安装与权限细节见 [Harness 说明](integrations/deepseek-harness/README.md)。

### 🎙️ 语音（TTS & STT）

- **语音输入** — 在 `dev` 中，配置好 SenseVoice 后，到**设置 → 语音配置 → 全局默认 → 语音识别**开启**服务端语音识别**。可选择先编辑识别结果或直接发送。
- **语音对话** — 在**语音对话**页点击**测试识别和播放**，测试不会发送聊天消息。测试需要 Silero VAD 和允许访问麦克风的安全页面。使用实时人声检测还需开启自动停录，可允许说话打断播放。没有实时检测时仍可用基础录音。连续对话期间，麦克风会持续开启。
- **角色音色** — 在**设置 → 语音配置**顶部选好人格，可继承默认引擎，或单独选用其他引擎并试听已保存的音色。Edge TTS 需要联网，KokoroTTS、GPT-SoVITS 和 Qwen3-TTS 需另行配置。
- **GPT-SoVITS** — 兼容 API v2 的服务可选**流式 · 均衡**或**流式 · 低延迟**，断音时可切回**整段合成**。可选的 FP16 仅适用于 Windows 本地 CUDA 整合包。更改后先停止语音服务，再从**新手引导**重启该服务。

### 🌱 人格演化（Persona Evolution）

一个月后再来的角色，和第一天认识的那个已经不完全一样——这是设计，不是 Bug。

- **记忆驱动重构**：每隔 N 轮对话，AI 根据积累的事实与好感度阶段，审视 `base_prompt` + `style_constraint` 是否需要调整。无需手动编辑。
- **审慎演化**：每轮最多 0～2 处改动，每处都要有跨多次对话仍成立的证据；证据不足的一轮直接跳过，不硬改。每逢第 3 次演化（可配置，0 = 关闭）会以原始人设为骨架重建，只保留有长期证据的变化。原有章节标题保持不变，超出长度上限的人设会被压缩。
- **核心锚点**：一组希望保留的性格特质（如「嘴硬心软；遇强则强；绝不承认在意」），每次重构时写入提示词，作为改写约束，帮助角色保留原有性格。
- **原始备份**：用户编写的初稿永久只读保留，演化写入并行的 `persona_evolved` 字段，初稿始终可以查看。
- **完整审计链**：每次演化附带改动摘要与理由，支持一键回滚到任意历史版本。
- **用户主控**：可按人格关闭演化；演化版本支持手动编辑；核心锚点随时可编辑或重新提炼。

### 🎭 角色系统与社区兼容

- **SillyTavern 导入**：`.json`（V1 / V2 卡）与 `.png`（tEXt chunk）均支持。
- **世界书（Lorebook）**：关键词触发的条目，在命中时将世界设定、角色背景或剧情规则注入 prompt。每条目支持 `keyword`（按关键词触发）、`constant`（始终注入）、`inherit`（继承全局设置）三种模式。
- **AI 补全人设**：根据 `base_prompt` 一键补全情绪描述、自省提示词、核心锚点等空白字段。
- **群聊**：多人格同会话，各角色流式输出，发言归属清晰。
- **命令系统** — 支持 `/fact`、`/recall`、`/memory`、`/search`、`/todo`、`/timer`、`/topic` 和 `/help`。使用 `/topic [回忆|生活|自己|随机]`，让角色聊个新话题。

### 核心配置（`config/app.yaml`）

以下默认值以仓库的 `config/app.yaml.example` 为准，实际运行配置可自行调整。

| 字段 | 默认值 | 说明 |
|---|---|---|
| `default_llm` | `"Gemini"` | `llm_presets` 下的预设名（示例模型见 `config/app.yaml.example`，如 `gemini-3-flash-preview`） |
| `default_tts` | `"edge_tts"` | 默认 TTS |
| `engines.emotion.enabled` | `true` | 情绪引擎 |
| `engines.affinity.enabled` | `true` | 好感度引擎 |
| `reflection.enabled` | `false` | 自省（需辅助模型）|
| `ase.enabled` | `false` | 主动发言 |
| `memory.enabled` | `true` | 长期记忆提取 |
| `memory.vector_enabled` | `false` | 向量检索（安装可选依赖 `chromadb` 后，设为 `true` 启用）|

### 目录结构

```
shikigami-protocol/
├── server.py              # FastAPI 入口
├── main.js                # Electron 主进程
├── init.bat / init.sh
├── launch.bat / launch.sh
├── Dockerfile / docker-compose.yml
├── config/app.yaml
├── src/                   # api, core, engines, memory, prompt, tts, tools
├── static/                # 前端（Vue 3 SPA）
├── profiles/              # example_luna.json, example_mochi.json（含英文版）
└── docs/                  # GETTING_STARTED.*, SETUP_FIRST_RUN.*, profile_prompts.*
```

自定义角色参考 `profiles/example_luna.json` 或 `profiles/example_mochi.json`，字段说明见 [docs/profile_prompts.zh.md](docs/profile_prompts.zh.md)。

<a id="cn-user-docs"></a>

## 文档

| 文档 | 说明 |
|---|---|
| [GETTING_STARTED.zh.md](docs/GETTING_STARTED.zh.md) / [.en.md](docs/GETTING_STARTED.en.md) | **推荐首读** |
| [ARCHITECTURE_REFERENCE.zh.md](docs/ARCHITECTURE_REFERENCE.zh.md) / [.en.md](docs/ARCHITECTURE_REFERENCE.en.md) | 架构与模块边界 |
| [SETUP_FIRST_RUN.zh.md](docs/SETUP_FIRST_RUN.zh.md) / [.en.md](docs/SETUP_FIRST_RUN.en.md) | 安装、init、Docker、闪退排查 |
| [profile_prompts.zh.md](docs/profile_prompts.zh.md) / [.en.md](docs/profile_prompts.en.md) | 人格 JSON 字段参考 |
| [desktop-models.md](docs/desktop-models.md) | 桌宠模型格式、导入方法与 Cubism Core 配置 |

本地运行时可直接在 UI 内打开 `/docs-viewer.html?doc=GETTING_STARTED.zh.md`。

<a id="cn-discussions"></a>

## 💬 参与讨论

如果你在安装/使用中遇到问题，欢迎来到我们的讨论区：

- [🗣️ GitHub Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) (**推荐**，用于日常交流、求助)
- [🐛 GitHub Issues](https://github.com/Shikigami-Lab/Shikigami-Protocol/issues) (仅用于反馈明确的 Bug 或功能建议)

<a id="cn-license-community"></a>

## 协议与社区契约

本仓库以 [**GNU Affero General Public License v3.0**（AGPL-3.0）](LICENSE) 发布。

- **本地与自托管**：在遵守 AGPL 的前提下，可以自由使用、修改、再分发。
- **网络服务 / SaaS**：若基于本项目的修改版本向用户提供网络服务，须遵守 AGPL 关于提供「对应源码」等义务。
- **贡献**：欢迎 PR（Demo 截图/GIF、翻译、Bug 报告）。提交前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)，并按 [DCO 1.1](DCO.md) 使用 `git commit -s`（`Signed-off-by`）。
- **安全**：请勿在公开 Issue 中披露可利用漏洞；报告方式见 [SECURITY.md](SECURITY.md)。

*以上为摘要，不构成法律意见；以 [LICENSE](LICENSE) 与 [DCO](DCO.md) 全文为准。*

---

<div align="center">

本地运行，对话数据持久化在用户设备；使用云端模型时，相关提示词与对话上下文会发送给所选服务商。本项目为开源工具，不提供托管 AI 服务，生成内容取决于用户自行配置的第三方模型。使用须符合所在法域的适用法律及各服务商条款，相关费用与后果由用户自行承担。

</div>
