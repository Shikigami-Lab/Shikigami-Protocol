<div align="center">

<img src="assets/shikigami_protocol_icon.png" width="120" alt="Shikigami Protocol" />

# Shikigami Protocol

**A local-first AI desktop companion for work and study**

*Long-term memory across sessions, background reasoning while idle, and proactive outreach driven by internal state — not a fixed timer.*

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](https://github.com/Shikigami-Lab/Shikigami-Protocol)
[![Release](https://img.shields.io/github/v/release/Shikigami-Lab/Shikigami-Protocol)](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/latest)

<a href="README_zh.md">简体中文</a>

<br>

[Quick start](#quick-start) · [Example personas](#example-personas) · [Features](#features) · [Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) · [License](#license-community) · [Documentation](#documentation) · [Changelog](CHANGELOG.md)

</div>

> ⚠️ **Current release** — [v0.12.0 Public Beta](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/tag/v0.12.0). Feedback is welcome in [Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions).
>
> This README covers the latest `dev` source. The desktop pet, updated layout, voice streaming and memory changes described below are not in the v0.12.0 download.

Shikigami Protocol is a desktop companion for work and study, aiming for the feeling of having Lofi Girl alongside you — with someone you can talk to and build shared memories with. With the backend running and reflection and proactive speech enabled, the character uses context and internal state to start conversations when its trigger conditions are met; you can also discuss images, talk by voice, or look things up, keep todos, and set reminders within the conversation. Open-source, AGPL-3.0 — **conversation logs, memory, and engine state stay on your disk**; **LLM inference and embeddings** can be cloud APIs, fully local (e.g. Ollama), or a mix — your stack, your choice.

- **Local-first data** — chat, facts, vectors, and persona state live on your machine.
- **Reflection + proactive speech (ASE)** — During a quiet stretch, your companion can reflect on recent conversations and bring up a topic when the timing feels right.
- **Group chat** — multiple personas in one session, streamed with clear attribution.

![Shikigami Protocol UI: Multiple themes — light, dark, and more](assets/readme/ui-themes.png)

*The screenshots show the earlier interface with the example character Mochi. The navigation below follows the updated layout.*

On `dev`, switch between direct and group chats on the left. Each chat keeps its own draft while you switch. On the right, check a character’s status, open their **Workspace** or view group members. **Activity** shows how many messages you’ve sent each day and how many were in direct chats or groups with that character.

Choose a theme in **Settings**. Use the profile selector at the top to search for a character, or press `Ctrl+K` (`⌘K` on macOS) to find a setting.

<a id="example-personas"></a>

## Example personas

Shipped with the repo — once installation and model configuration are complete, pick a persona and start chatting, no card writing required.

### Luna — Still water · quiet observer · late-night presence

She doesn't say much. She's been paying attention the whole time.

> "You okay? You've been quieter than usual."
>
> "Just tired, I guess."
>
> "I'm here. Want to talk, or just sit for a bit?"
>
> *(Three hours later, unprompted)* "You're two hours later than usual."

---

### Mochi — Digital nekomata · proud · insufferably clingy

A cat spirit who chose you as her feeder — unilaterally, non-negotiably.

> "You're back."
>
> "Did you miss me?"
>
> "…whatever. I wasn't waiting."
>
> *flicks her tail at you*

Full persona files: `profiles/example_luna.json` / `profiles/example_luna_en.json`, `profiles/example_mochi.json` / `profiles/example_mochi_en.json`.

---

### ✨ Core Highlights

- **Desktop + Web UI**: Run the desktop app [from source](#quick-start), or use Docker with the web UI.
- **Cross-device Web UI**: Runs a local server with a responsive web UI. Access from your phone or tablet on the same network — no separate app needed.
- **Desktop pet** (`dev`, Electron) — Open **Settings → Desktop pet**, enable it, select a profile at the top and import a PNG or layered `.pet.json`. The pet follows your active direct chat. Use **Reply** to send several messages, paste an image or dictate text without disturbing your draft in the main window.
  - Expressions and lip sync depend on the model. You can also import a single-model ZIP. Cubism `.model3.json` files require a separate copy of the official Core. See the [desktop model guide](docs/desktop-models.md).
- **Voice conversations** — Speak to your companion, review the transcription before sending or send it directly, and listen to the reply in your chosen voice.
- **AI Persona Wizard**: Describe a character in plain text — the wizard helps fill in the persona and related settings.

---

## 💡 Why Shikigami?

Shikigami bets on **state machines, reflection, proactivity, and an integrated memory pipeline** (**bones**) to give companionship continuity across work and study sessions, with search, todos, and reminders woven into character conversations.

| Dimension | What it brings to companionship | Shikigami Protocol |
|:---|:---|:---|
| **Emotion & state** | Let mood and relationship develop through your interactions. | **Emotion × energy × affinity state machine** tied to the chat loop — state persists and decays; not a one-shot mood reset. |
| **Silence & initiative** | Hear from your companion during quiet stretches of work or study. | **Reflection + urgency + ASE** — background monologue and urgency build up; **breaks the silence** when thresholds are met, not a dumb timer. |
| **Memory & cognition** | Bring earlier experiences and topics into later conversations. | **Fact extraction + vector retrieval + daily summaries** — pipelines are **built in** and aligned with prompt segments and retrieval policy. |
| **Persona growth** | Let shared memories help shape the character. | **Persona Evolution**: accumulated memories gradually reshape the persona. A *core anchor* guides evolution toward preserving the original traits; full changelog + one-click rollback built in. |
| **World context** | Talk about the time, surroundings, or what is on screen. | **Time / lunar / solar terms and weather** can be injected. Optional **VLM** adds screen context for replies and proactive speech. |
| **Companion tools** | Look things up, keep todos, and set reminders as you chat. | **Todos, timers, web search** (`/todo`, `/timer`, `/search`) live in the chat flow — remember, nudge, look things up. |
| **Multi-persona sessions** | Bring characters with different personalities into one conversation. | **Group chat** — multiple personas in one session, streamed output, per-character attribution. |
| **Data & sovereignty** | Keep your own conversations and persona state, and choose your model provider. | **Local-first** for logs and state on disks you control; **AGPL** — no platform custody of your persona and history. Inference/embeddings follow *your* provider choice. |

*For technical depth, see [Features](#features) below.*

## ❌ What this is not

- **Tools work within explicit permissions.** Optional Harness tasks can research, revisit original chats, and perform multiple file/code steps in a character workspace; reflection can also initiate tasks when enabled. Desktop control and browser automation are not included. See [Features](#features).
- **Character companionship is the focus.** Emotion and affinity shape how each character responds, giving conversations during breaks from work or study their own personality; looking things up, keeping todos, and setting reminders are part of that companionship.
- **Not a plug-and-play cloud app.** You supply the API keys or local model. Python environment or Docker required.

<a id="quick-start"></a>

## Quick start

> **Note:** Pre-built desktop installers are **not** published on GitHub Releases — use **source** or **Docker** below.

### Option 1: Run from source

**Requirements**

- **Python 3.12 recommended** (source-install test baseline; heavy optional AI packages are not guaranteed on 3.14/3.15)
- Node.js 18+ (Electron desktop only)
- An LLM API — Gemini / OpenAI / Ollama / any OpenAI-compatible endpoint

**Recommended: download the v0.12.0 source package**

Go to [v0.12.0 Release](https://github.com/Shikigami-Lab/Shikigami-Protocol/releases/tag/v0.12.0) and download the tested **`source.zip`** attachment. **`manifest.json`** is optional, for checking download integrity. Extract the ZIP and run the platform commands below from the extracted directory.

**Or clone `dev` for the latest development source**

```bash
git clone --branch dev https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
```

If you already have a `dev` checkout, continue with the startup steps below from the project root. To use `main` instead, replace `--branch dev` with `--branch main` in the clone command.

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

---

### Option 2: Docker (server / NAS)

```bash
git clone --branch main https://github.com/Shikigami-Lab/Shikigami-Protocol.git
cd Shikigami-Protocol
cp -n .env.example .env
cp -n config/app.yaml.example config/app.yaml
# Edit llm_presets/default_llm in config/app.yaml and keys in .env on the host
docker compose up -d
# open http://localhost:7788
```

This block uses macOS/Linux shell syntax and preserves existing configuration. In PowerShell use `Copy-Item .env.example .env` and `Copy-Item config/app.yaml.example config/app.yaml`, or CMD `copy` equivalents, **only for files that do not yet exist**.

`data/`, `profiles/`, `models/`, `Voices/`, `config/` are mounted as volumes. `.env` is mounted read-only: edit its keys on the host. This starts the **main application and Web UI**; the supplied image has no Docker CLI and Compose does not mount a Docker socket, so it does **not** enable Harness. Use the host source setup for Harness; see [first-run setup](docs/SETUP_FIRST_RUN.en.md). Uncomment `deploy.resources` in `docker-compose.yml` for GPU support (requires nvidia-container-toolkit).

---

### API keys

For source installs, open **Settings → Models**, save a preset with its provider, model ID, API key and base URL (for a local model, use its running OpenAI-compatible endpoint), then select it for chat. Or edit `llm_presets` / `default_llm` in `config/app.yaml` and the matching key in `.env`, e.g. preset `Gemini` → `GEMINI_API_KEY`. Basic chat requires neither Docker nor Harness when running from source.

**Docker:** configure both `llm_presets` / `default_llm` in the host `config/app.yaml` and keys in the host `.env`. Copy `config/app.yaml.example` only if `config/app.yaml` is missing. Creating or saving a preset in the UI also writes `.env`; its read-only mount can fail the whole save. Use host files for preset changes, then run `docker compose restart shikigami`.

### Pick a persona

In v0.12.0, open `Luna` or `Mochi` in **Settings → Profiles**. On `dev`, open **Settings → Profile settings** and click the profile selector at the top to find the character. In either version, check **Load to chat**, then select the character in the left sidebar to chat.

### Enable tools (optional)

AI tools, optional capabilities and reflection-initiated tasks are **off by default**. Harness additionally requires a running **Linux-container Docker engine** and the image build in [first-run setup](docs/SETUP_FIRST_RUN.en.md). Choose **Settings → Models → Tool execution model**. On `dev`, open **Settings → Tool access**, select **Defaults** at the top and enable AI tools and the permissions you need. Select a character there to inherit, enable or disable each permission. In v0.12.0, use **Settings → Tools** and **Profiles → Tools**. Check the local runtime status and test the model connection separately before trying a small task.

### Upgrading and compatibility

- **Back up before upgrading** — Stop the app and all tool tasks. Back up the corresponding old source code, `.env`, and the complete `config/`, `profiles/` (including workspaces), `data/`, `Voices/`, and `models/` directories. Keep these files when updating, reinstall dependencies, and rebuild the Harness image if you use it. Older Docker containers may store `/app/data` internally. Copy it out before recreating them. See the [upgrade steps for v0.11.0 users](docs/SETUP_FIRST_RUN.en.md#upgrading-from-v0110).
- If you use a desktop pet, also back up the imported models and settings in `desktop-pet/` under Electron’s user data directory. To roll back, restore the matching source, dependencies and data together.
- **Custom memory prompts on `dev`** — The app ignores `extraction_prompt` and `day_summary_prompt` under each persona’s `memory_config` when loading and removes them on save. There is no automatic migration. Back up your profiles first, then manually merge any instructions you want to keep into **Settings → Memory → Defaults → Global memory prompts**. All personas share these prompts. You can still choose the memory model and frequency separately for each persona.

### FAQ

> For complex issues see the [full setup guide](docs/SETUP_FIRST_RUN.en.md).

- **Blank page or can't connect on :7788** — the backend may still be starting; check the terminal output and refresh once the service is ready. If it still fails, look for the specific error.
- **Invalid API key / no response** — the variable name in `.env` must match the preset name in `config/app.yaml` (e.g. preset `Gemini` → variable `GEMINI_API_KEY`).
- **Memory not extracting** — On `dev`, enable memory in **Settings → Memory → Defaults**, then select the character at the top to check the fact-extraction model and extraction frequency. Test the saved preset under **Models**. In v0.12.0, the page is called **Memory settings**. Extraction runs after the configured number of conversation turns and does not require ChromaDB. For optional semantic retrieval, install `chromadb` via **Settings → First steps**, configure embeddings, then enable vectors on the memory page.
- **No TTS audio** — `edge_tts` (default) requires an internet connection; local engines (KokoroTTS / GPT-SoVITS) need separate installation and configuration via First steps.
- **Electron crashes or won't start on Windows** — run `init.bat` first. If it reports an invalid or outdated `.venv`, close the app, back up or rename that environment (e.g. `.venv-old`), then rerun `init.bat` to create a new one; keep the old environment for rollback.
- **Server / NAS deployment** — use the Docker option for the Web UI. Preserve the mounted data and configuration when upgrading; copy any legacy container-only `/app/data` out before recreating it.

<a id="features"></a>

## Features

![Shikigami Protocol Core Architecture (Whiteboard Style)](assets/readme/shikigami_architecture_excalidraw.png)

### 🧠 Memory System (Soul)

![Shikigami Protocol Memory System: fact extraction, vector retrieval, and weight decay](assets/readme/memory-demo.png)

- **Long-term facts** — Rolling summaries carry long conversations forward. A language model separately extracts facts into JSON. On `dev`, a shared experience can keep its start and end dates.
- **Vector Retrieval**: Optional ChromaDB semantic retrieval can be combined with BM25 keyword search to find extracted facts relevant to the current conversation.
- **Sources and review** — Open **Memory content** in the sidebar to search or edit a memory, review revisions and check linked messages against the original chat.
- **Reflections** (`dev`) — In **Settings → Memory**, select a profile at the top and turn on **Include reflections in memory extraction**. The app saves the character’s thoughts locally and sends them to the memory model separately labeled as reflections.
- **Daily summaries and memory review**:
  - **Personal Journals**: When enabled, daily summaries use the character's persona and that day's conversation on the configured memory schedule (example: 00:05). This is separate from background reflection.
  - **Optional Curation**: Preview proposed memory changes and review, archive or restore records; scheduled curation has its own switch and cadence. Daily summaries do not automatically merge all facts.
  - **Expiration and Recall**: Expired plans leave recall; keyword and optional vector indexes follow memory changes. Archiving keeps records available for review rather than treating weight decay as deletion.

### ❤️ Emotion & Affinity (Bones)

![Shikigami Protocol Emotion & Affinity: energy, emotion layers, and relationship tiers](assets/readme/emotion-affinity.png)

- **Emotion Engine**: Real-time state machine affecting tone and TTS sentiment.
- **Energy System**:
  - **Social Burnout**: AI gets tired; conversations drain energy.
  - **Rest & Recovery**: Energy restores slowly while the backend is running and you take a break from chatting.
- **Relationship Tiers**: 8 tiers from *Stranger* to *Eternal Bond*, unlocking deeper dialogue.

### 💭 Autonomous Drive (Will)

![Shikigami Protocol Autonomous Drive: inner reflection state and proactive message](assets/readme/autonomous-demo.png)

Reflection and proactive speech are disabled in the example config. Once enabled, they need the backend to keep running while you are away or quiet; stopping the service stops these background activities too.

- **Background Reflection**:
  - **Inner Monologue**: AI thinks and daydreams while you are quiet.
  - **Social Urge**: Decides how much they *want* to talk based on their own thoughts.
- **Proactive Engagement (ASE)**:
  - **Breaking Silence**: Reaches out when they have a thought or you've been gone too long.
  - **Living Presence**: They tease, share ideas, or check in — no longer just a static box.

### 👁️ Visual & Context Awareness

They live in your world, not in a vacuum.

- **Spatiotemporal Resonance**:
  - Feels the 3 AM quiet or a busy Monday morning.
  - Knows your weather, the change of seasons, and Chinese lunar solar terms.
  - Remembers your special dates — anniversaries, birthdays, custom milestones — and weaves them into conversation naturally.
- **Shared Vision (VLM)**:
  - **Images and screenshots** — On `dev`, native Gemini vision lets your companion see images you upload or screenshots you share.
  - **Screen awareness** — You can optionally enable screen awareness to give your companion visual context from your screen. When using cloud-based vision, the relevant images are sent to the cloud service.

### 🔧 Companion Tools

Not a corporate bot. A life partner who actually cares.

- **Shared Commitments**:
  - **Natural Reminders**: Set `/todo` or `/timer` casually in chat.
  - **Friendly Nudges**: Reminds you within the conversation, not via system alerts.
- **Seamless Knowledge**:
  - **Live Search**: Use `/search` to pull web data directly into the chat.
  - **Stay Focused**: Never tab out; information flows naturally into the chat.

- **Character tasks and workspaces** — With Harness enabled in a direct chat, ask for research with sources, original messages or help with files and code. The chat model decides whether to delegate to the tool execution model and uses the results to write its reply. On `dev`, open **Workspace** from the sidebar to preview and download files, check **To-dos & plans** and **Reminders**, or review **Tasks**. **Stop** leaves completed actions in place. **Continue** starts a new run using previous records. Harness is disabled in group chats.
- **Reminders and reports**: Dated reminders persist across restarts. Configure a per-character daily report in **Reminders → Daily report**; it runs at server-local time while the backend is running and the character is loaded.

See [Harness setup and permission details](integrations/deepseek-harness/README.md).

### 🎙️ Voice (TTS & STT)

- **Voice input** — On `dev`, set up SenseVoice and enable **Server-side speech recognition** under **Settings → Voice → Defaults → Speech-to-Text**. Choose whether to edit the transcript first or send it immediately.
- **Voice conversations** — In **Conversation**, use **Test input and output** to check recognition and playback without sending a chat message. The test requires Silero VAD and microphone access in a secure context. For live speech detection, enable auto-stop too. You can allow speech to interrupt playback or use basic recording without live detection. Continuous conversation keeps the microphone open.
- **Character voices** — In **Settings → Voice**, select a profile at the top to inherit the default engine or choose another and preview the saved voice. Edge TTS requires an internet connection. KokoroTTS, GPT-SoVITS and Qwen3-TTS need separate setup.
- **GPT-SoVITS** — With a compatible API v2 service, choose **Streaming · Balanced** or **Streaming · Fast**. If playback breaks up, switch to **Complete audio**. Optional FP16 applies only to the local Windows CUDA bundle. Stop the voice server and restart it from **First steps** to apply the change.

### 🌱 Persona Evolution

The character that comes back a month later is not the same one you met on day one — and that is by design.

- **Memory-driven reconstruction**: every N conversation turns, the AI reviews `base_prompt` + `style_constraint` against accumulated facts and affinity state. No manual editing required.
- **Conservative by design**: at most 0–2 changes per round, each backed by evidence that holds across conversations; a round with too little evidence is skipped instead of forcing a change. Every 3rd evolution (configurable, 0 = off) rebuilds on the original persona and keeps only changes with lasting evidence. Original section headings are preserved, and a persona that grows past its length cap gets compressed.
- **Core anchor**: a set of traits to preserve (e.g. *"hides warmth behind distance; never admits she cares first"*) included in each rewrite prompt to guide the changes and help retain the character's original personality.
- **Original preserved**: the user-authored original is kept read-only, always visible. Evolution writes to a parallel `persona_evolved` field; the original is untouched.
- **Full audit trail**: per-run changelog with change summary, rationale, and one-click rollback to any prior version.
- **User in control**: evolution can be disabled per-persona; the evolved version is manually editable; the core anchor is editable and re-extractable at any time.

### 🎭 Persona System & Community Compatibility

- **SillyTavern import** — `.json` (V1 flat / V2 `chara_card_v2`) and `.png` (tEXt chunk).
- **Lorebook** — keyword-triggered world entries inject lore, setting facts, or scenario rules into the prompt at the right moment. Per-entry modes: `keyword`, `constant`, or `inherit`.
- **AI persona autofill** — generates emotion descriptions, reflection prompts, and core anchor from `base_prompt` in one click.
- **Group chat** — multiple personas in one session, streamed with per-character attribution.
- **Commands** — Available commands include `/fact`, `/recall`, `/memory`, `/search`, `/todo`, `/timer`, `/topic`, and `/help`. Use `/topic [recall|life|self|random]` to ask your companion to bring up a new topic.

### Core config (`config/app.yaml`)

Defaults below follow the repository's `config/app.yaml.example`; your runtime configuration can be adjusted.

| Field | Default | Notes |
|---|---|---|
| `default_llm` | `"Gemini"` | Key under `llm_presets` (e.g. model `gemini-3-flash-preview` in `config/app.yaml.example`) |
| `default_tts` | `"edge_tts"` | TTS backend |
| `engines.emotion.enabled` | `true` | Emotion engine |
| `engines.affinity.enabled` | `true` | Affinity engine |
| `reflection.enabled` | `false` | Needs secondary model |
| `ase.enabled` | `false` | Proactive speech |
| `memory.enabled` | `true` | Long-term memory |
| `memory.vector_enabled` | `false` | Install the optional `chromadb` dependency, then set to `true` to enable retrieval |

### Repository layout

```
shikigami-protocol/
├── server.py              # FastAPI entry point
├── main.js                # Electron main process
├── init.bat / init.sh
├── launch.bat / launch.sh
├── Dockerfile / docker-compose.yml
├── config/app.yaml
├── src/                   # api, core, engines, memory, prompt, tts, tools
├── static/                # Vue 3 SPA frontend
├── profiles/              # example_luna.json, example_mochi.json (+ _en variants)
└── docs/                  # GETTING_STARTED.*, SETUP_FIRST_RUN.*, profile_prompts.*
```

To author your own persona, use `profiles/example_luna.json` or `profiles/example_mochi.json` as a template. Full field reference: [profile_prompts.en.md](docs/profile_prompts.en.md).

<a id="documentation"></a>

## Documentation

| Doc | Purpose |
|---|---|
| [GETTING_STARTED.en.md](docs/GETTING_STARTED.en.md) / [.zh.md](docs/GETTING_STARTED.zh.md) | **Start here** |
| [ARCHITECTURE_REFERENCE.en.md](docs/ARCHITECTURE_REFERENCE.en.md) / [.zh.md](docs/ARCHITECTURE_REFERENCE.zh.md) | Architecture & module boundaries |
| [SETUP_FIRST_RUN.en.md](docs/SETUP_FIRST_RUN.en.md) / [.zh.md](docs/SETUP_FIRST_RUN.zh.md) | Install, init, Docker, troubleshooting |
| [profile_prompts.en.md](docs/profile_prompts.en.md) / [.zh.md](docs/profile_prompts.zh.md) | Persona JSON field reference |
| [desktop-models.md](docs/desktop-models.md) | Desktop pet model formats, imports and Cubism Core setup |

When the app is running, open `/docs-viewer.html?doc=GETTING_STARTED.en.md` directly in the UI.

<a id="discussions"></a>

## 💬 Community & Discussions

Need help, or want to share your custom persona? Join our community:

- [🗣️ GitHub Discussions](https://github.com/Shikigami-Lab/Shikigami-Protocol/discussions) (**Recommended** for Q&A and general chat)
- [🐛 GitHub Issues](https://github.com/Shikigami-Lab/Shikigami-Protocol/issues) (For bug reports and feature requests only)

<a id="license-community"></a>

## License & community

This repository is licensed under [**AGPL-3.0**](LICENSE).

- **Local / self-hosted use**: free to use, modify, and redistribute under AGPL terms.
- **Network service / SaaS**: if you offer the modified program over a network, you must comply with AGPL source-offer obligations.
- **Contributing**: PRs welcome — demo GIFs/screenshots, translations, bug reports (OS + Python version + logs). Read [CONTRIBUTING.md](CONTRIBUTING.md) first and sign off each commit with `git commit -s` per [DCO 1.1](DCO.md).
- **Security**: Report vulnerabilities privately; see [SECURITY.md](SECURITY.md).

*This section is a summary, not legal advice; the [LICENSE](LICENSE) and [DCO](DCO.md) texts prevail.*

---

<div align="center">

Runs locally — chat data is persisted on your device; when you configure a cloud model, the relevant prompt and chat context are sent to that provider. This is an open-source tool, not a hosted AI service; output depends on your configured third-party models. Use must comply with applicable laws and each provider's terms of service. Associated costs and consequences are the user's own responsibility.

</div>
