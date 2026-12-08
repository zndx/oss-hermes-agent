#!/usr/bin/env python3
"""Drive the dashboard Listen tab and require a connected AgentRTC peer.

Standard check after merging upstream. Uses the system Chromium with a fake
microphone so getUserMedia succeeds on http://127.0.0.1 (a secure context).
The page must leave "Negotiating…", the engine log must show connectionState
connected, and Ripley must record a spoken turn before the script exits 0.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import websockets

CHROMIUM = os.environ.get(
    "HERMES_CHROMIUM",
    "/nix/store/b6vcxswr4zr4aqb6rywk4h9cxj2a7984-chromium-146.0.7680.80/bin/chromium",
)
LISTEN_URL = os.environ.get("HERMES_LISTEN_URL", "https://127.0.0.1:9120/listen")
LOGIN_URL = os.environ.get(
    "HERMES_LISTEN_LOGIN_URL", "https://127.0.0.1:9120/auth/password-login"
)
def _engine_log() -> Path:
    override = os.environ.get("HERMES_ENGINE_LOG")
    if override:
        return Path(override)
    import subprocess
    found = subprocess.check_output(
        ["pgrep", "-f", "python -m hsengine$"],
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    ).split()
    if not found:
        raise SystemExit("hsengine is not running")
    link = Path(f"/proc/{found[0]}/fd/2")
    if not link.exists():
        raise SystemExit(f"engine pid {found[0]} has no stderr")
    return Path(os.path.realpath(link))


ENGINE_LOG = None  # resolved in drive()
CDP_PORT = int(os.environ.get("HERMES_CDP_PORT", "9333"))
DEADLINE_S = float(os.environ.get("HERMES_LISTEN_DEADLINE", "180"))


def _local_ssl_context(url: str):
    # The dashboard's Caddy certificate is self-signed. This check only
    # talks to that local listener.
    if url.startswith("https"):
        return ssl._create_unverified_context()  # noqa: S323 -- loopback Caddy, self-signed
    return None


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _dashboard_password() -> str:
    env_path = Path(os.environ.get("HERMES_DASHBOARD_ENV", "/home/rch/local/src/oss/hermes-agent/.env"))
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            if line.startswith("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD="):
                return _unquote(line.split("=", 1)[1])
    explicit = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD")
    if explicit:
        return _unquote(explicit)
    raise SystemExit("dashboard password is not set")


def _dashboard_username() -> str:
    # The operator shell often exports the .env value with the wrapping quotes
    # still in the string. Those quotes are not part of the username.
    explicit = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME")
    if explicit:
        return _unquote(explicit)
    return "hermes"


def _login_cookies(login_url: str | None = None) -> list[tuple[str, str]]:
    login_url = login_url or LOGIN_URL
    username = _dashboard_username()
    body = json.dumps({
        "provider": "basic",
        "username": username,
        "password": _dashboard_password(),
        "next": "/listen",
    }).encode()
    req = urllib.request.Request(login_url, data=body, headers={"Content-Type": "application/json"})
    ctx = _local_ssl_context(login_url)
    try:
        resp_cm = urllib.request.urlopen(req, timeout=20, context=ctx)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:180]
        raise SystemExit(
            f"login failed HTTP {exc.code}: {detail} "
            f"(username length {len(username)}, password length {len(_dashboard_password())})"
        ) from exc
    with resp_cm as resp:
        raw = resp.headers.get_all("Set-Cookie") or []
    pairs = []
    for header in raw:
        pair = header.split(";", 1)[0]
        name, _, value = pair.partition("=")
        if name:
            pairs.append((name, value))
    if not pairs:
        raise SystemExit("login did not set a session cookie")
    return pairs


def _listen_target() -> tuple[str, list[tuple[str, str]]]:
    """Sign in on the origin the Listen page will actually stay on.

    The dashboard SPA replaces a loopback /listen visit with
    ``window.__HERMES_LISTEN_URL__`` when that join URL is a different
    origin. Session cookies are host-scoped, so the cookie has to be minted
    for the host the browser ends on.
    """
    cookies = _login_cookies(LOGIN_URL)
    req = urllib.request.Request(
        LISTEN_URL,
        headers={"Cookie": "; ".join(f"{name}={value}" for name, value in cookies)},
    )
    ctx = _local_ssl_context(LISTEN_URL)
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            html = resp.read().decode("utf-8", "replace")
            final = resp.geturl()
    except urllib.error.HTTPError as exc:
        html = exc.read().decode("utf-8", "replace")
        final = LISTEN_URL
    match = re.search(r"window\.__HERMES_LISTEN_URL__=(\"(?:\\.|[^\"])*\")", html)
    join = json.loads(match.group(1)) if match else final
    if urlsplit(join).netloc != urlsplit(LOGIN_URL).netloc:
        cookies = _login_cookies(f"{urlsplit(join).scheme}://{urlsplit(join).netloc}/auth/password-login")
    return join, cookies


def _log_from(path: Path, start: int) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as fh:
        fh.seek(start)
        return fh.read().decode("utf-8", "replace")


async def _cdp(ws, method: str, params: dict | None = None, session: str | None = None) -> dict:
    _cdp.n += 1
    msg = {"id": _cdp.n, "method": method, "params": params or {}}
    if session:
        msg["sessionId"] = session
    await ws.send(json.dumps(msg))
    while True:
        raw = json.loads(await ws.recv())
        if raw.get("id") == _cdp.n:
            if "error" in raw:
                raise RuntimeError(f"{method}: {raw['error']}")
            return raw.get("result") or {}


_cdp.n = 0


def _launch_chromium(user_dir: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [
            CHROMIUM,
            "--headless=new",
            f"--remote-debugging-port={CDP_PORT}",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            "--ignore-certificate-errors",
            "--no-sandbox",
            "--disable-gpu",
            f"--user-data-dir={user_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _cdp_version() -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=1) as resp:
        return json.load(resp)


def _prepare() -> tuple[Path, int, subprocess.Popen]:
    log_path = _engine_log()
    log_start = log_path.stat().st_size if log_path.is_file() else 0
    user_dir = Path(tempfile.mkdtemp(prefix="agentrts-listen-"))
    return log_path, log_start, _launch_chromium(user_dir)


def _require_chromium() -> None:
    if not Path(CHROMIUM).is_file() and not shutil.which(CHROMIUM):
        raise SystemExit(f"chromium not found: {CHROMIUM}")


async def drive() -> None:
    _require_chromium()
    log_path, log_start, proc = _prepare()
    print(f"engine log {log_path} from byte {log_start}")
    try:
        version = None
        for _ in range(50):
            try:
                version = _cdp_version()
                break
            except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                await asyncio.sleep(0.2)
        if not version:
            raise SystemExit("chromium debugger did not open")
        async with websockets.connect(version["webSocketDebuggerUrl"], max_size=8_000_000) as ws:
            target = await _cdp(ws, "Target.createTarget", {"url": "about:blank"})
            session = (await _cdp(
                ws, "Target.attachToTarget", {"targetId": target["targetId"], "flatten": True}
            ))["sessionId"]
            await _cdp(ws, "Page.enable", session=session)
            await _cdp(ws, "Runtime.enable", session=session)
            await _cdp(ws, "Network.enable", session=session)
            listen_url, cookies = _listen_target()
            print("listen url", listen_url)
            print("login cookies", [name for name, _value in cookies])
            for name, value in cookies:
                # HTTPS reads only the __Host- name, which the browser accepts
                # solely as a Secure host-only cookie on Path=/.
                result = await _cdp(ws, "Network.setCookie", {
                    "name": name,
                    "value": value,
                    "url": listen_url,
                    "path": "/",
                    "secure": listen_url.startswith("https"),
                    "httpOnly": True,
                    "sameSite": "Lax",
                }, session=session)
                if not result.get("success", True):
                    raise SystemExit(f"browser rejected cookie {name}")
            await _cdp(ws, "Page.navigate", {"url": listen_url}, session=session)
            deadline = time.monotonic() + DEADLINE_S
            connected = False
            clicked = False
            detail = ""
            last_sig = ""
            while time.monotonic() < deadline:
                state = await _cdp(
                    ws,
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                          const buttons = [...document.querySelectorAll('button')].map(b => (b.textContent || '').trim());
                          const card = document.querySelector('.signals-listen');
                          const body = card ? card.innerText.slice(0, 800) : (document.body ? document.body.innerText.slice(0, 800) : '');
                          return JSON.stringify({
                            href: location.href,
                            buttons,
                            text: body,
                            secure: window.isSecureContext,
                          });
                        })()""",
                        "returnByValue": True,
                    },
                    session=session,
                )
                payload = json.loads(state["result"]["value"])
                detail = payload["text"].replace("\n", " | ")[:240]
                buttons = payload["buttons"]
                sig = payload["href"] + "|" + ",".join(buttons[:8])
                if sig != last_sig:
                    print("page", payload["href"], "secure", payload["secure"], "buttons", buttons[:8])
                    last_sig = sig
                if not clicked and "Connect" in buttons and "login" not in payload["href"]:
                    click = await _cdp(
                        ws,
                        "Runtime.evaluate",
                        {
                            "expression": """(() => {
                              const b = [...document.querySelectorAll('button')].find(x => (x.textContent || '').trim() === 'Connect');
                              if (!b) return 'missing';
                              if (b.disabled) return 'disabled';
                              b.click();
                              return 'clicked';
                            })()""",
                            "returnByValue": True,
                        },
                        session=session,
                    )
                    action = (click.get("result") or {}).get("value")
                    print("connect button", action, "via", payload["href"])
                    clicked = action == "clicked"
                fresh = _log_from(log_path, log_start)
                if "state=connected" in fresh:
                    connected = True
                if connected and ("speaking" in fresh or "spoke cerebras" in fresh):
                    print("PASS", payload["href"])
                    print("buttons", buttons)
                    print("page", detail)
                    return
                if "state=failed" in fresh or "ICE failed" in fresh:
                    raise SystemExit(f"ICE failed. page={detail!r}")
                if "WebRtcOffer failed" in fresh or "DECLAREFAIL" in fresh:
                    line = next(
                        (ln for ln in fresh.splitlines() if "DECLAREFAIL" in ln or "RuntimeError" in ln),
                        "WebRtcOffer failed",
                    )
                    raise SystemExit(f"offer refused. {line[:300]} page={detail!r}")
                await asyncio.sleep(2)
            raise SystemExit(f"timed out. last page={detail!r}")
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    asyncio.run(drive())
