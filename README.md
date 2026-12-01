# t3code_setup

Lean Linux server setup for **T3 Code** (`0.1.13`) with **Antigravity**, **Pi** (NTNU IDUN HPC), **GitHub Copilot**, **T3 Connect**, GitHub SSH/HTTPS auth, and a headless split-tunnel **NTNU VPN** (`ntnu-vpn`).

See [`setup.md`](./setup.md) for the full step-by-step chatlog from setting up, debugging, slimming down, and backing up the VM.

## Reference Environment (`t3code`)

| Component | Version |
| --- | --- |
| OS | Debian GNU/Linux 13 (`trixie`), `aarch64` |
| T3 Code | `0.1.13` (`systemd` user service + T3 Connect) |
| Node.js / npm | `v22.23.5` / `10.9.9` |
| Pi (`@earendil-works/pi-coding-agent`) | `1.7.0` |
| Antigravity ACP | `1.5.20` (managed by T3 Code under `~/.t3/tools/antigravity-acp`) |
| GitHub Copilot CLI | `1.0.117` (managed by T3 Code under `~/.t3/tools/github-copilot-cli`, symlinked to `/usr/local/bin/copilot`) |
| Git / GitHub CLI / ripgrep | `2.47.3` / `2.46.0` / `14.1.1` |
| OpenConnect / Chromium Headless Shell | `9.12` / `156.0.8078.114` (`--no-install-recommends`) |

## Repository Structure

```text
.
├── configs/
│   ├── copilot/settings.json           # ~/.copilot/settings.json (plugins + storeTokenPlaintext for headless Linux)
│   ├── gemini/
│   │   ├── antigravity-cli-settings.json # ~/.gemini/antigravity-cli/settings.json
│   │   ├── config.json                 # ~/.gemini/config/config.json
│   │   └── settings.json               # ~/.gemini/settings.json
│   ├── pi/
│   │   ├── models.json.example         # Template for ~/.pi/agent/models.json (NTNU IDUN HPC models; fill apiKey)
│   │   └── settings.json               # ~/.pi/agent/settings.json
│   └── t3/
│       ├── keybindings.json            # ~/.t3/userdata/keybindings.json
│       └── settings.json               # ~/.t3/userdata/settings.json
├── ntnu-vpn/
│   ├── gnutls-tls12.cfg                # /opt/ntnu-vpn/gnutls-tls12.cfg (optional GnuTLS TLS 1.2 fallback)
│   ├── ntnu_vpn.py                     # /opt/ntnu-vpn/ntnu_vpn.py -> symlinked to /usr/local/bin/ntnu-vpn
│   └── requirements.txt                # Lean venv packages (~9.9 MB total): vpn-slice, requests, websockets
├── display/                            # T3 tactical board (agent-display LIVE/SYS/NEURAL/HQ themes, Telegram Mini App)
│   ├── lib/                            # T3 MCP snapshot + VM telemetry clients
│   ├── src/                            # Live theme sources and adapters
│   ├── server.mjs                      # 127.0.0.1:8787, /api/snapshot, token-gated Mini App
│   └── scripts/                        # build, init, tunnel, install-service
├── system/
│   ├── 99-no-recommends                # /etc/apt/apt.conf.d/99-no-recommends
│   ├── 99-ntnu-vpn-pbr.conf            # /etc/sysctl.d/99-ntnu-vpn-pbr.conf (loose RPF for split-tunnel SSH)
│   └── t3code.service                  # ~/.config/systemd/user/t3code.service
├── README.md
└── setup.md                            # Complete conversation log from the initial VM setup
```

## T3 tactical board (Telegram Mini App)

[`display/`](./display/README.md) runs the
[agent-display](https://github.com/cyberdaddyleo/agent-display) shell as a
read-only T3 tactical board on `127.0.0.1:8787`:

- **LIVE** — linked T3 environments, projects, threads, running/waiting/done states, pending requests, PR counts.
- **SYS** — live CPU, memory, disk, network, load, processes, and user services.
- **NEURAL** — the upstream three.js neural ring fed by real T3 projects and threads.
- **HQ** — the original 3D office scene with a live T3 projects/threads overlay.

`T` cycles `LIVE → SYS → NEURAL → HQ`; direct hashes are `#live`, `#sys`,
`#neural`, and `#hq`. The board is token-gated and can be exposed as a
Telegram Mini App through a Cloudflare tunnel.

```bash
cd display
npm run build                          # bundle into dist/index.html
node scripts/init.mjs                  # resolve T3 MCP env, write ~/.config/agent-display/env
bash scripts/install-service.sh        # agent-display, tunnel, and daily token-refresh units
```

The installer starts the board on `127.0.0.1:8787` and writes the public Mini
App URL to `~/.local/state/agent-display/public-url.json`. The board never
sends messages, approves requests, or changes T3 settings.

## Quick Reproduction Notes (Fresh Debian 13 / Ubuntu VM)

1. **Keep `apt` lean & install core packages**
   ```bash
   sudo cp system/99-no-recommends /etc/apt/apt.conf.d/99-no-recommends
   sudo apt-get update
   sudo apt-get install -y --no-install-recommends \
     git gh ripgrep unzip xz-utils ca-certificates \
     openconnect vpnc-scripts python3-venv chromium-headless-shell
   ```
2. **Install Node.js 22 LTS & Pi**
   - Install official `node-v22.x-linux-<arm64|x64>.tar.xz` into `/usr/local`.
   - `sudo npm install -g --ignore-scripts @earendil-works/pi-coding-agent`
   - Copy `configs/pi/models.json.example` to `~/.pi/agent/models.json` (`chmod 600`) and insert your NTNU IDUN HPC API key.
3. **Install T3 Code & enable T3 Connect service**
   - Install `t3` (`curl -fsSL https://t3.codes/install.sh | sh`), copy `configs/t3/settings.json` and `configs/t3/keybindings.json` to `~/.t3/userdata/`, then run `t3 up --connect`.
   - Enable linger so `t3code.service` persists without an active SSH session: `sudo loginctl enable-linger "$USER"`.
4. **Set up `ntnu-vpn` (headless split-tunnel NTNU VPN)**
   ```bash
   sudo mkdir -p /opt/ntnu-vpn && sudo chown "$USER:$USER" /opt/ntnu-vpn
   python3 -m venv /opt/ntnu-vpn/venv
   /opt/ntnu-vpn/venv/bin/pip install --no-cache-dir -r ntnu-vpn/requirements.txt
   cp ntnu-vpn/ntnu_vpn.py ntnu-vpn/gnutls-tls12.cfg /opt/ntnu-vpn/
   chmod 755 /opt/ntnu-vpn/ntnu_vpn.py
   sudo ln -sf /opt/ntnu-vpn/ntnu_vpn.py /usr/local/bin/ntnu-vpn
   sudo cp system/99-ntnu-vpn-pbr.conf /etc/sysctl.d/99-ntnu-vpn-pbr.conf
   sudo sysctl --system
   ```
   - `ntnu-vpn up` — Authenticates via Microsoft Entra ID SAML in headless Chromium (prints Outlook/Authenticator number matching code when prompted, reuses saved profile in `~/.config/ntnu-vpn/browser-profile`), configures source-based policy routing (`table 100`) so inbound SSH from NTNU IPs never drops, and routes only `129.241.0.0/16` (excluding `%129.241.78.0/24`) via `vpn-slice`.
   - `ntnu-vpn status` / `ntnu-vpn down` / `ntnu-vpn logs` / `ntnu-vpn probe`
5. **Interactive logins on a new machine**
   - **Antigravity**: Sign in via T3 Code UI (**Settings → Providers → Antigravity**).
   - **GitHub Copilot**: Copy `configs/copilot/settings.json` to `~/.copilot/settings.json` (`chmod 600`, keeps `storeTokenPlaintext: true` for headless Linux), symlink T3's managed `copilot` CLI, and run `copilot login --device-code`.
   - **GitHub (`gh` + SSH)**: Add GitHub host keys to `~/.ssh/known_hosts`, generate `~/.ssh/id_ed25519`, run `gh auth login -h github.com -p https -w --insecure-storage -s admin:public_key,repo,read:org,gist,workflow`, then `gh auth setup-git` and `gh ssh-key add ~/.ssh/id_ed25519.pub`.

## Security Notes

No secrets, OAuth tokens, SSH private keys, browser profiles, or API keys are committed to this repository. Real credentials live only on the VM (with `0700`/`0600` permissions) or in encrypted backups.
