# Atlas Chat

A local AI chat app for Windows. It runs on your own PC, with your own models. Nothing goes to a cloud unless you set it up that way.

I built it because I wanted one app that does the things I actually use: chat with bots, give them tools, and keep my own documents next to the chat.

**Status: pre-release.** I test it on my own PC. It works for me. It might not work for you yet. Read "What is tested" below before you trust any part of it.

## Quickstart: set up your own server

Atlas Chat has no shared server. The model server, your chats and your settings all live on your PC. You set up your own once.

This runs the app in your browser from source. It needs no installer and no extra Python packages.

**Get four things first** (none are included):

1. [Python 3.12](https://www.python.org/downloads/) and [Git](https://git-scm.com/download/win).
2. [llama-swap](https://github.com/mostlygeek/llama-swap/releases): it starts and stops your models. Download the Windows zip and unpack it.
3. [llama.cpp](https://github.com/ggml-org/llama.cpp/releases): it runs a model (`llama-server.exe`). Download the Windows zip for your graphics card, or the CPU one.
4. At least one model file ending in `.gguf`, for example from [Hugging Face](https://huggingface.co/models?library=gguf). Start with a small one.

**Then get the code:**

```powershell
git clone https://github.com/noprivacynofreedom/ASM-V0.git
```

```powershell
cd ASM-V0\atlas-rust-desktop\src-tauri\resources\atlas
```

**Run the setup script.** It asks where your three files are, writes your server config, and saves your settings:

```powershell
python setup_my_server.py
```

When it finishes, it prints the commands to start your model server (first PowerShell window) and the app (second window). Run them, open <http://127.0.0.1:8090>, and pick your model in the **MODEL** box. The starter bots show **NO MODEL** until you do this.

It also saves those commands as `start-model-server.ps1` and `start-atlas.ps1` in your data folder. If Windows blocks scripts, copy the commands into PowerShell instead.

To stop, press `Ctrl+C` in each window.

**Already run a llama-swap on this PC?** The script finds it and uses it.

### Optional services

These are all off until you add your own account. There is nothing of mine to connect to.

- Cloud models: put your own provider API key in your environment or in Atlas settings.
- RunPod: enter your own Pod ID.
- Sign-in features: they need your own Firebase project.

## Troubleshooting

| Problem | What to do |
|---|---|
| A bot shows **NO MODEL**, or a model is marked **[MISSING]** | Pick a model from the **MODEL** box. The starter bots ask for model names that your server may not have. |
| None of your local models are in the **MODEL** box | Check that your model server window is still open: <http://127.0.0.1:8080/v1/models> (use your port). |
| `WinError 10048` when you start the app | The port is already in use, often by a second copy of Atlas. Close it, or run the setup script again and pick another port. |
| Your chats are gone after a restart | You started the app without the `ATLAS_DATA_DIR` line, or with a different folder. Nothing was deleted: use `start-atlas.ps1` or set the same folder. |
| Change a port or add a model | Run `python setup_my_server.py` again. It asks before it replaces a file. |
| Where is `settings.json`? | In your data folder. The default is `%LOCALAPPDATA%\atlas-chat-data`. |
| `ModuleNotFoundError` for `compute_peers`, `context_engine`, `ctx_sync`, `swarm_run`, `dev_cycle` or `headless_dev` | Your copy is old or incomplete. Get the latest code with `git pull`. |
| `/swarm` says it is not included | That is expected. See "What this public build leaves out". |
| Library search mentions `requirements-knowledge.txt` | Keyword search still works. The extra packages are only needed for embedding search and some file types. |
| Cloud models show **KEY READY** | Atlas found API keys in your environment or settings. If you pick a cloud model, your chat is sent to that provider. |

## Screenshots

Atlas Node tab: hardware and model benchmark. The gateway part on this tab does not work yet.

![Atlas Node tab](docs/screenshots/atlas-node.png)

<details>
<summary>More screenshots</summary>

MCP integrations: live server check, the tools each server offers, and a manual test box.

![MCP integrations](docs/screenshots/mcp-integrations.png)

Skills library: your own skills, or add one from a URL.

![Skills library](docs/screenshots/skills-library.png)

The llama-swap tab: the models it manages. This is the llama-swap dashboard, embedded in the app.

![llama-swap models](docs/screenshots/llama-swap-models.png)

</details>

## What it does

- **Bots.** Each bot has its own model, settings and chats. Make your own or edit the starter ones.
- **Local models.** It talks to [llama-swap](https://github.com/mostlygeek/llama-swap), which starts and stops llama.cpp models for you.
- **Memory.** Save facts with `/remember`. This public build adds the newest ones to each chat.
- **Knowledge library.** Import your own documents. A bot with the library switched on gets matching passages.
- **Skills.** Reusable prompt add-ons that you switch on per bot.
- **MCP tools.** Bots can use MCP servers. The tool loop is bounded, and every tool call is logged.
- **Team run.** Several bots plan, build and review one goal.
- **Voice input.** Dictation into the message box.
- **Operations page.** The llama-swap dashboard inside the app. It uses port `8091`.

## What this public build leaves out

Six modules from my private version are replaced by small stand-ins, so the app starts without them:

- `/swarm` and swarm runs.
- Compute sharing with a second PC.
- Chat compaction and automatic context window detection. Memory is simpler than in my private version.
- Shared project notes (SYNC).
- Night dev (headless development) and the development cycle.

Some buttons for these are still on screen. They do not work here.

## Add any MCP server

You do not have to wait for me to build an integration. Atlas can use any standard MCP server that runs as a local program (stdio). That covers most servers in the public MCP lists.

1. Click **PLUGINS** in the top bar.
2. Click **+ ADD PLUGIN**.
3. Fill in the form:
   - **PLUGIN / SERVER NAME**: any short name, for example `filesystem`.
   - **EXECUTABLE / COMMAND**: the program. On Windows, write `npx.cmd`, not `npx`. Atlas starts the program without a shell, so it does not find `.cmd` files by itself. `uvx`, `python` and `node` work as they are.
   - **ARGUMENTS // JSON ARRAY**: the rest of the command line, as a JSON list.
   - **WORKING DIRECTORY**: leave `{project}`, or give a folder.
   - **ENVIRONMENT // JSON OBJECT**: API keys and other settings the server needs, for example `{"GITHUB_TOKEN": "..."}`. Atlas stores them in `settings.json` on your PC. The plugin list shows only the key names.
4. Click **SAVE PLUGIN**.
5. Click **MCP** in the top bar (MCP Monitor), then click **CHECK SERVERS**. A working server shows as online, with its tools.

Examples:

| Server | Command | Arguments |
|---|---|---|
| Files in one folder | `npx.cmd` | `["-y", "@modelcontextprotocol/server-filesystem", "{workspace}"]` |
| Fetch web pages | `uvx` | `["mcp-server-fetch"]` |
| A remote server with a URL | `npx.cmd` | `["-y", "mcp-remote", "https://example.com/mcp"]` |

`{workspace}` is the Workspace folder you set in Settings. `{project}` is the Atlas app folder. `{python}` is the Python that ships with Atlas.

Atlas has no URL field. Remote MCP servers (HTTP or SSE) go through a small local bridge such as `mcp-remote`, as in the last example.

An MCP server can read files, run programs and use the network. Only add servers you trust. Each tool call is logged in MCP Monitor.

## Swarm core (closed source)

The swarm orchestration, the coding swarm workers, the dev engine, context management and compute-peer routing are not in this repo. They are closed source. [core-files.txt](core-files.txt) lists the private files. The six `.py` stand-ins in the server folder are public code written for this repo.

## What is tested

All on Windows with Python 3.12.

- The setup script, then a real llama-swap and llama.cpp with a small model on CPU, then one chat through the app. This used test ports, not the default ones.
- In the browser against a fake model server: chat, memory, library passages, the `/swarm` message, a team run, voice settings, and the Operations page (with a real llama-swap).
- Voice dictation with a microphone is **not** tested.
- Backend tests: `python -m unittest discover -s ../../../validation-tests -p "test_*.py"` from the server folder. 985 tests ran: 53 are skipped (most need the closed modules) and 1 failed on my PC because its DNS answers made-up host names.
- The desktop app and installer build from this tree. I have **not** installed or launched them.
- Linux and macOS are not tested.

## Desktop app (optional)

You need Windows, Git, Node.js, Rust (MSVC toolchain), the Visual Studio C++ Build Tools, and WebView2. The built app uses the Python installed on your PC.

```powershell
cd ASM-V0\atlas-rust-desktop
```

```powershell
npm install
```

```powershell
npm run tauri build
```

The installer is written to `src-tauri\target\release\bundle\nsis`. If the build stops with `LNK1104`, your folder path is too long: set `$env:CARGO_TARGET_DIR` to a short folder and build again.

Before you open the app, point it at your own model server:

```powershell
python src-tauri\resources\atlas\setup_my_server.py --desktop
```

The desktop app uses port `8090` and keeps its data in `%LOCALAPPDATA%\atlas-chat\data\app`.

## Where things are

| Path | What |
|---|---|
| `atlas-rust-desktop/` | Tauri + Rust shell and the React frame |
| `atlas-rust-desktop/src-tauri/resources/atlas/` | Python backend and chat UI. This is what the installer ships |
| `validation-tests/`, `tests/` | Tests |
| `docs/` | Notes |
| `settings.example.json` | Example settings. Copy to `settings.json` in your data folder and edit |

## What is not in this repo

- The private modules. See "Swarm core" above.
- The paid gateway and control plane. The gateway fields in the Atlas Node tab do nothing without them. You do not need them to run Atlas.

## Licence

MIT, from 2026-11-15. See [LICENSE](LICENSE).

The first 2 commits (2026-11-10) were published under Apache-2.0. Code from those commits stays under Apache-2.0. See [NOTICE](NOTICE).
