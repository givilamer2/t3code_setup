#!/opt/ntnu-vpn/venv/bin/python
"""Lean headless split-tunnel NTNU VPN (Cisco AnyConnect + Entra ID SAML via CDP + vpn-slice)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
import websockets

VPN_HOST = "vpn.ntnu.no"
AC_VERSION = "5.1.0"
USER_AGENT = f"AnyConnect Linux_64 {AC_VERSION}"
OPENCONNECT_BIN = "/usr/sbin/openconnect"
VPN_SLICE_BIN = "/opt/ntnu-vpn/venv/bin/vpn-slice"
CHROMIUM_BIN = "/usr/bin/chromium-headless-shell"
GNUTLS_TLS12_CFG = "/opt/ntnu-vpn/gnutls-tls12.cfg"
PID_FILE = Path("/run/ntnu-vpn.pid")
LOG_FILE = Path("/var/log/ntnu-vpn.log")
TUN_IFACE = "tun-ntnu"
DEFAULT_ROUTES = [
    "129.241.0.0/16",
    "%129.241.78.0/24",
    "llm.hpc.ntnu.no",
]
PROFILE_DIR = Path.home() / ".config" / "ntnu-vpn" / "browser-profile"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_pid() -> int | None:
    try:
        try:
            raw = PID_FILE.read_text().strip()
        except PermissionError:
            r = subprocess.run(["sudo", "cat", str(PID_FILE)], capture_output=True, text=True, check=False)
            raw = r.stdout.strip() if r.returncode == 0 else ""
        if not raw:
            return None
        pid = int(raw)
        return pid if _pid_alive(pid) else None
    except Exception:
        return None


def _ensure_inbound_pbr() -> None:
    """Ensure inbound replies on primary NIC bypass VPN routes (prevents asymmetric SSH drops from NTNU IPs)."""
    r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, check=False)
    parts = r.stdout.strip().splitlines()[0].split() if r.stdout.strip() else []
    gw = dev = src = None
    for i, tok in enumerate(parts):
        if tok == "via" and i + 1 < len(parts):
            gw = parts[i + 1]
        elif tok == "dev" and i + 1 < len(parts):
            dev = parts[i + 1]
        elif tok == "src" and i + 1 < len(parts):
            src = parts[i + 1]
    if not (gw and dev and src):
        return
    subprocess.run(
        [
            "sudo",
            "sysctl",
            "-q",
            "-w",
            "net.ipv4.conf.all.rp_filter=2",
            "net.ipv4.conf.default.rp_filter=2",
            f"net.ipv4.conf.{dev}.rp_filter=2",
        ],
        check=False,
    )
    subprocess.run(["sudo", "ip", "route", "replace", gw, "dev", dev, "scope", "link", "src", src, "table", "100"], check=False)
    subprocess.run(["sudo", "ip", "route", "replace", "default", "via", gw, "dev", dev, "table", "100"], check=False)
    subprocess.run(["sudo", "ip", "rule", "del", "from", f"{src}/32", "table", "100"], stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["sudo", "ip", "rule", "add", "from", f"{src}/32", "table", "100", "priority", "100"], check=False)


def _cisco_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "X-Transcend-Version": "1",
            "X-Aggregate-Auth": "1",
            "X-Support-HTTP-Auth": "true",
            "Content-Type": "application/x-www-form-urlencoded",
        }
    )
    return s


def _xml_init(url: str, no_cert: bool = False) -> bytes:
    root = ET.Element("config-auth", {"client": "vpn", "type": "init", "aggregate-auth-version": "2"})
    ET.SubElement(root, "version", {"who": "vpn"}).text = AC_VERSION
    ET.SubElement(root, "device-id").text = "linux-64"
    ET.SubElement(root, "group-access").text = url
    caps = ET.SubElement(root, "capabilities")
    ET.SubElement(caps, "auth-method").text = "single-sign-on-v2"
    if no_cert:
        ET.SubElement(root, "client-cert-fail")
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def _xml_finish(opaque_el: ET.Element, sso_token: str) -> bytes:
    root = ET.Element("config-auth", {"client": "vpn", "type": "auth-reply", "aggregate-auth-version": "2"})
    ET.SubElement(root, "version", {"who": "vpn"}).text = AC_VERSION
    ET.SubElement(root, "device-id", {"computer-name": socket.gethostname()}).text = "linux-64"
    ET.SubElement(root, "session-token")
    ET.SubElement(root, "session-id")
    root.append(opaque_el)
    auth = ET.SubElement(root, "auth")
    ET.SubElement(auth, "sso-token").text = sso_token
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def _start_cisco_saml(server: str = VPN_HOST) -> tuple[requests.Session, str, dict]:
    session = _cisco_session()
    probe_url = f"https://{server}/"
    r0 = session.post(probe_url, data=_xml_init(probe_url), allow_redirects=False, timeout=15)
    gw_url = urllib.parse.urljoin(probe_url, r0.headers["Location"]) if r0.status_code in (301, 302, 303, 307, 308) and r0.headers.get("Location") else probe_url

    resp = session.post(gw_url, data=_xml_init(gw_url), timeout=15)
    resp.raise_for_status()
    xml = ET.fromstring(resp.content)
    if xml.find(".//client-cert-request") is not None:
        resp = session.post(gw_url, data=_xml_init(gw_url, no_cert=True), timeout=15)
        resp.raise_for_status()
        xml = ET.fromstring(resp.content)

    err = xml.findtext(".//error")
    if err:
        raise RuntimeError(f"Cisco gateway returned error: {err}")
    auth = xml.find("auth")
    opaque = xml.find("opaque")
    if auth is None or opaque is None:
        raise RuntimeError(f"Unexpected Cisco auth-init XML: {resp.text[:300]}")
    login_url = auth.findtext("sso-v2-login")
    if not login_url:
        raise RuntimeError(f"Missing sso-v2-login in Cisco response: {resp.text[:300]}")
    info = {
        "login_url": login_url,
        "login_final_url": auth.findtext("sso-v2-login-final") or "",
        "token_cookie_name": auth.findtext("sso-v2-token-cookie-name") or "acSamlv2Token",
        "opaque": opaque,
    }
    return session, gw_url, info


def _complete_cisco_saml(session: requests.Session, gw_url: str, info: dict, sso_token: str) -> str:
    resp = session.post(gw_url, data=_xml_finish(info["opaque"], sso_token), timeout=15)
    resp.raise_for_status()
    xml = ET.fromstring(resp.content)
    tok = xml.findtext("session-token")
    if not tok:
        raise RuntimeError(f"Cisco auth-reply failed: {resp.text[:300]}")
    return tok


def _load_creds(args) -> tuple[str | None, str | None]:
    username = args.user or os.environ.get("NTNU_VPN_USER")
    password = os.environ.get("NTNU_VPN_PASSWORD")
    if args.creds_file:
        p = Path(args.creds_file)
        data = json.loads(p.read_text(encoding="utf-8"))
        username = username or data.get("username")
        password = password or data.get("password")
        if args.delete_creds_file:
            p.unlink(missing_ok=True)
    if args.password_file:
        p = Path(args.password_file)
        password = p.read_text(encoding="utf-8").strip()
        if args.delete_creds_file:
            p.unlink(missing_ok=True)
    return username, password


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CDP:
    def __init__(self, ws):
        self.ws = ws
        self.seq = 0

    async def call(self, method: str, params: dict | None = None) -> dict:
        self.seq += 1
        mid = self.seq
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})

    async def eval(self, expr: str):
        res = await self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        return res.get("result", {}).get("value")


async def _cdp_authenticate(
    info: dict,
    username: str | None,
    password: str | None,
    totp_file: str | None,
    timeout_sec: int = 180,
    debug: bool = False,
    probe_only: bool = False,
) -> str:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PROFILE_DIR.parent, 0o700)
    os.chmod(PROFILE_DIR, 0o700)

    port = _free_port()
    proc = subprocess.Popen(
        [
            CHROMIUM_BIN,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            f"--user-data-dir={PROFILE_DIR}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ws_url = None
        for _ in range(50):
            try:
                targets = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=1).json()
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)
        if not ws_url:
            raise RuntimeError("Timed out waiting for chromium-headless-shell DevTools endpoint")

        token_name = info["token_cookie_name"]
        login_url = info["login_url"]

        async with websockets.connect(ws_url, max_size=8_000_000) as ws:
            cdp = _CDP(ws)
            await cdp.call("Page.enable")
            await cdp.call("Network.enable")
            await cdp.call(
                "Network.setUserAgentOverride",
                {
                    "userAgent": (
                        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
                    )
                },
            )
            print(f"[ntnu-vpn] Opening SAML login at {urllib.parse.urlparse(login_url).netloc} ...", flush=True)
            await cdp.call("Page.navigate", {"url": login_url})

            if probe_only:
                await asyncio.sleep(3)
                snap = await cdp.eval(
                    "({url: location.href, title: document.title, inputs: Array.from(document.querySelectorAll('input')).filter(e => e.offsetWidth||e.offsetHeight).map(e => ({type:e.type,name:e.name,id:e.id}))})"
                )
                print(f"[probe] {json.dumps(snap)}", flush=True)
                return ""

            filled_user = False
            filled_pass = False
            filled_totp = False
            shown_display_sign: str | None = None
            notified_push = False
            notified_totp_wait = False
            kmsi_clicked = False
            last_state: str | None = None

            js_inspect = """(() => {
                const vis = (sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return null;
                    const s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || !(el.offsetWidth || el.offsetHeight)) return null;
                    return el;
                };
                const firstVis = (sels) => { for (const s of sels) { const e = vis(s); if (e) return {sel: s, text: (e.innerText || e.value || '').trim()}; } return null; };
                const body = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 240);
                return {
                    url: location.href,
                    title: document.title,
                    body,
                    err: firstVis(['#usernameError', '#passwordError', '#idDiv_SAOTCC_ErrorMsg_OTC', '#idDiv_SAOTCS_ErrorMsg', '#idDiv_SAOTCAS_ErrorMsg', '.alert-error']),
                    user: firstVis(["input[name='loginfmt']", "input#i0116", "input#username", "input[type='email']"]),
                    passwd: firstVis(["input[name='passwd']", "input#i0118", "input#password", "input[type='password']"]),
                    sign: firstVis(['#idRichContext_DisplaySign', "[data-testid='displaySign']", '.displaySign']),
                    otc: firstVis(["input#idTxtBx_SAOTCC_OTC", "input[name='otc']", "input[name='totp']"]),
                    kmsi: firstVis(['#KmsiDescription', '#idBtn_Back']),
                };
            })()"""

            async def fill_and_submit(sel: str, value: str, click_submit: bool = True):
                await cdp.eval(
                    f"""(() => {{
                        const el = document.querySelector({json.dumps(sel)});
                        if (!el) return false;
                        el.focus();
                        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                        setter.call(el, {json.dumps(value)});
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        return true;
                    }})()"""
                )
                if click_submit:
                    await asyncio.sleep(0.3)
                    await cdp.eval(
                        """(() => {
                            for (const s of ['input#idSubmit_SAOTCC_Continue', 'input#idSIButton9', "button[type='submit']", "input[type='submit']"]) {
                                const b = document.querySelector(s);
                                if (b && (b.offsetWidth || b.offsetHeight)) { b.click(); return true; }
                            }
                            return false;
                        })()"""
                    )

            deadline = time.time() + timeout_sec
            while time.time() < deadline:
                cookies = (await cdp.call("Network.getAllCookies")).get("cookies", [])
                for c in cookies:
                    if c.get("name") == token_name and c.get("value"):
                        print("[ntnu-vpn] SAML authentication succeeded!", flush=True)
                        return c["value"]

                st = await cdp.eval(js_inspect) or {}
                cur_url = st.get("url", "")
                body_snip = st.get("body", "")
                u_key = f"{urllib.parse.urlparse(cur_url).netloc}{urllib.parse.urlparse(cur_url).path} | {body_snip[:140]}"
                if u_key != last_state and cur_url != "about:blank":
                    last_state = u_key
                    print(f"[ntnu-vpn] State: {u_key}", flush=True)
                if debug:
                    print(f"[debug] url={cur_url[:100]} title={st.get('title')!r}", flush=True)

                if st.get("err") and st["err"].get("text"):
                    raise RuntimeError(f"Login error from identity provider: {st['err']['text']}")

                # Account picker tile for remembered session
                if username:
                    norm_u = username if "@" in username else f"{username}@ntnu.no"
                    clicked_tile = await cdp.eval(
                        f"""(() => {{
                            const t = document.querySelector("div[data-test-id=" + {json.dumps(norm_u)} + "]");
                            if (t && (t.offsetWidth || t.offsetHeight)) {{ t.click(); return true; }}
                            return false;
                        }})()"""
                    )
                    if clicked_tile:
                        print(f"[ntnu-vpn] Selecting remembered account {norm_u} ...", flush=True)
                        await asyncio.sleep(1.5)
                        continue

                if not filled_user and st.get("user"):
                    if not username:
                        username = input("NTNU email (e.g. username@ntnu.no): ").strip()
                    if "@" not in username:
                        username = f"{username}@ntnu.no"
                    print(f"[ntnu-vpn] Entering account {username} ...", flush=True)
                    click_next = (not st.get("passwd")) or ("login.microsoftonline.com" in cur_url)
                    await fill_and_submit(st["user"]["sel"], username, click_submit=click_next)
                    filled_user = True
                    await asyncio.sleep(1.5)
                    continue

                if not filled_pass and st.get("passwd"):
                    if not password:
                        password = getpass.getpass("NTNU password: ")
                    print("[ntnu-vpn] Submitting password ...", flush=True)
                    await fill_and_submit(st["passwd"]["sel"], password, click_submit=True)
                    filled_pass = True
                    await asyncio.sleep(2.0)
                    continue

                if st.get("sign") and st["sign"].get("text"):
                    num = st["sign"]["text"]
                    if num != shown_display_sign:
                        shown_display_sign = num
                        print("", flush=True)
                        print("=======================================================", flush=True)
                        print(f"  MICROSOFT AUTHENTICATOR NUMBER MATCHING CODE:  {num}", flush=True)
                        print("  Open Outlook mobile / Microsoft Authenticator on your phone and enter it.", flush=True)
                        print("=======================================================", flush=True)
                        print("", flush=True)
                    await asyncio.sleep(1.0)
                    continue

                if not notified_push and not shown_display_sign and ("approve sign" in body_snip.lower() or "authenticator" in body_snip.lower()):
                    notified_push = True
                    print("[ntnu-vpn] Approve the sign-in request in Outlook / Microsoft Authenticator ...", flush=True)
                    await asyncio.sleep(1.0)
                    continue

                if not filled_totp and st.get("otc"):
                    code = None
                    if totp_file:
                        tp = Path(totp_file)
                        if tp.exists() and tp.read_text(encoding="utf-8").strip():
                            code = tp.read_text(encoding="utf-8").strip()
                            tp.unlink(missing_ok=True)
                        elif not sys.stdin.isatty():
                            if not notified_totp_wait:
                                notified_totp_wait = True
                                print(f"[ntnu-vpn] WAITING_FOR_TOTP_FILE: {totp_file}", flush=True)
                            await asyncio.sleep(1.0)
                            continue
                    if not code:
                        code = input("Enter 6-digit MFA/TOTP code: ").strip()
                    await fill_and_submit(st["otc"]["sel"], code, click_submit=True)
                    filled_totp = True
                    await asyncio.sleep(1.5)
                    continue

                if not kmsi_clicked and (st.get("kmsi") or "stay signed in" in body_snip.lower() or "forbli pålogget" in body_snip.lower()):
                    print("[ntnu-vpn] Confirming 'Stay signed in' for faster reconnects ...", flush=True)
                    await cdp.eval(
                        """(() => {
                            const c = document.querySelector('input#KmsiCheckboxField');
                            if (c && !c.checked) c.click();
                            const b = document.querySelector('input#idSIButton9, button#idSIButton9');
                            if (b) b.click();
                        })()"""
                    )
                    kmsi_clicked = True
                    await asyncio.sleep(1.5)
                    continue

                await asyncio.sleep(1.0)

            raise TimeoutError(f"Timed out after {timeout_sec}s waiting for SAML token '{token_name}'. Last state: {last_state}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _authenticate_manual(info: dict) -> str:
    print(f"\nOpen this URL in your browser and complete NTNU login:\n  {info['login_url']}\n", flush=True)
    print(f"After landing on {info['login_final_url']}, copy cookie '{info['token_cookie_name']}' from DevTools.", flush=True)
    tok = getpass.getpass(f"Paste {info['token_cookie_name']} cookie value: ").strip()
    if not tok:
        raise RuntimeError("No SSO token provided.")
    return tok


def _check_llm_reachability() -> tuple[bool, str]:
    try:
        r = subprocess.run(
            ["curl", "-sS", "-o", "/dev/null", "-w", "HTTP %{http_code}", "--max-time", "5", "https://llm.hpc.ntnu.no/"],
            capture_output=True,
            text=True,
            check=False,
        )
        out = (r.stdout or r.stderr).strip()
        return (r.returncode == 0 and out.startswith("HTTP ") and not out.startswith("HTTP 000")), out
    except Exception as exc:
        return False, str(exc)


def _launch_openconnect(gw_url: str, session_token: str, vpn_slice_cmd: str, force_tls12: bool) -> tuple[int, str]:
    env_prefix = [f"GNUTLS_SYSTEM_PRIORITY_FILE={GNUTLS_TLS12_CFG}"] if force_tls12 else []
    oc_args = [
        OPENCONNECT_BIN,
        "--protocol=anyconnect",
        f"--useragent={USER_AGENT}",
        f"--interface={TUN_IFACE}",
        "--cookie-on-stdin",
        "--background",
        f"--pid-file={PID_FILE}",
        f"--script={vpn_slice_cmd}",
        gw_url,
    ]
    cmd = ["sudo", *env_prefix, "sh", "-c", f'exec "$@" > "{LOG_FILE}" 2>&1', "--", *oc_args]
    r = subprocess.run(cmd, input=f"{session_token}\n", text=True, timeout=30, check=False)
    log_txt = ""
    if LOG_FILE.exists():
        log_txt = subprocess.run(["sudo", "cat", str(LOG_FILE)], capture_output=True, text=True, check=False).stdout
    return r.returncode, log_txt


def cmd_up(args) -> int:
    existing = _read_pid()
    if existing:
        print(f"[ntnu-vpn] Already running (PID {existing}). Run `ntnu-vpn status` or `ntnu-vpn down`.", flush=True)
        return 0

    session, gw_url, info = _start_cisco_saml(args.server)
    if args.manual:
        sso_token = _authenticate_manual(info)
    else:
        username, password = _load_creds(args)
        sso_token = asyncio.run(
            _cdp_authenticate(info, username=username, password=password, totp_file=args.totp_file, timeout_sec=args.timeout, debug=args.debug)
        )

    session_token = _complete_cisco_saml(session, gw_url, info, sso_token)
    print(f"[ntnu-vpn] Gateway authorized ({gw_url}). Launching split-tunnel OpenConnect ...", flush=True)

    routes = list(DEFAULT_ROUTES) + (args.extra_route or [])
    vpn_slice_cmd = " ".join([VPN_SLICE_BIN, "-K", "--no-ns-hosts", *routes])

    _ensure_inbound_pbr()
    rc, log_txt = _launch_openconnect(gw_url, session_token, vpn_slice_cmd, force_tls12=args.tls12)
    if rc != 0 and not args.tls12 and any(k in log_txt for k in ("TLS", "GnuTLS", "SSL")):
        print("[ntnu-vpn] Retrying OpenConnect with GnuTLS TLS 1.2 fallback ...", flush=True)
        rc, log_txt = _launch_openconnect(gw_url, session_token, vpn_slice_cmd, force_tls12=True)
    if rc != 0:
        print("[ntnu-vpn] OpenConnect failed to start:", file=sys.stderr, flush=True)
        print(log_txt, file=sys.stderr, flush=True)
        return rc
    subprocess.run(["sudo", "chmod", "644", str(PID_FILE)], check=False)

    for _ in range(15):
        r = subprocess.run(["ip", "addr", "show", "dev", TUN_IFACE], capture_output=True, text=True)
        if r.returncode == 0 and "inet " in r.stdout:
            break
        time.sleep(0.5)
    return cmd_status(args)


def cmd_probe(args) -> int:
    _session, gw_url, info = _start_cisco_saml(args.server)
    print(f"[probe] Gateway={gw_url} cookie={info['token_cookie_name']}", flush=True)
    asyncio.run(_cdp_authenticate(info, None, None, None, probe_only=True))
    return 0


def cmd_down(_args) -> int:
    pid = _read_pid()
    if not pid:
        print("[ntnu-vpn] Not running.", flush=True)
        subprocess.run(["sudo", "rm", "-f", str(PID_FILE)], check=False)
        return 0
    print(f"[ntnu-vpn] Stopping OpenConnect (PID {pid}) ...", flush=True)
    subprocess.run(["sudo", "kill", "-INT", str(pid)], check=False)
    for _ in range(20):
        if not _pid_alive(pid):
            break
        time.sleep(0.3)
    if _pid_alive(pid):
        subprocess.run(["sudo", "kill", "-TERM", str(pid)], check=False)
    subprocess.run(["sudo", "rm", "-f", str(PID_FILE)], check=False)
    print("[ntnu-vpn] Disconnected.", flush=True)
    return 0


def cmd_status(_args) -> int:
    pid = _read_pid()
    if not pid:
        print("NTNU VPN: disconnected", flush=True)
        return 1
    print(f"NTNU VPN: connected (PID {pid})", flush=True)
    r_ip = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", TUN_IFACE], capture_output=True, text=True)
    if r_ip.returncode == 0 and r_ip.stdout.strip():
        print(f"Interface: {r_ip.stdout.strip()}", flush=True)
    r_rt = subprocess.run(["ip", "route", "show", "dev", TUN_IFACE], capture_output=True, text=True)
    if r_rt.returncode == 0 and r_rt.stdout.strip():
        print("Split-tunnel routes:", flush=True)
        for line in r_rt.stdout.strip().splitlines():
            print(f"  {line}", flush=True)
    r_def = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True)
    print(f"Default route (unchanged): {r_def.stdout.strip()}", flush=True)
    ok, detail = _check_llm_reachability()
    print(f"NTNU IDUN HPC (https://llm.hpc.ntnu.no/): {'REACHABLE' if ok else 'UNREACHABLE'} ({detail})", flush=True)
    return 0


def cmd_logs(args) -> int:
    if not LOG_FILE.exists():
        print("(no log file yet)", flush=True)
        return 0
    subprocess.run(["sudo", "tail", "-n", str(args.lines), str(LOG_FILE)], check=False)
    return 0


def cmd_reset_profile(_args) -> int:
    if PROFILE_DIR.exists():
        import shutil
        shutil.rmtree(PROFILE_DIR)
        print(f"[ntnu-vpn] Removed saved browser profile at {PROFILE_DIR}", flush=True)
    else:
        print("[ntnu-vpn] No saved browser profile found.", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="ntnu-vpn", description="Lean headless split-tunnel NTNU VPN.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("up", help="Authenticate via NTNU SAML SSO and start split-tunnel VPN in background")
    p_up.add_argument("--server", default=VPN_HOST)
    p_up.add_argument("-u", "--user")
    p_up.add_argument("--creds-file")
    p_up.add_argument("--password-file")
    p_up.add_argument("--delete-creds-file", action="store_true")
    p_up.add_argument("--totp-file")
    p_up.add_argument("--manual", action="store_true")
    p_up.add_argument("--tls12", action="store_true")
    p_up.add_argument("--extra-route", action="append")
    p_up.add_argument("--timeout", type=int, default=180)
    p_up.add_argument("--debug", action="store_true")
    p_up.set_defaults(func=cmd_up)

    p_probe = sub.add_parser("probe", help="Smoke-test headless Chromium CDP against NTNU SAML login page")
    p_probe.add_argument("--server", default=VPN_HOST)
    p_probe.set_defaults(func=cmd_probe)

    sub.add_parser("down", help="Disconnect NTNU VPN cleanly").set_defaults(func=cmd_down)
    sub.add_parser("status", help="Check VPN status, routes, and NTNU IDUN HPC reachability").set_defaults(func=cmd_status)
    p_logs = sub.add_parser("logs", help="Show OpenConnect logs")
    p_logs.add_argument("-n", "--lines", type=int, default=50)
    p_logs.set_defaults(func=cmd_logs)
    sub.add_parser("reset-profile", help="Clear saved Chromium SSO session cookies").set_defaults(func=cmd_reset_profile)

    args = parser.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n[ntnu-vpn] Cancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[ntnu-vpn] Error: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
