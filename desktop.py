"""本機歷史紀錄與使用者選擇匯出的去識別摘要。"""
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

from core import APP_VERSION, parse_book


def trusts_kernel(base, digest):
    try:
        entry = json.loads((base / "kernel-trust.json").read_text(encoding="utf-8"))
        return entry == {"sha256": digest}
    except (OSError, ValueError, RecursionError):
        return False


def remember_kernel(base, digest):
    """只保存最近一次勾選的雜湊；傳入 None 即清除。"""
    path = base / "kernel-trust.json"
    if digest is None:
        path.unlink(missing_ok=True)
        return
    tmp = base / f"kernel-trust.json.{uuid4().hex}.tmp"
    stream = tmp.open("x", encoding="utf-8")
    try:
        with stream:
            json.dump({"sha256": digest}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_history(base):
    path = base / "history.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list):
            raise ValueError("歷史格式應為清單")
    except FileNotFoundError:
        return []
    except (ValueError, RecursionError) as exc:
        quarantine = path.with_suffix(f".json.{uuid4().hex}.bad")
        path.rename(quarantine)
        logging.warning("損壞歷史已隔離到 %s：%s", quarantine.name, exc)
        return []
    history = []
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("url", "title")):
            continue
        if not row["title"].strip() or not isinstance(row.get("time", ""), str):
            continue
        try:
            url = parse_book(row["url"]).url
        except ValueError:
            continue
        history.append(dict(url=url, title=row["title"], time=row.get("time", "")))
        if len(history) >= 15:
            break
    return history


def save_history(base, url, title):
    url = parse_book(url).url
    history = [item for item in load_history(base) if item["url"] != url]
    history.insert(0, dict(url=url, title=title, time=datetime.now().strftime("%Y-%m-%d %H:%M")))
    tmp = base / f"history.json.{uuid4().hex}.tmp"
    stream = tmp.open("x", encoding="utf-8")
    try:
        with stream:
            json.dump(history[:15], stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, base / "history.json")
    finally:
        tmp.unlink(missing_ok=True)


def export_summary(filename, result):
    # 不轉抄例外、原始紀錄或任何來自核心的字串。
    report = {
        "程式版本": APP_VERSION, "終態": result.title, "預期": result.expected,
        "結果": result.counts, "已取消": result.cancelled,
        "警告數": sum(len(p.warnings) for p in result.pairs),
        "收尾異常": result.cleanup_failed,
    }
    with Path(filename).open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
