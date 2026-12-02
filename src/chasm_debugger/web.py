"""Local browser frontend for a live sevm debug session."""

from __future__ import annotations

import json
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .commands.render import _plain
from .mcp_server import DebugDriver, DriverError


class WebFrontend:
    """Serve the browser UI and bridge its requests to one DebugDriver."""

    def __init__(self, driver: DebugDriver) -> None:
        self.driver = driver
        self._log: list[str] = []

    def state(self) -> dict[str, Any]:
        try:
            report = self.driver.status()
            data: dict[str, Any] = {"report": report, "log": self._log[-100:]}
            if report.get("stopped"):
                data.update(
                    source=self.driver.read_source(),
                    disassembly=self.driver.disassemble(),
                    stack=self.driver.read_stack(),
                    backtrace=self.driver.get_backtrace(),
                    locals=self.driver.get_locals(),
                    storage=self.driver.read_storage(),
                )
            return data
        except DriverError as exc:
            return {"error": str(exc), "log": self._log[-100:]}

    def command(self, line: str) -> dict[str, Any]:
        line = line.strip()
        if not line:
            return self.state()
        with self.driver._lock:
            processor = self.driver._processor
            if processor is None:
                self._log.append("error: no active debug session")
            else:
                result = processor.execute(line)
                self._log.append(f"(sevm) {line}")
                self._log.extend(_plain(row) for row in result.lines)
                if result.notice:
                    self._log.append(result.notice)
                if result.error:
                    self._log.append(f"error: {result.error}")
        return self.state()


def _ui_path() -> Path:
    path = Path(__file__).resolve().parents[2] / "UI.html"
    if not path.is_file():
        raise RuntimeError(f"browser UI is missing: {path}")
    return path


def serve(
    driver: DebugDriver,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    frontend = WebFrontend(driver)
    page = _ui_path().read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, body: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/state":
                self._send_json(frontend.state())
                return
            if path in ("/", "/UI.html"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if urlparse(self.path).path != "/api/command":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                line = body["command"]
                if not isinstance(line, str):
                    raise ValueError("command must be a string")
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json(frontend.command(line))

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{server.server_port}/"
    print(f"sevm web UI: {url}")
    print("Press Ctrl+C here to close the browser frontend and debugger.")
    if open_browser:
        threading.Timer(0.1, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nclosing sevm web UI")
    finally:
        server.server_close()
        driver.stop()
