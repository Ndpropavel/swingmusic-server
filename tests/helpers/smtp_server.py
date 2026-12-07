"""
A minimal SMTP server for tests (``smtpd`` is gone since Python 3.12).

Speaks enough of RFC 5321 for ``smtplib``: EHLO/HELO, AUTH PLAIN/LOGIN,
MAIL, RCPT, DATA, RSET, NOOP, QUIT. Received messages are collected in
``messages`` as dicts ``{"from", "to", "data", "auth"}``.
"""

from __future__ import annotations

import base64
import socket
import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def _send(self, line: str):
        self.wfile.write((line + "\r\n").encode())

    def handle(self):
        server: "SmtpTestServer" = self.server.owner  # type: ignore[attr-defined]
        self._send("220 test ESMTP")
        mail_from, rcpts, auth = None, [], None

        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode().rstrip("\r\n")
            cmd = line.split(" ", 1)[0].upper()
            arg = line[len(cmd) + 1 :]

            if cmd in ("EHLO", "HELO"):
                self.wfile.write(b"250-test\r\n250 AUTH PLAIN LOGIN\r\n")
            elif cmd == "AUTH":
                mech, _, initial = arg.partition(" ")
                if mech.upper() == "PLAIN":
                    if not initial:
                        self._send("334 ")
                        initial = self.rfile.readline().decode().strip()
                    _, user, pwd = base64.b64decode(initial).decode().split("\0")
                else:  # LOGIN
                    self._send("334 VXNlcm5hbWU6")
                    user = base64.b64decode(self.rfile.readline().strip()).decode()
                    self._send("334 UGFzc3dvcmQ6")
                    pwd = base64.b64decode(self.rfile.readline().strip()).decode()
                if server.credentials and (user, pwd) != server.credentials:
                    self._send("535 authentication failed")
                else:
                    auth = (user, pwd)
                    self._send("235 ok")
            elif cmd == "MAIL":
                mail_from, rcpts = arg.split(":", 1)[1].strip().strip("<>"), []
                self._send("250 ok")
            elif cmd == "RCPT":
                addr = arg.split(":", 1)[1].strip().strip("<>")
                if addr in server.reject:
                    self._send("550 no such user")
                else:
                    rcpts.append(addr)
                    self._send("250 ok")
            elif cmd == "DATA":
                self._send("354 go ahead")
                lines = []
                while True:
                    data_line = self.rfile.readline().decode()
                    if data_line in (".\r\n", ".\n", ""):
                        break
                    lines.append(data_line[1:] if data_line.startswith("..") else data_line)
                server.messages.append(
                    {"from": mail_from, "to": list(rcpts), "data": "".join(lines), "auth": auth}
                )
                self._send("250 queued")
            elif cmd == "QUIT":
                self._send("221 bye")
                return
            elif cmd in ("RSET", "NOOP"):
                self._send("250 ok")
            else:
                self._send("502 not implemented")


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class SmtpTestServer:
    def __init__(self, credentials: tuple[str, str] | None = None, reject=()):
        self.credentials = credentials
        self.reject = set(reject)
        self.messages: list[dict] = []
        self._server = _TCPServer(("127.0.0.1", 0), _Handler)
        self._server.owner = self  # type: ignore[attr-defined]
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
