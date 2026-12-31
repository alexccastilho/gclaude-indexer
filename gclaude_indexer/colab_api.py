# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Google Colab machines through its official API, with the standard library
only: sign-in, create a machine, send and read files, start a program, delete.

The API is a beta version and does not say how many computing units are left,
so whoever uses a machine limits its time (`colab_run`). Every machine is
written down in this computer's private folder before it is asked for, and
taken out only after it was deleted: `delete_forgotten_machines` finishes the
job if the program or the computer went down in the middle.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import os
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import cloud_secrets, remote_record

API = "https://colaboratory.googleapis.com/v1beta"
SCOPE = "https://www.googleapis.com/auth/colaboratory"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 (an address)
SIGN_IN_SECONDS = 600
START_SECONDS = 420
_LINK_SECONDS = 600


class ColabError(Exception):
    """`code`: the HTTP status, 0 when there was none."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class SignInNeeded(ColabError):
    """No sign-in on this computer, or Google no longer accepts it."""


# --- sign-in ------------------------------------------------------------------


def read_client(text: str) -> dict:
    """The `client_id`, `client_secret` and `project_id` of the file Google
    Cloud gives for a "Desktop app" client. `ValueError` for anything else."""
    try:
        client = json.loads(text)["installed"]
        kept = {name: client[name] for name in ("client_id", "client_secret", "project_id")}
    except (json.JSONDecodeError, KeyError, TypeError):
        raise ValueError("not a desktop client file") from None
    if not all(isinstance(value, str) and value for value in kept.values()):
        raise ValueError("not a desktop client file")
    if not kept["client_id"].endswith(".apps.googleusercontent.com"):
        raise ValueError("not a desktop client file")
    return kept


def _client() -> dict:
    stored = cloud_secrets.load(cloud_secrets.COLAB_CLIENT)
    if not stored:
        raise SignInNeeded("no client file")
    try:
        return read_client(json.dumps({"installed": json.loads(stored)}))
    except ValueError:
        raise SignInNeeded("damaged client file") from None


def _token(form: dict) -> dict:
    client = _client()
    body = urllib.parse.urlencode(
        {"client_id": client["client_id"], "client_secret": client["client_secret"], **form}
    ).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401):
            raise SignInNeeded("Google refused the sign-in", exc.code) from None
        raise ColabError(f"sign-in: HTTP {exc.code}", exc.code) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ColabError(f"sign-in: {type(exc).__name__}") from None


_sign_in_lock = threading.Lock()
_sign_in_server: http.server.HTTPServer | None = None


def begin_sign_in() -> str:
    """The Google address the user opens. The answer comes to a loopback
    address of this computer (state and PKCE), served by a thread for
    `SIGN_IN_SECONDS`; a second call replaces the first."""
    global _sign_in_server
    client = _client()
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    outcome: dict[str, bool] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if not secrets.compare_digest(query.get("state", "").encode(), state.encode()):
                self.send_error(400)
                return
            try:
                answer = _token({
                    "code": query.get("code", ""), "code_verifier": verifier,
                    "grant_type": "authorization_code", "redirect_uri": redirect,
                })
                cloud_secrets.save(cloud_secrets.COLAB_TOKEN, answer["refresh_token"])
                text = "Pronto. Volte ao GClaude Indexer. / Done. Go back to GClaude Indexer. / Listo. Vuelva a GClaude Indexer."
            except (ColabError, KeyError, OSError):
                text = "Não deu certo. Tente de novo. / It did not work. Try again. / No funcionó. Inténtelo de nuevo."
            outcome["answered"] = True
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode("utf-8"))

        def log_message(self, *_args):
            """Silent: the address carries the authorization code."""

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect = f"http://127.0.0.1:{server.server_port}"
    with _sign_in_lock:
        _sign_in_server = server

    def wait() -> None:
        limit = time.monotonic() + SIGN_IN_SECONDS
        while not outcome and time.monotonic() < limit and _sign_in_server is server:
            server.handle_request()
        server.server_close()

    threading.Thread(target=wait, name="colab-sign-in", daemon=True).start()
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent",
    })


def _request(method: str, url: str, headers: dict, body=None, timeout: int = 120) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data=data, method=method, headers={**headers, "Content-Type": "application/json"}
    )
    # Only the last word of the address goes into the text of an error.
    where = f"{method} {url.split('?')[0].rsplit('/', 1)[-1]}"
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            raw = answer.read()
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        found = re.search(r'"message"\s*:\s*"([^"]{1,200})', detail)
        raise ColabError(f"{where}: HTTP {exc.code} {found.group(1) if found else ''}".strip(), exc.code) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ColabError(f"{where}: {type(exc).__name__}") from None


class Session:
    """The signed-in user; renews the access by itself."""

    def __init__(self):
        self._client = _client()
        self._access, self._expires = "", 0.0

    def call(self, method: str, path: str, body=None) -> dict:
        if time.time() > self._expires - 300:
            refresh = cloud_secrets.load(cloud_secrets.COLAB_TOKEN)
            if not refresh:
                raise SignInNeeded("not signed in")
            answer = _token({"grant_type": "refresh_token", "refresh_token": refresh})
            self._access, self._expires = answer["access_token"], time.time() + int(answer["expires_in"])
        headers = {"Authorization": f"Bearer {self._access}", "x-goog-user-project": self._client["project_id"]}
        return _request(method, f"{API}/{path}", headers, body)


# --- machines -----------------------------------------------------------------


def delete_forgotten_machines(session: Session | None = None) -> int:
    """Deletes what a run that went down left on. Returns how many are still
    there (no network, no sign-in): they keep spending units."""
    def delete(name: str) -> bool:
        nonlocal session
        try:
            session = session or Session()
            session.call("DELETE", f"runtimes/{name}?allowMissing=true")
            return True
        except ColabError:
            return False

    return remote_record.clean(remote_record.COLAB, delete)


class Machine:
    """One Colab machine. Leaving the `with` block deletes it."""

    def __init__(self, session: Session, card: str, cancelled=lambda: False):
        self._session, self._card, self._cancelled = session, card, cancelled
        self._id = f"r-{uuid.uuid4()}"  # has to start with a letter
        self.name = f"runtimes/{self._id}"
        self._record: remote_record.Record | None = None
        # Set when `delete` failed: the machine may still be on.
        self.left_on = False
        self._link: dict = {}
        self._link_time = 0.0

    def __enter__(self) -> "Machine":
        self._record = remote_record.Record(remote_record.COLAB, self._id)
        try:
            limit = time.monotonic() + START_SECONDS
            operation = self._session.call(
                "POST", f"runtimes?runtimeId={self._id}",
                {"runtimeSpec": {"variant": "VARIANT_GPU", "shape": "SHAPE_STANDARD", "accelerator": self._card}},
            )
            while not operation.get("done"):
                if time.monotonic() > limit or self._cancelled():
                    raise ColabError("the machine did not start in time")
                time.sleep(3)
                operation = self._session.call("GET", operation["name"])
            if "error" in operation:
                raise ColabError(str(operation["error"].get("message"))[:200], 429)
            return self
        except BaseException:
            self.delete()
            raise

    def __exit__(self, *_error) -> None:
        self.delete()

    def delete(self) -> bool:
        """`False` when it could not be deleted now: it stays written down and
        `delete_forgotten_machines` tries again."""
        record, self._record = self._record, None
        if record is None:
            return True
        for attempt in range(4):
            try:
                self._session.call("DELETE", f"{self.name}?allowMissing=true")
                record.forget()
                return True
            except ColabError:
                if attempt < 3:
                    time.sleep(3)
        record.release()
        self.left_on = True
        return False

    def _proxy(self) -> tuple[str, dict]:
        if time.monotonic() - self._link_time > _LINK_SECONDS or not self._link:
            link = self._session.call("GET", self.name)["connectionInfo"]
            if urllib.parse.urlsplit(link["url"]).scheme != "https":
                raise ColabError("the machine's address is not secure")
            self._link, self._link_time = link, time.monotonic()
        return self._link["url"].rstrip("/"), {"X-Colab-Runtime-Proxy-Token": self._link["token"]}

    def put(self, path: str, data: bytes) -> None:
        base, headers = self._proxy()
        _request("PUT", f"{base}/api/contents/{urllib.parse.quote(path)}", headers,
                 {"type": "file", "format": "base64", "content": base64.b64encode(data).decode()}, timeout=600)

    def get(self, path: str) -> bytes | None:
        base, headers = self._proxy()
        try:
            found = _request("GET", f"{base}/api/contents/{urllib.parse.quote(path)}?type=file&format=base64", headers)
        except ColabError as exc:
            if exc.code == 404:
                return None
            raise
        return base64.b64decode(found["content"])

    def run(self, code: str, timeout: float = 120) -> str:
        """Runs a short piece of Python and returns what it printed."""
        base, headers = self._proxy()
        kernel = _request("POST", f"{base}/api/kernels", headers, {"name": "python3"})["id"]
        # The machine drops the connection when the two session names differ.
        session, message_id = uuid.uuid4().hex, uuid.uuid4().hex
        link = _WebSocket(
            f"{base}/api/kernels/{kernel}/channels?session_id={session}", headers, timeout
        )
        try:
            link.send(json.dumps({
                "header": {
                    "msg_id": message_id, "username": "gclaude", "session": session, "msg_type": "execute_request",
                    "version": "5.3", "date": time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime()),
                },
                "parent_header": {}, "metadata": {}, "channel": "shell",
                "content": {
                    "code": code, "silent": False, "store_history": False, "user_expressions": {},
                    "allow_stdin": False, "stop_on_error": True,
                },
            }))
            printed, waiting = [], {"execute_reply", "idle"}
            limit = time.monotonic() + timeout
            while waiting:
                if time.monotonic() > limit:
                    raise ColabError("the machine did not answer in time")
                message = json.loads(link.receive())
                if message.get("parent_header", {}).get("msg_id") != message_id:
                    continue
                kind, content = message["header"]["msg_type"], message["content"]
                if kind == "stream":
                    printed.append(content["text"])
                elif kind == "error":
                    raise ColabError(f"{content['ename']}: {content['evalue']}"[:200])
                waiting.discard(content.get("execution_state") if kind == "status" else kind)
            return "".join(printed)
        except OSError as exc:
            raise ColabError(f"machine: {type(exc).__name__}") from None
        finally:
            link.close()


class _WebSocket:
    """Client side, just enough for the machine's Python kernel."""

    def __init__(self, url: str, headers: dict, timeout: float):
        parts = urllib.parse.urlsplit(url)
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            raw = socket.create_connection((parts.hostname, parts.port or 443), timeout=timeout)
            self._socket = context.wrap_socket(raw, server_hostname=parts.hostname)
        except OSError as exc:
            raise ColabError(f"machine: {type(exc).__name__}") from None
        lines = [
            f"GET {parts.path}?{parts.query} HTTP/1.1", f"Host: {parts.netloc}", "Upgrade: websocket",
            "Connection: Upgrade", f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}",
            "Sec-WebSocket-Version: 13", *(f"{name}: {value}" for name, value in headers.items()),
        ]
        self._socket.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self._buffer = b""
        while b"\r\n\r\n" not in self._buffer:
            self._more()
        head, self._buffer = self._buffer.split(b"\r\n\r\n", 1)
        if b" 101" not in head.split(b"\r\n", 1)[0]:
            self.close()
            raise ColabError("the machine refused the connection")

    def _more(self) -> None:
        chunk = self._socket.recv(65536)
        if not chunk:
            raise ColabError("the machine closed the connection")
        self._buffer += chunk

    def _take(self, count: int) -> bytes:
        while len(self._buffer) < count:
            self._more()
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _send(self, opcode: int, data: bytes) -> None:
        size = len(data)
        head = bytes([0x80 | opcode])
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 65536:
            head += bytes([0xFE]) + struct.pack(">H", size)
        else:
            head += bytes([0xFF]) + struct.pack(">Q", size)
        mask = os.urandom(4)
        self._socket.sendall(head + mask + bytes(byte ^ mask[i % 4] for i, byte in enumerate(data)))

    def send(self, text: str) -> None:
        self._send(1, text.encode())

    def receive(self) -> str:
        message = b""
        while True:
            first, second = self._take(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._take(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._take(8))[0]
            data, opcode = self._take(size), first & 0x0F
            if opcode == 8:
                raise ColabError("the machine closed the connection")
            if opcode == 9:
                self._send(10, data)
            elif opcode in (0, 1, 2):
                message += data
                if first & 0x80:
                    return message.decode("utf-8", "replace")

    def close(self) -> None:
        self._socket.close()
