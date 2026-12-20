import re
import sys
from dataclasses import dataclass
from pathlib import Path

# ================= 全域常數 =================
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36'
DIR_DOWNLOADS = 'downloads'
DIR_SIMP = '簡體'
DIR_TRAD = '繁體'
MAX_VOLUMES = 10000
MAX_VOLUME_TITLE = 4096

@dataclass(frozen=True)
class Book:
    id: str

    @property
    def url(self):
        return f"https://tw.linovelib.com/novel/{self.id}.html"

    @property
    def catalog(self):
        return f"https://tw.linovelib.com/novel/{self.id}/catalog"


def parse_book(value: str) -> Book:
    match = re.fullmatch(r'(?:(?i:https?://tw\.linovelib\.com)/novel/([0-9]+)(?:\.html)?|([0-9]+))',
                         value.strip())
    if not match or len(match[1] or match[2]) > 20:
        raise ValueError("請輸入數字 ID 或書籍網址，例如 https://tw.linovelib.com/novel/2.html")
    return Book((match[1] or match[2]).lstrip("0") or "0")


def volume_input(value: str) -> str:
    number = r"[1-9][0-9]{0,5}"
    item = rf"{number}(?:-{number})?"
    clean = re.sub(r"\s*-\s*", "-", value.strip().replace("，", ","))
    if not re.fullmatch(rf"{item}(?:(?:\s*,\s*|\s+){item})*", clean):
        raise ValueError("指定分卷請輸入正整數或範圍，例如 1,3-5")
    if any(int(n) > MAX_VOLUMES for n in re.findall(r"[0-9]+", clean)):
        raise ValueError(f"分卷編號超出支援範圍（1–{MAX_VOLUMES}）")
    return clean

DOWNLOAD_TIMEOUT_SECONDS = 21600  # 下載超時上限（秒），預設 6 小時
STALL_TIMEOUT_SECONDS = 900       # 停滯偵測：連續無 log 活動上限（秒），預設 15 分鐘

# ================= 核心工具函式 =================

def get_resource_path(relative_path: str) -> Path:
    """獲取資源檔案的絕對路徑"""
    if hasattr(sys, '_MEIPASS'):
        return Path(sys._MEIPASS) / relative_path
    return Path(__file__).resolve().parent / relative_path

def get_base_path() -> Path:
    """獲取程式執行的根目錄"""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    else:
        return Path(__file__).resolve().parent

def _read_version() -> str:
    version_file = get_resource_path('version.txt')
    if version_file.exists():
        return version_file.read_text(encoding='utf-8-sig').strip()
    return 'v0.0.0-dev'

APP_VERSION = _read_version()
