import codecs
import json
import logging
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import psutil

from core import MAX_VOLUMES as _MAX_VOLUMES, MAX_VOLUME_TITLE
from epub_tools import S2TW_CONVERTER, validate_basic_epub as _validate_epub
from kernels import find_downloader_exe  # 保留原有的匯入入口


@dataclass
class PackerResult:
    success: bool
    reason: str
    returncode: Optional[int] = None
    output_files: list[Path] = field(default_factory=list)
    message: str = ""
    job_id: str = ""
    selected: list[int] = field(default_factory=list)
    expected_outputs: Optional[int] = None
    phase: str = "url"
    output_stats: list[tuple[int, int, int, int]] = field(default_factory=list)
    released: Optional[Callable[[], bool]] = None


class PackerProtocolError(ValueError):
    pass


# 核心提示語保留上游原文，避免轉換文字後影響協定比對
_URL_PROMPTS = {
    "0.2.44": "请输入URL(支持哔哩轻小说&轻小说文库):",
    "0.2.50": "请输入链接(多个链接使用空格隔开):",
}
_VOLUME_PROMPTS = {
    "0.2.44": "请选择需要下载的分卷(可输入如1-9进行范围选择以及如2,5单独选择):",
    "0.2.50": "请选择要下载的分卷:",
}
# 已核對互動提示的版本；不代表 kernels.json 已核准發版。
_TESTED_CLI_VERSIONS = frozenset(_URL_PROMPTS) | {"0.2.52"}
_MERGE_PROMPT = "是否合并选择的分卷为一个文件?"
_TITLE_PROMPT = "是否在每章开头添加章节标题?"
_EXIT_PROMPT = "全部任务已完成，按回车键退出."
# 錯誤訊息尾端可能帶新版版本號，不以固定版本字串判斷失敗
_FATAL_PROMPT = re.compile(r"运行出错(?:，按回车键退出)?[.。](?:\([^\r\n()]+\))?")
_PROMPTS = tuple(_URL_PROMPTS.values()) + tuple(_VOLUME_PROMPTS.values()) + (
    _MERGE_PROMPT, _TITLE_PROMPT, _EXIT_PROMPT,
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MAX_BUFFER = 65536
_QUESTION = re.compile(r"(?:请输入|请选择|是否|Please enter|Please select|Enter ).*[?:：？]")
_CONSOLE_LOG_LIMIT = 2 * 1024 * 1024


def _selected_indices(value: str, menu: dict[int, str]) -> list[int]:
    """只正規化分卷編號輸入，保留卷名原文及其中的逗號。"""
    if (not menu or len(menu) > _MAX_VOLUMES
            or any(n != index for n, index in enumerate(menu, 1))):
        raise PackerProtocolError("下載器分卷選單不完整。")
    value = str(value).strip().replace("，", ",")
    if value in ("", "0"):
        return list(menu)
    value = re.sub(r"\s*-\s*", "-", value)
    selected = {}
    expanded = 0
    for part in re.split(r"[,\s]+", value):
        if not re.fullmatch(r"[0-9]{1,5}(?:-[0-9]{1,5})?", part):
            raise PackerProtocolError(f"分卷範圍格式錯誤: {value[:100]}")
        ends = [int(n) for n in part.split("-")]
        start, end = min(ends), max(ends)
        if start < 1 or end > len(menu):
            raise PackerProtocolError(f"分卷範圍超出選單: {part}")
        expanded += end - start + 1
        if expanded > 4 * _MAX_VOLUMES:
            raise PackerProtocolError("分卷指定範圍重疊過多。")
        for index in range(start, end + 1):
            selected[index] = None
    return list(selected)


class _PackerProtocol:
    """逐段讀取核心輸出，依可辨識的互動格式與順序送出答案。"""

    def __init__(self, url: str, volumes: str, merge: str, title: str, cwd: Path, *,
                 preview_titles=None, preview_count=None, on_progress=None, on_volume=None,
                 expected_version=None):
        if not url or re.search(r"\s", url):
            raise PackerProtocolError("一次下載僅接受一個完整網址。")
        if merge not in ("1", "2") or title not in ("1", "2"):
            raise PackerProtocolError("合併與章節標題選項應為 1 或 2。")
        self.url, self.volumes, self.merge, self.title = url, volumes, merge, title
        self.cwd = cwd.resolve()
        self.version = None
        self.expected_version = expected_version
        self.profile = None
        self.phase = "url"
        self.preview_titles = preview_titles
        self.preview_count = preview_count
        self.on_progress = on_progress
        self.on_volume = on_volume
        self.current_volume = 0
        self._entries = []
        self._separator = False
        self.menu: dict[int, str] = {}
        self.menu_complete = False
        self.selected: list[int] = []
        self.expected_outputs = None
        self.output_files: list[Path] = []
        self.boundary = None
        self.buffer = ""
        self.pending_question = False

    def feed(self, text: str, final: bool = False) -> list[str]:
        self.buffer += text
        replies = []
        question = self.pending_question
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            replies.extend(self._line(line))
            clean = _ANSI.sub("", line).strip()
            if clean:
                question = self._possible_description(clean) and bool(_QUESTION.fullmatch(clean))
        # 選卷與是非提問沒有換行，需另外處理尚未成行的輸出
        fragment = _ANSI.sub("", self.buffer).strip()
        if fragment in _PROMPTS and not self._possible_description(fragment):
            self.buffer = ""
            replies.extend(self._prompt(fragment))
        if _FATAL_PROMPT.fullmatch(_ANSI.sub("", self.buffer).strip()):
            raise PackerProtocolError("下載器回報執行錯誤。")
        if final and self.buffer.strip():
            line, self.buffer = self.buffer, ""
            replies.extend(self._line(line))
        # 分塊可能剛好停在簡介的問號。已有後續位元組時繼續解析，
        # 只有核心停在疑似新提問時才由 runner 限時停止。
        self.pending_question = (bool(_QUESTION.fullmatch(fragment)) if self.buffer.strip()
                                 else question and not replies)
        if len(self.buffer) > _MAX_BUFFER:
            raise PackerProtocolError("下載器輸出單行過長，無法判讀互動提示。")
        return replies

    def _possible_description(self, line):
        return (self.phase == "volumes" and not self.menu_complete
                and line not in _URL_PROMPTS.values() and line not in _VOLUME_PROMPTS.values())

    def _menu_line(self, line: str):
        """簡介可能帶條列。保留最後一段連續候選，見到 0 號才確認。"""
        entry = re.fullmatch(r"\[\s*([0-9]+)\]\s*(.*)", line)
        if not entry:
            if self.menu_complete:
                return
            if self._entries and re.fullmatch(r"-{3,}", line):
                self._separator = True  # 上游用最長卷名補滿整行連字號
            else:
                self._entries.clear()
                self._separator = False
            return
        if self.menu_complete:
            raise PackerProtocolError("下載器分卷選單結束後仍有額外編號。")
        raw_number, name = entry.groups()
        if len(raw_number) > 5 or len(name) > MAX_VOLUME_TITLE:
            raise PackerProtocolError("下載器分卷編號或卷名超長。")
        index = int(raw_number)
        if index:
            if self._separator or len(self._entries) >= _MAX_VOLUMES or index > _MAX_VOLUMES:
                raise PackerProtocolError("下載器分卷選單格式或數量異常。")
            self._entries.append((index, name))
            return
        if name != "选择全部" or not self._entries:
            raise PackerProtocolError("下載器缺少有效的分卷與選擇全部選項。")
        for expected, (number, title) in enumerate(self._entries, 1):
            if number != expected or not title:
                raise PackerProtocolError("下載器分卷選單重號、缺號或卷名空白。")
        self.menu = dict(self._entries)
        self.menu_complete = True

    def _report_volume(self, line):
        if not self.on_volume or self.current_volume >= len(self.selected):
            return
        index = self.selected[self.current_volume]
        title = self.menu[index]
        if line in (f"正在处理: {title}", f"开始打包 {title}..."):
            self.current_volume += 1
            self.on_volume(self.current_volume, len(self.selected))

    def _line(self, raw: str) -> list[str]:
        line = _ANSI.sub("", raw).strip()
        if _FATAL_PROMPT.fullmatch(line):
            raise PackerProtocolError("下載器回報執行錯誤: " + line[:300])
        version = re.fullmatch(r"当前版本:\s*(\S+)", line)
        if version:
            if self.version is not None:
                if self.version != version.group(1):
                    raise PackerProtocolError("下載器在工作中變更版本資訊。")
                return []
            self.version = version.group(1)
            if self.expected_version and self.version.removeprefix("v") != self.expected_version:
                raise PackerProtocolError(
                    f"核心回報版本 {self.version[:60]} 與確認的 {self.expected_version} 不符，未送出網址。")
            if self.version.removeprefix("v") not in _TESTED_CLI_VERSIONS:
                logging.warning("核心版本 %s 尚未實測，將依互動格式嘗試執行；"
                                "遇到不相容的提問或完成訊號會停止。", self.version)
        if self.phase == "volumes":
            self._menu_line(line)
        if self.phase == "packing":
            self._report_volume(line)
        if self.phase in ("packing", "finished") and line.startswith("打包完成:"):
            raw_path = line[len("打包完成:"):].strip()
            path = Path(raw_path)
            path = path if path.is_absolute() else self.cwd / path
            try:
                relative = path.relative_to(self.cwd)
            except ValueError:
                raise PackerProtocolError("下載器輸出路徑超出本次暫存目錄。")
            if ".." in relative.parts or ":" in str(relative) or path.resolve() != path:
                raise PackerProtocolError("下載器輸出路徑包含連結或無效成分。")
            if path.suffix.lower() != ".epub" or path in self.output_files:
                raise PackerProtocolError("下載器回報重複或非 EPUB 輸出。")
            if len(self.output_files) >= self.expected_outputs:
                raise PackerProtocolError("下載器回報的輸出數量超出所選分卷。")
            self.output_files.append(path)
            if self.on_progress:
                self.on_progress(len(self.output_files), self.expected_outputs)
        if self._possible_description(line):
            return []
        if line in _PROMPTS:
            return self._prompt(line)
        if _QUESTION.fullmatch(line):
            raise PackerProtocolError(f"下載器出現未知互動提示: {line[:200]}")
        return []

    def _prompt(self, prompt: str) -> list[str]:
        if self.version is None:
            raise PackerProtocolError("下載器未提供可辨識的版本資訊。")
        if prompt in _URL_PROMPTS.values():
            if self.phase == "url":
                # 版本號只供提示；由實際網址提問選擇互動格式
                self.profile = next(key for key, value in _URL_PROMPTS.items() if value == prompt)
                self.phase = "volumes"
                return [self.url]
            if prompt != _URL_PROMPTS[self.profile]:
                raise PackerProtocolError("下載器在工作中變更網址提示格式。")
            if self.phase == "packing":
                self._check_complete()
                self.phase, self.boundary = "finished", "idle"
                return []
            raise PackerProtocolError("下載器提早返回網址提示，任務尚未完整完成。")
        if prompt in _VOLUME_PROMPTS.values():
            if (self.phase != "volumes" or prompt != _VOLUME_PROMPTS[self.profile]
                    or not self.menu_complete):
                raise PackerProtocolError("下載器分卷提示順序或選單格式異常。")
            if self.preview_count is not None and len(self.menu) != self.preview_count:
                raise PackerProtocolError("分卷數量與預覽不符，請重新查詢並確認選卷。")
            if self.preview_titles is not None:
                titles = tuple(S2TW_CONVERTER.convert(title).strip() for title in self.menu.values())
                if titles != tuple(self.preview_titles):
                    raise PackerProtocolError("分卷順序或名稱與預覽不符，請重新查詢並確認選卷。")
            self.selected = _selected_indices(self.volumes, self.menu)
            self.expected_outputs = (1 if len(self.selected) > 1 and self.merge == "1"
                                     else len(self.selected))
            self.phase = "merge" if len(self.selected) > 1 else "title"
            if self.on_progress:
                self.on_progress(0, self.expected_outputs)
            answer = ",".join(str(i) for i in self.selected)
            # 大型選單仍以單一小訊息交給管線，避免核心卡住時同步寫入也被阻塞。
            if len(answer) > 4000:
                if self.selected == list(self.menu):
                    return ["0"]
                raise PackerProtocolError("指定分卷過多，請拆成較小的範圍。")
            return [answer]
        if prompt == _MERGE_PROMPT and self.phase == "merge":
            self.phase = "title"
            return [self.merge]
        if prompt == _TITLE_PROMPT and self.phase == "title":
            self.phase = "packing"
            return [self.title]
        if prompt == _EXIT_PROMPT and self.phase == "packing":
            self._check_complete()
            self.phase, self.boundary = "finished", "exit"
            return [""]
        raise PackerProtocolError(f"下載器互動提示順序異常: {prompt}")

    def _check_complete(self):
        if not self.expected_outputs or len(self.output_files) != self.expected_outputs:
            raise PackerProtocolError(
                f"任務已返回等待輸入，但預期 {self.expected_outputs} 個 EPUB，"
                f"僅收到 {len(self.output_files)} 個完成記錄。")


def _output_stat(path: Path, work: Path):
    """交接實體檔案的身分，排除重新導向與同一檔案的多個名稱。"""
    if path.resolve(strict=True) != path or not path.is_relative_to(work):
        raise ValueError(f"核心成品路徑已變更: {path.name}")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"核心成品非獨立的普通檔案: {path.name}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def run_interactive_packer(
    exe_path, url, o1, o2, o3, cwd, cancel_event, *,
    job_id="", preview_titles=None, preview_count=None, on_process=None, on_line=None, on_tick=None,
    on_progress=None, on_volume=None, on_phase=None, expected_version=None,
    timeout_seconds=21600, stall_seconds=900, startup_seconds=30, question_seconds=2,
) -> PackerResult:
    """執行一個下載工作，避免向 0.2.50 的常駐輸入迴圈送出 EOF。

    callback 應保持簡短，GUI 更新交回主執行緒。
    呼叫端負責封存 packer_console.log 與 bili_novel.log。
    收尾只停止本次啟動的子程序，不依名稱批次終止其他程序。
    """
    work = Path(cwd).resolve()
    process = None
    pid_record = None
    reader = None
    stop_reader = threading.Event()
    chunks = queue.Queue(maxsize=128)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    protocol = None
    console_buffer = ""
    log_bytes = 0
    log_limit_reported = False
    result = PackerResult(False, "error")
    started = last_activity = time.monotonic()
    last_tick = -1
    last_log_stat = None
    exit_deadline = None
    controlled_stop = False
    eof = False
    phase = "url"
    pending_since = None

    def change_phase(value):
        nonlocal phase
        if value != phase:
            phase = value
            if on_phase:
                on_phase(phase)

    def stop_process():
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                # Windows 的 kill() 與 terminate() 相同，重呼叫不會更強制
                raise RuntimeError("已要求停止下載器，但程序在 5 秒內仍未結束。")
            process.kill()
            process.wait(timeout=5)

    def read_output():
        try:
            while not stop_reader.is_set():
                data = os.read(process.stdout.fileno(), 4096)
                while not stop_reader.is_set():
                    try:
                        chunks.put(data if data else None, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if not data:
                    return
        except (OSError, ValueError) as error:
            while not stop_reader.is_set():
                try:
                    chunks.put(error, timeout=0.1)
                    break
                except queue.Full:
                    continue

    def send(replies):
        change_phase(protocol.phase)
        for reply in replies:
            if cancel_event.is_set():
                raise InterruptedError("使用者已取消下載。")
            data = (reply + "\n").encode("utf-8")
            if len(data) > 4096 or process.stdin.write(data) != len(data):
                raise PackerProtocolError("無法完整送出核心輸入，已停止工作。")
            process.stdin.flush()

    def emit_console(text, final=False):
        nonlocal console_buffer
        console_buffer += text
        while "\n" in console_buffer:
            line, console_buffer = console_buffer.split("\n", 1)
            if on_line and line.strip():
                on_line(_ANSI.sub("", line).rstrip("\r")[:4096])
        if len(console_buffer) > _MAX_BUFFER:
            if on_line:
                on_line(console_buffer[:4096] + " [長行已截斷]")
            console_buffer = console_buffer[-_MAX_BUFFER:]
        if final and console_buffer.strip():
            if on_line:
                on_line(_ANSI.sub("", console_buffer)[:4096])
            console_buffer = ""

    try:
        protocol = _PackerProtocol(url, o1, o2, o3, work, preview_titles=preview_titles, preview_count=preview_count,
                                   on_progress=on_progress, on_volume=on_volume,
                                   expected_version=expected_version)
        if cancel_event.is_set():
            raise InterruptedError("使用者已取消下載。")
        if os.path.lexists(_packer_pid_file(work)):
            raise RuntimeError("本次工作目錄已有下載器 PID 紀錄，請先核對。")
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        with (work / "packer_console.log").open("wb") as console_log:
            process = subprocess.Popen(
                [str(Path(exe_path).resolve())], cwd=str(work), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                shell=False, **kwargs,
            )
            pid_record = write_packer_pid(work, process.pid, job_id)
            if on_process:
                on_process(process)
            reader = threading.Thread(target=read_output, name="packer-console-reader", daemon=True)
            reader.start()
            while True:
                now = time.monotonic()
                elapsed = now - started
                if cancel_event.is_set():
                    result = PackerResult(False, "cancelled", message="使用者已取消下載。")
                    break
                if elapsed >= timeout_seconds:
                    result = PackerResult(False, "timeout", message="下載超過總時間上限。")
                    break
                if protocol.phase == "url" and elapsed >= startup_seconds:
                    result = PackerResult(False, "startup", message="核心啟動握手逾時，未收到版本與網址提示。")
                    break
                if pending_since is not None and now - pending_since >= question_seconds:
                    raise PackerProtocolError("下載器出現未知互動提示，未送出答案。")
                # 0.2.50 的章節與網路活動可能只寫入核心日誌，也要計入停滯判定
                try:
                    log_stat = (work / "bili_novel.log").stat()
                    signature = (log_stat.st_size, log_stat.st_mtime_ns)
                    if signature != last_log_stat:
                        last_log_stat, last_activity = signature, now
                except FileNotFoundError:
                    pass
                if now - last_activity >= stall_seconds:
                    result = PackerResult(False, "stall", message="下載器長時間沒有輸出或日誌活動。")
                    break
                if int(elapsed) != last_tick:
                    last_tick = int(elapsed)
                    if on_tick:
                        on_tick(elapsed)
                try:
                    data = chunks.get(timeout=0.1)
                except queue.Empty:
                    data = b""
                if isinstance(data, Exception):
                    raise data
                if data is None:
                    eof = True
                    text = decoder.decode(b"", final=True)
                    emit_console(text, final=True)
                    send(protocol.feed(text, final=True))
                elif data:
                    last_activity = time.monotonic()
                    if log_bytes < _CONSOLE_LOG_LIMIT:
                        retained = data[:_CONSOLE_LOG_LIMIT - log_bytes]
                        console_log.write(retained)
                        log_bytes += len(retained)
                    elif not log_limit_reported:
                        log_limit_reported = True
                        if on_line:
                            on_line("核心 console 日誌達 2 MiB 上限，後續仍持續讀取。")
                    text = decoder.decode(data)
                    emit_console(text)
                    send(protocol.feed(text))
                    if not protocol.pending_question:
                        pending_since = None
                    elif pending_since is None:
                        pending_since = time.monotonic()

                if protocol.boundary and exit_deadline is None:
                    if protocol.boundary == "idle":
                        # 回到網址提問只代表閒置；協定解析器已先核對全部成品記錄
                        if process.poll() is None:
                            process.terminate()
                            controlled_stop = True
                    exit_deadline = time.monotonic() + 5
                returncode = process.poll()
                if returncode is not None and eof:
                    if returncode != 0 and not controlled_stop:
                        raise PackerProtocolError(f"下載器異常退出，代碼: {returncode}")
                    if not protocol.boundary:
                        raise PackerProtocolError("下載器退出前沒有完整任務結束訊號。")
                    process.wait(timeout=5)
                    protocol._check_complete()
                    change_phase("validation")
                    output_stats = []
                    for output in protocol.output_files:
                        if cancel_event.is_set():
                            raise InterruptedError("使用者已取消下載。")
                        before = _output_stat(output, work)
                        _validate_epub(output, cancel_event)
                        if before != _output_stat(output, work):
                            raise ValueError(f"驗證期間核心成品已變更: {output.name}")
                        output_stats.append(before)
                    if cancel_event.is_set():
                        raise InterruptedError("使用者已取消下載。")
                    result = PackerResult(True, "success", output_files=list(protocol.output_files),
                                          output_stats=output_stats, message="核心打包完成，全部 EPUB 已通過基本驗證。")
                    break
                if returncode is not None and exit_deadline is None:
                    exit_deadline = time.monotonic() + 5
                if exit_deadline is not None and time.monotonic() >= exit_deadline:
                    raise PackerProtocolError("下載器結束或輸出管線收尾逾時。")
    except InterruptedError as error:
        result = PackerResult(False, "cancelled" if cancel_event.is_set() else "error", message=str(error))
    except Exception as error:
        logging.error("下載器互動失敗: %s", error)
        result = PackerResult(False, "error", message=str(error))
    finally:
        try:
            stop_process()
        except Exception as error:
            result = PackerResult(False, "cleanup", message=f"下載器收尾失敗: {error}")
        stop_reader.set()
        if process is not None:
            if process.stdin:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if reader and reader.ident is not None:
                reader.join(timeout=2)
            if process.stdout:
                try:
                    process.stdout.close()
                except OSError:
                    pass
            if reader and reader.is_alive():
                reader.join(timeout=1)
            if reader and reader.is_alive():
                result = PackerResult(False, "cleanup", message="下載器輸出讀取執行緒尚未結束。")
            code = process.poll()
            if code is None:
                result = PackerResult(False, "cleanup", message="下載器尚未結束，請核對本次工作目錄。")
            elif pid_record:
                try:
                    clear_packer_pid(work, pid_record)
                except OSError as error:
                    result = PackerResult(False, "cleanup", message=f"PID 紀錄尚未結清: {error}")
            result.returncode = code
            if result.reason == "cleanup":
                # 讓介面在較晚退出時恢復，不讓介面持有終止子程序的權限。
                result.released = lambda: process.poll() is not None and not (reader and reader.is_alive())
        result.job_id = job_id
        if protocol:
            result.selected = list(protocol.selected)
            result.expected_outputs = protocol.expected_outputs
            if phase != "validation":
                phase = protocol.phase
        result.phase = "cleanup" if result.reason == "cleanup" else phase
    return result


def _packer_pid_file(temp_dir: Path) -> Path:
    return temp_dir / 'packer.pid'


def write_packer_pid(work: Path, pid: int, job_id: str) -> bytes:
    proc = psutil.Process(pid)
    data = json.dumps({"job_id": job_id, "pid": pid, "created": proc.create_time(),
                       "exe": str(Path(proc.exe()).resolve())}).encode("utf-8")
    with _packer_pid_file(work).open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return data


def clear_packer_pid(work: Path, record: bytes):
    path = _packer_pid_file(work)
    if path.is_symlink() or path.read_bytes() != record:
        raise OSError("PID 紀錄已變更，保留待核對。")
    path.unlink()


def inspect_packer_pid(work: Path, exe_path: Optional[Path] = None, job_id: str = "") -> str:
    """只清已能確認結束的本工作紀錄；舊版 PID、活程序或不明紀錄均不動。"""
    path = _packer_pid_file(work)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    except OSError as error:
        return f"下載器 PID 紀錄待核對: {error}"
    try:
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 8192 or path.resolve() != path.absolute()
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return f"下載器 PID 紀錄路徑或大小異常，請核對 {path}"
        record = path.read_bytes()
        data = json.loads(record)
        if (not isinstance(data, dict) or not job_id or data.get("job_id") != job_id
                or type(data.get("pid")) is not int or not 0 < data["pid"] <= 0xFFFFFFFF
                or type(data.get("created")) not in (int, float) or not data["created"] > 0
                or not exe_path or not isinstance(data.get("exe"), str)
                or Path(data["exe"]) != exe_path.resolve()):
            return f"舊版或身分不明的下載器紀錄，請核對 {path}"
        try:
            proc = psutil.Process(data["pid"])
        except psutil.NoSuchProcess:
            clear_packer_pid(work, record)
            return ""
        if proc.create_time() != data["created"] or Path(proc.exe()).resolve() != Path(data["exe"]):
            return f"下載器 PID 已重用或身分不符，請核對 {path}"
        return f"上次下載器仍在執行，請核對 {path}"
    except (OSError, ValueError, OverflowError, RuntimeError, psutil.Error) as error:
        return f"下載器 PID 紀錄待核對: {path} ({error})"


def cleanup_orphaned_packer(temp_dir: Path, exe_path: Path):
    warning = inspect_packer_pid(temp_dir, exe_path)
    if warning:
        logging.warning("%s", warning)
    return warning
