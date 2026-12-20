"""由核准清單選取核心，只離線自檢本次建置的主程式，不執行核心。"""
import argparse
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kernels import active_kernel, find_downloader_exe, sha256_stream


def build_info(tag=None):
    version = (ROOT / "version.txt").read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version) or tag is not None and tag != version:
        raise ValueError("version.txt 與主程式標籤須一致且格式為 vX.Y.Z")
    kernel = active_kernel(release=tag is not None)
    return dict(version=version, zip=f"BiliNovelDownloader-{version}-windows-x64.zip", kernel=kernel)


def payload(kernel):
    # 確切八檔。拒絕從整個資料夾遞迴組包，避免夾帶私人資料。
    return {
        "BiliNovelDownloader.exe": ROOT / "dist/BiliNovelDownloader.exe",
        "LICENSE.txt": ROOT / "LICENSE",
        "NOTICES.txt": ROOT / "NOTICES.txt",
        "THIRD_PARTY_LICENSES.txt": ROOT / "THIRD_PARTY_LICENSES.txt",
        "readme.txt": ROOT / "packaging/readme.txt",
        "tools/LICENSE-bili_novel_packer.txt": ROOT / "tools/LICENSE-bili_novel_packer.txt",
        "tools/README.md": ROOT / "tools/README.md",
        "tools/" + kernel["filename"]: ROOT / "tools" / kernel["filename"],
    }


def verify_resources(reader, dictionary):
    required = {p: ROOT / p for p in ("version.txt", "icon.ico", "kernels.json")}
    resources = [p for p in dictionary.iterdir() if p.suffix in (".json", ".ocd2")]
    if not any(p.suffix == ".ocd2" for p in resources) or dictionary / "s2tw.json" not in resources:
        raise ValueError("缺少來源 OpenCC s2tw 或字典")
    for path in resources:
        required["opencc/clib/share/opencc/" + path.name] = path
    names = {name.replace("\\", "/"): name for name in reader.toc}
    for name, path in required.items():
        if not path.stat().st_size or name not in names or reader.extract(names[name]) != path.read_bytes():
            raise ValueError(f"主程式內嵌資源缺失或不符：{name}")


def verify_zip(path, info):
    files = payload(info["kernel"])
    if path.name != info["zip"]:
        raise ValueError("ZIP 版本或檔名錯誤")
    # 本專案固定為無註解的小型 ZIP；zipfile 本身容許前後附加資料。
    with path.open("rb") as stream:
        if stream.read(4) != b"PK\x03\x04" or path.stat().st_size < 22:
            raise ValueError("ZIP 開頭異常")
        stream.seek(-22, 2)
        end = stream.read(22)
        if end[:4] != b"PK\x05\x06" or end[-2:] != b"\0\0":
            raise ValueError("ZIP 結尾異常")
    with zipfile.ZipFile(path) as archive:
        if (len(archive.infolist()) != len(files) or set(archive.namelist()) != files.keys()
                or archive.comment):
            raise ValueError("ZIP 清單有缺漏、重名或額外內容")
        for item in archive.infolist():
            name = item.filename
            source = files[name]
            if (item.orig_filename != name or item.flag_bits & 1 or item.comment or item.extra
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                    or not item.file_size or item.file_size != source.stat().st_size):
                raise ValueError(f"ZIP 項目異常：{name}")
            with source.open("rb") as original, archive.open(item) as stream:
                digest = sha256_stream(stream)  # 讀至 EOF，觸發 ZIP CRC 檢查
                if digest != sha256_stream(original):
                    raise ValueError(f"ZIP 內容與建置來源不符：{name}")
                if name == "tools/" + info["kernel"]["filename"] and digest != info["kernel"]["sha256"]:
                    raise ValueError("ZIP 核心 SHA-256 不符")
    with path.open("rb") as verified:
        return sha256_stream(verified)


def check_executable(executable):
    # 只限制自檢子程序；避免開發機 PATH 中的 Python / OpenSSL 補齊漏打包的 DLL。
    env = os.environ.copy()
    env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32") if os.name == "nt" else os.defpath
    subprocess.run([str(executable), "--check-resources"], cwd=executable.parent,
                   env=env, check=True, timeout=90)


def package(info):
    import opencc
    from PyInstaller.archive.readers import CArchiveReader

    files = payload(info["kernel"])
    reader = CArchiveReader(str(files["BiliNovelDownloader.exe"]))
    verify_resources(reader, Path(opencc.__file__).parent / "clib/share/opencc")
    check_executable(files["BiliNovelDownloader.exe"])
    path = ROOT / info["zip"]
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, source in files.items():
            if not source.is_file() or source.resolve() != source:
                raise ValueError(f"檔案遺漏或路徑轉向：{name}")
            archive.write(source, name)
    print(verify_zip(path, info))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", help="標籤建置必須傳入，且須使用已核准核心")
    parser.add_argument("--mode", choices=("info", "local", "package"), default="info")
    args = parser.parse_args()
    info = build_info(args.tag)
    if args.mode != "info":
        find_downloader_exe(ROOT)
    if args.mode == "package":
        package(info)
    else:
        print(json.dumps(info))
