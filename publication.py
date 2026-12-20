"""核心整批交接後，逐對驗證、拒絕覆寫入庫。兩次改名不是成對原子操作。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Callable
from uuid import uuid4

from core import DIR_DOWNLOADS, DIR_SIMP, DIR_TRAD
from epub_tools import S2TW_CONVERTER, convert_epub, read_source_id

WORK = ".bnd-work"
MARKER = "pending.json"
SIDES = (DIR_SIMP, DIR_TRAD)


@dataclass
class Pair:
    source: Path
    status: str = "未處理"
    targets: tuple[Path, ...] = ()
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    verified: bool = False


@dataclass
class JobResult:
    work: Path
    expected: int | None
    pairs: list[Pair] = field(default_factory=list)
    failure: str = ""
    cancelled: bool = False
    late_cancel: bool = False
    cleanup_failed: bool = False
    released: Callable[[], bool] | None = None
    retained_bytes: int = 0

    @property
    def counts(self):
        counts = {s: 0 for s in ("新增", "略過", "失敗", "未處理", "待核對")}
        for pair in self.pairs:
            counts[pair.status] += 1
        if self.expected and self.expected > len(self.pairs):
            counts["未處理"] += self.expected - len(self.pairs)
        return counts

    @property
    def title(self):
        c = self.counts
        if self.cleanup_failed or c["待核對"]:
            return "收尾未完成" if self.cleanup_failed else "待核對"
        if self.cancelled:
            return "已取消"
        if self.expected and len(self.pairs) > self.expected:
            return "失敗"
        if self.failure or not self.expected or c["失敗"] or c["未處理"]:
            return "部分成功" if c["新增"] or c["略過"] else "失敗"
        if c["略過"] == self.expected:
            return "無須更新"
        return "完成但有警告" if any(p.warnings for p in self.pairs) else "全部完成"

    def summary(self):
        details = [self.failure] if self.failure else []
        if self.expected:
            details.append(f"預期 {self.expected} 對：" + "、".join(
                f"{k} {v}" for k, v in self.counts.items()))
        if self.late_cancel:
            details.append("取消前已處理完畢，取消未生效。")
        if self.retained_bytes:
            details.append(f"工作區已保留本次 EPUB 約 {self.retained_bytes:,} 位元組（另有日誌）。")
        for p in sorted(self.pairs, key=lambda p: not p.error):
            notes = [p.error] if p.error else []
            notes.extend(p.warnings)
            name = p.targets[0].name if p.targets else p.source.name
            details.append(f"{p.status}：{name}" + (" — " + "；".join(notes) if notes else ""))
        return "\n".join(details)


def _check(event):
    if event is not None and event.is_set():
        raise InterruptedError("已取消")


def _component(name):
    if (not name or name in (".", "..") or name.endswith((" ", "."))
            or re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
            or (os.path.isreserved(name) if hasattr(os.path, "isreserved") else PureWindowsPath(name).is_reserved())):
        raise ValueError(f"不安全的檔名：{name!r}")
    return name


def _checked(base, path, *, directory=False, create=False):
    """逐層檢查，拒絕跳接點、符號連結、跨磁碟及非普通來源。"""
    parts = path.relative_to(base).parts
    here = base
    device = base.stat().st_dev
    for i, name in enumerate(parts):
        here /= _component(name)
        folder = directory or i < len(parts) - 1
        if create and folder:
            here.mkdir(exist_ok=True)
        s = here.lstat()
        if (s.st_dev != device or stat.S_ISLNK(s.st_mode)
                or getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR if folder else stat.S_ISREG)(s.st_mode)):
            raise OSError(f"工作區或目的地類型、連結或磁碟區異常：{here}")
    return here


def preflight(base: Path):
    for path in [base / "log", base / WORK, *(base / DIR_DOWNLOADS / s for s in SIDES)]:
        _checked(base, path, directory=True, create=True)
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"1")
            probe.flush()


def create_work(base: Path, job_id: str):
    if not re.fullmatch("[0-9a-f]{32}", job_id):
        raise ValueError("工作代號異常")
    root = _checked(base, base / WORK, directory=True, create=True)
    work = root / job_id
    work.mkdir()
    (work / "core").mkdir()
    (work / "stage").mkdir()
    return work


def _stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _identity(path, event=None):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while True:
            _check(event)
            block = f.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


def _matches(base, path, identity, event=None):
    try:
        _checked(base, path)
        return path.stat().st_size == identity[0] and _identity(path, event) == identity
    except FileNotFoundError:
        return False


def _move_new(src, dst):
    # Windows rename 不取代目的檔。POSIX 用排他建立的硬連結，不用會覆蓋的 rename。
    for delay in (0, .05, .15):
        if delay:
            time.sleep(delay)
        try:
            if os.name == "nt":
                os.rename(src, dst)
            else:
                os.link(src, dst)
                src.unlink()
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (32, 33) or delay == .15:
                raise


def _record(work, paths, targets, identities, base):
    payload = {
        "job": work.name, "pair": uuid4().hex,
        "files": [
            {"src": src.relative_to(work).as_posix(),
             "dst": dst.relative_to(base).as_posix(), "size": size, "sha256": sha}
            for src, dst, (size, sha) in zip(paths, targets, identities)
        ],
    }
    tmp = work / (payload["pair"] + ".tmp")
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    stamp = _stamp(tmp)
    _move_new(tmp, work / MARKER)
    return stamp


def _clear_marker(base, marker, stamp):
    if _stamp(_checked(base, marker)) != stamp:
        raise ValueError("核對期間未完成紀錄已變更，保留現場")
    marker.unlink()


def _reconcile(base, work, marker):
    stamp = _stamp(_checked(base, marker))
    if stamp[2] > 32768:
        raise ValueError("紀錄過大")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("job") != work.name
            or not re.fullmatch("[0-9a-f]{32}", work.name)
            or not re.fullmatch("[0-9a-f]{32}", data.get("pair", ""))
            or not isinstance(data["files"], list) or len(data["files"]) != 2):
        raise ValueError("工作紀錄不符")
    targets = {}
    for f, side, subdir in zip(data["files"], SIDES, ("core", "stage")):
        src, dst = f["src"].split("/"), f["dst"].split("/")
        for part in src + dst:
            _component(part)
        if (len(dst) != 4 or dst[:2] != [DIR_DOWNLOADS, side] or src[0] != subdir
                or len(src) != (3 if subdir == "core" else 2)
                or (subdir == "stage" and not re.fullmatch(r"[1-9][0-9]*\.epub", src[-1]))
                or not all(x[-1].lower().endswith(".epub") for x in (src, dst))
                or type(f["size"]) is not int or f["size"] <= 0
                or not re.fullmatch("[0-9a-f]{64}", f["sha256"])):
            raise ValueError("配對路徑或雜湊異常")
        path = base.joinpath(*dst)
        targets[path] = _stamp(_checked(base, path))
        if not _matches(base, path, (f["size"], f["sha256"])):
            raise ValueError("成品不齊或已變更")
    if any(_stamp(_checked(base, path)) != expected for path, expected in targets.items()):
        raise ValueError("復原期間成品已變更")
    _clear_marker(base, marker, stamp)


def recover(base: Path):
    """只讀取本程式的未完成紀錄，未知狀態全面暫停入庫。"""
    resolved, pending = [], []
    root = base / WORK
    if not root.exists():
        return resolved, pending
    _checked(base, root, directory=True)
    for work in root.iterdir():
        try:
            _checked(base, work, directory=True)
            marker = work / MARKER
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            _reconcile(base, work, marker)
            resolved.append(work)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            pending.append(f"{work}：{exc}")
    return resolved, pending


def _owned(base, folder, book_id, event, approved):
    try:
        _checked(base, folder, directory=True)
    except FileNotFoundError:
        return True
    for item in folder.iterdir():
        _check(event)
        if item.suffix.lower() != ".epub":
            return False
        stamp = _stamp(_checked(base, item))
        if approved.get(item) != stamp:
            if read_source_id(item) != book_id:
                return False
            approved[item] = stamp
    return True


def _folders(base, name, book_id, event, approved):
    names = (_component(name), _component(S2TW_CONVERTER.convert(name)))
    for n in range(1000):
        suffix = "" if not n else f" (ID-{book_id})" + (f" ({n})" if n > 1 else "")
        folders = tuple(base / DIR_DOWNLOADS / side / (label + suffix)
                        for side, label in zip(SIDES, names))
        if all(_owned(base, folder, book_id, event, approved) for folder in folders):
            for folder in folders:
                _checked(base, folder, directory=True, create=True)
            return folders, n
    raise ValueError("找不到可確認歸屬的資料夾")


def _targets(base, pair, folders, identities, reserved, event):
    title = pair.source.parent.name
    stem = pair.source.stem
    prefix = title + " " + title
    if stem.startswith(prefix):
        stem = title + stem[len(prefix):]
    stems = (stem, S2TW_CONVERTER.convert(stem))
    # 編號可能不連續。先比對現有的同名版次，避免補洞時重複交付。
    occupied = []
    for folder, stem in zip(folders, stems):
        pattern = re.compile(re.escape(stem.casefold()) + r"(?: \(([1-9][0-9]{0,3})\))?\.epub")
        numbers = set()
        for item in folder.iterdir():
            _check(event)
            match = pattern.fullmatch(item.name.casefold())
            if match:
                numbers.add(int(match[1] or 1))
        occupied.append(numbers)
    paired = occupied[0] & occupied[1]
    free = None
    for n in range(1, 1001):
        _check(event)
        if free is not None and not paired:
            break
        if n not in paired and (free is not None or any(n in nums for nums in occupied)):
            continue
        paired.discard(n)
        suffix = (f" ({n})" if n > 1 else "") + ".epub"
        paths = tuple(d / _component(s + suffix) for d, s in zip(folders, stems))
        if any(len(str(p).encode("utf-16-le")) >= 520 for p in paths):
            raise ValueError("目的完整路徑過長，請縮短程式目錄")
        keys = {str(p).casefold() for p in paths}
        if keys & reserved:
            continue
        if all(_matches(base, p, ident, event) for p, ident in zip(paths, identities)):
            pair.targets = paths
            reserved.update(keys)
            return True
        if free is None and not any(os.path.lexists(p) for p in paths):
            free = (n, paths, keys)
    if free is None:
        raise ValueError("配對撞名次數超限")
    n, pair.targets, keys = free
    reserved.update(keys)
    if n > 1:
        pair.warnings.append(f"同名檔內容不同或只有單側，配對另存 ({n}).epub")
        logging.warning(pair.warnings[-1])
    return False


def _commit(base, work, pair, paths, identities, stamps, event, approved):
    marker = work / MARKER
    for path in paths:
        _checked(base, path)
    for target in pair.targets:
        _checked(base, target.parent, directory=True)
    if shutil.disk_usage(work).free < 65536:
        raise OSError("磁碟空間不足")
    _check(event)
    record_stamp = _record(work, paths, pair.targets, identities, base)
    pair.status = "待核對"
    # 最後一次判定是提交起點；之後即使收到取消也先完成這一對。
    if event.is_set():
        _clear_marker(base, marker, record_stamp)
        pair.status = "未處理"
        raise InterruptedError()
    for src, dst in zip(paths, pair.targets):
        _checked(base, dst.parent, directory=True)
        if _stamp(_checked(base, src)) != stamps[src]:
            raise OSError("提交前檔案身分或大小已改變")
        _move_new(src, dst)
    for dst, ident in zip(pair.targets, identities):
        stamp = _stamp(_checked(base, dst))
        if not _matches(base, dst, ident) or _stamp(dst) != stamp:
            raise OSError("移入後檔案身分或雜湊不符")
        approved[dst] = stamp
    _clear_marker(base, marker, record_stamp)
    pair.status = "新增"


def _accept(base, work, book_id, result, event):
    files = result.output_files
    if (not result.success or result.job_id != work.name or not result.selected
            or any(type(i) is not int or i <= 0 for i in result.selected)
            or len(set(result.selected)) != len(result.selected)
            or not files or result.expected_outputs != len(files)
            or len(result.output_stats) != len(files) or len(set(files)) != len(files)
            or len(files) not in (1, len(result.selected))):
        raise ValueError(result.message if not result.success else "核心清單、工作或數量不符")
    seen = set()
    for file, stamp in zip(files, result.output_stats):
        _check(event)
        relative = file.relative_to(work / "core")
        _checked(base, file)
        if (len(relative.parts) != 2 or file.suffix.lower() != ".epub"
                or _stamp(file) != stamp or stamp[2] <= 0 or stamp[:2] in seen
                or file.stat().st_nlink != 1):
            raise ValueError("來源路徑、身分或大小不符")
        seen.add(stamp[:2])
        source = read_source_id(file, incoming=True)
        if source and source != book_id:
            raise ValueError(f"來源書籍 ID 不符：{file.name}")


def publish(base: Path, work: Path, book_id: str, result, event, progress=lambda text: None):
    job = JobResult(work, result.expected_outputs)
    try:
        if (not re.fullmatch("[0-9a-f]{32}", work.name) or work.parent != base / WORK
                or not re.fullmatch("[0-9]+", book_id)):
            raise ValueError("工作區或書籍代號異常")
        _checked(base, work / "stage", directory=True)
        _, pending = recover(base)
        if pending:
            raise ValueError("先核對上次的未完成配對：" + pending[0])
        progress("驗收核心清單")
        _accept(base, work, book_id, result, event)
    except InterruptedError:
        job.cancelled = True
        return job
    except Exception as exc:
        job.failure = f"核心未完整交付或驗收失敗，未入庫：{exc}"
        return job

    job.pairs = [Pair(path) for path in result.output_files]
    reserved = set()
    approved = {}  # 僅此批有效。已核對過的書目依檔案身分與修改時間重用。
    for idx, pair in enumerate(job.pairs, 1):
        original = pair.source
        stage = work / "stage" / f"{idx}.epub"
        phase = "來源驗證"
        try:
            _check(event)
            stamp = result.output_stats[idx - 1]
            _checked(base, original)
            if _stamp(original) != stamp:
                raise OSError("來源已改變")
            if shutil.disk_usage(work).free < stamp[2] + 65536:
                raise OSError("磁碟空間不足")
            before = _identity(original, event)
            phase = "繁化及重開驗證"
            progress(f"{phase} 第 {idx}/{job.expected} 對")
            info = convert_epub(original, stage, event)
            _check(event)
            pair.warnings.extend(info.warnings)
            if info.source_id and info.source_id != book_id:
                raise OSError("書籍 ID 不符")
            if not info.source_id:
                pair.warnings.append("來源未標明書籍 ID")
            phase = "入庫"
            paths = (original, stage)
            stamps = {original: stamp, stage: _stamp(_checked(base, stage))}
            identities = (before, _identity(_checked(base, stage), event))
            pair.verified = True
            folders, conflict = _folders(base, original.parent.name, book_id, event, approved)
            if conflict:
                pair.warnings.append("同名書目歸屬不同或不明，已分開存放")
            same = _targets(base, pair, folders, identities, reserved, event)
            if _stamp(original) != stamp or _identity(original, event) != before:
                raise OSError("驗證期間來源已改變")
            progress(f"入庫 第 {idx}/{job.expected} 對")
            _check(event)
            if not all(_owned(base, d, book_id, event, approved) for d in folders):
                raise OSError("核對期間書目歸屬改變，停止入庫")
            if same:
                if not all(_matches(base, dst, ident, event)
                           for dst, ident in zip(pair.targets, identities)):
                    raise OSError("既有配對在核對期間被移除或修改，保留來源供確認")
                _check(event)
                pair.status = "略過"
                # 僅清除自己剛產生、身分仍相符的繁體暫存；核心來源仍保留。
                try:
                    if _stamp(_checked(base, stage)) == stamps[stage]:
                        stage.unlink()
                except OSError as exc:
                    pair.warnings.append(f"暫存保留：{exc}")
            else:
                for folder in folders:
                    with tempfile.TemporaryFile(dir=folder) as probe:
                        probe.write(b"1")
                        probe.flush()
                _commit(base, work, pair, paths, identities, stamps, event, approved)
        except InterruptedError:
            job.cancelled = True
            break
        except Exception as exc:
            pair.error = f"{phase}：{exc}"
            if pair.status != "待核對":
                pair.status = "失敗"
            logging.error("%s：%s", original.name, pair.error)
            if phase != "繁化及重開驗證" or isinstance(exc, OSError):
                break
    for idx, pair in enumerate(job.pairs, 1):
        if pair.status != "新增":
            for path in (pair.source, work / "stage" / f"{idx}.epub"):
                try:
                    job.retained_bytes += _checked(base, path).stat().st_size
                except (OSError, ValueError):
                    pass
    if event.is_set():
        if job.counts["未處理"]:
            job.cancelled = True
        elif not job.cancelled:
            job.late_cancel = True
    return job
