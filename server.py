#!/usr/bin/env python3
"""Zero-dependency HTTP + SSE server for the Home Cocktail Competition app."""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import queue
import re
import threading
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import Database
from qr import make_qr_svg

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

_DATA_URL_RE = re.compile(r"^data:image/(jpeg|jpg|png|webp|gif);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)
_EXT_MAP = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}
_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB


class SSEHub:
    """Thread-safe fan-out hub for Server-Sent Events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: List[queue.Queue[str]] = []

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, event: str, payload: Dict[str, Any]) -> None:
        msg = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
        with self._lock:
            dead: List[queue.Queue[str]] = []
            for q in self._clients:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._clients.remove(q)


class AppContext:
    def __init__(self, db_path: Path, uploads_dir: Path, admin_pin: str) -> None:
        self.db = Database(db_path)
        self.uploads_dir = uploads_dir
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.admin_pin = admin_pin
        self.hub = SSEHub()

    def verify_pin(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode("utf-8"), self.admin_pin.encode("utf-8"))

    def save_image_data(self, image_data: str) -> str:
        match = _DATA_URL_RE.match(image_data.strip())
        if not match:
            raise ValueError("Unsupported image format. Please upload a JPEG, PNG, WebP, or GIF.")
        ext = _EXT_MAP[match.group(1).lower()]
        raw = base64.b64decode(match.group(2), validate=True)
        if len(raw) > _MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds 5 MB limit.")
        filename = f"cocktail_{uuid.uuid4().hex[:12]}.{ext}"
        target = self.uploads_dir / filename
        target.write_bytes(raw)
        return f"/uploads/{filename}"

    def remove_upload(self, image_path: Optional[str]) -> None:
        if not image_path or not image_path.startswith("/uploads/"):
            return
        name = Path(image_path).name
        target = self.uploads_dir / name
        if target.is_file():
            target.unlink()

    def notify_state(self) -> None:
        self.hub.broadcast("state", self.db.get_public_state(include_results=False))


def _make_handler(ctx: AppContext):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep stdout clean unless DEBUG_HTTP=1
            if os.environ.get("DEBUG_HTTP") == "1":
                super().log_message(format, *args)

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, data: Any) -> None:
            self._send_bytes(
                status,
                json.dumps(data).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            ctype, _ = mimetypes.guess_type(str(path))
            if path.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif path.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif path.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            self._send_bytes(HTTPStatus.OK, path.read_bytes(), ctype or "application/octet-stream")

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > 8 * 1024 * 1024:
                raise ValueError("Request payload too large.")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def _require_admin(self) -> bool:
            pin = self.headers.get("X-Admin-Pin", "")
            if not ctx.verify_pin(pin):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing admin PIN."})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/vote"):
                self._send_file(STATIC_DIR / "vote.html")
                return
            if path == "/tv":
                self._send_file(STATIC_DIR / "tv.html")
                return
            if path == "/admin":
                self._send_file(STATIC_DIR / "admin.html")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                target = (STATIC_DIR / rel).resolve()
                if STATIC_DIR.resolve() not in target.parents:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                    return
                self._send_file(target)
                return

            if path.startswith("/uploads/"):
                rel = Path(path[len("/uploads/"):]).name
                target = (ctx.uploads_dir / rel).resolve()
                if target.parent != ctx.uploads_dir.resolve():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                    return
                self._send_file(target)
                return

            if path == "/api/state":
                is_admin = ctx.verify_pin(self.headers.get("X-Admin-Pin", ""))
                self._send_json(HTTPStatus.OK, ctx.db.get_public_state(include_results=is_admin))
                return

            if path == "/api/my-votes":
                token = (qs.get("voter_token") or [""])[0]
                self._send_json(HTTPStatus.OK, {"votes": ctx.db.get_voter_votes(token)})
                return

            if path == "/api/qr.svg":
                url = (qs.get("url") or [""])[0].strip()
                if not url:
                    host = self.headers.get("Host", "localhost:8080")
                    proto = self.headers.get("X-Forwarded-Proto", "http")
                    url = f"{proto}://{host}/vote"
                try:
                    svg = make_qr_svg(url)
                    self._send_bytes(HTTPStatus.OK, svg.encode("utf-8"), "image/svg+xml; charset=utf-8")
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = ctx.hub.subscribe()
                try:
                    initial = ctx.db.get_public_state(include_results=False)
                    self.wfile.write(f"event: state\ndata: {json.dumps(initial)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=20.0)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    ctx.hub.unsubscribe(q)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/vote":
                try:
                    res = ctx.db.submit_vote(
                        cocktail_id=int(body.get("cocktail_id", 0)),
                        voter_token=str(body.get("voter_token", "")),
                        scores=body.get("scores") or {},
                        voter_name=str(body.get("voter_name", "")),
                        notes=str(body.get("notes", "")),
                    )
                    ctx.notify_state()
                    self._send_json(HTTPStatus.OK, res)
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except (ValueError, TypeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/admin/auth":
                pin = str(body.get("pin", ""))
                if ctx.verify_pin(pin):
                    self._send_json(HTTPStatus.OK, {"ok": True})
                else:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Wrong PIN."})
                return

            if path == "/api/admin/cocktails":
                if not self._require_admin():
                    return
                try:
                    image_path = ""
                    if body.get("image_data"):
                        image_path = ctx.save_image_data(str(body["image_data"]))
                    created = ctx.db.add_cocktail(
                        name=str(body.get("name", "")),
                        maker=str(body.get("maker", "")),
                        description=str(body.get("description", "")),
                        image_path=image_path,
                    )
                    ctx.notify_state()
                    self._send_json(HTTPStatus.CREATED, created)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/admin/categories":
                if not self._require_admin():
                    return
                try:
                    created = ctx.db.add_category(str(body.get("name", "")))
                    ctx.notify_state()
                    self._send_json(HTTPStatus.CREATED, created)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/admin/reset-votes":
                if not self._require_admin():
                    return
                ctx.db.reset_votes()
                ctx.notify_state()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if not self._require_admin():
                return
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/admin/settings":
                updated = ctx.db.update_settings(body)
                ctx.notify_state()
                self._send_json(HTTPStatus.OK, updated)
                return

            m_cocktail = re.fullmatch(r"/api/admin/cocktails/(\d+)", path)
            if m_cocktail:
                cid = int(m_cocktail.group(1))
                try:
                    existing = [c for c in ctx.db.list_cocktails() if c["id"] == cid]
                    if not existing:
                        raise KeyError(f"Cocktail {cid} not found.")
                    old_image = existing[0]["image_path"]
                    patch = dict(body)
                    if body.get("remove_image"):
                        patch["image_path"] = ""
                        ctx.remove_upload(old_image)
                    elif body.get("image_data"):
                        patch["image_path"] = ctx.save_image_data(str(body["image_data"]))
                        ctx.remove_upload(old_image)
                    updated = ctx.db.update_cocktail(cid, patch)
                    ctx.notify_state()
                    self._send_json(HTTPStatus.OK, updated)
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            m_cat = re.fullmatch(r"/api/admin/categories/(\d+)", path)
            if m_cat:
                cat_id = int(m_cat.group(1))
                try:
                    updated = ctx.db.update_category(cat_id, body)
                    ctx.notify_state()
                    self._send_json(HTTPStatus.OK, updated)
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if not self._require_admin():
                return

            m_cocktail = re.fullmatch(r"/api/admin/cocktails/(\d+)", path)
            if m_cocktail:
                cid = int(m_cocktail.group(1))
                try:
                    old_image = ctx.db.delete_cocktail(cid)
                    ctx.remove_upload(old_image)
                    ctx.notify_state()
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            m_cat = re.fullmatch(r"/api/admin/categories/(\d+)", path)
            if m_cat:
                cat_id = int(m_cat.group(1))
                try:
                    ctx.db.delete_category(cat_id)
                    ctx.notify_state()
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(
    host: str = "0.0.0.0",
    port: int = 8080,
    data_dir: Optional[Path] = None,
    admin_pin: Optional[str] = None,
) -> Tuple[ReusableThreadingHTTPServer, AppContext]:
    root_data = data_dir or (BASE_DIR / "data")
    pin = admin_pin if admin_pin is not None else os.environ.get("ADMIN_PIN", "1234")
    ctx = AppContext(
        db_path=root_data / "cocktails.db",
        uploads_dir=root_data / "uploads",
        admin_pin=pin,
    )
    server = ReusableThreadingHTTPServer((host, port), _make_handler(ctx))
    return server, ctx


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server, ctx = create_server(host=host, port=port)
    print(f"Cocktail Competition running at http://{host}:{port}")
    print(f"  Guest vote : http://localhost:{port}/vote")
    print(f"  TV display : http://localhost:{port}/tv")
    print(f"  Host admin : http://localhost:{port}/admin (PIN: {ctx.admin_pin})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
