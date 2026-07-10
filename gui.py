"""Tkinter GUI: URL input, folder picker, progress bar, log."""
from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_ID = "PinterestBoardDownloader.App.1"
ICON_PATH = Path(__file__).parent / "icon.ico"


def _set_windows_app_id() -> None:
    """Tell Windows this is a distinct app so the shortcut's icon owns the taskbar slot."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (OSError, AttributeError):
        pass

from downloader import download_pins
from pinterest_client import (
    BoardNotFoundError,
    PinterestAPIError,
    PinterestClient,
    parse_board_url,
    sanitize_folder_name,
)

POLL_MS = 100


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Pinterest Board Downloader")
        root.geometry("640x480")
        if ICON_PATH.exists():
            try:
                root.iconbitmap(default=str(ICON_PATH))
            except tk.TclError:
                pass

        self.url_var = tk.StringVar()
        self.folder_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready.")

        self.events: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}

        frm = ttk.Frame(self.root)
        frm.pack(fill="both", expand=True, **pad)

        ttk.Label(frm, text="Board URL:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(frm, textvariable=self.url_var, width=60).grid(row=0, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(frm, text="Save to:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(frm, textvariable=self.folder_var).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Button(frm, text="Browse…", command=self._pick_folder).grid(row=1, column=2, **pad)

        self.action_btn = ttk.Button(frm, text="Download", command=self._on_action)
        self.action_btn.grid(row=2, column=0, columnspan=3, sticky="ew", **pad)

        self.progress = ttk.Progressbar(frm, mode="determinate")
        self.progress.grid(row=3, column=0, columnspan=3, sticky="ew", **pad)

        ttk.Label(frm, textvariable=self.status_var).grid(row=4, column=0, columnspan=3, sticky="w", **pad)

        log_frame = ttk.Frame(frm)
        log_frame.grid(row=5, column=0, columnspan=3, sticky="nsew", **pad)
        self.log = tk.Text(log_frame, height=15, wrap="word", state="disabled")
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(5, weight=1)

    def _pick_folder(self) -> None:
        path = filedialog.askdirectory()
        if path:
            self.folder_var.set(path)

    def _on_action(self) -> None:
        if self.worker and self.worker.is_alive():
            self.cancel_event.set()
            self.status_var.set("Cancelling…")
            self.action_btn.configure(state="disabled")
            return
        self._start_download()

    def _start_download(self) -> None:
        url = self.url_var.get().strip()
        folder = self.folder_var.get().strip()
        if not url:
            messagebox.showerror("Missing input", "Please enter a board URL.")
            return
        if not folder:
            messagebox.showerror("Missing input", "Please pick an output folder.")
            return
        try:
            username, slug = parse_board_url(url)
        except ValueError as e:
            messagebox.showerror("Invalid URL", str(e))
            return

        self._clear_log()
        self._log(f"Starting: {username}/{slug}")
        self.progress.configure(mode="indeterminate")
        self.progress.start(80)
        self.status_var.set("Fetching board…")
        self.action_btn.configure(text="Cancel")
        self.cancel_event = threading.Event()

        self.worker = threading.Thread(
            target=self._worker_main,
            args=(username, slug, Path(folder)),
            daemon=True,
        )
        self.worker.start()
        self.root.after(POLL_MS, self._drain_events)

    def _worker_main(self, username: str, slug: str, base_folder: Path) -> None:
        try:
            client = PinterestClient()
            board = client.fetch_board(username, slug)
            self.events.put({"kind": "board", "board": board})

            out_dir = base_folder / sanitize_folder_name(board.name)
            pins = list(client.iter_pins(board, source_url=f"/{username}/{slug}/"))
            self.events.put({"kind": "pins-listed", "count": len(pins)})

            download_pins(
                pins,
                out_dir,
                on_progress=self.events.put,
                cancel_event=self.cancel_event,
            )
        except BoardNotFoundError as e:
            self.events.put({"kind": "error", "detail": f"Board not found or private: {e}"})
        except PinterestAPIError as e:
            self.events.put({"kind": "error", "detail": f"Pinterest API changed: {e}"})
        except Exception as e:
            self.events.put({"kind": "error", "detail": f"{type(e).__name__}: {e}"})
        finally:
            self.events.put({"kind": "worker-done"})

    def _drain_events(self) -> None:
        try:
            while True:
                ev = self.events.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass
        if self.worker and self.worker.is_alive():
            self.root.after(POLL_MS, self._drain_events)

    def _handle_event(self, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "board":
            board = ev["board"]
            self._log(f"Board: {board.name} ({board.pin_count} pins)")
        elif kind == "pins-listed":
            count = ev["count"]
            self._log(f"Found {count} pins to process.")
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(count, 1), value=0)
            self.status_var.set(f"Downloading 0 / {count}…")
            self._total = count
            self._done = 0
        elif kind == "started":
            pass
        elif kind in ("downloaded", "skipped", "failed"):
            self._done = getattr(self, "_done", 0) + 1
            total = getattr(self, "_total", 0)
            self.progress.configure(value=self._done)
            self.status_var.set(f"Downloading {self._done} / {total}…")
            if kind == "failed":
                self._log(f"FAILED {ev['pin_id']}: {ev.get('detail','?')}")
            elif kind == "skipped":
                self._log(f"skipped {ev['pin_id']} (already have it)")
            else:
                self._log(f"downloaded {ev['pin_id']} → {ev.get('detail','')}")
        elif kind == "finished":
            s = ev["stats"]
            self._log(f"Done. downloaded={s.downloaded} skipped={s.skipped} failed={s.failed}")
            self.status_var.set(
                f"Done. {s.downloaded} downloaded, {s.skipped} skipped, {s.failed} failed."
            )
        elif kind == "error":
            self._log(f"ERROR: {ev['detail']}")
            self.status_var.set("Error — see log.")
        elif kind == "worker-done":
            self.progress.stop()
            self.action_btn.configure(text="Download", state="normal")

    def _log(self, msg: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")


def run() -> None:
    _set_windows_app_id()
    root = tk.Tk()
    App(root)
    root.mainloop()
