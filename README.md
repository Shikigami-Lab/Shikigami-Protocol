<div align="center">

<img src="assets/shikigami_protocol_icon.png" width="120" alt="Shikigami Protocol" />

# Shikigami Protocol

**A local-first AI desktop companion for work, study and everyday life**

*Remembers where you left off, keeps you company while you finish, and might ask how the tomato on the windowsill is doing.*

If Shikigami has become part of your daily routine, a ⭐ would mean a lot to me.

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](https://github.com/Shikigami-Lab/Shikigami-Protocol)

<a href="README_zh.md">简体中文</a>

<br>

[Why Shikigami](#why-shikigami) · [Quick start](#quick-start) · [Features](#features) · [Architecture](#architecture) · [Documentation](#documentation) · [Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) · [Changelog](CHANGELOG.md) · [License](#license-community)

</div>

The idea began with Lofi Girl: someone quietly there while you code or study. Shikigami gives that company a memory. A character card describes who your companion is on day one. From there, the time you spend together shapes what they know about you, the mood they’re in, and what they decide to do next. They can sit with you while you focus, keep your long-term goals in mind and ask how they’re going, and take on research, files and code when you ask.

At work, you and Mira put together a handoff sheet for the museum’s exhibit labels. After dinner, you pull out yesterday’s radio schematic. Tonight, you just want to figure out one thing.

![Studying a voltage divider with Mira, who remembers the two resistors circled yesterday](assets/readme/ui-themes.png)

*These screenshots show the current interface with a demo character, Mira. The conversations, tasks and character states are fictional.*

<a id="why-shikigami"></a>

## Why Shikigami?

Most of the project comes back to one question: how can what happened yesterday matter to the character you talk to today?

- **[Memory](#memory)** — They pick out facts and shared experiences from your chats, update them as things change, and can show you the original messages.
- **[State](#state)** — Mood, energy and affinity carry over, so a good evening or a long silence affects the next reply.
- **[Reflection](#reflection)** — While you’re quiet, they can think in the background, then speak up, stay silent or start a task you’ve allowed.
- **[Growth](#persona-evolution)** — Long-term memories can gradually adjust their personality. Every change is logged and can be rolled back.
- **[Tasks](#tools)** — They can search the web, look up old conversations, write files and run code in a workspace of their own, then talk you through the result.

### Company for tonight’s work and the long haul

**Body doubling.** Hard things are easier to start with someone beside you. Say what you want to get done tonight, set a timer and switch proactive messages to **Focus**. Your companion stays quietly nearby and rarely interrupts. Keep the desktop pet on screen if you like. When time is up, they’ll message you, and you can talk about how it went.

**Long-term goals.** Preparing for an exam, learning a craft or finishing a project you’ve put off can take months. They can remember why you started and where you stopped, keep the next steps on your to-do list and remind you at the deadline. After a while, they may ask how it’s going. When you want a hand, they can pick up earlier notes and files in the workspace.

Memory, to-dos, timers, proactive messages and the workspace make this possible together. Turn on the parts you want. [See how to set it up](#focus)

### What each part needs

| | What you get | What it needs |
|:---|:---|:---|
| **Right away** | Chat, memory, emotion, energy and affinity, persona evolution, group chat, `/todo`, `/timer` and `/search` | A chat model (cloud API or local) |
| **Turn on in Settings** | Reflection, proactive messages, image and screen understanding, weather, desktop pet (Electron) | A suitable model where one is used. Background features make extra model calls. |
| **Extra setup** | Tasks in natural language, files, code, autonomous tasks | Source install, Docker on the same machine and [a one-time image build](docs/SETUP_FIRST_RUN.en.md#ai-tools-harness-optional) |
| **Extra components** | Voice input, local voices, semantic memory search | [Optional downloads](docs/GETTING_STARTED.en.md#optional-enhancements) |

Chat history, memories and character state are stored on your device. If you use a cloud model, the messages, memories or images needed for a request are sent to that provider. Online voices, web search and weather also contact their own services.

<a id="quick-start"></a>

## Quick start

There are no pre-built installers. Run from **source** for the desktop app and AI tools, or use **Docker** for the web UI on a server or NAS.

### Option 1: Run from source

**Requirements**

- **Python 3.12 recommended** (3.10+ supported; some optional AI packages may not install on 3.14 or later)
- Node.js 18+ (desktop app only)
- An LLM API — Gemini / OpenAI / Ollama / any OpenAI-compatible endpoint

These commands use the default branch (`main`). You can also [download the source ZIP](https://github.com/Shikigami-Lab/Shikigami-Protocol/archive/refs/heads/main.zip), extract it and open the extracted folder instead of running `git clone` and `cd`.

```bash
git clone https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
```

**Windows (PowerShell)**

```powershell
.\init.bat
.\launch.bat
```

**macOS / Linux**

```bash
bash init.sh
bash launch.sh
```

### Option 2: Docker (server / NAS)

```bash
git clone https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
cp -n .env.example .env
cp -n config/app.yaml.example config/app.yaml
# Edit llm_presets/default_llm in config/app.yaml and keys in .env on the host
docker compose up -d
# open http://localhost:7788
```

This block uses macOS/Linux shell syntax and keeps existing configuration. In PowerShell, use `Copy-Item` for files that do not exist yet.

`data/`, `profiles/`, `models/`, `Voices/` and `config/` are mounted as volumes. This option runs the main application and web UI. AI tools need the source setup, because the container cannot start task containers. For GPU support and details, see [first-run setup](docs/SETUP_FIRST_RUN.en.md#docker-server--nas--no-electron).

### Start chatting

1. **Add a model.** With a source install, open **Settings → Models**, save a preset with its provider, model ID, API key and base URL, then select it for chat. For a local model, use its running OpenAI-compatible endpoint.
2. **Pick a persona.** <a id="example-personas"></a>Open **Settings → Profile settings** and use the profile selector at the top. Start with Luna for quiet company or Mochi for a livelier conversation, or describe a character and let the AI persona wizard draft one.
3. Check **Load to chat**, then select the character in the left sidebar.

You can also configure models by hand: edit `llm_presets` / `default_llm` in `config/app.yaml` and put the key in `.env` under the matching name, e.g. preset `Gemini` → `GEMINI_API_KEY`.

**With Docker, use those two host files for model changes**, then run `docker compose restart shikigami`. `.env` is mounted read-only, so saving a preset in the UI can fail.

### Enable AI tools (optional)

1. Keep a Linux-container Docker engine running and build the task image once, as described in [first-run setup](docs/SETUP_FIRST_RUN.en.md#ai-tools-harness-optional).
2. Choose a model in **Settings → Models → Tool execution model**.
3. In **Settings → Tool access**, select **Defaults** at the top, then enable AI tools and the permissions you need. Select a character there to override them individually.

Try a small task first, such as finding an old message and writing a short note about it.

> **On your network:** the example config listens on all interfaces so phones and tablets can connect. There is no login, so use it only on networks you trust, or set `host: "127.0.0.1"` in `config/app.yaml`.

<a id="features"></a>

## Features

<a id="architecture"></a>

### System architecture

![User messages and background reflection draw on the same persona, memories and state. Tool results return to the chat model.](assets/readme/architecture.svg)

Chat, tool execution, reflection, memory extraction, vision and embeddings can each use their own model, so background work can run on something cheaper or local.

<a id="memory"></a>

### Memory

What were the first words you heard when the radio came back to life? Open the original messages under **Experiences** to find “Light rain tomorrow.”

![A shared experience expanded to show the original messages](assets/readme/memory-demo.png)

- **Facts and experiences** — Every few turns, a language model extracts facts, plans and shared experiences, and updates existing records when something changes. Dates are worked out from when a message was sent. A plan whose date has passed is marked unconfirmed until you say how it went.
- **User portrait** — Your companion keeps an evolving picture of your preferences, recent circumstances and how you address each other. You can edit it or roll it back.
- **Recall** — Keyword search finds memories relevant to the conversation. Optional ChromaDB embeddings add semantic search.
- **Sources and review** — Open **Memory content** in the sidebar to search, edit, pin or delete memories, see earlier revisions and check linked messages against the original chat.
- **Forgetting** — Short-lived details leave recall when they expire. You can preview suggested clean-ups, then archive or restore records. Archived experiences can still surface when they become relevant. Scheduled clean-up is optional.
- **Daily journal** — With daily summaries enabled, the character writes in their own voice. Entries stay on file indefinitely. Regular chat automatically includes up to the three most recent entries. If the day's messages span multiple batches, each batch takes one model call. The parts are saved in order as one entry.
- **Rolling summaries** — This option condenses earlier turns to keep long chats coherent. With [memory tools](integrations/deepseek-harness/README.md#memory-and-journals) enabled, the character can look up older journal entries and valid rolling summary segments.

<a id="state"></a>

### Emotion, energy and affinity

After three evenings of static, even the weather forecast is good news. The **Status** panel shows Mira’s mix of emotions, energy and affinity.

![Mira’s energy and three emotion levels when the radio starts working](assets/readme/emotion-affinity.png)

- **Emotion** — Classified in real time as you talk. It shapes the character’s tone, and their voice with supported speech engines. It settles back to neutral after a long silence.
- **Energy** — Chatting uses energy; quiet time restores it while the backend is running.
- **Affinity** — You begin as a *Stranger* and can grow all the way to an *Eternal Bond*, which changes how close and open the character is. It can fall as well as rise.

<a id="reflection"></a>

### Reflection and initiative

After a long day, the conversation turns to the tomato on the windowsill. **Awareness** shows Mira’s latest reflection, where the topic came from and when she might speak up.

![A conversation about a windowsill tomato alongside proactive speech and reflection](assets/readme/autonomous-demo.png)

- **Reflection** — While you are away, the character periodically looks at recent chats, the time, their mood and unfinished plans. They write a private thought and judge how much they want to speak. You can keep these thoughts and let them inform the character’s own memories.
- **Proactive messages** — Speaking up also depends on how long you’ve been quiet, a cooldown, a daily limit and unanswered messages. The app learns your usual sleeping hours and asks the character to hold back then. They can still choose to say nothing.
- **Activity mode** — Choose how often they reach out, from **Focus** (minimal interruption) to more talkative modes.
- **Topics** — They may return to something you said, share what’s on their mind or check in on an old to-do. `/topic [recall|life|self|random]` asks for a new subject right away.

Turn both on under **Settings → Behavior & reflection**. They run only while the backend is running and apply to the selected character.

<a id="persona-evolution"></a>

### Persona evolution

The character that comes back a month later is not quite the one you met on day one, and that is by design.

- **Slow changes** — After enough conversation (200 messages from you by default), a model reviews the persona against new memories. It is asked to make at most two small changes, each supported by evidence from several conversations, or none at all.
- **Staying in character** — A *core anchor* lists traits to preserve, e.g. *“hides warmth behind distance; never admits she cares first.”* Every third evolution rebuilds from your original text and keeps only changes with lasting evidence.
- **You have the last word** — Your original is never overwritten. Read the reason for each change, edit the current version, roll back to a recent one or turn evolution off for a character.

<a id="tools"></a>

### Tasks, tools and workspace

**Review a task without leaving the conversation.** Ask in your own words, then click the file card below the reply to read the handoff sheet, check assignments or download the file.

![An exhibit handoff sheet opens alongside the conversation from a file card](assets/readme/workspace.png)

- **Talk normally** — The chat model decides whether a request needs a tool. If it does, a separate tool model does the work through [DeepSeek Harness](integrations/deepseek-harness/README.md), and the character replies using the result.
- **What they can do** — Search and read web pages, find original messages from past chats, look up memories, manage to-dos, timers and reminders, and work with files and code. Desktop control and browser automation are not supported.
- **Their own workspace** — Each character has a separate folder that lasts between tasks. Open **Workspace** to preview, upload and download files, restore saved versions, or see **To-dos & plans**, **Reminders** and **Tasks**.
- **Stop and continue** — You can stop a task at any time; finished work stays. **Continue** starts a new run from the saved records.
- **Acting on their own** — With separate permission, reflection can start a task, such as looking something up or improving their notes. Results stay in the workspace and task history. These tasks cannot change your to-dos or set timers, and they have their own limits on how often they run.
- **Boundaries** — Every permission is off by default and can be set per character. Code runs in a container with no direct network access and sees only that character’s workspace. Group chats do not run tools.

<a id="focus"></a>

### Focus, to-dos and reminders

- **Focus sessions** — Start a countdown such as `/timer 25m`, then set the activity mode to **Focus** under **Settings → Behavior & reflection → Proactive messages**. The character messages you when time is up.
- **To-dos** — Use the panel or `/todo add`. With AI tools on, just say what you need to do and when, or that it’s done. When a deadline arrives, you get a notification and a message from the character.
- **Reminders** — With AI tools on, ask the character to time something or remind you at a specific date and time. Dated reminders survive a restart; countdowns do not.
- **Following up on goals** — With reflection, proactive messages and to-do access on, your companion may ask about one older to-do at a time. They won’t mark it done or delete it unless you say so.
- **Scheduled tasks** — Set up multiple tasks per character under **Workspace → Reminders → Scheduled tasks**. For each task, pick any combination of days from Monday through Sunday and one time. You can also ask the character to manage tasks in chat. Schedules use the backend’s local time. Missed runs are skipped.
  - `report` keeps the original daily report based on local task data.
  - `agent` runs the task through the existing autonomous tool Harness, then the character shares the result in chat. Proactive tool permissions, cooldowns and budgets apply. If the character is busy, the run is skipped.

### Time, surroundings and vision

- **Time and place** — The character knows the time of day, how long it has been since you last spoke, holidays including Chinese lunar ones, and dates you’ve marked as special. Weather is optional.
- **Images and screen** — Enable a vision model to let your companion look at images you share, or use your screen as context for proactive messages. Gemini and OpenAI-compatible vision models are supported.
- **Settings → Behavior & reflection → Screen awareness** — With vision enabled, choose **Off** (no automatic capture by default), **Proactive messages only** (legacy desktop or shared browser capture, without adaptive exclusions or limits), or **Adaptive reflection** (Windows Electron only). Adaptive mode checks the foreground window during reflection and proactive messages in the active direct chat.
  - Each character can inherit the default, turn observation off (blocks automatic capture and the tool), or turn it on (keeps legacy or adaptive mode, uses adaptive when the default is Off). Only adaptive mode supports `observe_screen`, which also requires separate `screen_enabled` and AI tool permissions.
  - Open the character’s direct chat to see local **Activity**, call counts and any available description. Viewing status takes no screenshot.
  - Adaptive mode compares images locally and reuses a description for up to 20 minutes by default. A first look, window switch, significant change or cache expiry can send the window image to your configured vision provider (default limits of 5 minutes between calls and 8 calls per hour).
  - Add sensitive app names or window title keywords to `vlm.screen_exclusions`. Checks skip matching windows, locked desktops and displays that are off. Manual screenshots are separate and can capture a whole display, including excluded apps.

### Voice

- **Speaking to them** — Local speech recognition uses SenseVoice. Review the transcript before sending, send it directly, or use continuous conversation and interrupt playback by talking. Live speech detection also needs Silero VAD.
- **Hearing them** — Edge TTS works without a download but needs an internet connection. KokoroTTS, GPT-SoVITS and Qwen3-TTS need separate setup. Each character can have their own voice.
- **Lower delay** — With a compatible GPT-SoVITS API v2 server, playback can begin before the whole clip is ready. If it breaks up, switch to **Complete audio**. Optional FP16 applies only to the local Windows CUDA bundle.

Use **Test input and output** to check your microphone and voice without sending a message. More in [Getting started](docs/GETTING_STARTED.en.md#optional-enhancements).

### Desktop pet and web UI

- **Desktop pet** — In the Electron app, open **Settings → Desktop pet** and import a PNG, a layered `.pet.json` or a Live2D Cubism `.model3.json`. The pet follows your active direct chat, and you can reply from its window with text, an image or your voice. Cubism models need the official Core, which you download separately. See the [desktop model guide](docs/desktop-models.md).
- **Phone and tablet** — Open the responsive web UI from another device on the same network. Microphone access there requires HTTPS.
- **Finding your way** — Direct and group chats keep separate drafts. **Activity** shows your daily messages with a character. Choose a theme in **Settings**, or press `Ctrl+K` (`⌘K` on macOS) to find any setting.

### Characters and community formats

- **SillyTavern import** — `.json` cards (V1, V2 and V3) and `.png` cards.
- **Lorebook** — Add world details or scenario rules that appear when a keyword comes up, or keep them always on.
- **Persona autofill** — Generate emotion descriptions, reflection prompts and a core anchor from an existing persona.
- **Group chat** — Bring several characters into one conversation.
- **Commands** — `/fact`, `/recall`, `/memory`, `/search`, `/todo`, `/timer`, `/topic` and `/help`.

To write a persona by hand, start from a file such as `profiles/example_luna_en.json` or `profiles/example_mochi_en.json`. The [persona field reference](docs/profile_prompts.en.md) covers every setting.

<details>
<summary>Core config (<code>config/app.yaml</code>)</summary>

Defaults below follow `config/app.yaml.example`. Most can also be changed in Settings.

| Field | Default | Notes |
|---|---|---|
| `default_llm` | `"Gemini"` | Key under `llm_presets` |
| `default_tts` | `"edge_tts"` | TTS backend |
| `engines.emotion.enabled` | `true` | Emotion engine |
| `engines.affinity.enabled` | `true` | Affinity engine |
| `memory.enabled` | `true` | Long-term memory |
| `memory.vector_enabled` | `false` | Semantic search; install `chromadb` first |
| `reflection.enabled` | `false` | Background reflection |
| `ase.enabled` | `false` | Proactive messages; needs reflection |
| `vlm.enabled` | `false` | Image and screen understanding |

</details>

<details>
<summary>Repository layout</summary>

```
shikigami-protocol/
├── server.py              # FastAPI entry point
├── main.js                # Electron main process
├── init.bat / init.sh
├── launch.bat / launch.sh
├── Dockerfile / docker-compose.yml
├── config/                # app.yaml.example, prompts
├── src/                   # agent, api, core, engines, memory, prompt, tts, tools
├── static/                # Vue 3 SPA frontend
├── desktop-pet/           # Desktop pet window
├── integrations/          # DeepSeek Harness
├── profiles/              # example_luna.json, example_mochi.json (+ _en variants)
└── docs/
```

</details>

## Upgrading

- **Back up first.** Stop the app and all tool tasks, then copy your old source, `.env`, and the complete `config/`, `profiles/` (including workspaces), `data/`, `Voices/` and `models/` directories. Keep these files when updating, reinstall dependencies, and rebuild the Harness image if you use it. To roll back, restore the matching source, dependencies and data together.
- **Older Docker containers** may store `/app/data` inside the container. Copy it out before recreating them. See the [upgrade steps](docs/SETUP_FIRST_RUN.en.md#upgrading-from-v0110).
- **Desktop pets** — Also back up `desktop-pet/` under Electron’s user data directory.
- **Custom memory prompts** — Per-character `extraction_prompt` and `day_summary_prompt` are no longer used and are removed on save. Copy anything you want to keep into **Settings → Memory → Defaults → Global memory prompts** first.

## FAQ

- **Blank page or can't connect on :7788** — The backend may still be starting. Check the terminal and refresh once the service is ready.
- **Invalid API key / no response** — The name in `.env` must match the preset name in `config/app.yaml` (e.g. preset `Gemini` → `GEMINI_API_KEY`).
- **Memory not extracting** — Enable memory in **Settings → Memory → Defaults**, then select the character to check its extraction model and frequency, and test that preset under **Models**. Extraction runs after the configured number of turns and does not need ChromaDB.
- **They never message first** — Reflection and proactive messages are separate switches, both off by default, and need the backend to stay running. **Awareness** shows what is holding them back.
- **No voice** — `edge_tts` needs an internet connection. Check local engines in **Settings → Voice**.
- **Electron won't start on Windows** — Run `init.bat`. If it reports an invalid `.venv`, close the app, rename that folder and run `init.bat` again.

For anything else, see [setup and troubleshooting](docs/SETUP_FIRST_RUN.en.md#troubleshooting).

<a id="documentation"></a>

## Documentation

| Doc | Purpose |
|---|---|
| [Getting started](docs/GETTING_STARTED.en.md) | **Start here**: settings, voice, memory and companion behavior |
| [Setup and first run](docs/SETUP_FIRST_RUN.en.md) | Install, Docker, AI tools, upgrades, troubleshooting |
| [Persona fields](docs/profile_prompts.en.md) | Persona JSON field reference |
| [AI tools](integrations/deepseek-harness/README.md) | Harness permissions, isolation and limits |
| [Desktop models](docs/desktop-models.md) | Desktop pet formats, imports and Cubism Core setup |
| [Architecture reference](docs/ARCHITECTURE_REFERENCE.en.md) | Module boundaries |

When the app is running, open `/docs-viewer.html?doc=GETTING_STARTED.en.md` directly in the UI.

<a id="discussions"></a>

## Community

- [GitHub Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) — questions, ideas and custom personas
- [GitHub Issues](https://github.com/Shikigami-Lab/Shikigami-Protocol/issues) — bug reports and feature requests

PRs are welcome: demo GIFs, translations, fixes. Read [CONTRIBUTING.md](CONTRIBUTING.md) first and sign off each commit with `git commit -s` per [DCO 1.1](DCO.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

<a id="license-community"></a>

## License

This repository is licensed under [**AGPL-3.0**](LICENSE). You are free to use, modify and redistribute it under those terms. If you offer a modified version over a network, you must also offer its source code. This is a summary, not legal advice; the license text prevails.

---

<div align="center">

Shikigami is an open-source tool, not a hosted service. Replies depend on the models you configure; their terms and costs apply.

</div>
