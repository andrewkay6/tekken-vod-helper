"""A zero-external-dependency Chrome DevTools Protocol helper for the legacy-parity E2E suite.

The suite drives the real built frontend inside a real headless Chromium, so this module
owns the whole browser transport with the standard library only:

* :class:`Chrome` launches ``chromium`` with ``--headless=new --no-sandbox --disable-gpu
  --remote-debugging-port=0`` and a temporary ``--user-data-dir``, discovers the DevTools
  port from the ``DevToolsActivePort`` file, and keeps the process for clean teardown.
* :class:`WebSocket` is a minimal RFC-6455 client over ``socket``: the opening handshake,
  masked client frames, reassembly of fragmented server frames, ping/pong and close.
* :class:`CdpSession` speaks request/response CDP over that socket.
* :class:`Page` is what the tests touch: several tabs share one browser (and therefore one
  origin, cookie jar and ``BroadcastChannel``), and each tab offers navigation, JS
  evaluation, DOM-condition waiting, real keyboard and mouse input, and cookie reads.

Nothing here mocks anything in the browser: every event is a real CDP input event a page
cannot tell apart from an operator's.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse
from urllib.request import urlopen

#: How long one blocking CDP read may take before the suite calls it a hang.
CDP_TIMEOUT_SECONDS = 60.0


class CdpError(RuntimeError):
    """A DevTools transport, command or page-evaluation failure the tests should see."""


def find_chromium() -> str:
    """The Chromium binary the suite drives: ``TVH_CHROMIUM_BIN`` first, then PATH."""
    override = os.environ.get("TVH_CHROMIUM_BIN", "").strip()
    candidates = [override] if override else []
    candidates.extend(which for which in (shutil.which("chromium"), shutil.which("chromium-browser")) if which)
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise CdpError(
        "no Chromium binary found: set TVH_CHROMIUM_BIN or put chromium on PATH"
    )


# --------------------------------------------------------------------------- WebSocket


class WebSocket:
    """A minimal RFC-6455 client over the stdlib socket: everything CDP needs.

    Client frames are masked as the RFC requires; server frames are read whole, with
    continuation frames reassembled, pings answered with pongs, and a peer close raised
    as a :class:`CdpError` so a hung connection never stalls a test silently.
    """

    def __init__(self, host: str, port: int, path: str, timeout: float = CDP_TIMEOUT_SECONDS):
        self._timeout = timeout
        try:
            self._sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise CdpError(f"could not connect to DevTools at {host}:{port}: {exc}") from exc
        self._sock.settimeout(timeout)
        self._buffer = b""
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._send_raw(request.encode("ascii"))
        self._handshake()

    # ------------------------------------------------------------------ transport

    def _send_raw(self, data: bytes) -> None:
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise CdpError(f"DevTools WebSocket send failed: {exc}") from exc

    def _recv_raw(self, size: int) -> bytes:
        try:
            return self._sock.recv(size)
        except socket.timeout as exc:
            raise CdpError("timed out waiting for DevTools WebSocket data") from exc
        except OSError as exc:
            raise CdpError(f"DevTools WebSocket socket error: {exc}") from exc

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._recv_raw(max(65536, count - len(self._buffer)))
            if not chunk:
                raise CdpError("DevTools WebSocket closed mid-frame")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _handshake(self) -> None:
        while b"\r\n\r\n" not in self._buffer:
            chunk = self._recv_raw(4096)
            if not chunk:
                raise CdpError("DevTools WebSocket closed during the handshake")
            self._buffer += chunk
        head, _, rest = self._buffer.partition(b"\r\n\r\n")
        self._buffer = rest
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status_line:
            raise CdpError(f"DevTools WebSocket handshake refused: {status_line}")

    # ---------------------------------------------------------------------- frames

    def send_text(self, payload: str) -> None:
        data = payload.encode("utf-8")
        mask = secrets.token_bytes(4)
        header = bytearray([0x81])  # FIN + text opcode
        if len(data) < 126:
            header.append(0x80 | len(data))
        elif len(data) < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack(">H", len(data))
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", len(data))
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        self._send_raw(bytes(header) + masked)

    def recv_text(self) -> str:
        """One logical text message, reassembling any continuation frames."""
        chunks: list[bytes] = []
        while True:
            first = self._recv_exact(1)[0]
            second = self._recv_exact(1)[0]
            finished = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(byte ^ mask_key[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x8:
                raise CdpError("DevTools WebSocket closed by the peer")
            if opcode == 0x9:
                self._send_control(0xA, payload)  # ping -> pong
                continue
            if opcode == 0xA:
                continue
            if opcode not in (0x0, 0x1):
                raise CdpError(f"unexpected DevTools WebSocket opcode {opcode:#x}")
            chunks.append(payload)
            if finished:
                break
        return b"".join(chunks).decode("utf-8")

    def _send_control(self, opcode: int, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        header = bytearray([0x80 | opcode, 0x80 | len(payload)])
        header += mask
        header += bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        try:
            self._sock.sendall(bytes(header))
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------------- CDP session


class CdpSession:
    """One DevTools connection (the browser or a page target) with request ids."""

    def __init__(self, ws: WebSocket):
        self._ws = ws
        self._next_id = 0

    def call(self, method: str, params: Optional[dict] = None) -> dict:
        self._next_id += 1
        message_id = self._next_id
        payload: dict[str, Any] = {"id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._ws.send_text(json.dumps(payload))
        while True:
            answer = json.loads(self._ws.recv_text())
            if answer.get("id") != message_id:
                continue  # an event on this connection; the tests do not subscribe
            if "error" in answer:
                error = answer["error"]
                raise CdpError(f"{method} failed: {error.get('message', error)}")
            return answer.get("result") or {}

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        exception = result.get("exceptionDetails")
        if exception:
            described = (exception.get("exception") or {}).get("description") or exception.get("text", "exception")
            raise CdpError(f"page evaluation raised: {described}")
        value = result.get("result") or {}
        if value.get("type") == "undefined":
            return None
        return value.get("value")

    def close(self) -> None:
        self._ws.close()


# ------------------------------------------------------------------------------- page


def _key_descriptor(key: str, modifiers: int) -> tuple[str, str, int, int]:
    """The DOM key, code and virtual key codes Chromium expects for one key."""
    if key == "Backspace":
        return "Backspace", "Backspace", 8, 8
    if key == "Enter":
        return "Enter", "Enter", 13, 13
    if key == "Tab":
        return "Tab", "Tab", 9, 9
    if key == " ":
        return " ", "Space", 32, 32
    if len(key) == 1 and key.isascii() and key.isalpha():
        upper = key.upper()
        if key.isupper() and not (modifiers & 8):
            modifiers |= 8  # Shift is what makes the letter uppercase
        return key.lower(), f"Key{upper}", ord(upper), ord(upper)
    if len(key) == 1 and key.isascii() and key.isdigit():
        return key, f"Digit{key}", ord(key), ord(key)
    if len(key) == 1:
        return key, "", 0, 0
    return key, "", 0, 0


class Page:
    """One tab of the shared browser: navigation, evaluation, waiting and real input."""

    def __init__(self, session: CdpSession, chrome: "Chrome", target_id: str):
        self.session = session
        self._chrome = chrome
        self.target_id = target_id

    # ------------------------------------------------------------------ navigation

    def navigate(self, url: str, timeout: float = 30.0) -> None:
        self.session.call("Page.navigate", {"url": url})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.session.evaluate("document.readyState") == "complete":
                    return
            except CdpError:
                pass  # a navigation in flight can drop the evaluation context
            time.sleep(0.05)
        raise CdpError(f"the page never finished loading {url}")

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        return self.session.evaluate(expression, await_promise=await_promise)

    def wait_for(self, expression: str, *, timeout: float = 20.0, poll: float = 0.1) -> bool:
        """Poll a JS expression until it is truthy; ``True`` once it came true."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.session.evaluate(expression):
                    return True
            except CdpError:
                pass  # a navigation in flight can drop the evaluation context
            time.sleep(poll)
        return False

    def wait_for_button(self, label: str, *, timeout: float = 20.0) -> bool:
        expression = (
            "[...document.querySelectorAll('button')].some((button) => "
            f"(button.textContent || '').includes({json.dumps(label)}))"
        )
        return self.wait_for(expression, timeout=timeout)

    # ---------------------------------------------------------------------- input

    def click_button(self, label: str, timeout: float = 20.0) -> None:
        """Click the first enabled button whose text contains ``label``."""
        point = self._wait_for_point(
            "(() => { const button = [...document.querySelectorAll('button')].find("
            f"(entry) => (entry.textContent || '').includes({json.dumps(label)}) && !entry.disabled"
            "); if (!button) return null; button.scrollIntoView({block: 'center', inline: 'center'}); "
            "const rect = button.getBoundingClientRect(); "
            "return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2}; })()",
            timeout=timeout,
            description=f"an enabled button matching {label!r}",
        )
        self._mouse_click(point["x"], point["y"])

    def click(self, selector: str, timeout: float = 20.0) -> None:
        point = self._wait_for_point(
            "(() => { const element = document.querySelector(" + json.dumps(selector) + "); "
            "if (!element) return null; "
            "element.scrollIntoView({block: 'center', inline: 'center'}); "
            "const rect = element.getBoundingClientRect(); "
            "return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2}; })()",
            timeout=timeout,
            description=f"an element matching {selector!r}",
        )
        self._mouse_click(point["x"], point["y"])

    def _wait_for_point(self, script: str, *, timeout: float, description: str) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                point = self.session.evaluate(script)
            except CdpError:
                point = None
            if point:
                return point
            time.sleep(0.1)
        raise CdpError(f"the page never showed {description}")

    def _mouse_click(self, x: float, y: float) -> None:
        self.session.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y, "buttons": 0},
        )
        self.session.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        )
        self.session.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        )

    def type(self, selector: str, text: str, *, replace: bool = True, timeout: float = 20.0) -> None:
        """Type ``text`` into the field matching ``selector`` as real key events.

        The field is focused, its current content selected with Ctrl+A and cleared with
        Backspace when ``replace`` is set, then every character arrives as a Chromium
        key-down/key-up pair with its ``text`` payload, which is what a controlled React
        input sees as typing. A dialog whose asynchronous state lands mid-burst can drop
        the whole typing -- the field the keys met is no longer the one on screen, or its
        value is rewritten once the answer arrives -- so a ``replace`` typing repeats
        until the field itself holds exactly the typed text, the way an operator retypes
        what did not stick.
        """
        deadline = time.monotonic() + timeout
        while True:
            self._type_once(selector, text, replace=replace, timeout=timeout)
            if not replace or self.value(selector) == text:
                return
            if time.monotonic() >= deadline:
                raise CdpError(
                    f"typing {text!r} into {selector!r} never stuck: the field holds "
                    f"{self.value(selector)!r} instead"
                )
            time.sleep(0.1)

    def _type_once(self, selector: str, text: str, *, replace: bool, timeout: float) -> None:
        focused = self._wait_for_point(
            "(() => { const element = document.querySelector(" + json.dumps(selector) + "); "
            "if (!element) return null; element.focus(); "
            "return element === document.activeElement ? {x: 0, y: 0} : null; })()",
            timeout=timeout,
            description=f"a focusable field matching {selector!r}",
        )
        del focused
        if replace:
            self._dispatch_key("a", modifiers=2)  # Ctrl selects the field's content
            self._dispatch_key("Backspace")
        for character in text:
            self._dispatch_key(character)

    def _dispatch_key(self, key: str, *, modifiers: int = 0) -> None:
        dom_key, code, windows_key, native_key = _key_descriptor(key, modifiers)
        printable = len(key) == 1 and key.isprintable() and not (modifiers & 2)
        base: dict[str, Any] = {
            "key": dom_key,
            "code": code,
            "windowsVirtualKeyCode": windows_key,
            "nativeVirtualKeyCode": native_key,
            "modifiers": modifiers,
        }
        if printable:
            base["text"] = key
            base["unmodifiedText"] = key
        self.session.call("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        self.session.call("Input.dispatchKeyEvent", {"type": "keyUp", **base})

    # ------------------------------------------------------------------- read back

    def value(self, selector: str) -> Optional[str]:
        return self.session.evaluate(
            "(() => { const element = document.querySelector(" + json.dumps(selector) + "); "
            "return element ? element.value : null; })()"
        )

    def text_of(self, selector: str) -> Optional[str]:
        return self.session.evaluate(
            "(() => { const element = document.querySelector(" + json.dumps(selector) + "); "
            "return element ? (element.textContent || '') : null; })()"
        )

    # --------------------------------------------------------------------- cookies

    def cookie_value(self, name: str, url: str) -> Optional[str]:
        """One cookie the browser holds for ``url``, HttpOnly included."""
        try:
            result = self.session.call("Network.getCookies", {"urls": [url]})
        except CdpError:
            self.session.call("Network.enable")
            result = self.session.call("Network.getCookies", {"urls": [url]})
        for cookie in result.get("cookies", []):
            if cookie.get("name") == name:
                return cookie.get("value")
        return None

    def set_cookie(self, name: str, value: str, url: str) -> None:
        self.session.call(
            "Network.setCookie", {"name": name, "value": value, "url": url, "path": "/"}
        )


# ----------------------------------------------------------------------------- chrome


class Chrome:
    """One real headless Chromium shared by the suite, with clean teardown."""

    def __init__(self, binary: Optional[str] = None, *, width: int = 1440, height: int = 900):
        self._binary = binary or find_chromium()
        self._width = width
        self._height = height
        self._user_data_dir = Path(tempfile.mkdtemp(prefix="tvh-legacy-parity-chrome-"))
        self._process: Optional[subprocess.Popen] = None
        self._port: Optional[int] = None
        self._browser: Optional[CdpSession] = None
        self._pages: list[Page] = []

    @property
    def port(self) -> int:
        if self._port is None:
            raise CdpError("Chromium is not started")
        return self._port

    def start(self) -> "Chrome":
        command = [
            self._binary,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--remote-debugging-port=0",
            f"--user-data-dir={self._user_data_dir}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-extensions",
            "--disable-component-update",
            "--disable-translate",
            "--metrics-recording-only",
            "--mute-audio",
            "--hide-scrollbars",
            f"--window-size={self._width},{self._height}",
            "about:blank",
        ]
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise CdpError(f"could not launch {self._binary}: {exc}") from exc
        self._port = self._wait_for_devtools_port()
        version = self._http_json("/json/version")
        ws_url = version.get("webSocketDebuggerUrl", "")
        path = urlparse(ws_url).path
        if not path:
            raise CdpError(f"Chromium reported no browser WebSocket URL: {version}")
        self._browser = CdpSession(WebSocket("127.0.0.1", self._port, path))
        return self

    def _wait_for_devtools_port(self, timeout: float = 30.0) -> int:
        path = self._user_data_dir / "DevToolsActivePort"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise CdpError(f"Chromium exited early with code {self._process.returncode}")
            if path.is_file():
                try:
                    first_line = path.read_text(encoding="utf-8").splitlines()[0].strip()
                    if first_line:
                        return int(first_line)
                except (OSError, ValueError):
                    pass
            time.sleep(0.1)
        raise CdpError("Chromium never wrote its DevToolsActivePort file")

    def _http_json(self, path: str) -> dict:
        with urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    # ----------------------------------------------------------------------- tabs

    def open_tab(self, url: str = "about:blank") -> Page:
        created = self._browser.call("Target.createTarget", {"url": url}) if self._browser else None
        if created is None:
            raise CdpError("Chromium is not started")
        target_id = created["targetId"]
        session = CdpSession(WebSocket("127.0.0.1", self.port, f"/devtools/page/{target_id}"))
        session.call("Page.enable")
        session.call("Runtime.enable")
        page = Page(session, self, target_id)
        self._pages.append(page)
        return page

    def close_tab(self, page: Page) -> None:
        if page in self._pages:
            self._pages.remove(page)
        if self._browser is not None:
            try:
                self._browser.call("Target.closeTarget", {"targetId": page.target_id})
            except CdpError:
                pass
        page.session.close()

    # -------------------------------------------------------------------- teardown

    def close(self) -> None:
        for page in list(self._pages):
            self.close_tab(page)
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=10)
            self._process = None
        shutil.rmtree(self._user_data_dir, ignore_errors=True)

    def __enter__(self) -> "Chrome":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.close()