"""只顯示更新資訊。主程式看正式版，核心分開顯示上游候選與本機核准版。"""
import re

import requests

from core import APP_VERSION, USER_AGENT
from desktop import trusts_kernel
from kernels import CLI_NAME, PACKER_REPO, VERSION, active_kernel, inspect_kernel

APP_REPO = "allen3206/BiliNovelDownloader"
_MAX_PAGES = 10
_cache = {}  # 記憶體內 ETag 快取，手動重新檢查仍向伺服器確認


def parse_version(text):
    match = re.fullmatch("v?" + VERSION, text) if isinstance(text, str) else None
    if match:
        return (*map(int, match.groups()[:3]), match[4] is None)
    return None


def is_newer(remote, local) -> bool | None:
    r, l = parse_version(remote), parse_version(local)
    return r > l if r and l else None


def get_local_packer_version(exe_path) -> str | None:
    match = CLI_NAME.fullmatch(exe_path.name) if exe_path else None
    return match["version"] if match else None


class _Unavailable(Exception):
    pass


def _get_page(url):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    cached = _cache.get(url)
    if cached:
        headers["If-None-Match"] = cached[0]
    resp = requests.get(url, timeout=10, headers=headers, allow_redirects=False)
    if resp.status_code == 304 and cached:
        return cached[1:]
    if resp.status_code in (403, 429):
        raise _Unavailable("ratelimit")
    if resp.status_code == 404:
        raise _Unavailable("empty")
    if resp.status_code != 200:
        raise _Unavailable("network")
    page = resp.json()
    more = "next" in resp.links
    etag = resp.headers.get("ETag")
    if etag:
        _cache[url] = (etag, page, more)
    else:
        _cache.pop(url, None)
    return page, more


def _has_cli(item, version):
    assets = item.get("assets")
    if not isinstance(assets, list):
        return False
    # 0.3 起只接受名稱明示 cli 的 Windows x64 附件。
    name = f"bili_novel_packer-{item['tag_name'].removeprefix('v')}-x86_64-windows"
    name += "-cli.exe" if version[:3] >= (0, 3, 0) else ".exe"
    matching = [a for a in assets if isinstance(a, dict) and a.get("name") == name]
    return (len(matching) == 1 and matching[0].get("state") == "uploaded"
            and type(matching[0].get("size")) is int and matching[0]["size"] > 0)


def _releases(repo):
    base = f"https://api.github.com/repos/{repo}/releases"
    if repo == APP_REPO:
        item, _ = _get_page(base + "/latest")
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            raise _Unavailable("incomplete")
        version = parse_version(item.get("tag_name"))
        if not version or not version[-1]:
            raise _Unavailable("unknown")
        return item, None
    best = problem = None
    for number in range(1, _MAX_PAGES + 1):
        try:
            # 不跟隨 API 傳回的任意 next URL。
            items, more = _get_page(f"{base}?per_page=100&page={number}")
        except _Unavailable as exc:
            if number == 1:
                raise
            return best, "incomplete" if str(exc) == "empty" else str(exc)
        if not isinstance(items, list):
            raise _Unavailable("incomplete")
        for item in items:
            if not isinstance(item, dict):
                problem = "incomplete"
                continue
            if item.get("draft"):
                continue
            version = parse_version(item.get("tag_name"))
            if not version:
                problem = "unknown"
            elif not _has_cli(item, version):
                problem = problem or "incomplete"
            elif not best or version > parse_version(best["tag_name"]):
                best = item
        if not more:
            return best, problem
    return best, "incomplete"


def check_target(repo, local) -> dict:
    if repo not in (APP_REPO, PACKER_REPO):
        raise ValueError("未知更新來源")
    result = {"repo": repo, "local": local, "latest": None, "url": None,
              "status": "empty", "prerelease": False, "recommended": None, "detail": ""}
    try:
        item, problem = _releases(repo)
        if not item:
            result["status"] = problem or "empty"
            return result
        tag = result["latest"] = item["tag_name"]
        result["prerelease"] = bool(item.get("prerelease") or tag.endswith("-alpha"))
        if problem:
            result["status"] = problem
        elif not local:
            result["status"] = "no_local"
        elif is_newer(tag, local) is None:
            result["status"] = "unknown"
        elif not is_newer(tag, local):
            result["status"] = "latest" if parse_version(tag) == parse_version(local) else "ahead"
        elif repo == APP_REPO:
            result["status"] = "update"
        else:
            result["status"] = "candidate"
            kernel = active_kernel()
            if kernel["status"] == "approved" and kernel["tag"] == tag:
                result["recommended"] = tag
                result["status"] = "update"
        if result["status"] == "update":
            # repo 及 tag 均經白名單驗證；不開啟 API 的 html_url。
            result["url"] = f"https://github.com/{repo}/releases/tag/{tag}"
    except _Unavailable as exc:
        result["status"] = str(exc)
    except requests.RequestException:
        result["status"] = "network"
    except (KeyError, TypeError, ValueError):
        result["status"] = "incomplete"
    return result


def check_updates(base_path) -> dict:
    results = {}
    for key, repo in (("app", APP_REPO), ("packer", PACKER_REPO)):
        detail = ""
        local_status = None
        local = APP_VERSION
        if key == "packer":
            try:
                choice = inspect_kernel(base_path)
                local = choice.version
                local_status = choice.status
                if choice.is_default:
                    detail = "已驗證核准" if choice.status == "approved" else "基準版，雜湊相符"
                else:
                    note = "已記住" if trusts_kernel(base_path, choice.sha256) else "下載前需確認"
                    detail = f"未驗證（{note}）"
            except Exception as exc:
                local = None
                detail = str(exc)
        try:
            results[key] = check_target(repo, local)
        except Exception:
            # 單一來源出錯時，仍查另一個來源。
            results[key] = dict(repo=repo, local=local, latest=None, url=None, status="network")
        results[key]["detail"] = detail
        results[key]["local_status"] = local_status
    return results


def update_text(result, *, include_local=True) -> str:
    status = result["status"]
    message = {
        "latest": "與本機相同", "ahead": "本機版本較新", "update": "有更新",
        "candidate": "上游候選", "empty": "查無發行資料", "unknown": "有版號無法比較",
        "no_local": "未確認本機版本", "incomplete": "發行清單或附件不完整",
        "ratelimit": "API 限流，請稍後檢查", "network": "更新服務連線失敗",
    }.get(status, "未知狀態")
    label = result.get("latest") or ""
    if result.get("prerelease"):
        label += "（預發布）"
    if status == "unknown" and label and parse_version(result.get("local")) and parse_version(result.get("latest")):
        message = "其他版本無法比較"
    lines = [f"{label} · {message}" if label else message]
    if result.get("repo") == PACKER_REPO:
        tag = result.get("recommended")
        lines.append(f"本工具已驗證推薦：{tag}" if tag else "尚無已驗證更新")
    if include_local and result.get("detail"):
        lines.append("本機：" + result["detail"])
    return "\n".join(lines)
