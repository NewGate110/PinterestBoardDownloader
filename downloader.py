"""Thread-pooled image downloader with skip-if-exists, retry, and cancel."""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlparse

import requests

from pinterest_client import Pin, USER_AGENT

MAX_WORKERS = 6
CHUNK_SIZE = 64 * 1024
RETRY_DELAYS = (1.0, 2.0, 4.0)


@dataclass
class Stats:
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0


ProgressEvent = dict  # {"kind": "started"|"done"|"skipped"|"failed"|"finished", ...}


def _extension_for(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _download_one(
    pin: Pin,
    out_dir: Path,
    session: requests.Session,
    cancel_event: threading.Event,
) -> tuple[str, str]:
    """Return (status, detail). status is 'downloaded' | 'skipped' | 'failed'."""
    ext = _extension_for(pin.image_url)
    target = out_dir / f"{pin.id}{ext}"
    if target.exists():
        return ("skipped", str(target.name))

    if cancel_event.is_set():
        return ("failed", "cancelled")

    part = target.with_suffix(target.suffix + ".part")
    last_err: Optional[str] = None

    for attempt in range(len(RETRY_DELAYS) + 1):
        if cancel_event.is_set():
            _safe_unlink(part)
            return ("failed", "cancelled")
        try:
            with session.get(pin.image_url, stream=True, timeout=30) as r:
                if r.status_code == 429:
                    last_err = "HTTP 429 rate-limited"
                    if attempt < len(RETRY_DELAYS):
                        time.sleep(RETRY_DELAYS[attempt])
                        continue
                    _safe_unlink(part)
                    return ("failed", last_err)
                r.raise_for_status()
                with open(part, "wb") as f:
                    for chunk in r.iter_content(CHUNK_SIZE):
                        if cancel_event.is_set():
                            f.close()
                            _safe_unlink(part)
                            return ("failed", "cancelled")
                        if chunk:
                            f.write(chunk)
            os.replace(part, target)
            return ("downloaded", str(target.name))
        except requests.RequestException as e:
            last_err = f"{type(e).__name__}: {e}"
            _safe_unlink(part)
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            return ("failed", last_err)

    return ("failed", last_err or "unknown error")


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def download_pins(
    pins: Iterable[Pin],
    out_dir: Path,
    on_progress: Callable[[ProgressEvent], None],
    cancel_event: Optional[threading.Event] = None,
    session: Optional[requests.Session] = None,
    max_workers: int = MAX_WORKERS,
) -> Stats:
    out_dir.mkdir(parents=True, exist_ok=True)
    cancel_event = cancel_event or threading.Event()
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    stats = Stats()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for pin in pins:
            if cancel_event.is_set():
                break
            fut = pool.submit(_download_one, pin, out_dir, session, cancel_event)
            futures[fut] = pin
            on_progress({"kind": "started", "pin_id": pin.id})

        for fut in as_completed(futures):
            pin = futures[fut]
            try:
                status, detail = fut.result()
            except Exception as e:
                status, detail = "failed", f"{type(e).__name__}: {e}"

            if status == "downloaded":
                stats.downloaded += 1
            elif status == "skipped":
                stats.skipped += 1
            else:
                stats.failed += 1

            on_progress({"kind": status, "pin_id": pin.id, "detail": detail})

    on_progress({"kind": "finished", "stats": stats})
    return stats
