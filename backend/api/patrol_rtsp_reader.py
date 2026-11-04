"""
单线程拉取 RTSP 子码流，缓存最新 JPEG 帧，供 /api/patrol/camera-mjpeg 多客户端复用。

不走 OpenCV 解码：直接用 ffmpeg 把 RTSP 转成 MJPEG 字节流，再按 JPEG 帧边界切出最新一帧。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Optional

from django.conf import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_stop_evt = threading.Event()
_worker: Optional[threading.Thread] = None
_worker_url: Optional[str] = None
_latest_jpeg = b""
_proc: Optional[subprocess.Popen] = None


def _ffmpeg_bin() -> str:
    configured = (
        getattr(settings, "PATROL_FFMPEG_PATH", None)
        or os.environ.get("PATROL_FFMPEG_PATH")
        or ""
    ).strip()
    if configured:
        return configured
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"D:\ffmpeg\bin\ffmpeg.exe",
        r"D:\oopz\ffmpeg.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    return "ffmpeg"


def _stop_proc() -> None:
    global _proc
    proc = _proc
    _proc = None
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        logger.exception("patrol_rtsp_reader: 停止 ffmpeg 失败")
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass


def _extract_latest_jpeg(buf: bytearray) -> None:
    """从缓冲中取出最近完整 JPEG（SOI..EOI），并丢弃已消费前缀。"""
    global _latest_jpeg
    soi = b"\xff\xd8"
    eoi = b"\xff\xd9"
    last_frame = b""
    while True:
        start = buf.find(soi)
        if start < 0:
            if len(buf) > 2:
                del buf[:-2]
            break
        if start > 0:
            del buf[:start]
        end = buf.find(eoi, 2)
        if end < 0:
            if len(buf) > 8 * 1024 * 1024:
                del buf[:-1024]
            break
        frame = bytes(buf[: end + 2])
        del buf[: end + 2]
        last_frame = frame
    if last_frame:
        with _lock:
            _latest_jpeg = last_frame


def _run(url: str) -> None:
    global _proc
    ffmpeg = _ffmpeg_bin()
    # image2pipe/mjpeg 直接输出 JPEG 序列，避免 OpenCV 解码再编码
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
        "-i",
        url,
        "-an",
        "-vsync",
        "0",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "5",
        "-",
    ]
    backoff = 0.5
    while not _stop_evt.is_set():
        try:
            logger.info("patrol_rtsp_reader: 启动 ffmpeg 拉流 url=%s bin=%s", url, ffmpeg)
            _proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                # stderr 用 DEVNULL，避免 PIPE 写满导致 ffmpeg 阻塞
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                bufsize=0,
            )
            assert _proc.stdout is not None
            buf = bytearray()
            while not _stop_evt.is_set():
                if _proc.poll() is not None:
                    logger.warning(
                        "patrol_rtsp_reader: ffmpeg 退出 exit=%s",
                        _proc.returncode,
                    )
                    break
                chunk = _proc.stdout.read(4096)
                if not chunk:
                    time.sleep(0.01)
                    continue
                buf.extend(chunk)
                _extract_latest_jpeg(buf)
            backoff = 0.5
        except FileNotFoundError:
            logger.error("patrol_rtsp_reader: 未找到 ffmpeg，可设置 PATROL_FFMPEG_PATH")
            time.sleep(3.0)
        except Exception:
            logger.exception("patrol_rtsp_reader: 拉流异常")
            time.sleep(backoff)
            backoff = min(5.0, backoff * 1.5)
        finally:
            _stop_proc()
        if not _stop_evt.is_set():
            time.sleep(backoff)


def ensure_rtsp_reader(url: str) -> None:
    global _worker, _worker_url, _stop_evt
    url = (url or "").strip()
    if not url:
        return
    with _lock:
        if _worker is not None and _worker.is_alive() and _worker_url == url:
            return
        _stop_evt.set()
        _stop_proc()
        if _worker is not None:
            _worker.join(timeout=2.5)
        _stop_evt = threading.Event()
        _worker_url = url
        _worker = threading.Thread(target=_run, args=(url,), daemon=True, name="patrol-rtsp-reader")
        _worker.start()


def get_latest_jpeg() -> bytes:
    with _lock:
        return _latest_jpeg


def configured_rtsp_url() -> str:
    return (getattr(settings, "PATROL_RAW_CAMERA_RTSP_URL", None) or "").strip()
