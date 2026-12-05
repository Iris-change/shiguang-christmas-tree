#!/usr/bin/env python3
"""Zero-dependency local HTTP server for「拾光圣诞 · 手势粒子树」."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".task": "application/octet-stream",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def root_fingerprint(root: Path) -> str:
    normalized = os.path.normcase(os.path.realpath(str(root)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def is_port_occupied(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def probe_single_port(port: int, expected: str) -> bool:
    if not is_port_occupied(port):
        return False
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        conn.request("HEAD", "/")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200 and resp.getheader("X-Shiguang-Root") == expected
    except OSError:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def read_state_port(root: Path) -> int | None:
    state_path = root / ".server.json"
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        port = data.get("port")
        return int(port) if isinstance(port, int) and 1 <= port <= 65535 else None
    except Exception:
        return None


def make_handler(root: Path, fingerprint: str):
    resolved_root = root.resolve()

    class ShiguangHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _serve(self, send_body: bool) -> None:
            raw_path = urllib.parse.urlsplit(self.path).path
            try:
                decoded = urllib.parse.unquote(raw_path)
            except Exception:
                self.send_error(400)
                return

            if decoded == "/":
                decoded = "/index.html"

            rel_parts = [p for p in decoded.split("/") if p]
            if any(part.startswith(".") or part == ".." for part in rel_parts):
                self.send_response(403)
                self.end_headers()
                return

            target = (resolved_root / Path(*rel_parts)).resolve()
            try:
                target.relative_to(resolved_root)
            except ValueError:
                self.send_response(403)
                self.end_headers()
                return

            if not target.is_file():
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                if send_body:
                    try:
                        self.wfile.write(b"Not found")
                    except OSError:
                        pass
                return

            try:
                data = target.read_bytes()
            except OSError:
                self.send_response(500)
                self.end_headers()
                return

            content_type = MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Shiguang-Root", fingerprint)
            self.end_headers()
            if send_body:
                try:
                    self.wfile.write(data)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    pass

        def do_GET(self) -> None:
            self._serve(send_body=True)

        def do_HEAD(self) -> None:
            self._serve(send_body=False)

    return ShiguangHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def acquire_or_reuse_server(root: Path, preferred_port: int, span: int = 50) -> tuple[ThreadingHTTPServer | None, int]:
    fingerprint = root_fingerprint(root)
    state_port = read_state_port(root)
    if state_port is not None and probe_single_port(state_port, fingerprint):
        return None, state_port

    handler = make_handler(root, fingerprint)
    last_error: OSError | None = None
    for port in range(preferred_port, preferred_port + span + 1):
        try:
            server = ReusableThreadingHTTPServer(("127.0.0.1", port), handler)
            state_path = root / ".server.json"
            tmp_state = state_path.with_suffix(".json.tmp")
            tmp_state.write_text(
                json.dumps({"port": port, "pid": os.getpid(), "fingerprint": fingerprint}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_state, state_path)
            return server, port
        except OSError as exc:
            last_error = exc
            if probe_single_port(port, fingerprint):
                return None, port
            continue
    raise RuntimeError(f"无法绑定本地端口 ({preferred_port}-{preferred_port + span}): {last_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动「拾光圣诞 · 手势粒子树」本地服务")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="网站根目录（默认为本脚本所在目录）",
    )
    parser.add_argument("--port", type=int, default=5173, help="首选监听端口（默认 5173）")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if not (root / "index.html").is_file():
        print(f"错误：目录 {root} 下未找到 index.html", file=sys.stderr)
        return 1

    server, port = acquire_or_reuse_server(root, args.port)
    url = f"http://127.0.0.1:{port}/"
    if server is None:
        print(f"READY_URL={url}", flush=True)
        print(f"拾光圣诞已在运行：{url}", flush=True)
        if not args.no_open:
            webbrowser.open(url)
        return 0

    print(f"READY_URL={url}", flush=True)
    print(f"拾光圣诞已启动：{url}", flush=True)
    print("保持此窗口运行即可体验手势互动，按 Ctrl+C 可停止服务。", flush=True)

    if not args.no_open:
        def _open_later() -> None:
            time.sleep(0.35)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_later, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state_path = root / ".server.json"
        try:
            if state_path.is_file():
                data = json.loads(state_path.read_text(encoding="utf-8"))
                if data.get("pid") == os.getpid():
                    state_path.unlink()
        except Exception:
            pass
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
