"""FastAPI + WebSocket backend for mobile and cloud video downloading."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import hmac
import importlib.metadata
import os
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.websockets import WebSocketState

from src.core.downloader import (
    QUALITY_PRESETS,
    DownloadCancelledError,
    UniversalDownloaderEngine,
    validate_http_url,
)
from src.core.ffmpeg_helper import find_ffmpeg

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DOCS_INDEX = PROJECT_ROOT / "docs" / "index.html"


def _is_cloud_env() -> bool:
    return bool(
        os.environ.get("RENDER") or os.environ.get("KOYEB_APP_NAME") or os.environ.get("CLOUD_ENV")
    )


# Use temp directory in cloud containers (e.g. Render/Koyeb), Downloads locally
_IS_CLOUD = _is_cloud_env()
_DEFAULT_TEMP_DIR = Path(tempfile.gettempdir()) / "WebVideoDownloads"
DOWNLOAD_DIR = Path(
    os.environ.get(
        "DOWNLOAD_DIR",
        str(_DEFAULT_TEMP_DIR)
        if _IS_CLOUD
        else os.path.join(os.path.expanduser("~"), "Downloads", "WebVideoDownloads"),
    )
)
try:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    DOWNLOAD_DIR = _DEFAULT_TEMP_DIR
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

AUTO_CLEANUP = os.environ.get("AUTO_CLEANUP", "1" if _IS_CLOUD else "0").lower() in (
    "1",
    "true",
    "yes",
)
FILE_TTL_SECONDS = max(30, int(os.environ.get("FILE_TTL_SECONDS", "600")))
MAX_CONCURRENT_DOWNLOADS = max(
    1, int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2" if _IS_CLOUD else "4"))
)

_RAW_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "*").strip()
ALLOWED_ORIGINS = (
    ["*"]
    if not _RAW_ORIGINS or _RAW_ORIGINS == "*"
    else [o.strip() for o in _RAW_ORIGINS.split(",") if o.strip()]
)

_active_downloads_lock = threading.Lock()
_active_downloads = 0
_cleanup_lock = threading.Lock()
_last_cleanup_ts = 0.0
_CLEANUP_COOLDOWN_SECONDS = 30.0
_index_cache: tuple[float, str, str] | None = None


def _get_yt_dlp_version() -> str:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _get_access_token() -> str:
    return os.environ.get("API_ACCESS_TOKEN", "").strip()


def _is_auth_misconfigured() -> bool:
    """In cloud deployments, fail closed if API_ACCESS_TOKEN is missing unless explicitly opted out."""
    if not _is_cloud_env():
        return False
    allow_unauth = os.environ.get("ALLOW_UNAUTHENTICATED_CLOUD", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    return not allow_unauth and not _get_access_token()


def _allow_web_browser_cookies() -> bool:
    """Only allow WebSocket clients to read host browser cookies when explicitly opted in locally."""
    if _is_cloud_env():
        return False
    return os.environ.get("ALLOW_WEB_BROWSER_COOKIES", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _is_authorized(provided_token: str) -> bool:
    if _is_auth_misconfigured():
        return False
    expected = _get_access_token()
    if not expected:
        return True
    candidate = (provided_token or "").strip()
    if not candidate:
        return False
    return hmac.compare_digest(candidate, expected)


def _create_cookie_context() -> tuple[str, str | None]:
    """Resolve cookie file from COOKIES_DATA env var (per-task temp file) or COOKIE_FILE."""
    cookies_data = os.environ.get("COOKIES_DATA", "").strip()
    if cookies_data:
        with tempfile.NamedTemporaryFile(
            mode="w",
            delete=False,
            suffix="_cloud_cookies.txt",
            encoding="utf-8",
        ) as tmp:
            with contextlib.suppress(OSError):
                os.chmod(tmp.name, 0o600)
            tmp.write(cookies_data)
            return tmp.name, tmp.name

    env_cookie_file = os.environ.get("COOKIE_FILE", "").strip()
    if env_cookie_file and os.path.exists(env_cookie_file):
        return env_cookie_file, None
    return "", None


def _safe_delete(path: Path) -> None:
    with contextlib.suppress(OSError):
        if path.exists():
            path.unlink()


def cleanup_expired_downloads(
    download_dir: Path = DOWNLOAD_DIR,
    ttl_seconds: int = FILE_TTL_SECONDS,
) -> int:
    """Remove expired media files and stale .part artifacts older than ttl_seconds."""
    global _last_cleanup_ts
    if not AUTO_CLEANUP or not download_dir.exists():
        return 0
    use_cooldown = download_dir == DOWNLOAD_DIR and ttl_seconds == FILE_TTL_SECONDS
    if use_cooldown:
        now_m = time.monotonic()
        with _cleanup_lock:
            if now_m - _last_cleanup_ts < _CLEANUP_COOLDOWN_SECONDS:
                return 0
            _last_cleanup_ts = now_m
    cutoff = time.time() - ttl_seconds
    removed = 0
    for entry in download_dir.iterdir():
        if not entry.is_file():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _cleanup_partial_artifacts(download_dir: Path, started_after: float) -> None:
    """Remove unfinished .part/.ytdl temp artifacts created during a cancelled task."""
    if not download_dir.exists():
        return
    for entry in download_dir.iterdir():
        if entry.is_file() and entry.name.endswith((".part", ".ytdl")):
            with contextlib.suppress(OSError):
                if entry.stat().st_mtime >= started_after - 1.0:
                    entry.unlink()


app = FastAPI(title="Universal Video Hub Web API", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


@app.get("/", response_class=HTMLResponse)
async def get_index(if_none_match: str = Header(default="")) -> Response:
    global _index_cache
    if not DOCS_INDEX.exists():
        return HTMLResponse("<h1>Universal Video Hub</h1><p>Frontend not found.</p>", status_code=404)
    mtime = DOCS_INDEX.stat().st_mtime
    if _index_cache is None or _index_cache[0] != mtime:
        html = DOCS_INDEX.read_text(encoding="utf-8")
        etag = f'"{hashlib.blake2b(html.encode("utf-8"), digest_size=8).hexdigest()}"'
        _index_cache = (mtime, html, etag)
    _, html, etag = _index_cache
    if isinstance(if_none_match, str) and if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return HTMLResponse(html, headers={"ETag": etag, "Cache-Control": "no-cache"})


@app.get("/api/health")
async def health_check() -> JSONResponse:
    await asyncio.to_thread(cleanup_expired_downloads)
    return JSONResponse(
        {
            "status": "ok",
            "ffmpeg": bool(find_ffmpeg()),
            "yt_dlp_version": _get_yt_dlp_version(),
            "auth_required": bool(_get_access_token()) or _is_auth_misconfigured(),
            "auth_misconfigured": _is_auth_misconfigured(),
            "web_browser_cookies_enabled": _allow_web_browser_cookies(),
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "presets": [{"key": k, "label": v["label"]} for k, v in QUALITY_PRESETS.items()],
        }
    )


@app.get("/download/{filename}")
async def serve_file(
    filename: str,
    background_tasks: BackgroundTasks,
    token: str = "",
    authorization: str = Header(default=""),
):
    auth_header = authorization if isinstance(authorization, str) else ""
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if _is_auth_misconfigured():
        return HTMLResponse("Server API_ACCESS_TOKEN not configured", status_code=503)
    if not _is_authorized(bearer_token or token):
        return HTMLResponse("Unauthorized", status_code=401)

    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename:
        return HTMLResponse("Invalid filename", status_code=400)

    base = DOWNLOAD_DIR.resolve()
    target = (base / safe_name).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        return HTMLResponse("File Not Found", status_code=404)

    if AUTO_CLEANUP and background_tasks is not None:
        # Touch mtime so active multi-request downloads (e.g. iOS Safari) aren't swept mid-transfer,
        # and sweep only files older than FILE_TTL_SECONDS.
        with contextlib.suppress(OSError):
            os.utime(target, None)
        background_tasks.add_task(cleanup_expired_downloads, DOWNLOAD_DIR, FILE_TTL_SECONDS)

    return FileResponse(
        path=str(target),
        filename=safe_name,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    global _active_downloads

    if _is_auth_misconfigured():
        await ws.close(code=4403, reason="Server API_ACCESS_TOKEN not configured")
        return

    query_token = ws.query_params.get("token", "")
    auth_header = ws.headers.get("authorization", "")
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if not _is_authorized(bearer_token or query_token):
        await ws.close(code=4401, reason="Unauthorized")
        return

    await ws.accept()
    loop = asyncio.get_running_loop()
    ws_closed = False

    async def safe_send(payload: dict) -> None:
        if ws_closed or ws.client_state != WebSocketState.CONNECTED:
            return
        with contextlib.suppress(Exception):
            await ws.send_json(payload)

    def send_async(payload: dict) -> None:
        if ws_closed:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(safe_send(payload), loop)

    try:
        while True:
            data = await ws.receive_json()
            if data.get("action") == "cancel":
                continue

            raw_url = (data.get("url") or "").strip()
            fmt = (data.get("format") or "best").strip()
            requested_browser = (data.get("browser") or "").strip().lower()
            if requested_browser == "none":
                requested_browser = ""
            browser = requested_browser if _allow_web_browser_cookies() else ""

            try:
                url = await asyncio.to_thread(validate_http_url, raw_url)
            except ValueError as val_err:
                await safe_send({"type": "error", "data": str(val_err)})
                continue

            with _active_downloads_lock:
                if _active_downloads >= MAX_CONCURRENT_DOWNLOADS:
                    await safe_send(
                        {
                            "type": "finished",
                            "success": False,
                            "data": f"伺服器目前忙碌中（同時上限 {MAX_CONCURRENT_DOWNLOADS} 個任務），請稍後再試。",
                        }
                    )
                    continue
                _active_downloads += 1

            await asyncio.to_thread(cleanup_expired_downloads)
            cancel_event = threading.Event()
            started_at = time.time()
            cookie_file, temp_cloud_cookie = _create_cookie_context()

            try:
                await safe_send({"type": "log", "data": f">> 開始任務：{url}"})
                if requested_browser and not browser:
                    await safe_send(
                        {
                            "type": "log",
                            "data": ">> 安全政策已停用遠端指定本機瀏覽器 Cookie（如需本機啟用請設定 ALLOW_WEB_BROWSER_COOKIES=1）。",
                        }
                    )
                elif browser:
                    await safe_send(
                        {
                            "type": "log",
                            "data": f">> 嘗試自動調用本機 [{browser.capitalize()}] Cookie...",
                        }
                    )

                engine = UniversalDownloaderEngine(
                    on_progress=lambda pct: send_async(
                        {"type": "progress", "percent": pct, "desc": f"下載進度：{pct}%"}
                    ),
                    on_status=lambda desc: send_async({"type": "status", "desc": desc}),
                    on_log=lambda msg: send_async({"type": "log", "data": msg}),
                    is_cancelled=cancel_event.is_set,
                )

                download_call = functools.partial(
                    engine.download,
                    url=url,
                    save_path=str(DOWNLOAD_DIR),
                    quality_option=fmt,
                    cookie_file=cookie_file,
                    browser_name=browser,
                    filename_template="%(title).60s [%(id)s].%(ext)s",
                )
                download_future = loop.run_in_executor(None, download_call)

                while not download_future.done():
                    recv_task = asyncio.create_task(ws.receive_json())
                    done, _ = await asyncio.wait(
                        {download_future, recv_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if recv_task in done:
                        try:
                            ctrl_msg = recv_task.result()
                            if ctrl_msg.get("action") == "cancel":
                                cancel_event.set()
                                await safe_send({"type": "log", "data": ">> 收到中止指令，正在停止任務..."})
                        except WebSocketDisconnect:
                            ws_closed = True
                            cancel_event.set()
                            break
                        except Exception:
                            ws_closed = True
                            cancel_event.set()
                            break
                    else:
                        recv_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await recv_task

                if ws_closed:
                    with contextlib.suppress(Exception):
                        await download_future
                    _cleanup_partial_artifacts(DOWNLOAD_DIR, started_at)
                    return

                result = await download_future
                if not result.filepath or not os.path.exists(result.filepath):
                    raise RuntimeError("下載已完成，但找不到輸出檔案。")

                filename = os.path.basename(result.filepath)
                encoded_name = urllib.parse.quote(filename, safe="")
                await safe_send(
                    {
                        "type": "finished",
                        "success": True,
                        "title": result.title,
                        "download_url": f"/download/{encoded_name}",
                    }
                )
            except DownloadCancelledError:
                _cleanup_partial_artifacts(DOWNLOAD_DIR, started_at)
                await safe_send(
                    {"type": "finished", "success": False, "data": "任務已依使用者要求中止。"}
                )
            except Exception as exc:
                await safe_send({"type": "finished", "success": False, "data": str(exc)})
            finally:
                if temp_cloud_cookie:
                    _safe_delete(Path(temp_cloud_cookie))
                with _active_downloads_lock:
                    _active_downloads = max(0, _active_downloads - 1)
    except WebSocketDisconnect:
        ws_closed = True
