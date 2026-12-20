"""主程式與封裝共用的核心政策。只信任內嵌的清單，不讀 tools 裡的設定。"""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from core import get_resource_path


PACKER_REPO = "Montaro2017/bili_novel_packer"
VERSION = r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(-alpha)?"
CLI_NAME = re.compile(rf"bili_novel_packer-(?P<version>{VERSION})-x86_64-windows(?:-cli)?\.exe")
MANUAL_NAME = re.compile(
    r"bili_novel_packer-(?P<version>\d{1,9}\.\d{1,9}\.\d{1,9}(?:-[a-zA-Z0-9.]{1,24})?)"
    r"-x86_64-windows(?:-cli)?\.exe", re.ASCII)


def sha256_stream(stream) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def load_kernels() -> list[dict]:
    try:
        rows = json.loads(get_resource_path("kernels.json").read_text(encoding="utf-8"))
        if not isinstance(rows, list) or not rows:
            raise ValueError
        tags = set()
        for row in rows:
            match = CLI_NAME.fullmatch(row["filename"])
            tag = row["tag"]
            if (not match or tag != "v" + match["version"] or tag in tags
                    or row["platform"] != "windows" or row["arch"] != "x86_64"
                    or row["interface"] != "cli" or row["protocol"] != "interactive-0.2.50"
                    or row["source"] != f"https://github.com/{PACKER_REPO}/releases/tag/{tag}"
                    or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
                    or row["status"] not in {"approved", "baseline", "candidate", "disabled"}):
                raise ValueError
            tags.add(tag)
            if row["verified_on"] is not None or row["status"] in {"approved", "baseline"}:
                date.fromisoformat(row["verified_on"])
        return rows
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise ValueError("內嵌核心清單缺失或無效，請重新解壓完整程式。") from exc


def active_kernel(*, release=False) -> dict:
    """預設版本須唯一。基準可用於試建，不自動取得發版資格。"""
    return _default(load_kernels(), release)


def _default(manifest, release=False):
    rows = [row for row in manifest if row["status"] in {"approved", "baseline"}]
    if len(rows) != 1 or (release and rows[0]["status"] != "approved"):
        raise ValueError("核心清單須有唯一核准的 CLI；發版須另行驗收核准。")
    return rows[0]


@dataclass(frozen=True)
class KernelChoice:
    path: Path
    sha256: str
    version: str
    status: str

    @property
    def is_default(self):
        return self.status in {"approved", "baseline"}


def _is_x64_console(stream):
    """只檢查陌生檔案的 PE 平台與子系統，不執行檔案，不代表相容或可信。"""
    header = stream.read(64)
    if len(header) != 64 or header[:2] != b"MZ":
        return False
    stream.seek(int.from_bytes(header[60:], "little"))
    pe = stream.read(94)
    return (pe[:6] == b"PE\0\0\x64\x86" and pe[24:26] == b"\x0b\x02"
            and pe[92:94] == b"\x03\x00")


def inspect_kernel(base_path: Path) -> KernelChoice:
    """唯讀辨識；使用者是否接受此版本由下載前的 GUI 決定。"""
    manifest = load_kernels()
    expected = _default(manifest)
    folder = base_path / "tools"
    try:
        if not folder.is_dir():
            raise ValueError("找不到 tools 資料夾，請重新解壓完整程式。")
        files = [p for p in folder.iterdir() if p.suffix.lower() == ".exe"]
        if not files:
            raise ValueError("tools 缺少核心：" + expected["filename"])
        if len(files) != 1:
            raise ValueError("tools 有多個執行檔，請將多餘的檔案移出後再試。")
        path = files[0]
        if path.name.lower().endswith("-tui.exe"):
            raise ValueError("不支援全螢幕 TUI，請使用隨附的 CLI。")
        match = MANUAL_NAME.fullmatch(path.name)
        if not match or not path.is_file() or path.resolve() != path.absolute():
            raise ValueError("核心路徑或平台不符；請保留 Windows x64 CLI 的原始檔名。")
        known = next((row for row in manifest if row["tag"] == "v" + match["version"]), None)
        if known and (path.name != known["filename"] or known["status"] == "disabled"):
            raise ValueError("此核心已停用或與清單中的檔名不符。")
        with path.open("rb") as stream:
            if not known:
                if not _is_x64_console(stream):
                    raise ValueError("檔案不是 Windows x64 主控台程式。")
                stream.seek(0)
            digest = sha256_stream(stream)
            if known and digest != known["sha256"]:
                raise ValueError("核心 SHA-256 不符，請重新解壓完整程式。")
            if not known and any(row["sha256"] == digest for row in manifest):
                raise ValueError("已知核心被重新命名，請還原原始檔名。")
        return KernelChoice(path, digest, match["version"], known["status"] if known else "manual")
    except OSError as exc:
        raise ValueError("無法讀取核心，請確認 tools 與檔案存取權限。") from exc


def find_downloader_exe(base_path: Path, *, snapshot: KernelChoice | None = None) -> Path:
    """封裝不傳快照，只接受預設版。下載則重驗使用者剛確認的實際檔案。"""
    current = inspect_kernel(base_path)
    if snapshot is None:
        if not current.is_default:
            raise ValueError("此版本不是內嵌清單的預設核心。")
    elif current != snapshot:
        raise ValueError("工作期間核心設定變更，請重新確認。")
    return current.path
