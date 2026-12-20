import sys
import ctypes
import importlib
import tkinter as tk
from tkinter import messagebox

try:
    # 讓 Windows 知道這個程式支援高解析度縮放，避免字體模糊
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

# 啟動前檢查第三方套件，缺少時一次列出並友善退出
def _check_dependencies():
    required = {
        'requests': 'requests', 'PIL': 'Pillow', 'psutil': 'psutil',
        'opencc': 'opencc', 'bs4': 'beautifulsoup4', 'lxml.etree': 'lxml',
    }
    missing = []
    for mod, pkg in required.items():
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(pkg)
    return missing

_missing_deps = _check_dependencies()
_resource_check = sys.argv[1:] == ["--check-resources"]
if _missing_deps:
    if _resource_check:
        sys.exit(1)
    _root = tk.Tk()
    _root.withdraw()
    messagebox.showerror(
        "缺少必要套件",
        "無法啟動，缺少以下套件：\n\n"
        + "\n".join(f"　• {p}" for p in _missing_deps)
        + "\n\n請在終端機安裝後再開啟：\npip install " + " ".join(_missing_deps)
    )
    sys.exit(1)

# 依賴齊備後才載入會匯入第三方套件的模組，確保上面的友善提示能先生效
from gui import Application, ensure_single_instance, _listen_for_reactivation
from core import get_base_path
from publication import preflight

if __name__ == "__main__":
    if _resource_check:
        # 離線試啟動：不取單實例、不建立 Tk 視窗、不執行核心或檢查更新。
        try:
            import ssl
            import requests
            from urllib3.util.ssl_ import create_urllib3_context
            context = create_urllib3_context()
            context.load_verify_locations(cafile=requests.certs.where())
            if not context.get_ca_certs() or context.verify_mode != ssl.CERT_REQUIRED:
                sys.exit(1)
        except Exception:
            sys.exit(1)
        from core import APP_VERSION, get_resource_path
        from kernels import active_kernel
        from epub_tools import S2TW_CONVERTER

        valid = (active_kernel() and APP_VERSION != "v0.0.0-dev"
                 and get_resource_path("icon.ico").is_file()
                 and S2TW_CONVERTER.convert("这里 他躺在床上 头发 软件、网络")
                 == "這裡 他躺在床上 頭髮 軟件、網絡")
        sys.exit(0 if valid else 1)
    try:
        if not ensure_single_instance():
            sys.exit(0)
        preflight(get_base_path())
        app = Application()
    except (OSError, ValueError) as exc:
        messagebox.showerror("啟動失敗", f"{exc}\n請確認沒有其他實例，並使用可寫入的本機資料夾。")
        sys.exit(1)
    _listen_for_reactivation(app)
    app.mainloop()
