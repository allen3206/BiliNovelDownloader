# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files
import sys
from pathlib import Path

datas = [('icon.ico', '.'), ('version.txt', '.'), ('kernels.json', '.')]
datas += collect_data_files('opencc')

a = Analysis(
    ['BiliNovelDownloader.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# 不讓 PATH 上其他應用程式的同名 DLL 混入目前 Python 的 OpenSSL。
for i, (dest, src, kind) in enumerate(a.binaries):
    name = Path(dest).name
    if name.lower().startswith(('libssl-', 'libcrypto-')) and name.lower().endswith('.dll'):
        for folder in ('Library/bin', 'DLLs', '.'):
            dll = Path(sys.base_prefix) / folder / name
            if dll.is_file():
                a.binaries[i] = (dest, str(dll), kind)
                break
        else:
            raise RuntimeError('找不到目前 Python 的 ' + name)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='BiliNovelDownloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
