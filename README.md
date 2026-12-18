# koreader-t3

`t3code.koplugin` is a native e-ink KOReader plugin paired with a zero-dependency Python REST bridge that turns any KOReader device (Kindle, Kobo, PocketBook, or Android) into a lightweight client for [T3 Code](https://t3.codes). It lets you browse threads, read clean e-ink–styled Markdown with live agent status, expandable tool activity, and clickable cross-thread links, and reply or start new conversations from a full-screen compose view. The bridge runs locally alongside your T3 Code server over LAN or Tailscale using the `t3` CLI and read-only SQLite state—no browser, no cloud relay, and no extra dependencies required.

---

## Features

- **Native e-ink UI:** Built with KOReader's own widgets (`Menu`, `TextViewer`, `InputDialog`, `ButtonDialog`)—crisp high-contrast rendering, zero browser bloat, and automatic Wi-Fi wake via `NetworkMgr`.
- **Clean Markdown rendering:** Renders headings, bold/italic, inline code, fenced code blocks, tables, lists, blockquotes, and file links using MuPDF HTML + KOReader's bundled `NotoSans` and `DroidSansMono` fonts.
- **Live agent status & expandable activity:** Running threads surface their current step (`Cmd`, `Edit`, `Search`, `Agent`, `Thought`, etc.) and elapsed time right in the thread list and in a top `WORKING` banner. Tap `[+ Show activity]` / `[+ Work: ...]` (or long-press **Refresh**) to expand or collapse step-by-step tool logs.
- **Clickable cross-thread links:** `t3-thread://...` and `https://app.t3.codes/threads/...` links inside agent replies open the linked thread directly on your e-reader.
- **Full-screen compose dialog:** Reply to existing threads or start new ones with a multi-line compose box sized to fill the entire screen above KOReader's virtual keyboard.
- **Project filtering & ordering:** Filter threads by workspace project, switch between newest-first and oldest-first reading order, and configure message history limits.
- **Zero-dependency bridge:** `bridge.py` uses only the Python 3 standard library, talks to `t3` over CLI and opens `statev2.sqlite` strictly read-only (`mode=ro`), with optional Bearer token authentication.

---

## Architecture

```text
┌──────────────────────────────┐        HTTP + JSON        ┌──────────────────────────────┐
│   E-Reader running KOReader  │ ◄──── LAN / Tailscale ──► │    bridge.py (Python stdlib) │
│                              │                           │                              │
│  t3code.koplugin/main.lua    │                           │  • t3 CLI (list/show/send)   │
│  • Thread list (Menu)        │                           │  • statev2.sqlite (read-only)│
│  • Reader (MuPDF HTML)       │                           │  • Markdown → e-ink HTML/CSS │
│  • Compose (InputDialog)     │                           │  • Optional Bearer auth      │
└──────────────────────────────┘                           └──────────────────────────────┘
```

All Markdown-to-HTML conversion and live activity aggregation happen on the host in `bridge.py`, keeping the e-reader fast and light on RAM/CPU.

---

## Requirements

- **Host machine:**
  - [T3 Code](https://t3.codes) installed with the `t3` CLI available (`t3 thread list|show|start|send`).
  - Python 3.10+ (standard library only—no `pip install` needed).
- **E-reader:**
  - Any device running [KOReader](https://koreader.rocks/) (tested on Kindle Paperwhite 11th Gen / PW5; works on Kobo, PocketBook, and Android).
  - Network reachability to the host over local Wi-Fi or Tailscale.

---

## Quick Start

### 1. Start the bridge on your T3 Code host

Clone this repository on the machine running T3 Code and launch `bridge.py`:

```bash
git clone https://github.com/JaredEzz/koreader-t3.git
cd koreader-t3
python3 bridge.py
```

By default, the bridge listens on `http://0.0.0.0:8198` and auto-detects `t3` in `PATH` (or `~/.local/bin/t3`) and T3 Code's data directory at `~/.t3/userdata`.

To require a shared secret token (recommended on shared Wi-Fi networks):

```bash
KOREADER_T3_TOKEN="pick-a-long-random-token" python3 bridge.py
```

Verify it is up from another terminal:

```bash
curl http://localhost:8198/healthz
# {"ok": true, "version": "1.0.0", "authRequired": false}
```

#### Run as a systemd service (optional)

An example unit file is included at [`contrib/koreader-t3.service`](contrib/koreader-t3.service). Edit `User`, `WorkingDirectory`, `ExecStart`, and optional environment variables, then enable it:

```bash
sudo cp contrib/koreader-t3.service /etc/systemd/system/koreader-t3.service
sudo systemctl daemon-reload
sudo systemctl enable --now koreader-t3.service
```

Make sure your host firewall allows TCP port `8198` from your LAN subnet or Tailscale interface only (do not expose port `8198` to the public internet).

---

### 2. Install `t3code.koplugin` on your e-reader

Copy the `t3code.koplugin/` directory into KOReader's `plugins/` folder:

| Platform | KOReader `plugins/` path |
|---|---|
| **Kindle** (jailbroken) | `/mnt/us/koreader/plugins/t3code.koplugin/` |
| **Kobo** | `/mnt/onboard/.adds/koreader/plugins/t3code.koplugin/` |
| **PocketBook** | `/mnt/ext1/applications/koreader/plugins/t3code.koplugin/` |
| **Android** | `/sdcard/koreader/plugins/t3code.koplugin/` |

Or, if your e-reader has SSH enabled, use the included helper script:

```bash
chmod +x scripts/install-ssh.sh
./scripts/install-ssh.sh kindle                             # Kindle default path
./scripts/install-ssh.sh root@192.168.1.42 /mnt/onboard/.adds/koreader/plugins  # Kobo
```

Restart KOReader completely so `PluginLoader` picks up the new plugin.

---

### 3. Configure in KOReader

1. Swipe down from the top of the screen and open **Tools → T3 Code** (works from both File Manager and inside a book).
2. On first launch, enter your bridge URL—for example `http://192.168.1.100:8198` (or your host's Tailscale IP).
3. If you set `KOREADER_T3_TOKEN`, open **Settings → Auth Token** (or tap **Auth Token** on the connection error dialog) and enter it.

Settings are stored in KOReader's settings directory (`settings/t3code.lua`).

---

## Controls & Navigation

### Thread List

Threads are sorted with running threads, pending requests, and pinned threads first, then by most recent activity:

| Prefix | Meaning |
|---|---|
| `[!]` | Thread has a pending approval / input / secret request in T3 Code |
| `[RUN]` | Agent is actively working (right column shows live elapsed time & current step) |
| `[ERR]` | Last run failed |
| `[*]` | Pinned thread |

- **Tap** a thread to open it.
- **Long-press** a thread for quick actions (**Open Thread** or **Quick Reply**).
- **+ New Thread** starts a new conversation in the active project filter (or your default project when set to `all`).

### Thread Reader

Bottom bar buttons:

| Button | Action |
|---|---|
| **Close** | Return to the thread list |
| **Oldest 1st / Newest 1st** | Toggle message order (saved across sessions) |
| **Refresh** | Fetch latest messages & live agent progress *(long-press to toggle expanded work activity)* |
| **Reply** | Open the full-screen compose dialog and send a follow-up prompt |

Inside the thread body:
- Tap **`[+ Show activity]`** or **`[+ Work: ...]`** to expand or collapse step-by-step tool logs.
- Tap any **`t3-thread://`** or **`app.t3.codes/threads/...`** link to jump straight into that thread.

---

## Configuration

### Bridge Environment Variables & CLI Flags

| Environment Variable | CLI Flag | Default | Description |
|---|---|---|---|
| `KOREADER_T3_HOST` | `--host` | `0.0.0.0` | Address to bind |
| `KOREADER_T3_PORT` | `--port` | `8198` | TCP port to listen on |
| `KOREADER_T3_TOKEN` | `--token` | *(none)* | Optional Bearer token required on all routes except `/healthz` |
| `T3_BIN` | `--t3-bin` | `t3` in `PATH` or `~/.local/bin/t3` | Path to the `t3` CLI executable |
| `T3_USERDATA` | — | `~/.t3/userdata` | Base directory containing `statev2.sqlite` and `settings.json` |
| `T3_DB` | `--t3-db` | `$T3_USERDATA/statev2.sqlite` | Path to T3 Code's SQLite database (opened read-only) |
| `T3_SETTINGS` | `--t3-settings` | `$T3_USERDATA/settings.json` | Path to T3 Code's settings file (used to resolve default favorite model) |
| `T3_DEFAULT_PROJECT` | `--default-project` | First active T3 project | Fallback workspace path when starting a new thread with filter = `all` |
| `KOREADER_T3_CLI_TIMEOUT` | — | `20` | Timeout in seconds for each `t3` CLI invocation |

### Plugin Settings (**Tools → T3 Code → Settings**)

- **Bridge URL:** Base URL of `bridge.py` (e.g. `http://192.168.1.100:8198`).
- **Auth Token:** Optional Bearer token matching `KOREADER_T3_TOKEN`.
- **Work Activity:** Default to `Compact` (1-line summary pills) or `Expanded` (full step logs).
- **Default Order:** `Newest first` (handy for reading latest replies immediately) or `Oldest first`.
- **Messages per thread:** Cycle between `15`, `25`, and `50`.

---

## REST API Reference

If you want to inspect the bridge with `curl` or build another thin client:

| Method & Path | Description |
|---|---|
| `GET /healthz` | Health check (`{"ok": true, "version": "...", "authRequired": ...}`) — unauthenticated |
| `GET /projects` | List active T3 Code workspaces + `defaultProject` |
| `GET /models` | List recently used `(provider, model)` pairs |
| `GET /threads?project=all&limit=40` | List active threads with live `workSummary` for running threads |
| `GET /threads/<id>?messages=25&order=newest&work=0` | Thread detail + `einkText`, `einkHtml`, `einkCss`, `activity`, `pendingRequests` |
| `POST /threads` | Start a new thread (`{"project": "...", "message": "...", "title": "...", "provider": "...", "model": "..."}`) |
| `POST /threads/<id>/send` | Send a reply to an existing thread (`{"message": "..."}`) |

---

## Security Notes

- **Keep it private:** `bridge.py` can start agent turns and read thread transcripts. Bind it only to a private LAN or Tailscale network, and restrict port `8198` with your host firewall.
- **Enable Bearer auth on shared Wi-Fi:** Set `KOREADER_T3_TOKEN` and configure the same token in the plugin's Settings.
- **Read-only DB access:** The bridge opens `statev2.sqlite` with SQLite `mode=ro` and delegates all mutations strictly through the official `t3` CLI.

---

## Troubleshooting

- **Cannot reach T3 bridge:** Confirm `bridge.py` is running (`curl http://<host-ip>:8198/healthz` from another device on the same Wi-Fi), check your host firewall for TCP `8198`, and verify the URL in **Settings → Bridge URL**.
- **Plugin doesn't appear under Tools:** Make sure the folder is named `t3code.koplugin` (containing `_meta.lua` and `main.lua`) directly inside KOReader's `plugins/` directory, then fully restart KOReader.
- **Updated plugin changes aren't taking effect:** KOReader loads Lua plugins once at startup—exit and relaunch KOReader after replacing `main.lua`.
- **Kindle opens KOReader rotated / taps are misaligned:** Check if Kindle's window manager locked landscape orientation (`lipc-get-prop com.lab126.winmgr orientationLock`). Resetting it to portrait (`lipc-set-prop com.lab126.winmgr orientationLock U`) fixes the framebuffer rotation before launching KOReader.
- **Starting a new thread fails:** Check `bridge.py`'s stderr logs. If your workspace has no default model configured in T3 Code, set a favorite model in T3 Code or pass `T3_DEFAULT_PROJECT` matching an existing T3 workspace.

---

<details>
<summary><strong>🤖 For AI Agents: Automated Setup & Deployment Guide</strong></summary>

If a user asked you to install or configure `koreader-t3` for them, follow this checklist directly. Ask the user only for missing environment specifics (device SSH target or USB mount, whether they want Bearer auth, and whether to configure a systemd service/firewall).

### 1. Inspect the Host Environment

```bash
which t3 || ls -l ~/.local/bin/t3
python3 --version          # requires 3.10+
ls -l ~/.t3/userdata/statev2.sqlite ~/.t3/userdata/settings.json
```

Verify the `t3` CLI works for the user who will run `bridge.py`:

```bash
t3 thread list --json | head -c 300
```

### 2. Start and Verify `bridge.py`

Run `bridge.py` as the user who owns `~/.t3/userdata`:

```bash
# Quick foreground test
python3 bridge.py --host 0.0.0.0 --port 8198

# Recommended on shared Wi-Fi: enable Bearer auth
export KOREADER_T3_TOKEN="$(openssl rand -hex 24)"
python3 bridge.py --host 0.0.0.0 --port 8198
```

Smoke-test locally:

```bash
curl -fsS http://127.0.0.1:8198/healthz
# Without token: {"ok": true, "version": "1.0.0", "authRequired": false}

# With token set:
curl -fsS -H "Authorization: Bearer $KOREADER_T3_TOKEN" http://127.0.0.1:8198/projects
curl -fsS -H "Authorization: Bearer $KOREADER_T3_TOKEN" "http://127.0.0.1:8198/threads?limit=5"
```

### 3. Persist the Service & Firewall (Linux / systemd)

1. Copy [`contrib/koreader-t3.service`](contrib/koreader-t3.service) to `/etc/systemd/system/koreader-t3.service` (or `~/.config/systemd/user/koreader-t3.service` for a user service).
2. Set `User`, `WorkingDirectory`, `ExecStart`, and (if needed) `T3_BIN`, `T3_USERDATA`, `T3_DEFAULT_PROJECT`, and `KOREADER_T3_TOKEN`.
3. Enable and start:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now koreader-t3.service
   sudo systemctl status koreader-t3.service --no-pager
   ```
4. Restrict TCP port `8198` in the host firewall (`ufw`, `nftables`, `iptables`, or NixOS `networking.firewall`) to the local LAN subnet and/or `tailscale0` only. Never expose port `8198` publicly.

### 4. Deploy `t3code.koplugin` to the E-Reader

- **Over SSH** (jailbroken Kindle / Kobo with SSH enabled):
  ```bash
  ./scripts/install-ssh.sh <ssh-host> [remote-koreader-plugins-dir]
  # Kindle default: /mnt/us/koreader/plugins
  # Kobo:           /mnt/onboard/.adds/koreader/plugins
  # PocketBook:     /mnt/ext1/applications/koreader/plugins
  ```
- **Over USB / ADB:** Copy the entire `t3code.koplugin/` folder (`_meta.lua` + `main.lua`) into `<koreader>/plugins/t3code.koplugin/`.
- **Pre-seed settings (optional):** To save the user typing the URL/token on an e-ink keyboard, write `<koreader>/settings/t3code.lua`:
  ```lua
  return {
      ["server_url"] = "http://<HOST_LAN_OR_TAILSCALE_IP>:8198",
      ["auth_token"] = "", -- or the KOREADER_T3_TOKEN value
      ["order"] = "newest",
      ["message_limit"] = 25,
      ["project_filter"] = "all",
      ["show_work"] = false,
  }
  ```
- **Verify on-device (if SSH is available):**
  ```bash
  # Example for Kindle (adjust path for Kobo/PocketBook)
  ssh <ssh-host> 'cd /mnt/us/koreader && ./luajit -e "assert(loadfile(\"plugins/t3code.koplugin/_meta.lua\")); assert(loadfile(\"plugins/t3code.koplugin/main.lua\")); print(\"OK\")"'
  ```
- Remind the user to **fully restart KOReader** so `PluginLoader` loads the plugin, then open **Tools → T3 Code**.

### 5. Key Implementation Notes (If Extending the Plugin)

- **MuPDF CSS injection:** KOReader's `TextViewer` (`text_format = "html"`) uses MuPDF, which ignores `<style>` tags inside `<body>`. Custom CSS must be passed via `viewer.box_widget:setContent(html, css, font_size)` so MuPDF receives it in `<head><style>`.
- **Cross-device font paths:** `bridge.py` emits `{{KOREADER_DIR}}` in `einkCss`, and `main.lua` substitutes it with `lfs.currentdir()` at runtime so bundled `NotoSans` and `DroidSansMono` resolve on Kindle, Kobo, PocketBook, and Android alike.
- **Custom link handling:** MuPDF normalizes unknown URI schemes (e.g. `t3://...`), so internal actions use fragment anchors (`#toggle-work`, `#t3-open/<thread-id>`), which MuPDF preserves verbatim in `html_link_tapped_callback`.
- **JSON safety:** Uses KOReader's `common/json.lua` (rather than `rapidjson`) to avoid `rapidjson.null` userdata truthiness bugs.
- **Kindle orientation quirk:** If a Kindle opens KOReader sideways with rotated touch coordinates, check `lipc-get-prop com.lab126.winmgr orientationLock` and reset with `lipc-set-prop com.lab126.winmgr orientationLock U`.

</details>

---

## License

[MIT](LICENSE)
