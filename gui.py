import ctypes
from ctypes import wintypes
import logging
import os
import queue
import socket as _socket
import threading
import time
import tkinter as tk
import webbrowser
from enum import Enum, auto
from tkinter import filedialog, font as tkfont, ttk, messagebox
from typing import List, Tuple

from PIL import Image, ImageOps, ImageTk

from core import DIR_DOWNLOADS, get_resource_path, get_base_path, APP_VERSION, parse_book, volume_input
from desktop import load_history, save_history, export_summary, trusts_kernel, remember_kernel
from jobs import Job, run_job, startup_issues
from kernels import PACKER_REPO, inspect_kernel
from publication import JobResult
from scraper import NovelScraper, NovelInfo
from updater import check_updates, update_text


_SINGLE_INSTANCE_PORT = 19876
_lock_socket = None
_SHOW = b"BND/1 show\n"
_ACK = b"BND/1 OK\n"
_VERIFIED = "#146B3A"
_UNVERIFIED = "#895B00"  # 白／淺灰底用深金黃色，避免亮黃字難以閱讀。
_MUTED = "#595959"


def _read_handshake(conn, expected):
    """TCP 可能分段到達；整次比對共用一秒，而非每段重設一秒。"""
    deadline = time.monotonic() + 1
    data = b""
    while len(data) < len(expected):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        conn.settimeout(remaining)
        part = conn.recv(32)
        if not part:
            return False
        data += part
        if not expected.startswith(data):
            return False
    return data == expected


def _listen_for_reactivation(app: 'Application'):
    listener, events = _lock_socket, app.events

    def _server():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            try:
                with conn:
                    if _read_handshake(conn, _SHOW):
                        events.put((None, "show", None))
                        conn.sendall(_ACK)
            except OSError:
                continue
    thread = threading.Thread(target=_server, daemon=True)
    thread.start()
    return thread


def _bring_to_front(app: 'Application'):
    app.deiconify()
    app.lift()
    app.focus_force()
    try:
        ctypes.windll.user32.FlashWindow(int(app.wm_frame()), True)
    except Exception:
        pass


def ensure_single_instance() -> bool:
    """已確認喚回才回傳 False；無關埠或無回應明示衝突。"""
    global _lock_socket
    addr = ("127.0.0.1", _SINGLE_INSTANCE_PORT)
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        if hasattr(_socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(addr)
        sock.listen(5)
        _lock_socket = sock
        return True
    except OSError:
        sock.close()
    try:
        with _socket.create_connection(addr, timeout=1) as client:
            client.sendall(_SHOW)
            if _read_handshake(client, _ACK):
                return False
    except OSError:
        pass
    raise OSError("無法確認既有視窗，請檢查程式是否仍在執行或本機連接埠遭占用。")


class AppState(Enum):
    IDLE = auto()
    CHECKING = auto()
    DOWNLOADING = auto()

class LogHandler(logging.Handler):
    def __init__(self, lines):
        super().__init__()
        self.lines = lines
        self.omitted = 0

    def emit(self, record):
        # 背景程序不觸碰任何 Tk 物件；原始日誌仍獨立寫入檔案。
        try:
            self.lines.put_nowait((self.format(record)[:4096], record.levelname))
        except queue.Full:
            self.omitted += 1

    def take_omitted(self):
        self.acquire()
        try:
            count, self.omitted = self.omitted, 0
            return count
        finally:
            self.release()


def _work_area(root):
    """主要顯示器可用區域，不包含工作列；Tk 已採用系統 DPI。"""
    rect = wintypes.RECT()
    if os.name == "nt" and ctypes.windll.user32.SystemParametersInfoW(
            0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


class Application(tk.Tk):
    def px(self, value):
        """只縮放像素常數；Tk 的字級、字元寬度和行數不再乘一次。"""
        return round(value * self.ui_scale)

    def __init__(self):
        super().__init__()
        self.title(f"嗶哩輕小說自動下載與繁化工具 {APP_VERSION}")
        
        # 嘗試載入視窗圖示
        icon_path = get_resource_path('icon.ico')
        if icon_path.exists():
            try:
                self.iconbitmap(str(icon_path))
            except Exception as e:
                logging.warning(f"無法載入視窗圖示: {e}")
                
        left, top, area_w, area_h = _work_area(self)
        self.ui_scale = round(self.winfo_fpixels("1i")) / 96
        width = min(self.px(1024), area_w - self.px(24))
        height = min(self.px(768), area_h - self.px(72))
        self.compact = height < self.px(650)
        self.short = height < self.px(515)
        self.configure(padx=self.px(10), pady=self.px(5))

        self.cover_size = tuple(self.px(n) for n in ((150, 210) if self.compact else (200, 280)))
        # 只取一次較大的底圖；縮放時從同一張重繪，不再下載或反覆放大縮圖。
        self.max_cover_size = (self.px(340), self.px(476))
        self.scraper = NovelScraper(cover_size=self.max_cover_size)
        self._cover_source = self._cover_timer = None
        self._wide_preview = None
        self.app_state = AppState.IDLE
        self.events = queue.SimpleQueue()
        self.lines = queue.Queue(maxsize=1000)
        self.job = self.worker = self.last_result = None
        self.closing = self.confirming = self.cleanup_blocked = False
        self.last_checked_url = ""
        self.preview_titles = None

        self._update_results = None       # 更新檢查結果，主程式與核心下載器各一筆
        self._update_checking = False
        self._update_menu_added = False
        self._update_win = None

        self.withdraw()
        self.create_widgets()
        self.update_idletasks()
        # 設定選單後再指定用戶區大小，以免 Windows 從內容高度扣掉選單。
        x = left + (area_w - width) // 2
        y = top + max(0, (area_h - height - self.px(60)) // 2)
        self.minsize(min(width, self.px(840)), min(height, self.px(600)))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.deiconify()
        self.setup_logging()
        self._poll_id = self.after(40, self._poll)
        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        self._start_update_check()
        issues = startup_issues(get_base_path())
        if issues:
            messagebox.showwarning("上次工作待核對", "\n".join(issues[:4]) +
                "\n請核對兩側檔案與工作目錄的紀錄，保留未確認的資料。入庫暫停。")

    def _load_history(self):
        try:
            return load_history(get_base_path())
        except OSError as exc:
            logging.warning("歷史紀錄讀取失敗：%s", exc)
            return []

    def _save_to_history(self, url, title):
        try:
            save_history(get_base_path(), url, title)
        except (OSError, ValueError) as exc:
            logging.warning("歷史紀錄未儲存：%s", exc)


    def _show_history_menu(self):
        history = self._load_history()
        if not history:
            messagebox.showinfo("下載歷史", "目前尚無下載記錄。")
            return
        
        menu = tk.Menu(self, tearoff=0)
        for item in history:
            label = f"{item['title']}  ({item.get('time', '')})"
            if len(label) > 40: label = label[:37] + "..."
            menu.add_command(
                label=label,
                command=lambda u=item['url']: self._fill_url_from_history(u)
            )
        
        x = self.history_btn.winfo_rootx()
        y = self.history_btn.winfo_rooty() + self.history_btn.winfo_height()
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _fill_url_from_history(self, url: str):
        if self._busy():
            return
        self.url_var.set(url)
        self.entry_url.configure(foreground="black")
        self.check_novel_info()

    def _busy(self):
        return self.job is not None or self.confirming or self.closing or self.cleanup_blocked

    def _confirm(self, title, text):
        self.confirming = True
        try:
            return messagebox.askyesno(title, text)
        finally:
            self.confirming = False

    def _ask_kernel(self, choice):
        win = tk.Toplevel(self)
        win.title("使用未驗收的下載核心？")
        win.transient(self)
        win.resizable(False, False)
        frame = ttk.Frame(win, padding=self.px(15))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="此版本未經本工具驗收，可能與下載流程不相容。\n"
                  "執行檔可存取你的檔案。請核對來源與雜湊；來源不明請取消。",
                  wraplength=self.px(480)).pack(anchor="w")
        ttk.Label(frame, text=choice.path.name, wraplength=self.px(480)).pack(anchor="w", pady=6)
        ttk.Label(frame, text="SHA-256").pack(anchor="w")
        digest = ttk.Entry(frame, width=66, font=("Consolas", 9))
        digest.insert(0, choice.sha256)
        digest.configure(state="readonly")
        digest.pack(fill="x")
        remember = tk.BooleanVar(win, value=False)
        ttk.Checkbutton(frame, text="記住這個核心（檔案內容改變時再次詢問）",
                        variable=remember).pack(anchor="w", pady=self.px(10))
        accepted = False

        def accept():
            nonlocal accepted
            accepted = True
            win.destroy()

        cancel = ttk.Button(frame, text="取消", command=win.destroy)
        cancel.pack(side="right")
        ttk.Button(frame, text="繼續使用", command=accept).pack(side="right", padx=6)
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        x = self.winfo_rootx() + (self.winfo_width() - win.winfo_width()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - win.winfo_height()) // 2
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        win.grab_set()
        cancel.focus_set()
        self.wait_window(win)
        return accepted, remember.get()

    def _choose_kernel(self):
        base = get_base_path()
        self.confirming = True
        try:
            choice = inspect_kernel(base)
            if not choice.is_default and not trusts_kernel(base, choice.sha256):
                accepted, remember = self._ask_kernel(choice)
                if not accepted:
                    return None
                if remember:
                    try:
                        remember_kernel(base, choice.sha256)
                    except OSError:
                        messagebox.showwarning("本次使用", "信任紀錄未儲存，下次仍會詢問。")
            return choice
        except ValueError as exc:
            messagebox.showwarning("下載核心", str(exc))
            return None
        finally:
            self.confirming = False

    def _clear_kernel_trust(self):
        try:
            remember_kernel(get_base_path(), None)
            messagebox.showinfo("下載核心", "已清除信任紀錄，下次使用未驗收版本時會再詢問。")
        except OSError as exc:
            messagebox.showerror("清除信任紀錄失敗", str(exc))

    def on_closing(self):
        if self.closing or self.confirming:
            return
        if self.cleanup_blocked:
            messagebox.showwarning("尚未完成收尾", "請先核對本次工作目錄與下載程序，請勿重複啟動。")
            return
        if self.job and not self.job.cancel.is_set():
            if not self._confirm("退出確認", "取消目前工作並等待收尾後關閉？"):
                return
        self.closing = True
        if self.job:
            self._request_cancel()
            self.close_since = time.monotonic()
        else:
            self.destroy()

    def destroy(self):
        self._clear_cover_source()
        for widget in (self.title_text, self.author_text, self.meta_text, self.update_text):
            if getattr(widget, "_size_callback", None):
                widget.after_cancel(widget._size_callback)
        if getattr(self, "_poll_id", None):
            self.after_cancel(self._poll_id)
            self._poll_id = None
        super().destroy()

    def _open_work(self):
        if self.last_result and self.last_result.work.is_dir():
            try:
                os.startfile(str(self.last_result.work))
            except OSError as exc:
                messagebox.showerror("開啟工作位置失敗", str(exc))
        else:
            messagebox.showinfo("本次工作", "目前沒有保留的工作目錄。")

    def _export_summary(self):
        if not self.last_result:
            messagebox.showinfo("診斷摘要", "尚無工作結果。")
            return
        filename = filedialog.asksaveasfilename(title="匯出去識別診斷摘要（請使用新檔名）",
                                              defaultextension=".txt")
        if filename:
            try:
                export_summary(filename, self.last_result)
            except OSError as exc:
                messagebox.showerror("診斷匯出失敗", str(exc))


    def create_widgets(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.rowconfigure(3, weight=3, minsize=self.px(125 if self.short else 155))
        self._build_menu()
        self._build_url_frame()
        self._build_settings_frame()
        self._build_run_frame()
        self._build_bottom_frame()

    def _build_menu(self):
        self.menubar = tk.Menu(self)
        file_menu = tk.Menu(self.menubar, tearoff=0)
        file_menu.add_command(label="開啟下載資料夾", command=self._open_downloads_folder)
        file_menu.add_command(label="開啟本次工作位置", command=self._open_work)
        file_menu.add_command(label="匯出去識別診斷摘要…", command=self._export_summary)
        file_menu.add_separator()
        file_menu.add_command(label="開啟下載核心資料夾", command=self._open_tools)
        file_menu.add_command(label="清除核心信任紀錄", command=self._clear_kernel_trust)
        self.menubar.add_cascade(label="檔案", menu=file_menu)
        help_menu = tk.Menu(self.menubar, tearoff=0)
        help_menu.add_command(label="檢查更新", command=lambda: self._show_update_window(recheck=True))
        help_menu.add_command(label="關於", command=self._show_about)
        self.menubar.add_cascade(label="說明", menu=help_menu)
        self.config(menu=self.menubar)

    def _show_about(self):
        win = tk.Toplevel(self)
        win.title("關於")
        win.resizable(False, False)
        win.transient(self)
        icon_path = get_resource_path('icon.ico')
        if icon_path.exists():
            try:
                win.iconbitmap(str(icon_path))
            except Exception:
                pass
        frm = ttk.Frame(win, padding=20)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"BiliNovelDownloader {APP_VERSION}",
                  font=("Microsoft JhengHei", 12, "bold")).pack(anchor="w")
        ttk.Label(frm, text="嗶哩輕小說自動下載與繁化工具").pack(anchor="w", pady=(0, 10))

        def add_link(text, url):
            lbl = ttk.Label(frm, text=text, foreground="#0066CC", cursor="hand2")
            lbl.pack(anchor="w")
            lbl.bind("<Button-1>", lambda e: webbrowser.open(url))

        add_link("https://github.com/allen3206/BiliNovelDownloader",
                 "https://github.com/allen3206/BiliNovelDownloader")
        ttk.Label(frm, text="\n核心下載功能由 bili_novel_packer（Montaro2017）提供").pack(anchor="w")
        add_link("https://github.com/Montaro2017/bili_novel_packer",
                 "https://github.com/Montaro2017/bili_novel_packer")
        ttk.Label(frm, text="\nMIT License").pack(anchor="w")

        btnf = ttk.Frame(frm)
        btnf.pack(fill="x", pady=(15, 0))
        ttk.Button(btnf, text="第三方授權", command=self._open_third_party_licenses).pack(side="left")

        # 置中於主視窗
        win.grab_set()
        win.update_idletasks()
        w, h = win.winfo_width(), win.winfo_height()
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + (self.winfo_height() - h) // 2
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def _open_third_party_licenses(self):
        path = get_base_path() / 'THIRD_PARTY_LICENSES.txt'
        if not path.exists():
            messagebox.showinfo("第三方授權", "找不到 THIRD_PARTY_LICENSES.txt。")
            return
        try:
            os.startfile(str(path))
        except Exception:
            webbrowser.open(path.as_uri())

    def _open_tools(self):
        folder = get_base_path() / "tools"
        if not folder.is_dir():
            messagebox.showwarning("下載核心", "找不到 tools 資料夾，請重新解壓完整程式。")
            return
        try:
            os.startfile(str(folder))
        except OSError as exc:
            messagebox.showerror("開啟核心資料夾失敗", str(exc))

    def _open_downloads_folder(self):
        folder = get_base_path() / DIR_DOWNLOADS
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except Exception as e:
            messagebox.showerror("錯誤", f"無法開啟下載資料夾:\n{e}")

    def _start_update_check(self):
        """背景查一次更新，已在查則不重複啟動"""
        if self._update_checking:
            return
        self._update_checking = True
        self._refresh_update_window()
        try:
            threading.Thread(target=self._thread_check_updates, daemon=True).start()
        except RuntimeError:
            self._apply_update_results({})

    def _thread_check_updates(self):
        try:
            results = check_updates(get_base_path())
        except Exception:
            logging.exception("更新檢查失敗")
            results = {k: dict(status="network") for k in ("app", "packer")}
        self.events.put((None, "updates", results))

    def _apply_update_results(self, results):
        self._update_checking = False
        self._update_results = results
        available = any(r.get('status') == 'update' for r in results.values())
        if not self._update_menu_added and available:
            self.menubar.add_command(label="有可用更新",
                                     command=lambda: self._show_update_window(recheck=False))
            self._update_menu_added = True
        elif self._update_menu_added and not available:
            self.menubar.delete("有可用更新")
            self._update_menu_added = False
        self._refresh_update_window()

    def _show_update_window(self, recheck=False):
        if self._update_win is not None and self._update_win.winfo_exists():
            self._update_win.lift()
            self._update_win.focus_force()
        else:
            self._build_update_window()
        if recheck or self._update_results is None:
            self._start_update_check()
        self._refresh_update_window()

    def _build_update_window(self):
        win = tk.Toplevel(self)
        win.title("檢查更新")
        win.resizable(False, False)
        win.transient(self)
        icon_path = get_resource_path('icon.ico')
        if icon_path.exists():
            try:
                win.iconbitmap(str(icon_path))
            except Exception:
                pass
        frm = ttk.Frame(win, padding=20)
        frm.pack(fill="both", expand=True)

        self._upd_labels = {}
        for i, (key, name) in enumerate((("app", "主程式"), ("packer", "核心下載器"))):
            base = i * 2
            pad_top = (0, 0) if i == 0 else (10, 0)
            ttk.Label(frm, text=name, font=("Microsoft JhengHei", 10, "bold")).grid(
                row=base, column=0, sticky="w", pady=pad_top)
            local = ttk.Label(frm, text=APP_VERSION if key == "app" else "檢查中…", wraplength=self.px(340))
            local.grid(row=base, column=1, sticky="w", padx=(15, 0), pady=pad_top)
            ttk.Label(frm, text="上游可取得").grid(row=base + 1, column=0, sticky="w")
            latest = ttk.Label(frm, text="檢查中…", foreground="gray", wraplength=self.px(340))
            latest.grid(row=base + 1, column=1, sticky="w", padx=(15, 0))
            link = ttk.Label(frm, text="前往下載", foreground="#0066CC", cursor="hand2")
            link.grid(row=base + 1, column=2, sticky="w", padx=(10, 0))
            link.grid_remove()
            self._upd_labels[key] = {'local': local, 'latest': latest, 'link': link}

        self._upd_warn = ttk.Label(frm, text="", foreground=_UNVERIFIED, wraplength=self.px(420))
        self._upd_warn.grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))
        self._upd_warn.grid_remove()

        btnf = ttk.Frame(frm)
        btnf.grid(row=5, column=0, columnspan=3, sticky="e", pady=(15, 0))
        ttk.Button(btnf, text="核心上游版本頁", command=lambda: webbrowser.open(
            f"https://github.com/{PACKER_REPO}/releases")).pack(side="left", padx=(0, 5))
        self._upd_recheck_btn = ttk.Button(btnf, text="重新檢查",
                                           command=lambda: self._show_update_window(recheck=True))
        self._upd_recheck_btn.pack(side="left", padx=(0, 5))
        ttk.Button(btnf, text="關閉", command=win.destroy).pack(side="left")

        self._update_win = win
        win.grab_set()
        win.update_idletasks()
        w, h = win.winfo_width(), win.winfo_height()
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + (self.winfo_height() - h) // 2
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def _refresh_update_window(self):
        """把目前的檢查狀態反映到檢查更新視窗（未開啟時不做事）"""
        if self._update_win is None or not self._update_win.winfo_exists():
            return
        results = self._update_results or {}
        checking = self._update_checking
        for key in ('app', 'packer'):
            widgets = self._upd_labels[key]
            r = results.get(key)
            if checking or not r:
                widgets['local'].config(text=APP_VERSION if key == "app" else "檢查中…" if checking else "未確認",
                                        foreground=_MUTED)
                widgets['latest'].config(text="檢查中…" if checking else "—", foreground=_MUTED)
                widgets['link'].grid_remove()
                continue
            local = r.get("local") or "未確認"
            local_color = remote_color = _MUTED
            link = r.get("url") if r.get("status") == "update" else None
            if key == "packer":
                if r.get("detail"):
                    local += " · " + r["detail"]
                local_color = _VERIFIED if r.get("local_status") in ("approved", "baseline") else _UNVERIFIED
                if r.get("recommended"):
                    remote_color = _VERIFIED
                elif r.get("latest") or r.get("status") in ("unknown", "incomplete"):
                    remote_color = _UNVERIFIED
            elif r.get("status") in ("latest", "ahead"):
                remote_color = _VERIFIED
            elif link:
                remote_color = "#0066CC"
            widgets['local'].config(text=local, foreground=local_color)
            widgets['latest'].config(text=update_text(r, include_local=False), foreground=remote_color)
            if link:
                widgets['link'].bind("<Button-1>", lambda e, u=link: webbrowser.open(u))
                widgets['link'].grid()
            else:
                widgets['link'].grid_remove()

        statuses = [r.get('status') for r in results.values()]
        if checking:
            warn = ""
        elif 'ratelimit' in statuses:
            warn = "查詢過於頻繁，請稍後再試。"
        elif 'network' in statuses:
            warn = "無法取得更新資訊，請檢查網路連線。"
        else:
            warn = ""
        if warn:
            self._upd_warn.config(text=warn)
            self._upd_warn.grid()
        else:
            self._upd_warn.grid_remove()
        self._upd_recheck_btn.config(state="disabled" if checking else "normal")

    def _build_url_frame(self):
        frame_url = ttk.LabelFrame(self, text="小說來源與資訊預覽")
        frame_url.grid(row=0, column=0, sticky="nsew", pady=5)
        frame_url.columnconfigure(0, weight=1)
        frame_url.rowconfigure(1, weight=1)
        
        url_input_frame = tk.Frame(frame_url)
        url_input_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=5)
        
        ttk.Label(url_input_frame, text="輸入網址或數字 ID:").pack(side="left")
        self.url_var = tk.StringVar()
        self.placeholder = "例如：https://tw.linovelib.com/novel/2.html 或 2"
        self.entry_url = ttk.Entry(url_input_frame, textvariable=self.url_var, font=("Consolas", 11), width=12)
        self.entry_url.pack(side="left", fill="x", expand=True, padx=5)
        self.entry_url.bind("<Return>", self.check_novel_info)
        
        def on_focus_in(event):
            if self.url_var.get() == self.placeholder:
                self.url_var.set("")
                self.entry_url.configure(foreground="black")

        def on_focus_out(event):
            if not self.url_var.get().strip():
                self.url_var.set(self.placeholder)
                self.entry_url.configure(foreground="gray")

        self.entry_url.bind("<FocusIn>", on_focus_in)
        self.entry_url.bind("<FocusOut>", on_focus_out)
        self.url_var.set(self.placeholder)
        self.entry_url.configure(foreground="gray")
        
        self.check_btn = ttk.Button(url_input_frame, text="檢查並載入資訊", width=16, command=self.check_novel_info)
        self.check_btn.pack(side="left", padx=5)

        self.history_btn = ttk.Button(url_input_frame, text="歷史紀錄", command=self._show_history_menu)
        self.history_btn.pack(side="left", padx=5)

        self.go_url_btn = ttk.Button(url_input_frame, text="前往網址", command=self.open_url)
        self.go_url_btn.pack(side="left", padx=5)

        # 矮工作區或長書名時只捲動預覽，不把操作區和分卷表擠出視窗。
        viewport = tk.Canvas(frame_url, height=self.cover_size[1], width=1, highlightthickness=0)
        viewport.grid(row=1, column=0, sticky="nsew", padx=10, pady=5)
        scroll = ttk.Scrollbar(frame_url, orient="vertical", command=viewport.yview)
        viewport.configure(yscrollcommand=scroll.set)
        preview_frame = tk.Frame(viewport)
        item = viewport.create_window(0, 0, anchor="nw", window=preview_frame)

        def fit_preview(event=None):
            width, height = viewport.winfo_width(), viewport.winfo_height()
            if width > 1 and height > 1:
                self._resize_preview(width, height)
            needed = preview_frame.winfo_reqheight()
            viewport.itemconfigure(item, width=width, height=height if height >= needed else 0)
            viewport.configure(scrollregion=(0, 0, width, max(height, needed)))
            if needed > height:
                scroll.grid(row=1, column=1, sticky="ns", pady=5)
            else:
                scroll.grid_remove()

        viewport.bind("<Configure>", fit_preview)
        preview_frame.bind("<Configure>", fit_preview)
        self._fit_preview = fit_preview
        self._preview_canvas = viewport
        
        self.cover_container = tk.Frame(preview_frame, width=self.cover_size[0], height=self.cover_size[1], bg="lightgray")
        self.cover_container.pack(side="left", anchor="n", padx=(0, self.px(12)))
        self.cover_container.pack_propagate(False)
        
        self.cover_label = tk.Label(self.cover_container, text="封面縮圖預覽", bg="lightgray",
                                    borderwidth=0, highlightthickness=0, padx=0, pady=0,
                                    wraplength=self.cover_size[0])
        self.cover_label.pack(expand=True, fill="both")
        
        self._details = tk.Frame(preview_frame)
        self._details.pack(side="left", fill="both", expand=True)
        info_text_frame = self._metadata = tk.Frame(self._details)
        info_text_frame.grid(row=0, column=0, sticky="new")
        
        self.title_text = self._make_info_field(info_text_frame, ("Microsoft JhengHei", 12, "bold"))
        self.title_text.pack(fill="x", pady=(0, 5))
        self.author_text = self._make_info_field(info_text_frame, ("Microsoft JhengHei", 10))
        self.author_text.pack(fill="x", pady=2)
        self.meta_text = self._make_info_field(info_text_frame, ("Microsoft JhengHei", 10))
        self.meta_text.pack(fill="x", pady=2)
        self.update_text = self._make_info_field(info_text_frame, ("Microsoft JhengHei", 10))
        self.update_text.pack(fill="x", pady=2)

        self._set_info_field(self.title_text, "書名：尚未載入")
        self._set_info_field(self.author_text, "-")
        self._set_info_field(self.meta_text, "-")
        self._set_info_field(self.update_text, "-")
        
        self._description = tk.Frame(self._details)
        ttk.Label(self._description, text="簡介：", font=("Microsoft JhengHei", 10)).pack(anchor="nw", pady=(2, 0))

        desc_container = tk.Frame(self._description)
        desc_container.pack(anchor="nw", fill="both", expand=True, pady=(0, 5))
        desc_container.columnconfigure(0, weight=1)
        desc_container.rowconfigure(0, weight=1)

        desc_v_scroll = ttk.Scrollbar(desc_container, orient="vertical")
        self.desc_text = tk.Text(desc_container, height=2, font=("Microsoft JhengHei", 10), foreground="black",
                                 wrap="word", borderwidth=0, highlightthickness=0, insertwidth=0)
        self.desc_text.bind("<Key>", self._readonly_text_key)  # 唯讀但可選取

        def set_desc_sb(first, last):
            if float(first) <= 0.0 and float(last) >= 1.0:
                desc_v_scroll.grid_remove()
            else:
                desc_v_scroll.grid(row=0, column=1, sticky="ns")
            desc_v_scroll.set(first, last)

        self.desc_text.config(yscrollcommand=set_desc_sb)
        desc_v_scroll.config(command=self.desc_text.yview)

        self.desc_text.config(bg=self.cget("bg"))
        self.desc_text.grid(row=0, column=0, sticky="nsew")
        self._set_desc("-")

        self.status_label = ttk.Label(self._details, text="", foreground="blue")
        self._layout_details(False)

    def _layout_details(self, wide):
        if self._wide_preview == wide:
            return
        self._wide_preview = wide
        # 寬螢幕不把單行簡介拉滿整個桌面，讓書目、簡介並排。
        frame = self._details
        frame.columnconfigure(0, weight=2, uniform="preview")
        frame.columnconfigure(1, weight=3 if wide else 0, uniform="preview" if wide else "")
        frame.rowconfigure(1, weight=0 if wide else 1)
        frame.rowconfigure(2, weight=1 if wide else 0)
        self._description.grid(row=0 if wide else 1, column=1 if wide else 0,
                               rowspan=3 if wide else 1, sticky="nsew",
                               padx=(self.px(16) if wide else 0, 0))
        self.status_label.grid(row=1 if wide else 2, column=0, sticky="nw", pady=(5, 0))

    def _resize_preview(self, width, height):
        # 以主視窗寬度切換，避免捲軸顯隱在臨界寬度引發反覆排版。
        self._layout_details(self.winfo_width() >= self.px(1350))
        h = min(self.max_cover_size[1], max(self.px(168), min(height, width * 7 // 20)))
        box = (round(h * 5 / 7), h)
        if box == self.cover_size:
            return
        self.cover_size = box
        self.cover_container.configure(width=box[0], height=box[1])
        self.cover_label.configure(wraplength=box[0])
        if self._cover_source is not None:
            if self._cover_timer is not None:
                self.after_cancel(self._cover_timer)
            self._cover_timer = self.after(90, self._draw_cover)

    def _readonly_text_key(self, event):
        """讓 Text 唯讀但仍可選取, 複製"""
        if event.state & 0x0004 and event.keysym.lower() in ("c", "insert"):
            return  # Ctrl+C, Ctrl+Insert 複製
        if not (event.state & 0x0004) and event.keysym in (
            "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next",
            "Shift_L", "Shift_R", "Control_L", "Control_R",
        ):
            return  # 移動游標與選取用的鍵
        return "break"

    def _autosize_info_field(self, widget):
        """依實際換行後的顯示行數調整 Text 高度，讓長字串完整顯示不被裁切"""
        if widget.winfo_width() <= 1:
            return
        try:
            res = widget.count("1.0", "end-1c", "displaylines")
            n = res[0] if isinstance(res, tuple) else res
        except Exception:
            n = 1
        n = min(2 if self.compact else 3, int(n or 0) + 1)
        if int(widget.cget("height")) != n:
            widget.configure(height=n)
            self.after_idle(self._fit_preview)

    def _make_info_field(self, parent, font):
        """建立唯讀、可選取、會自動換行並依內容調整高度的資訊欄位"""
        txt = tk.Text(parent, font=font, height=1, wrap="word", relief="flat",
                      borderwidth=0, highlightthickness=0, padx=0, pady=0,
                      insertwidth=0, bg=self.cget("bg"))
        txt.bind("<Key>", self._readonly_text_key)
        txt.bind("<Configure>", lambda e, w=txt: self._autosize_info_field(w))
        return txt

    def _set_info_field(self, widget, text):
        """更新資訊欄位內容並在版面就緒後重算高度"""
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        if getattr(widget, "_size_callback", None):
            widget.after_cancel(widget._size_callback)
        widget._size_callback = widget.after_idle(lambda: self._autosize_info_field(widget))

    def _set_desc(self, text):
        """更新簡介內容（唯讀 Text，免切換 state）"""
        self.desc_text.delete("1.0", "end")
        self.desc_text.insert("1.0", text)

    def _build_settings_frame(self):
        # 設定區塊_分卷下載與進階選項
        settings_container = tk.Frame(self)
        settings_container.grid(row=1, column=0, sticky="ew", pady=2)

        # 2. 分卷下載設定
        frame_vol = ttk.LabelFrame(settings_container, text="分卷下載設定")
        frame_vol.pack(side="left", fill="both", expand=True, padx=(0, 5))
        
        self.vol_mode_var = tk.StringVar(value="all")
        ttk.Radiobutton(frame_vol, text="下載全部分卷", variable=self.vol_mode_var, value="all", command=self.on_vol_mode_change).grid(row=0, column=0, sticky="w", padx=10, pady=2)
        ttk.Radiobutton(frame_vol, text="下載指定範圍：", variable=self.vol_mode_var, value="specific", command=self.on_vol_mode_change).grid(row=1, column=0, sticky="w", padx=10, pady=2)
        
        self.vol_specific_var = tk.StringVar()
        self.vol_entry = ttk.Entry(frame_vol, textvariable=self.vol_specific_var, state="disabled", width=15)
        self.vol_entry.grid(row=1, column=1, sticky="w", padx=5)
        ttk.Label(frame_vol, text="例：1,2-9,11（參考下方分卷編號）", foreground="gray",
                  font=("Microsoft JhengHei", 9)).grid(row=0, column=1, sticky="w", padx=5)
        
        # 3. 進階選項
        frame_opt = ttk.LabelFrame(settings_container, text="進階選項")
        frame_opt.pack(side="left", fill="both", expand=True, padx=(5, 0))
        
        self.merge_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame_opt, text="合併選取的分卷為單一檔案", variable=self.merge_var).pack(anchor="w", padx=10, pady=2)
        self.title_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame_opt, text="在每章開頭添加章節標題", variable=self.title_var).pack(anchor="w", padx=10, pady=2)
        
        self.options = frame_vol.winfo_children() + frame_opt.winfo_children()

    def _build_run_frame(self):
        # 4. 狀態與執行
        frame_run = tk.Frame(self)
        frame_run.grid(row=2, column=0, sticky="ew", pady=5)
        
        self.start_btn = ttk.Button(frame_run, text="開始下載", command=self.start_process, width=20)
        self.start_btn.pack(side="left" if self.short else "top", pady=(0, 2))
        
        self.progress_var = tk.StringVar(value="")
        ttk.Label(frame_run, textvariable=self.progress_var, font=("Microsoft JhengHei", 10),
                  foreground="black").pack(side="left" if self.short else "top", expand=self.short)

        self.progress_width = 150 if self.short else 500
        self.progress_canvas = tk.Canvas(frame_run, width=self.px(self.progress_width), height=self.px(14), bg='#E0E0E0', highlightthickness=0)
        self.progress_rect = self.progress_canvas.create_rectangle(0, 0, 0, 0, fill='#06B025', width=0)
        
    def _build_bottom_frame(self):
        # 下方區塊_分卷對照表與日誌視窗
        bottom_container = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        bottom_container.grid(row=3, column=0, sticky="nsew", pady=5)

        # 2.5 分卷對照表
        frame_vol_ref = ttk.LabelFrame(bottom_container, text="分卷對照表")
        bottom_container.add(frame_vol_ref, weight=4)
        
        frame_vol_ref.columnconfigure(0, weight=0)
        frame_vol_ref.columnconfigure(1, weight=1)
        frame_vol_ref.rowconfigure(0, weight=0)
        frame_vol_ref.rowconfigure(1, weight=1)

        def sync_yview(*args):
            self.vol_tree_id.yview(*args)
            self.vol_tree_name.yview(*args)

        self.header_id = ttk.Label(frame_vol_ref, text="編號", relief="flat", anchor="center", font=("Microsoft JhengHei", 9, "bold"), background="#E1E1E1")
        self.header_name = ttk.Label(frame_vol_ref, text="分卷名稱", relief="flat", anchor="center", font=("Microsoft JhengHei", 9, "bold"), background="#E1E1E1")
        self.header_id.grid(row=0, column=0, sticky="nsew")
        self.header_name.grid(row=0, column=1, sticky="nsew")

        self.volume_font = tkfont.Font(root=self, family="Microsoft JhengHei", size=9)
        style = "Volume.Treeview"
        row_height = self.volume_font.metrics("linespace") + self.px(5)
        ttk.Style(self).configure(style, font=self.volume_font, rowheight=row_height)
        id_width = max(self.px(50), self.volume_font.measure("10000") + self.px(10))
        self.vol_tree_id = ttk.Treeview(frame_vol_ref, columns=("id",), show="", selectmode="browse", height=1, style=style)
        self.vol_tree_id.column("#0", width=0, stretch=False)
        self.vol_tree_id.column("id", width=id_width, minwidth=id_width, stretch=False, anchor="center")
        
        def handle_id_click(event):
            if self.vol_tree_id.identify_region(event.x, event.y) == "separator": return "break"
        self.vol_tree_id.bind("<Button-1>", handle_id_click)
        self.vol_tree_id.bind("<B1-Motion>", handle_id_click)
        
        self.vol_tree_name = ttk.Treeview(frame_vol_ref, columns=("name",), show="", selectmode="browse", height=1, style=style)
        self.vol_tree_name.column("name", width=self.px(260), minwidth=self.px(100), stretch=True, anchor="w")
        
        vol_v_scroll = ttk.Scrollbar(frame_vol_ref, orient="vertical", command=sync_yview)
        vol_h_scroll = ttk.Scrollbar(frame_vol_ref, orient="horizontal", command=self.vol_tree_name.xview)
        
        def set_vol_v_sb(first, last):
            f, l = float(first), float(last)
            if (f <= 0.0 and l >= 0.999) or f == l: vol_v_scroll.grid_remove()
            else: vol_v_scroll.grid(row=1, column=2, sticky="ns")
            vol_v_scroll.set(first, last)

        def set_vol_h_sb(first, last):
            f, l = float(first), float(last)
            if (f <= 0.0 and l >= 0.999) or f == l: vol_h_scroll.grid_remove()
            else: vol_h_scroll.grid(row=2, column=1, sticky="ew")
            vol_h_scroll.set(first, last)

        self.vol_tree_id.config(yscrollcommand=set_vol_v_sb)
        self.vol_tree_name.config(yscrollcommand=set_vol_v_sb, xscrollcommand=set_vol_h_sb)
        
        def on_tree_mousewheel(event):
            delta = int(-1*(event.delta/120))
            self.vol_tree_id.yview_scroll(delta, "units")
            self.vol_tree_name.yview_scroll(delta, "units")
            return "break"

        self.vol_tree_id.bind("<MouseWheel>", on_tree_mousewheel)
        self.vol_tree_name.bind("<MouseWheel>", on_tree_mousewheel)
        self.vol_tree_id.grid(row=1, column=0, sticky="ns")
        self.vol_tree_name.grid(row=1, column=1, sticky="nsew")
        
        # 5. 日誌視窗
        frame_log = ttk.LabelFrame(bottom_container, text="執行日誌")
        bottom_container.add(frame_log, weight=6)
        frame_log.columnconfigure(0, weight=1)
        frame_log.rowconfigure(0, weight=1)
        
        log_v_scroll = ttk.Scrollbar(frame_log, orient="vertical")
        log_h_scroll = ttk.Scrollbar(frame_log, orient="horizontal")
        
        self.log_text = tk.Text(frame_log, state="disabled", font=("Consolas", 9), wrap="none", width=40, height=1)
        
        def set_log_sb(first, last, sb, orient):
            f, l = float(first), float(last)
            if (f <= 0.0 and l >= 0.999) or f == l: sb.grid_remove()
            else: sb.grid()
            sb.set(first, last)

        self.log_text.config(yscrollcommand=lambda f, l: set_log_sb(f, l, log_v_scroll, "v"), xscrollcommand=lambda f, l: set_log_sb(f, l, log_h_scroll, "h"))
        log_v_scroll.config(command=self.log_text.yview)
        log_h_scroll.config(command=self.log_text.xview)
        
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_v_scroll.grid(row=0, column=1, sticky="ns")
        log_h_scroll.grid(row=1, column=0, sticky="ew")
        
        self.log_text.tag_config("INFO", foreground="black")
        self.log_text.tag_config("WARNING", foreground="#D2691E")
        self.log_text.tag_config("ERROR", foreground="red")

    def setup_logging(self):
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        if logger.hasHandlers():
            logger.handlers.clear()
            
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        
        # GUI 顯示的 Log
        self.gui_handler = gui_handler = LogHandler(self.lines)
        gui_handler.setFormatter(formatter)
        logger.addHandler(gui_handler)
        
        # 寫入檔案的 Log
        log_dir = get_base_path() / 'log'
        log_dir.mkdir(exist_ok=True)
        file_handler = logging.FileHandler(log_dir / 'app_runtime.log', encoding='utf-8')
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    def open_url(self):
        try:
            webbrowser.open(parse_book(self.url_var.get()).url)
        except Exception as exc:
            messagebox.showwarning("開啟網址失敗", str(exc))

    def on_vol_mode_change(self):
        if not self._busy():
            if self.vol_mode_var.get() == "all":
                self.vol_entry.config(state="disabled")
                self.vol_specific_var.set("")
            else:
                self.vol_entry.config(state="normal")
                self.vol_entry.focus()

    def set_app_state(self, state):
        self.app_state = state
        idle = state == AppState.IDLE
        for widget in [self.check_btn, self.history_btn, self.entry_url, *self.options]:
            widget.configure(state="normal" if idle else "disabled")
        if idle:
            if self.vol_mode_var.get() == "all":
                self.vol_entry.config(state="disabled")
            self.start_btn.config(state="normal", text="開始下載", command=self.start_process)
            self.progress_canvas.pack_forget()
        else:
            self.start_btn.config(text="取消工作", command=self.cancel_download)
            if state == AppState.CHECKING:
                self.status_label.config(text="正在獲取小說資訊…", foreground="orange")
            self.progress_canvas.pack(side="right" if self.short else "top", pady=(2, 0))


    def reset_info_labels(self):
        self._clear_cover_source()
        self._preview_canvas.yview_moveto(0)
        self._set_info_field(self.title_text, "書名：尚未載入")
        self._set_info_field(self.author_text, "-")
        self._set_info_field(self.meta_text, "-")
        self._set_info_field(self.update_text, "-")
        self._set_desc("-")

        for item in self.vol_tree_id.get_children(): self.vol_tree_id.delete(item)
        for item in self.vol_tree_name.get_children(): self.vol_tree_name.delete(item)
        
        self.cover_label.config(image='', text="正在載入封面...", width=28, height=14)
        self.cover_label.image = None
        self._cover_error = None

    def check_novel_info(self, event=None, auto_start=False):
        self._begin(download=auto_start, force_query=True)

    def start_process(self):
        self._begin(download=True)

    def _begin(self, download, force_query=False):
        if self._busy() or self.app_state != AppState.IDLE:
            return
        try:
            book = parse_book(self.url_var.get())
            specific = download and self.vol_mode_var.get() == "specific"
            volumes = volume_input(self.vol_specific_var.get()) if specific else "0"
        except ValueError as exc:
            messagebox.showwarning("輸入錯誤", str(exc))
            return
        query = force_query or not self.last_checked_url
        mismatch = not query and self.last_checked_url != book.url
        if mismatch and not self._confirm("直接下載", "網址與預覽不同。直接依新書的核心選單下載，不套用舊目錄？"):
            return
        kernel = self._choose_kernel() if download else None
        if download and kernel is None:
            return
        titles = None if query or mismatch else self.preview_titles
        job = Job(book, download, query, volumes, "1" if self.merge_var.get() else "2",
                  "1" if self.title_var.get() else "2", titles, kernel)
        self.job = job
        self.started = time.monotonic()
        self.stage = "查詢中" if query else "準備下載"
        self.url_var.set(book.url)
        self.entry_url.icursor("end")
        self.entry_url.xview_moveto(1.0)
        self.entry_url.configure(foreground="black")
        if query or mismatch:
            self.last_checked_url = ""
            self.preview_titles = None
            self.reset_info_labels()
            if mismatch:
                self.cover_label.config(text="未預覽")
                self.status_label.config(text="直接下載，未載入預覽")
        if download:
            self.last_result = None
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
        self.set_app_state(AppState.CHECKING if query else AppState.DOWNLOADING)
        self.worker = threading.Thread(target=self._run_worker, args=(job,), daemon=True)
        try:
            self.worker.start()
        except RuntimeError as exc:
            self.job = self.worker = None
            self.set_app_state(AppState.IDLE)
            messagebox.showerror("啟動失敗", str(exc))

    def _run_worker(self, job):
        def post(kind, payload):
            self.events.put((job.id, kind, payload))
        try:
            result = run_job(job, get_base_path(), self.scraper, post)
        except Exception as exc:
            logging.exception("工作異常")
            result = JobResult(get_base_path() / ".bnd-work" / job.id, None, failure=str(exc))
        post("end", result)

    def _dispatch(self, job_id, kind, payload):
        if job_id is None:
            if kind == "updates":
                self._apply_update_results(payload)
            elif kind == "show":
                _bring_to_front(self)
            return
        if not self.job or self.job.id != job_id:
            return
        if kind == "end":
            if self.worker.is_alive() or self.confirming:
                # 終態可比 Thread.run 返回早到，也可能在模態對話內到達。
                self.events.put((job_id, kind, payload))
                return
            self._finish(payload)
        elif not self.job.cancel.is_set():
            if kind == "download":
                self.set_app_state(AppState.DOWNLOADING)
                self.stage = "準備下載"
            elif kind == "progress":
                self.stage = payload
                logging.info("%s", payload)
            elif kind == "info":
                self._apply_info_to_ui(payload)
                self.last_checked_url = self.job.book.url
            elif kind == "catalog":
                self.preview_titles = tuple(name for _, name in payload)
                self._apply_catalog_to_ui(payload)
            elif kind == "preview":
                image, error, status, color = payload
                self._apply_cover_to_ui(image, error)
                self._set_info_status(status, color)

    def _flush_log(self):
        if self.lines.empty():
            return
        self.log_text.configure(state="normal")
        try:
            omitted = self.gui_handler.take_omitted()
            if omitted:
                self.log_text.insert("end", f"畫面略過 {omitted} 筆訊息，完整內容見本機日誌。\n", "WARNING")
            for _ in range(100):
                try:
                    msg, tag = self.lines.get_nowait()
                except queue.Empty:
                    break
                self.log_text.insert("end", msg + "\n", tag)
            excess = int(self.log_text.index("end-1c").split(".")[0]) - 1500
            if excess > 0:
                self.log_text.delete("1.0", f"{excess + 1}.0")
            self.log_text.see("end")
        finally:
            self.log_text.configure(state="disabled")

    def _poll(self):
        self._poll_id = None
        try:
            # 避免在同一輪反覆派發尚未收尾的 end。
            for _ in range(min(100, self.events.qsize())):
                self._dispatch(*self.events.get_nowait())
                if self.closing and not self.job:
                    return
            self._flush_log()
            if self.cleanup_blocked and self.last_result.released and self.last_result.released():
                self.cleanup_blocked = False
                self.last_result.released = None
                self.set_app_state(AppState.IDLE)
                self.progress_var.set("程序已退出；本次失敗，請先核對工作位置")
            if self.job:
                now = time.monotonic()
                if self.closing and now - self.close_since > 8:
                    self.stage = "尚未完成收尾，請保留此視窗"
                elapsed = int(now - self.started)
                self.progress_var.set(f"{self.stage} · {elapsed // 60:02d}:{elapsed % 60:02d}")
                x = int((now - self.started) * 160) % (self.progress_width + 100) - 100
                self.progress_canvas.coords(self.progress_rect, self.px(x), 0, self.px(x + 100), self.px(14))
        finally:
            if not self.closing or self.job:
                self._poll_id = self.after(40, self._poll)

    def _finish(self, result):
        job = self.job
        self.job = self.worker = None
        if result is not None:
            self.last_result = result
            if job.cancel.is_set() and not result.cancelled and not result.cleanup_failed:
                result.late_cancel = True
            self.cleanup_blocked = result.cleanup_failed
            if result.counts["待核對"]:
                self.closing = False
            if self.cleanup_blocked:
                self.closing = False
                self.start_btn.configure(state="disabled", text="尚未完成收尾")
            if self.app_state == AppState.CHECKING:
                self.last_checked_url = ""
                self.preview_titles = None
                if result.cancelled:
                    self.reset_info_labels()
                    self.cover_label.config(text="已取消")
                    self.status_label.config(text="已取消查詢", foreground="orange")
                else:
                    self._handle_fetch_error(result.failure)
            self.progress_var.set(f"{result.title} · 耗時 {int(time.monotonic() - self.started)} 秒")
            logging.info("%s：%s", result.title, result.summary())
        else:
            self.progress_var.set("")
        if self.closing:
            self.destroy()
            return
        if not self.cleanup_blocked:
            self.set_app_state(AppState.IDLE)
        if result is not None:
            self._show_result(result)

    def _show_result(self, result):
        message = result.summary() or result.title
        if len(message) > 950:
            message = message[:950] + "\n…詳見本機日誌"
        if result.work.is_dir():
            message += f"\n\n工作位置：{result.work}\n可從「檔案」開啟本次工作位置。"
        if result.counts["待核對"]:
            message += "\n請保留現場，依 pending.json 核對兩側大小與 SHA-256；不要覆蓋既有書籍。"
        notify = messagebox.showinfo if result.title in ("全部完成", "無須更新") else messagebox.showwarning
        notify(result.title, message)


    def _apply_info_to_ui(self, info: NovelInfo):
        self._set_info_field(self.title_text, f"書名：{info.title}")
        self._set_info_field(self.author_text, f"作者：{info.author}")
        self._set_info_field(self.meta_text, f"{info.status} | {info.tags} | {info.rating}")
        self._set_info_field(self.update_text, f"最新進度：{info.latest} (更新時間：{info.update_time})")

        # 修正微軟正黑體會將 em-dash (— 或 ―) 顯示為上橫線的字體渲染 Bug
        # 改用製表符 (Box Drawing Light Horizontal U+2500) 讓線條相連
        display_desc = info.desc.replace('—', '─').replace('―', '─')
        self._set_desc(display_desc)

        self._save_to_history(info.url, info.title)

    def _clear_cover_source(self):
        if self._cover_timer is not None:
            self.after_cancel(self._cover_timer)
            self._cover_timer = None
        self._cover_source = None

    def _apply_cover_to_ui(self, image, error=None):
        self._clear_cover_source()
        self._cover_source = image
        self._cover_error = error
        self._draw_cover()

    def _draw_cover(self):
        self._cover_timer = None
        if self._cover_source is not None:
            try:
                image = ImageOps.contain(self._cover_source, self.cover_size, Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(image, master=self)
                self.cover_label.config(image=photo, text="", width=0, height=0)
                self.cover_label.image = photo
                self._cover_error = None
                return
            except Exception as e:
                logging.warning("封面顯示失敗: %s", e)
                self._cover_source = None
                self._cover_error = "封面顯示失敗，請重新載入資訊"
        self._cover_error = self._cover_error or "未提供封面圖片"
        self.cover_label.config(image='', text=self._cover_error, width=28, height=14)
        self.cover_label.image = None

    def _set_info_status(self, text, foreground):
        if self._cover_error:
            text += f"；{self._cover_error}"
            foreground = "orange"
        self.status_label.config(text=text, foreground=foreground)

    def _apply_catalog_to_ui(self, vols: List[Tuple[str, str]]):
        for item in self.vol_tree_id.get_children(): self.vol_tree_id.delete(item)
        for item in self.vol_tree_name.get_children(): self.vol_tree_name.delete(item)
        
        content = max((self.volume_font.measure(name) for _, name in vols), default=0)
        column_width = max(self.px(100), content + self.px(16))
        self.vol_tree_name.column("name", width=max(column_width, self.px(260)),
                                  minwidth=column_width, stretch=True)
        for v_id, v_name in vols:
            self.vol_tree_id.insert("", "end", values=(v_id,))
            self.vol_tree_name.insert("", "end", values=(v_name,))

    def _handle_fetch_error(self, error: str):
        self.reset_info_labels()
        self._set_info_field(self.title_text, "書名：載入失敗")
        self.status_label.config(text=str(error), foreground="red")
        self.cover_label.config(image='', text="[ 圖片載入失敗 ]", width=28, height=14)

    def _request_cancel(self):
        self.job.cancel.set()
        self.stage = "正在取消並等待收尾"
        self.start_btn.config(state="disabled", text="正在取消…")

    def cancel_download(self):
        if not self.job or self.job.cancel.is_set() or self.confirming:
            return
        if self._confirm("取消確認", "取消目前工作？已開始入庫的配對會先完成。"):
            self._request_cancel()
