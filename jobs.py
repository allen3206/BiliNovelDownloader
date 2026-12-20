"""不依賴 Tk 的單次工作。所有介面更新都由呼叫端以工作代號分派。"""
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from uuid import uuid4

from core import Book, DOWNLOAD_TIMEOUT_SECONDS, STALL_TIMEOUT_SECONDS
from kernels import KernelChoice, find_downloader_exe, inspect_kernel
from packer import inspect_packer_pid, run_interactive_packer
from scraper import BookMismatch, SINGLE_VOLUME
from publication import WORK, JobResult, create_work, publish, recover


@dataclass(frozen=True)
class Job:
    book: Book
    download: bool = False
    query: bool = True
    volumes: str = "0"
    merge: str = "2"
    title: str = "1"
    preview_titles: tuple[str, ...] | None = None
    kernel: KernelChoice | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    cancel: Event = field(default_factory=Event)


PHASES = {
    "url": "核心啟動", "volumes": "取得分卷", "merge": "選擇合併",
    "title": "選擇章標", "packing": "核心打包", "finished": "核心收尾",
    "validation": "驗證核心成品", "cleanup": "程序收尾",
}


def _diagnosis(work, result):
    phase = PHASES.get(result.phase, result.phase)
    message = f"{phase}（{result.reason}）：{result.message}"
    if result.reason in ("startup", "timeout", "stall", "cleanup") or result.phase == "validation":
        return message
    log = work / "core/bili_novel.log"
    context = result.message
    try:
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 65536))
            context += "\n" + stream.read(65536).decode("utf-8", errors="replace")
    except OSError:
        pass
    for pattern, hint in (
        (r"\b429\b|too many requests", "網站限流，請暫停下載，稍後再試。"),
        (r"\b403\b|forbidden", "網站拒絕存取，請確認來源狀態。"),
        (r"failed host lookup|getaddrinfo", "DNS 查詢失敗，請檢查網路設定。"),
        (r"(?:connect(?:ion)?)[ ._-]?timeout", "連線逾時，請檢查網路狀態。"),
        (r"receive[ ._-]?timeout", "接收逾時，請稍後確認網站狀態。"),
        (r"章节.*解析|解析.*章节|chapter.*(?:parse|script)", "章節解析失敗，請先確認核心相容性。"),
        (r"SocketException|HandshakeException|ClientException", "連線失敗，請檢查網路。"),
    ):
        if re.search(pattern, context, re.I):
            return message + "\n本次診斷：" + hint
    return message


def startup_issues(base):
    resolved, pending = recover(base)
    for work in resolved:
        logging.info("上次未結清的配對已核實就位：%s", work)
    legacy = inspect_packer_pid(base / "temp")
    if legacy:
        pending.append(legacy)
    root = base / WORK
    if root.is_dir():
        for work in root.iterdir():
            core = work / "core"
            if os.path.lexists(core / "packer.pid"):
                try:
                    exe = inspect_kernel(base).path
                except ValueError:
                    exe = None
                issue = inspect_packer_pid(core, exe, work.name)
                if issue:
                    pending.append(issue)
    return pending


def _preview(job, scraper, post):
    info = scraper.fetch_info(job.book.url, cancel_event=job.cancel)
    if job.cancel.is_set():
        return None
    post("info", info)
    titles = None
    try:
        vols = scraper.fetch_catalog(job.book.url, cancel_event=job.cancel)
        if vols:
            titles = tuple(v[1] for v in vols)
            post("catalog", vols)
            status = ("小說資訊與目錄載入成功", "green")
        else:
            status = ("資訊載入成功，目錄為空", "orange")
    except BookMismatch:
        raise
    except Exception as exc:
        status = (f"目錄抓取失敗：{exc}", "orange")
    if job.cancel.is_set():
        return None
    image, error = None, "未提供封面圖片"
    if info.cover_url:
        error = "封面載入失敗，請重新載入資訊"
        try:
            image = scraper.download_cover(info.cover_url, referer=job.book.url, cancel_event=job.cancel)
            if image is not None:
                error = None
        except Exception as exc:
            logging.warning("封面載入失敗：%s", exc)
    post("preview", (image, error, *status))
    return titles


def run_job(job, base: Path, scraper, post):
    """同一個 worker 查詢直轉下載；不呼叫 Tk，也不依目錄差集猜測產物。"""
    work = base / WORK / job.id
    stage = "查詢"
    try:
        if job.cancel.is_set():
            return JobResult(work, None, cancelled=True)
        titles = _preview(job, scraper, post) if job.query else job.preview_titles
        if job.cancel.is_set():
            return JobResult(work, None, cancelled=True)
        if not job.download:
            return None
        stage = "工作區檢查"
        post("download", None)
        issues = startup_issues(base)
        if issues:
            raise ValueError("有未結清的工作，請先核對：\n" + "\n".join(issues))
        if job.cancel.is_set():
            return JobResult(work, None, cancelled=True)
        work = create_work(base, job.id)
        post("progress", "核心啟動")
        stage = "核對核心"
        exe = find_downloader_exe(base, snapshot=job.kernel)
        if job.cancel.is_set():
            return JobResult(work, None, cancelled=True)
        stage = "核心打包"
        result = run_interactive_packer(
            exe, job.book.url, job.volumes, job.merge, job.title, work / "core", job.cancel,
            expected_version=job.kernel.version if job.kernel else None,
            job_id=job.id, preview_titles=titles if job.volumes != "0" and titles != (SINGLE_VOLUME,) else None,
            preview_count=1 if job.volumes != "0" and titles == (SINGLE_VOLUME,) else None,
            timeout_seconds=DOWNLOAD_TIMEOUT_SECONDS, stall_seconds=STALL_TIMEOUT_SECONDS,
            on_phase=lambda p: post("progress", PHASES.get(p, p)),
            on_volume=lambda k, n: post("progress", f"核心打包 第 {k}/{n} 卷"),
            on_progress=lambda k, n: post("progress", f"打包回報 {k}/{n} 檔，尚待驗收"),
        )
        if not result.success:
            cancelled = result.reason == "cancelled"
            message = "" if cancelled else "核心未完整交付，未入庫。\n" + _diagnosis(work, result)
            return JobResult(work, result.expected_outputs, failure=message, cancelled=cancelled,
                             cleanup_failed=result.reason == "cleanup", released=result.released)
        expected = 1 if job.merge == "1" else len(result.selected)
        if result.expected_outputs != expected:
            return JobResult(work, expected, failure="核心交付數與分卷設定不符，未入庫。")
        stage = "入庫"
        return publish(base, work, job.book.id, result, job.cancel,
                       progress=lambda text: post("progress", text))
    except Exception as exc:
        logging.exception("%s失敗", stage)
        return JobResult(work, None, failure=f"{stage}：{exc}", cancelled=job.cancel.is_set())
