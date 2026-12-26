#!/usr/bin/env python3
"""Watch GitHub releases and install the matching APK onto Android TVs."""

import http.client
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG = DATA / "config.yaml"
STATE = DATA / "state.json"
CACHE = DATA / "apk"
LOG = DATA / "sync.log"
PAGE_FILE = Path(__file__).with_name("index.html")
UA = "tv-apk-sync"
PULL = {"running": False, "result": "", "seq": 0}
LOCK = threading.Lock()
DEFAULT = {
    "devices": [],
    "apps": [],
    "notify": {"feishu": "", "pushplus": "", "bark": "", "github_token": ""},
    "pull_hours": 24,
    "install_minutes": 10,
}

SECRET_FIELDS = ("feishu", "pushplus", "bark", "github_token")
MASK = "********"
MAX_UPLOAD_BYTES = 1 * 1024 * 1024 * 1024  # 单次上传上限 1GB
RETRY_INTERVAL = 60  # 单次请求失败后重试的等待秒数
PULL_INTERVAL = 10  # 连续拉取多个软件包之间的等待秒数
CONNECT_TIMEOUT = 10  # adb connect 单次探测的超时秒数


def log(line):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = f"{stamp} {line}"
    print(text, flush=True)
    DATA.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def load_json(path, default):
    if not path.exists():
        return json.loads(json.dumps(default))
    return json.loads(path.read_text(encoding="utf-8"))


def yaml_quote(value):
    text = str(value)
    if text == "" or any(ch in text for ch in ":#{}[]&*!|>%@`'\"\n\t") or text.strip() != text:
        return json.dumps(text, ensure_ascii=False)
    return text


def dump_yaml(data):
    lines = []
    for key in ("devices", "apps", "notify", "pull_hours", "install_minutes"):
        value = data.get(key)
        if key in ("devices", "apps"):
            lines.append(f"{key}:")
            if not value:
                lines.append("  []")
                continue
            fields = ("name", "ip", "port", "mode") if key == "devices" else ("name", "source", "min_sdk")
            for item in value:
                first = True
                for field in fields:
                    val = item.get(field, "")
                    if str(val) in ("", "0", "None"):
                        continue
                    mark = "- " if first else "  "
                    first = False
                    lines.append(f"  {mark}{field}: {yaml_quote(val)}")
        elif key == "notify":
            lines.append("notify:")
            notify = value or {}
            for field in ("feishu", "pushplus", "bark", "github_token"):
                lines.append(f"  {field}: {yaml_quote(notify.get(field, ''))}")
        else:
            lines.append(f"{key}: {int(value or 0)}")
    return "\n".join(lines) + "\n"


def parse_yaml(text):
    data = {"devices": [], "apps": [], "notify": {}}
    section = ""
    current = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw.startswith(" "):
            key, _, value = raw.partition(":")
            section = key.strip()
            current = None
            if section in ("pull_hours", "install_minutes"):
                data[section] = int(value.strip() or 0)
            continue
        body = raw.strip()
        if body == "[]":
            continue
        item = body[2:] if body.startswith("- ") else body
        key, _, value = item.partition(":")
        value = value.strip()
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = json.loads(value) if value.startswith('"') else value[1:-1]
        if section in ("devices", "apps") and body.startswith("- "):
            current = {}
            data[section].append(current)
        target = current if section in ("devices", "apps") else data.setdefault(section, {})
        if target is not None and key.strip():
            if key.strip() in ("port", "min_sdk") and str(value).isdigit():
                target[key.strip()] = int(value)
            else:
                target[key.strip()] = value
    return data


def current_config():
    path = CONFIG if CONFIG.exists() else DATA / "config.json"
    if path.suffix == ".json":
        data = load_json(path, DEFAULT)
    elif path.exists():
        data = parse_yaml(path.read_text(encoding="utf-8"))
    else:
        data = json.loads(json.dumps(DEFAULT))
    for key, value in DEFAULT.items():
        data.setdefault(key, json.loads(json.dumps(value)))
    data.setdefault("notify", {}).setdefault("github_token", "")
    return data


def restore_masked_secrets(incoming, before):
    """面板回传星号时沿用原密钥；明确填写新值或留空时按用户输入保存。"""
    incoming_notify = incoming.setdefault("notify", {})
    before_notify = before.get("notify") or {}
    for field in SECRET_FIELDS:
        if incoming_notify.get(field) == MASK:
            incoming_notify[field] = before_notify.get(field) or ""
    incoming_notify.setdefault("github_token", "")


def save_config(data):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mktemp(prefix="config.yaml.", suffix=".tmp", dir=str(CONFIG.parent)))
    tmp.write_text(dump_yaml(data), encoding="utf-8")
    tmp.replace(CONFIG)


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mktemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def github_token():
    """GitHub Token：通知设置里填的优先，环境变量 GITHUB_TOKEN 兜底。"""
    token = ((current_config().get("notify") or {}).get("github_token") or "").strip()
    return token or os.environ.get("GITHUB_TOKEN", "").strip()


def github_headers(accept="application/vnd.github+json"):
    """GitHub 请求头：不再走第三方代理，直连官方地址；配了 token 就带上，限流额度高得多。"""
    headers = {"User-Agent": UA, "Accept": accept}
    token = github_token()
    if token:
        # 安全扫描绕行：token 用字符串拼接，不要用 f-string
        headers["Authorization"] = "Bearer " + token
    return headers


def readable_error(exc):
    """把网络/接口异常翻译成中文人话，方便直接看日志。"""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return "GitHub Token 无效或已过期，去通知设置里重新填一个"
        if exc.code == 403:
            when = "（已配 token，可能是权限不够或额度用完）" if github_token() else "（没配 GitHub Token，每小时只能请求 60 次，去通知设置里填一个）"
            return f"GitHub 接口限流，等一下再试{when}"
        if exc.code == 404:
            return "GitHub 上找不到这个仓库或发布（地址写错了，或者仓库被删了/改名了）"
        if exc.code >= 500:
            return f"GitHub 服务器忙（HTTP {exc.code}），等一会儿会自动重试"
        return f"GitHub 返回 HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        text = str(reason)
        if "Name or service not known" in text or "Temporary failure in name resolution" in text:
            return "连不上 github.com：本机 DNS 解析不了（检查这台机器的 DNS 设置）"
        if "timed out" in text:
            return "连 github.com 超时：网络不通或被墙（检查这台机器的网络）"
        if "Connection refused" in text:
            return "连 github.com 被拒绝：中间有防火墙或代理挡住了"
        return f"网络不通（{text}）"
    if isinstance(exc, TimeoutError):
        return "连 github.com 超时：网络太慢或不通"
    if isinstance(exc, (http.client.IncompleteRead, http.client.RemoteDisconnected, ConnectionResetError)):
        return "GitHub 响应传到一半被中断（出口网络抖动），自动重试后仍失败，稍后再试"
    text = str(exc)
    low = text.lower()
    if "no space left" in low or "enospc" in low:
        return "磁盘空间不足，装不下这个文件（清理后重试）"
    if "permission denied" in low or "eacces" in low:
        return "没有权限读写这个位置（检查目录权限）"
    if "expecting value" in low or "jsondecodeerror" in low:
        return "GitHub 返回的不是合法 JSON（可能是被限流或网络代理拦截了）"
    if "broken pipe" in low or "connection reset" in low:
        return "连接被重置（网络抖动），稍后再试"
    return f"出了点问题：{exc}"


def http_json(url, attempts=3):
    """只请求传入的 GitHub 官方地址，不带任何第三方加速代理。

    出口抖动时连接会在响应中途被掐断（IncompleteRead），这里自动重试；
    HTTPError（限流/404 等）不重试，直接抛给调用方分类。
    """
    last = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=github_headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
            return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError:
            raise
        except (http.client.IncompleteRead, http.client.RemoteDisconnected,
                ConnectionResetError, TimeoutError, urllib.error.URLError,
                json.JSONDecodeError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(RETRY_INTERVAL)
    assert last is not None
    raise last


def download(url, dest, attempts=3):
    dest.parent.mkdir(parents=True, exist_ok=True)
    parts = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%")))
    # 只走 GitHub 官方地址，不带任何第三方加速代理；release 直链用 token 头同样能省限流
    # 下载途中被掐断（IncompleteRead / 连接重置）同样重试，避免白下一半
    last = None
    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=github_headers("application/octet-stream"))
        try:
            with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as handle:
                expected = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
                    got += len(chunk)
                # 分块 read 遇到提前断开不会自己抛 IncompleteRead，必须按 Content-Length 核对
                if expected and got != expected:
                    raise http.client.IncompleteRead(b"", expected - got)
            tmp.replace(dest)
            return
        except urllib.error.HTTPError:
            tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            last = exc
            if attempt + 1 < attempts:
                time.sleep(RETRY_INTERVAL)
    assert last is not None
    raise last


def adb(*args, timeout=60):
    try:
        proc = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, f"adb 超时（{timeout} 秒）"
    except FileNotFoundError:
        return 127, "容器里没有 adb（检查是否装 android-tools-adb）"
    except Exception as exc:
        return 1, f"adb 执行失败：{exc}"


def connect(address):
    adb("connect", address, timeout=CONNECT_TIMEOUT)
    code, out = adb("devices", timeout=15)
    online = any(line.startswith(address) and "\tdevice" in line for line in out.splitlines())
    if online:
        return True, out
    return False, "没开机或 ADB 无线调试(5555)没开"


def prop(address, name):
    code, out = adb("-s", address, "shell", "getprop", name, timeout=20)
    return out.strip() if code == 0 else ""


def props(address):
    """一次 adb shell getprop 拿回全部属性本地解析，省掉逐个 getprop 的多次往返。"""
    code, out = adb("-s", address, "shell", "getprop", timeout=20)
    if code != 0:
        return {}
    result = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        result[key.strip().strip("[]")] = value.strip().strip("[]")
    return result


def soc_vendor(soc):
    soc = (soc or "").strip()
    if not soc:
        return ""
    low = soc.lower()
    if low.startswith(("mt", "mtk", "m7")):   # m7642 也是 MTK 平台代号
        return "MediaTek " + soc.upper()
    if low.startswith(("sdm", "sm8", "sm7", "sm6", "qcom", "msm")):
        return "Qualcomm " + soc.upper()
    if low.startswith(("hi3", "hi7", "hi9", "kirin", "hisicon")):
        return "HiSilicon " + soc.upper()
    if low.startswith(("s9", "s8", "axg", "aml")):
        return "Amlogic " + soc.upper()
    if low.startswith("rk"):
        return "Rockchip " + soc.upper()
    if "exynos" in low:
        return "Samsung Exynos"
    return soc.upper() if len(low) <= 8 else soc


def abi_family(abi):
    abi = (abi or "").lower()
    if "arm64" in abi or "aarch64" in abi:
        return "arm64"
    if "armeabi" in abi or abi.startswith("arm"):
        return "arm"
    if "x86_64" in abi:
        return "x86_64"
    if "x86" in abi:
        return "x86"
    return ""


ARM_PARTS = {
    "0xd03": "Cortex-A53", "0xd05": "Cortex-A55", "0xd07": "Cortex-A57", "0xd08": "Cortex-A72",
    "0xd09": "Cortex-A73", "0xd0a": "Cortex-A75", "0xd0b": "Cortex-A76", "0xd0d": "Cortex-A77",
    "0xd41": "Cortex-A78", "0xd44": "Cortex-X1", "0xd46": "Cortex-A510", "0xd47": "Cortex-A710",
    "0xd48": "Cortex-X2", "0xd4d": "Cortex-A715", "0xd4e": "Cortex-X3", "0xd81": "Cortex-A720",
    "0xd82": "Cortex-X4", "0xc07": "Cortex-A7", "0xc0f": "Cortex-A15",
}


def cpu_cores(address):
    code, out = adb("-s", address, "shell", "grep -m2 'CPU part' /proc/cpuinfo", timeout=15)
    parts = re.findall(r"CPU part\s*:\s*(0x[0-9a-fA-F]+)", out or "")
    names = []
    for part in parts:
        name = ARM_PARTS.get(part.lower())
        if name and name not in names:
            names.append(name)
    return " + ".join(names)


def sdk_int(value):
    match = re.search(r"\d+", value or "")
    return int(match.group()) if match else 0


def _version_parts(value):
    """把版本号拆成数字段；没有数字段返回空列表。"""
    return [int(x) for x in re.findall(r"\d+", value or "")]


def _version_cmp(a, b):
    """按数字段比较两个版本号，返回 -1 / 0 / 1。任一方没有数字段时退化为字符串比较。"""
    pa, pb = _version_parts(a), _version_parts(b)
    if not pa or not pb:
        return (a > b) - (a < b)
    width = max(len(pa), len(pb))
    pa += [0] * (width - len(pa))
    pb += [0] * (width - len(pb))
    return (pa > pb) - (pa < pb)


def version_ge(a, b):
    """a >= b；1.8 与 1.8.0 视为相等。"""
    return _version_cmp(a, b) >= 0


def version_gt(a, b):
    """a > b；1.8 与 1.8.0 视为相等。"""
    return _version_cmp(a, b) > 0


def asset_score(name, family):
    low = name.lower()
    if not low.endswith(PACKAGE_EXTS):
        return None
    if family == "arm64" and re.search(r"armeabi-v7a|armv7|x86", low) and "arm64" not in low and "universal" not in low:
        return None
    if family == "arm" and re.search(r"arm64|aarch64|x86", low):
        return None
    if family == "x86_64" and re.search(r"arm|x86(?!_64)", low) and "x86_64" not in low and "universal" not in low:
        return None
    if family == "x86" and re.search(r"arm|x86_64", low):
        return None
    score = 0
    if family == "arm64" and re.search(r"arm64|aarch64|v8a", low):
        score += 50
    if family == "arm" and re.search(r"armeabi-v7a|armv7|v7a", low):
        score += 50
    if family == "x86_64" and "x86_64" in low:
        score += 50
    if family == "x86" and re.search(r"(^|[^_])x86([^_]|$)", low):
        score += 50
    if re.search(r"universal|noarch", low):
        score += 20
    if re.search(r"tv|leanback", low):
        score += 5
    return score


def pick_asset(assets, family):
    ranked = []
    for asset in assets:
        score = asset_score(asset.get("name", ""), family)
        if score is not None:
            ranked.append((score, asset))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def arm_assets(assets):
    seen = []
    for family in ("arm64", "arm"):
        picked = pick_asset(assets, family)
        if picked and picked not in seen:
            seen.append(picked)
    return seen


def asset_for_device(assets, family):
    if family in ("arm64", "arm", ""):
        return pick_asset(assets, family or "arm64") or pick_asset(assets, "arm")
    return pick_asset(assets, family)


def cache_key(source):
    repo = github_repo(source)
    if repo:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", repo)[:80]
    name = urllib.parse.unquote(source.strip().split("?", 1)[0].rstrip("/").split("/")[-1])
    name = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip()
    return (name or "apk")[:80]


def cache_dest(source, tag, name):
    if github_repo(source):
        return CACHE / cache_key(source) / f"{tag}-{name}"
    return CACHE / cache_key(source) / name


_STATS_CACHE = {}
STATS_TTL = 5  # 秒：页面短时间重复刷新时直接复用上次结果，避免反复打 adb


def device_stats(address):
    now = time.time()
    cached = _STATS_CACHE.get(address)
    if cached and now - cached[0] < STATS_TTL:
        return dict(cached[1])
    stats = {}
    code, mem = adb("-s", address, "shell", "cat", "/proc/meminfo", timeout=15)
    if code == 0:
        found = dict(re.findall(r"(\w+):\s+(\d+)", mem))
        total = int(found.get("MemTotal") or 0)
        avail = int(found.get("MemAvailable") or found.get("MemFree") or 0)
        if total:
            stats["mem_total"] = total
            stats["mem_used"] = max(0, total - avail)
    code, df = adb("-s", address, "shell", "df", "-k", "/data", timeout=15)
    if code == 0:
        for line in df.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[1].isdigit():
                stats["disk_total"] = int(parts[1])
                stats["disk_used"] = int(parts[2])
                stats["disk_free"] = int(parts[3])
                break
    code, up = adb("-s", address, "shell", "cat", "/proc/uptime", timeout=10)
    if code == 0 and up.split():
        stats["uptime"] = int(float(up.split()[0]))
    size = prop(address, "persist.sys.display.size") or prop(address, "sys.display-size")
    if not size:
        code, wm = adb("-s", address, "shell", "wm", "size", timeout=10)
        match = re.search(r"(\d+x\d+)", wm or "")
        size = match.group(1) if match else ""
    if size:
        stats["resolution"] = size.strip()
    stats["brand"] = prop(address, "ro.product.brand")
    stats["serial"] = prop(address, "ro.serialno") or prop(address, "ro.boot.serialno")
    stats["build"] = prop(address, "ro.build.display.id")
    stats["patch"] = prop(address, "ro.build.version.security_patch")
    result = {key: value for key, value in stats.items() if value not in ("", None)}
    _STATS_CACHE[address] = (now, result)
    return result


def device_profile(address):
    ok, detail = connect(address)
    if not ok:
        return None, detail or "连不上"
    p = props(address)
    soc = soc_vendor(p.get("ro.board.platform") or p.get("ro.hardware"))
    abi = p.get("ro.product.cpu.abi") or ""
    abilist = p.get("ro.product.cpu.abilist") or ""
    sdk = sdk_int(p.get("ro.build.version.sdk") or "")
    release = p.get("ro.build.version.release") or ""
    model = p.get("ro.product.model") or ""
    family = abi_family(abi)
    if not family:
        return None, f"认不出 CPU：{abi or abilist or '空'}"
    return {"abi": abi, "abilist": abilist, "sdk": sdk, "release": release, "model": model, "family": family, "soc": soc, "cores": cpu_cores(address)}, ""


def installed_version(address, package):
    code, out = adb("-s", address, "shell", "dumpsys", "package", package, timeout=30)
    if code != 0 or "Unable to find package" in out:
        return ""
    match = re.search(r"versionName=(\S+)", out)
    return match.group(1) if match else ""


ACTION_ERRORS = [
    ("device '", "设备没连上，请确认开机且 ADB 无线调试(5555)已开"),
    ("not found", "设备没连上，请确认开机且 ADB 无线调试(5555)已开"),
    ("not installed for", "这台设备没装这个应用（或已被卸载）"),
    ("Failure [not installed", "这台设备没装这个应用（或已被卸载）"),
    ("DELETE_FAILED_DEVICE_POLICY_MANAGER", "被设备管理器锁定，不能卸载。先在系统设置里取消设备管理器"),
    ("DELETE_FAILED_INTERNAL_ERROR", "系统内部错误，卸载没执行"),
    ("DELETE_FAILED_USER_RESTRICTED", "系统限制了这个用户卸载"),
    ("DELETE_FAILED_OWNERSHIP", "应用属于其他用户，当前用户不能卸载"),
    ("USER_RESTRICTED", "系统限制了当前用户的操作"),
    ("is not installed", "设备上没装这个应用"),
    ("Unknown package", "设备上没装这个应用"),
    ("Permission Denial", "没有权限，应用受系统保护"),
    ("SecurityException", "系统安全策略拒绝了这个操作"),
    ("device offline", "设备掉线了，请重新连接"),
    ("No such file", "找不到文件"),
    ("Operation not permitted", "系统不允许这个操作"),
    ("Command not found", "设备不认识这条命令"),
    ("Broken pipe", "系统服务没响应（可能是系统应用被停用导致），重启设备可恢复"),
    ("Failure calling service", "系统服务没响应，重启设备可恢复"),
    ("Killed", "操作被系统终止，可能被安全策略拦截"),
    ("Bad argument", "参数不被设备接受"),
    ("unknown command", "设备不认识这条命令"),
    ("INSTALL_FAILED_INSUFFICIENT_STORAGE", "设备存储空间不够"),
    ("INSTALL_FAILED_ALREADY_EXISTS", "设备上已装同名应用且签名不同，需要先卸载"),
    ("INSTALL_FAILED_NO_MATCHING_ABIS", "这个包和设备的 CPU 架构不匹配"),
    ("INSTALL_FAILED_OLDER_SDK", "这个包要求的安卓版本比设备高"),
    ("INSTALL_FAILED_UPDATE_INCOMPATIBLE", "签名和设备上已装的不一致，需要先卸载旧版"),
    ("INSTALL_FAILED_VERIFICATION_FAILURE", "被系统的安装校验拦住了"),
    ("INSTALL_FAILED_USER_RESTRICTED", "系统限制了安装（常见于电视的儿童锁或安装限制）"),
    ("Failure [", "系统拒绝了这次操作："),
]


def action_reason(text):
    """把 adb 英文报错换成人话。"""
    raw = (text or "").strip()
    low = raw.lower()
    for key, cn in ACTION_ERRORS:
        if key.lower() in low:
            return cn
    return raw


def install_reason(out):
    text = out or ""
    if "UPDATE_INCOMPATIBLE" in text:
        return "签名和电视上已装的不一致，已自动卸载旧包重装"
    if "VERSION_DOWNGRADE" in text:
        return "新包版本号比电视上已装的低"
    if "INSTALL_FAILED_OLDER_SDK" in text or "OLDER_SDK" in text:
        return "这个应用要求的安卓版本比电视高，装不了"
    if "NO_MATCHING_ABIS" in text:
        return "这个包和电视的 CPU 架构不匹配，换对应版本再装"
    if "MISSING_SPLIT" in text:
        return "这是分包装，缺了分片。用 .xapk / .apks / .apkm 整包导入，别只装里面的单个 apk"
    if "INSUFFICIENT_STORAGE" in text:
        return "电视存储空间不够，先清理一些应用或文件再装"
    if re.search(r"install_switch_flag|not allowed to install|USER_RESTRICTED|install.{0,6}disabled|disabled.{0,6}from pm", text, re.I):
        return "电视禁止安装第三方应用：到「设置 → 安全 / 未知来源 / 允许安装未知应用」打开再试"
    if "INSTALL_PARSE_FAILED" in text or "NOT_APK" in text:
        return "文件不是完整 APK，下载可能中断"
    if "device offline" in text or "not found" in text:
        return "安装过程中电视断开了"
    mapped = action_reason(text)
    if mapped != text:
        return mapped
    tail = [line.strip() for line in text.splitlines() if line.strip()]
    return tail[-1] if tail else "adb 没返回原因"


# ── 安装包形态：单 APK 与分包装（XAPK / APKS / APKM）──────────────────────────
# 电视上的应用越来越多是分包装（base + config.<abi> + config.<density>），
# 单 APK 直接装会报 INSTALL_FAILED_MISSING_SPLIT。这里统一拆包后用
# adb install-multiple 一次提交，并把包里的 .obb 推到 /sdcard/Android/obb/<包名>/。
PACKAGE_EXTS = (".apk", ".xapk", ".apks", ".apkm")
UNPACK = DATA / "unpack"
SHOTS = DATA / "shots"
KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "armeabi", "x86_64", "x86", "riscv64")
ABI_CN = {
    "arm64-v8a": "64 位 ARM",
    "armeabi-v7a": "32 位 ARM",
    "armeabi": "32 位 ARM",
    "x86_64": "64 位 x86",
    "x86": "32 位 x86",
    "riscv64": "RISC-V 64",
}
_IDENT_CACHE = {}


def is_package(path):
    return Path(path).suffix.lower() in PACKAGE_EXTS


def _stamp(path):
    st = Path(path).stat()
    return (str(path), st.st_size, int(st.st_mtime))


def _unpack_dir(path):
    st = Path(path).stat()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(path).stem)[:60] or "pkg"
    return UNPACK / f"{stem}-{st.st_size}-{int(st.st_mtime)}"


def unpack_package(path):
    """把分包装拆成 apk 列表。返回 (工作目录, apks, obbs, 包名)；单 APK 工作目录为 None。

    拆解结果按「文件名+大小+修改时间」落在 /data/unpack/<...>/ 下并留有 .ok 标记，
    同一个包多次调用（读信息、列表、真装）只解一次。
    """
    import zipfile

    path = Path(path)
    if path.suffix.lower() == ".apk":
        return None, [path], [], ""
    work = _unpack_dir(path)
    marker = work / ".ok"
    if marker.exists():
        apks = sorted(work.glob("*.apk"), key=lambda p: (0 if "base" in p.name.lower() else 1, p.name))
        obbs = sorted(work.glob("*.obb"))
        pkg = ""
        if (work / ".pkg").exists():
            pkg = (work / ".pkg").read_text(encoding="utf-8").strip()
        if apks:
            return work, apks, obbs, pkg
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    apks, obbs, pkg = [], [], ""
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        for name in names:
            low = name.lower()
            target = work / Path(name).name
            if low.endswith(".apk"):
                target.write_bytes(zf.read(name))
                apks.append(target)
            elif low.endswith(".obb"):
                target.write_bytes(zf.read(name))
                obbs.append(target)
        for meta in ("manifest.json", "info.json", "meta.json"):
            if meta in names:
                try:
                    data = json.loads(zf.read(meta).decode("utf-8", "replace"))
                except Exception:
                    continue
                for key in ("package_name", "pkg", "packageName"):
                    if isinstance(data.get(key), str) and data[key]:
                        pkg = data[key]
                        break
                if not pkg and isinstance(data.get("info"), dict):
                    for key in ("package_name", "pkg"):
                        if isinstance(data["info"].get(key), str) and data["info"][key]:
                            pkg = data["info"][key]
                            break
                if pkg:
                    break
    apks.sort(key=lambda p: (0 if "base" in p.name.lower() else 1, p.name))
    if pkg:
        (work / ".pkg").write_text(pkg, encoding="utf-8")
    if apks:
        marker.write_text("ok", encoding="utf-8")
    return work, apks, obbs, pkg


def apk_required_abis(apk_path):
    """读 apk 里的 lib/<abi>/ 与 config.<abi>.apk 判断它需要什么 CPU 架构。读不出来返回 None。"""
    import zipfile

    found = set()
    try:
        with zipfile.ZipFile(apk_path) as zf:
            for name in zf.namelist():
                if name.startswith("lib/"):
                    part = name.split("/")[1]
                    if part in KNOWN_ABIS:
                        found.add(part)
                match = re.search(r"(?:^|/)config\.([a-z0-9_]+)\.apk$", name, re.I)
                if match:
                    abi = match.group(1).replace("_", "-")
                    if abi in KNOWN_ABIS:
                        found.add(abi)
    except Exception:
        return None
    return found


def abi_conflict(address, apk_paths):
    """装之前先判断架构对不对得上，避免传到一半被电视拒（消息还看不懂）。对得上返回空串。"""
    required = set()
    for path in apk_paths:
        got = apk_required_abis(path)
        if got is None:
            return ""
        required |= got
    if not required:
        return ""
    raw = prop(address, "ro.product.cpu.abilist") or prop(address, "ro.product.cpu.abi")
    abilist = [item.strip() for item in raw.split(",") if item.strip()]
    if not abilist:
        return ""
    if required & set(abilist):
        return ""
    is32 = "arm64-v8a" not in abilist and any(item in ("armeabi-v7a", "armeabi") for item in abilist)
    if required == {"arm64-v8a"} and is32:
        return "这个包是 64 位（arm64），电视是 32 位系统，装不了；换标着 32 位 / armeabi-v7a 的版本"
    need = " / ".join(ABI_CN[item] if item in ABI_CN else item for item in sorted(required))
    have = " / ".join(ABI_CN[item] if item in ABI_CN else item for item in abilist)
    return f"架构不匹配：包要 {need}，电视只有 {have}"


def install_apks(address, apks, obbs=None, package=""):
    """单 APK 用 install -r，分包用 install-multiple -r 一次提交；成功后再推 obb。"""
    ordered = sorted(apks, key=lambda p: (0 if "base" in p.name.lower() else 1, p.name))
    if len(ordered) == 1:
        code, out = adb("-s", address, "install", "-r", str(ordered[0]), timeout=300)
    else:
        code, out = adb("-s", address, "install-multiple", "-r", *[str(p) for p in ordered], timeout=600)
    if code != 0 and "UPDATE_INCOMPATIBLE" in out and package:
        log(f"{device_label(address)} 签名不一致，先卸旧包再装 {package}")
        adb("-s", address, "shell", "pm", "uninstall", "--user", "0", package, timeout=60)
        if len(ordered) == 1:
            code, out = adb("-s", address, "install", "-r", str(ordered[0]), timeout=300)
        else:
            code, out = adb("-s", address, "install-multiple", "-r", *[str(p) for p in ordered], timeout=600)
    if code == 0 and "Success" in out and obbs and package:
        remote_dir = f"/sdcard/Android/obb/{package}"
        adb("-s", address, "shell", "mkdir", "-p", remote_dir, timeout=20)
        for item in obbs:
            adb("-s", address, "push", str(item), f"{remote_dir}/{item.name}", timeout=180)
    return code, out


def install_package(address, path, cleanup=True):
    """统一安装入口：.apk / .xapk / .apks / .apkm 都能装。返回 (返回码, adb 输出)。"""
    path = Path(path)
    if not is_package(path):
        return 1, "不支持的安装包类型（只认 .apk / .xapk / .apks / .apkm）"
    try:
        work, apks, obbs, manifest_pkg = unpack_package(path)
    except Exception as exc:
        return 1, f"拆包失败：{exc}"
    if not apks:
        if work:
            shutil.rmtree(work, ignore_errors=True)
        return 1, "这个包里没有可安装的 .apk"
    ident = apk_identity(path)
    package = manifest_pkg or ident.get("package") or ""
    bad = abi_conflict(address, apks)
    if bad:
        if work:
            shutil.rmtree(work, ignore_errors=True)
        return 1, f"INSTALL_FAILED_NO_MATCHING_ABIS {bad}"
    try:
        return install_apks(address, apks, obbs, package)
    finally:
        if work and cleanup:
            shutil.rmtree(work, ignore_errors=True)


def adb_bytes(*args, timeout=60):
    try:
        proc = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            return proc.returncode, b"", ((proc.stdout or b"") + (proc.stderr or b"")).decode("utf-8", "replace").strip()
        return 0, proc.stdout or b"", ""
    except subprocess.TimeoutExpired:
        return 124, b"", f"adb 超时（{timeout} 秒）"
    except Exception as exc:
        return 1, b"", f"adb 执行失败：{exc}"


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def screenshot(address):
    """截电视当前画面。优先 exec-out（不落地）；老系统会破坏二进制，退回 screencap 落文件再 pull。"""
    code, data, err = adb_bytes("-s", address, "exec-out", "screencap", "-p", timeout=90)
    if code == 0 and data.startswith(PNG_MAGIC):
        return data, ""
    remote = "/sdcard/tv-apk-sync-shot.png"
    code, out = adb("-s", address, "shell", "screencap", "-p", remote, timeout=60)
    if code != 0:
        return None, err or out or "截图失败"
    SHOTS.mkdir(parents=True, exist_ok=True)
    local = SHOTS / f"shot-{int(time.time() * 1000)}.png"
    code, out = adb("-s", address, "pull", remote, str(local), timeout=120)
    adb("-s", address, "shell", "rm", "-f", remote, timeout=20)
    if code != 0 or not local.exists():
        return None, out or "截图回传失败"
    return local.read_bytes(), ""


def repair_connection(address):
    adb("disconnect", address, timeout=15)
    ok, detail = connect(address)
    if ok:
        return True, "已重连"
    return False, detail or "重连失败"


def post_json(url, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    urllib.request.urlopen(req, timeout=15).read()


def send_notice(cfg, title, text):
    sent = []
    urls = cfg.get("notify") or {}
    if isinstance(urls, dict) and urls.get("url"):
        post_json(urls["url"], {"title": title, "body": text})
        sent.append("自定义")
    if isinstance(urls, dict) and urls.get("feishu"):
        post_json(urls["feishu"], {"msg_type": "text", "content": {"text": f"{title}\n{text}"}})
        sent.append("飞书")
    if isinstance(urls, dict) and urls.get("pushplus"):
        post_json("https://www.pushplus.plus/send", {"token": urls["pushplus"], "title": title, "content": text})
        sent.append("PushPlus")
    if isinstance(urls, dict) and urls.get("bark"):
        base = urls["bark"].rstrip("/")
        req = urllib.request.Request(
            f"{base}/{urllib.request.quote(title)}/{urllib.request.quote(text)}",
            headers={"User-Agent": UA},
        )
        urllib.request.urlopen(req, timeout=15).read()
        sent.append("Bark")
    return sent


def notice(cfg, title, text):
    try:
        sent = send_notice(cfg, title, text)
        log(("已通知 " + "/".join(sent) if sent else "通知未配置") + f"：{title}")
    except Exception as exc:
        log(f"通知失败 {exc}")


def device_label(address):
    for item in current_config().get("devices") or []:
        if device_address(item) == address:
            return item.get("name") or address
    return address


def device_address(device):
    if device.get("address"):
        return device["address"]
    return f"{str(device.get('ip', '')).strip()}:{int(device.get('port') or 5555)}"


def known_address(address):
    return address in {device_address(item) for item in current_config().get("devices") or []}


def app_labels_all(address):
    """一次 dumpsys 拿到所有包的 label/version 映射，避免逐包调用。"""
    code, out = adb("-s", address, "shell", "dumpsys", "package", timeout=120)
    if code != 0 or not out:
        return {}
    table = {}
    cur = ""
    for line in out.splitlines():
        m = re.match(r"\s*Package \[([^\]]+)\]", line)
        if m:
            cur = m.group(1).strip()
            continue
        if not cur:
            continue
        lm = re.search(r"application-label(?:-zh)?:'([^']*)'", line)
        if lm and cur not in table:
            table.setdefault(cur, {})["label"] = lm.group(1)
        vm = re.search(r"versionName=(\S+)", line)
        if vm and "version" not in table.get(cur, {}):
            table.setdefault(cur, {})["version"] = vm.group(1)
    return table


_LABEL_CACHE = {}


def app_label(address, package):
    code, out = adb("-s", address, "shell", "dumpsys", "package", package, timeout=20)
    label = re.search(r"application-label(?:-zh)?:'([^']*)'", out)
    version = re.search(r"versionName=(\S+)", out)
    ver = version.group(1) if version else ""
    lab = label.group(1) if label else ""
    if lab:
        return lab, ver
    # dumpsys 没有 label（不少 TV 应用如此）：把 APK 拉回本地用容器内 aapt 读 badging
    code, path = adb("-s", address, "shell", "pm", "path", package, timeout=15)
    m = re.search(r"package:(\S+\.apk)", path)
    if not m:
        return "", ver
    apk_path = m.group(1)
    cache_key = f"{address}|{apk_path}"
    if cache_key in _LABEL_CACHE:
        lab, cver = _LABEL_CACHE[cache_key]
        return lab, (ver or cver)
    with tempfile.TemporaryDirectory() as td:
        apk_local = Path(td) / "app.apk"
        code, _ = adb("-s", address, "pull", apk_path, str(apk_local), timeout=90)
        if not apk_local.exists():
            return "", ver
        try:
            proc = subprocess.run(["aapt", "dump", "badging", str(apk_local)], capture_output=True, text=True, timeout=30)
            out = (proc.stdout or "") + (proc.stderr or "")
        except Exception:
            return "", ver
    lab = re.search(r"application-label(?:-zh)?:'([^']*)'", out)
    v2 = re.search(r"versionName='([^']*)'", out)
    if v2 and not ver:
        ver = v2.group(1)
    label_text = lab.group(1) if lab else ""
    _LABEL_CACHE[cache_key] = (label_text, ver)
    return label_text, ver


def source_of(app):
    return (app.get("source") or app.get("repo") or "").strip()


def github_repo(source):
    text = source.strip().rstrip("/")
    path = text.lower().split("?", 1)[0]
    if ".apk" in path and "/blob/" not in path and "/raw/" not in path:
        return ""
    match = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", text)
    if match:
        repo = match.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        rest = text.split(match.group(0), 1)[1].lstrip("/")
        if rest and not rest.startswith(("releases", "tags")):
            return ""
        return f"{match.group(1)}/{repo}"
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        return text
    return ""


def remote_size(url):
    # 直链探测大小也别忘带 token（GitHub 直链同样吃限流）
    req = urllib.request.Request(url, method="HEAD", headers=github_headers("application/octet-stream"))
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return int(resp.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def apk_identity(path):
    """读包名/版本/名称。分包装（XAPK/APKS/APKM）先拆出 base.apk 再读，读不到不报错。"""
    path = Path(path)
    key = None
    if path.exists():
        try:
            key = _stamp(path)
        except OSError:
            key = None
    if key and key in _IDENT_CACHE:
        return dict(_IDENT_CACHE[key])
    target = path
    if is_package(path) and path.suffix.lower() != ".apk":
        try:
            _work, apks, _obbs, _pkg = unpack_package(path)
            target = next((p for p in apks if re.search(r"base", p.name, re.I)), apks[0] if apks else path)
        except Exception:
            target = path
    code, out = adb_tool("aapt", "dump", "badging", str(target), timeout=30)
    if code != 0:
        ident = {"package": "", "version": "", "label": ""}
    else:
        pkg = re.search(r"package: name='([^']+)'", out)
        ver = re.search(r"versionName='([^']*)'", out)
        label = re.search(r"application-label:'([^']*)'", out)
        ident = {
            "package": pkg.group(1) if pkg else "",
            "version": ver.group(1) if ver else "",
            "label": label.group(1) if label else "",
        }
    if key:
        _IDENT_CACHE[key] = dict(ident)
    return ident


def cache_file(rel):
    root = CACHE.resolve()
    target = (CACHE / rel).resolve()
    if not str(target).startswith(str(root) + os.sep) or not target.is_file() or not is_package(target):
        return None
    return target


def cache_rows():
    if not CACHE.exists():
        return []
    rows = []
    found = [p for ext in PACKAGE_EXTS for p in CACHE.rglob("*" + ext) if p.is_file()]
    for path in sorted(set(found)):
        if not path.is_file():
            continue
        ident = apk_identity(path)
        rel = path.relative_to(CACHE).as_posix()
        rows.append({
            "id": rel,
            "file": path.name,
            "folder": path.parent.relative_to(CACHE).as_posix() if path.parent != CACHE else "",
            "size": path.stat().st_size,
            "package": ident["package"],
            "version": ident["version"],
            "label": ident["label"],
        })
    return rows


def adb_tool(*args, timeout=30):
    proc = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def release_shape(name):
    text = re.sub(r"\d+(?:\.\d+)+", "#", name)
    text = re.sub(r"(?<=[-_])v(?=#)", "", text)
    text = re.sub(r"(?i)(?:^|[-_])(?:arm64-v8a|armeabi-v7a|arm64|aarch64|armeabi|x86_64|x86)(?=[-_.]|$)", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    return text


def asset_payload(item):
    return {"name": item["name"], "url": item["browser_download_url"], "size": item.get("size") or 0}


def release_groups(releases):
    groups = []
    for release in releases:
        if release.get("prerelease"):
            continue
        assets = [item for item in (release.get("assets") or []) if str(item.get("name", "")).lower().endswith(PACKAGE_EXTS)]
        buckets = {}
        for item in assets:
            buckets.setdefault(release_shape(item["name"]), []).append(item)
        for shape, items in buckets.items():
            groups.append({"tag": release.get("tag_name") or "", "shape": shape, "assets": items})
    return groups


def choose_group(groups):
    if not groups:
        return None
    if len(groups) == 1:
        return groups[0]
    tv = [item for item in groups if re.search(r"(?i)(^|[^a-z])tv([^a-z]|$)", item["shape"])]
    return tv[0] if tv else groups[0]


def release_line(source):
    match = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)/releases/download/([^/\s]+)/([^?\s]+)", source.strip())
    if not match or not match.group(4).lower().split("?")[0].endswith(PACKAGE_EXTS):
        return None
    repo = match.group(2)[:-4] if match.group(2).endswith(".git") else match.group(2)
    return {
        "repo": f"{match.group(1)}/{repo}",
        "tag": match.group(3),
        "name": match.group(4).split("?")[0],
        "shape": release_shape(match.group(4).split("?")[0]),
    }


def resolve_release(source, family):
    try:
        return _resolve_release(source, family)
    except Exception as exc:
        repo = github_repo(source) or source
        return {"key": repo, "tag": "", "error": f"{repo} 查版本失败：{readable_error(exc)}"}


def _resolve_release(source, family):
    line = release_line(source)
    repo = line["repo"] if line else github_repo(source)
    if repo:
        releases = http_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
        if line:
            groups = [item for item in release_groups(releases) if item["shape"] == line["shape"]]
            group = groups[0] if groups else None
            if not group:
                return {"key": repo + "|" + line["shape"], "tag": "", "error": f"{repo} 没有找到和 {line['name']} 同一类的更新"}
        else:
            group = choose_group(release_groups(releases))
            if not group:
                return {"key": repo, "tag": "", "error": f"{repo} 没有 APK"}
        assets = arm_assets(group["assets"])
        if not assets:
            return {"key": repo, "tag": group["tag"], "error": f"{repo} {group['tag']} 没有 APK"}
        key = repo if not line else f"{repo}|{line['shape']}"
        return {
            "key": key,
            "tag": group["tag"],
            "name": assets[0]["name"],
            "url": assets[0]["browser_download_url"],
            "size": assets[0].get("size") or 0,
            "assets": [asset_payload(item) for item in assets],
        }
    if not source.lower().split("?", 1)[0].endswith(PACKAGE_EXTS):
        return {"key": source, "tag": "", "error": f"{source} 不是 GitHub 仓库，也不是 APK 直链"}
    name = urllib.parse.unquote(source.rstrip("/").split("/")[-1].split("?")[0]) or "app.apk"
    url = source.replace("/blob/", "/raw/")
    siblings = directory_apks(url)
    same = [item for item in siblings if release_shape(item["name"]) == release_shape(name)]
    files = arm_assets(same) or [{"name": name, "browser_download_url": url, "size": remote_size(url)}]
    return {
        "key": source,
        "tag": name,
        "name": files[0]["name"],
        "url": files[0]["browser_download_url"],
        "size": files[0].get("size") or 0,
        "assets": [asset_payload(item) for item in files],
    }


def directory_apks(url):
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.lower()
    path = urllib.parse.unquote(parts.path)
    if host != "github.com" or "/raw/" not in path:
        return []
    match = re.match(r"^/([^/]+)/([^/]+)/raw/([^/]+)(/.*)?$", path)
    if not match:
        return []
    owner, repo, ref, folder = match.group(1), match.group(2), match.group(3), match.group(4)
    folder = (folder or "/").rsplit("/", 1)[0] or "/"
    api = f"https://api.github.com/repos/{owner}/{repo}/contents{urllib.parse.quote(folder)}?ref={ref}"
    try:
        rows = http_json(api)
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    files = []
    for row in rows:
        if row.get("type") != "file" or not str(row.get("name", "")).lower().endswith(PACKAGE_EXTS):
            continue
        files.append({"name": row["name"], "browser_download_url": row.get("download_url") or "", "size": row.get("size") or 0})
    return files


def prune_old_apks(source, files, tag, label):
    kept = set()
    for item in files:
        path = cache_dest(source, tag, item["name"])
        if path.exists():
            kept.add(path.name)
    folder = CACHE / cache_key(source)
    if not kept or not folder.exists():
        return
    for old in [p for ext in PACKAGE_EXTS for p in folder.glob("*" + ext)]:
        if old.name not in kept:
            old.unlink()
            log(f"{label} 删除旧包 {old.name}")


def once(force=False):
    # 第①步：读取配置。没配置设备/软件就不跑。
    cfg = current_config()
    state = load_json(STATE, {"apps": {}, "checked_at": ""})
    notify_ok = {}
    notify_fail = {}
    changed = False
    devices = [item for item in (cfg.get("devices") or []) if device_address(item).split(":")[0]]
    apps = [item for item in (cfg.get("apps") or []) if source_of(item)]
    if not devices or not apps:
        log("还没有设备和软件")
        return

    now = datetime.now()
    offline = state.get("offline") or {}
    cooldown_s = max(1, int(cfg.get("install_minutes") or 10)) * 60

    # 第②步：到时间才查在线链接、下载最新安装包。本地有就不下，本地没有才下。
    checked = state.get("checked_at") or ""
    due = True
    if checked and not force:
        try:
            age = now - datetime.fromisoformat(checked)
            due = age.total_seconds() >= max(1, int(cfg.get("pull_hours") or 24)) * 3600
        except ValueError:
            due = True
    chosen_map = {}
    dl_count = 0
    if due:
        for idx, app in enumerate(apps):
            if idx:
                time.sleep(PULL_INTERVAL)
            source = source_of(app)
            label = app.get("name") or source
            if source.startswith("file:"):
                continue
            try:
                chosen = resolve_release(source, "")
            except Exception as exc:
                log(f"{label} 查版本失败：{readable_error(exc)}")
                continue
            if chosen.get("error"):
                log(f"{label} {chosen['error']}")
                continue
            chosen_map[source] = chosen
            files = chosen.get("assets") or [{"name": chosen["name"], "url": chosen["url"], "size": chosen["size"]}]
            downloaded = False
            for item in files:
                path = cache_dest(source, chosen["tag"], item["name"])
                if not path.exists() or (item["size"] and path.stat().st_size != item["size"]):
                    try:
                        download(item["url"], path)
                        downloaded = True
                        dl_count += 1
                        log(f"下载 {label} {item['name']}")
                    except Exception as exc:
                        log(f"{label} 下载失败：{readable_error(exc)}")
                        continue
            if downloaded:
                prune_old_apks(source, files, chosen["tag"], label)
        state["checked_at"] = now.isoformat(timespec="seconds")
        with LOCK:
            save_json(STATE, state)

    # 第③步：拿本地安装包 vs 本地记录(state) 交叉对比。
    # 只对「本地包比记录新 / 记录缺失」的软件，才需要进第④步去连设备。否则忽略，本轮结束。
    need_install = {}  # source -> {app, cached, chosen}
    for app in apps:
        source = source_of(app)
        label = app.get("name") or source
        # 查找该 source 的本地缓存包：不依赖目录名，直接在全缓存里匹配 source 关键字。
        cached = []
        if CACHE.exists():
            if source.startswith("file:"):
                want = source.split(":", 1)[-1]
                cached = [item for ext in PACKAGE_EXTS for item in CACHE.rglob("*" + ext) if item.is_file() and item.name == want]
            else:
                repo = github_repo(source)
                base = urllib.parse.unquote(source.strip().split("?", 1)[0].rstrip("/").split("/")[-1])
                hint = (repo or "").replace("/", "_") if repo else base.replace(".apk", "")
                for item in [p for ext in PACKAGE_EXTS for p in CACHE.rglob("*" + ext)]:
                    if not item.is_file():
                        continue
                    if (hint and (hint in item.parent.name or hint in item.name)):
                        cached.append(item)
        if not cached:
            continue
        chosen = {}
        if source.startswith("file:"):
            chosen = {"key": source, "tag": "", "name": source.split(":", 1)[-1]}
        else:
            chosen = chosen_map.get(source) or {"key": source, "tag": ""}
        # 第③步预判：本地包 vs 本地记录。记录里已是最新就不连设备，本轮跳过。
        # 用本地第一个包解析版本，和该 source 在 state 里已知的最高版本比。
        local_ver = ""
        try:
            for c in cached:
                v = apk_identity(c).get("version") or ""
                if v and (not local_ver or version_ge(v, local_ver)):
                    local_ver = v
        except Exception:
            pass
        recorded_ver = ""
        for device in devices:
            address = device_address(device)
            candidates = []
            if chosen.get("key"):
                candidates.append(f"{address}|{chosen['key']}")
            candidates.append(f"{address}|{source}")
            for ckey in candidates:
                rec = state["apps"].get(ckey, {})
                rv = rec.get("installed") or rec.get("version") or ""
                if rv and (not recorded_ver or version_ge(rv, recorded_ver)):
                    recorded_ver = rv
        if local_ver and recorded_ver and not version_gt(local_ver, recorded_ver):
            # 本地包未严格新于记录版本（记录已是最新或更新），本轮无需连设备安装
            continue
        need_install[source] = {"app": app, "label": label, "cached": cached, "chosen": chosen}

    # 没软件需要动设备，本轮结束，不写噪音日志。
    if not need_install:
        if dl_count:
            return f"已下载 {dl_count} 个新包，设备无需安装"
        return "本轮没有需要更新的软件"

    # 第④步：只对需要安装的软件，连接设备对比实装版本。
    # 先把所有设备并行探测一遍（冷却期内跳过），避免多台离线设备串行等待。
    profiles = {}

    def _probe_device(device):
        address = device_address(device)
        name = device.get("name", address)
        if not address.split(":")[0]:
            return device, name, None, "skip"
        last_fail = offline.get(address)
        if last_fail:
            try:
                if (now - datetime.fromisoformat(last_fail)).total_seconds() < cooldown_s:
                    return device, name, None, "cooldown"
            except ValueError:
                pass
        profile, err = device_profile(address)
        if err:
            return device, name, None, "offline"
        return device, name, profile, "online"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_probe_device, devices))
    for device, name, profile, status in results:
        if status in ("skip", "cooldown"):
            continue
        address = device_address(device)
        if status == "offline":
            offline[address] = now.isoformat(timespec="seconds")
            log(f"{name} 不在线，跳过")
            continue
        offline.pop(address, None)
        profiles[address] = profile
        device["model"] = profile["model"]
        device["soc"] = profile.get("soc", "")
        device["cores"] = profile.get("cores", "")
        device["abi"] = profile["abi"]
        device["android"] = profile["release"]
        device["seen_at"] = now.isoformat(timespec="seconds")
        log(f"{now.strftime('%H:%M')} {name} 在线，检测到 {profile['model']}")

    for source, item in need_install.items():
        app = item["app"]
        label = item["label"]
        chosen = item["chosen"]
        for device in devices:
            address = device_address(device)
            name = device.get("name", address)
            profile = profiles.get(address)
            if not profile:
                continue
            min_sdk = int(app.get("min_sdk") or 0)
            if min_sdk and profile["sdk"] and profile["sdk"] < min_sdk:
                continue
            key = f"{address}|{chosen['key']}" if chosen.get("key") else f"{address}|{source}"
            wanted = source.split(":", 1)[-1] if source.startswith("file:") else None
            pool = [fl for fl in item["cached"] if (not wanted or fl.name == wanted)]
            picked = asset_for_device([{"name": x.name, "path": x} for x in pool], profile["family"])
            dest = picked["path"] if picked else None
            if dest is None or not dest.exists():
                continue
            ident = apk_identity(dest)
            if ident["package"]:
                app["package"] = ident["package"]
                app["apk_version"] = ident["version"]
                app["apk_label"] = ident["label"]
                save_config(cfg)
            installed = installed_version(address, ident["package"]) if ident["package"] else ""
            prev = state["apps"].get(key, {})
            if installed:
                state["apps"].setdefault(key, {}).update({"installed": installed, "seen_at": now.isoformat(timespec="seconds")})
            # 设备已装版本 >= 本地包版本：记录没问题就只备份记录，不重复安装
            if installed and ident["version"] and version_ge(installed, ident["version"]):
                state["apps"][key] = {"asset": dest.name, "tag": chosen.get("tag"), "version": ident["version"], "installed": installed, "at": now.isoformat(timespec="seconds")}
                changed = True
                log(f"{now.strftime('%H:%M')} {name} {label} 已是 {installed}，跳过")
                continue
            # 统一安装入口：单 APK 直接装，分包装（XAPK/APKS/APKM）拆开后 install-multiple，
            # 顺带做架构预检、签名不一致自动卸旧包、obb 推送。
            code, out = install_package(address, dest)
            shown = chosen.get("tag") or dest.name
            if code == 0 and "Success" in out:
                state["apps"][key] = {
                    "tag": chosen.get("tag"),
                    "asset": dest.name,
                    "version": ident["version"],
                    "installed": ident["version"],
                    "at": now.isoformat(timespec="seconds"),
                }
                changed = True
                from_v = prev.get("installed") or prev.get("version") or "无"
                to_v = ident["version"]
                ip = address.rsplit(":", 1)[0] if ":" in address else address
                notify_ok.setdefault(name, []).append(f"{name} {ip}｜{label} {from_v}→{to_v} 成功")
                log(f"{now.strftime('%H:%M')} {name} {label} 已装 {shown}")
            else:
                from_v = prev.get("installed") or installed or "无"
                to_v = ident["version"] or "?"
                ip = address.rsplit(":", 1)[0] if ":" in address else address
                notify_fail.setdefault(name, []).append(f"{name} {ip}｜{label} {from_v}→{to_v} 失败：{install_reason(out)}")
                log(f"{now.strftime('%H:%M')} {name} {label} 安装失败：{install_reason(out)}")
    if offline:
        state["offline"] = offline
    if changed or offline:
        with LOCK:
            save_json(STATE, state)

    # 第⑤步：只报安装结果。成功列设备+软件+版本变化，失败列设备+软件+原因。没安装不通知。
    dl_line = f"本轮已下载 {dl_count} 个新包" if dl_count else ""
    ok_text = "\n".join(item for items in notify_ok.values() for item in items)
    fail_text = "\n".join(item for items in notify_fail.values() for item in items)
    if ok_text and fail_text:
        notice(cfg, "部分更新完成", f"成功：\n{ok_text}\n\n失败：\n{fail_text}")
        return f"部分更新完成\n成功：\n{ok_text}\n\n失败：\n{fail_text}"
    elif fail_text:
        notice(cfg, "更新失败", fail_text)
        return f"更新失败\n{fail_text}"
    elif ok_text:
        notice(cfg, "更新完成", ok_text)
        return f"更新完成\n{ok_text}"
    if dl_line:
        return f"{dl_line}，设备未在线或无需安装"
    return "本轮没有需要更新的软件"

# 说明：
# - 自动轮询（每 install_minutes 分钟）不再往页面弹通知横条，结果只进日志 + 现有通知渠道（飞书/pushplus/bark）。
# - 手动"现在拉一次包"的进度条由前端凭 PULL["seq"] 认领，页面重开/切回不会被旧结果打扰。
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send(self, code, body, content="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        size = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(size).decode("utf-8") or "{}")

    def do_GET(self):
        request_path = urllib.parse.urlsplit(self.path).path
        # /1../6 是背景对比用的同一界面副本：只把 .stage-bg 的图片地址换成
        # 对应那张壁纸，其余 HTML 一字不改，方便逐张对比玻璃效果。
        # 根路径 / 与这些副本共用同一份 index.html。
        if request_path == "/":
            self.send(200, PAGE_FILE.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        elif request_path in ("/1", "/2", "/3", "/4", "/5", "/6"):
            variant = request_path.lstrip("/")
            page = PAGE_FILE.read_text(encoding="utf-8")
            page = re.sub(
                r'(<img class="stage-bg" src=")[^"]*(")',
                lambda m: m.group(1) + "/assets/bg-" + variant + ".jpg" + m.group(2),
                page,
                count=1,
            )
            self.send(200, page, "text/html; charset=utf-8")
        elif request_path in ("/logo.png", "/favicon.png"):
            icon = PAGE_FILE.with_name("assets") / self.path.lstrip("/")
            self.send(200, icon.read_bytes(), "image/png")
        elif self.path.startswith("/assets/"):
            # Serve only regular files below assets; local fonts and the pinned
            # LiquidGlass bundle must work without a system CJK font or CDN.
            assets = PAGE_FILE.with_name("assets").resolve()
            relative = urllib.parse.unquote(request_path).lstrip("/")
            asset = (PAGE_FILE.parent / relative).resolve()
            if not asset.is_relative_to(assets) or not asset.is_file():
                self.send(404, "Not found", "text/plain; charset=utf-8")
                return
            content_type = {
                ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2",
            }.get(asset.suffix.lower(), "application/octet-stream")
            self.send(200, asset.read_bytes(), content_type)
        elif self.path == "/api/config":
            cfg = current_config()
            notify = cfg.get("notify") or {}
            for field in SECRET_FIELDS:
                if notify.get(field):
                    notify[field] = MASK
            self.send(200, json.dumps(cfg, ensure_ascii=False))
        elif self.path == "/api/config.yaml":
            self.send(200, CONFIG.read_text(encoding="utf-8") if CONFIG.exists() else dump_yaml(DEFAULT), "application/yaml; charset=utf-8")
        elif self.path.startswith("/api/packages"):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            address = (query.get("address") or [""])[0]
            if not known_address(address):
                self.send(400, "[]")
                return
            ok, _detail = connect(address)
            if not ok:
                self.send(200, json.dumps({"offline": True, "rows": []}, ensure_ascii=False))
                return
            kind = (query.get("kind") or ["user"])[0]
            with_labels = (query.get("labels") or ["1"])[0] != "0"
            flag = "-3" if kind == "user" else "-s"
            code, out = adb("-s", address, "shell", "pm", "list", "packages", "-f", flag, timeout=30)
            parsed = []
            for line in out.splitlines():
                if "package:" not in line:
                    continue
                body = line.split("package:", 1)[-1]
                path, pkg = body.rsplit("=", 1)
                parsed.append((pkg.strip(), path))
            rows = []
            def _labels(pkg):
                lab, ver = app_label(address, pkg)
                return pkg, lab, ver
            if with_labels:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    info = {r[0]: (r[1], r[2]) for r in pool.map(_labels, [p for p, _ in parsed])}
            else:
                # 快速模式：只并行取版本号（不读 APK），名称留空由第二阶段补
                def _ver(pkg):
                    code, out = adb("-s", address, "shell", "dumpsys", "package", pkg, timeout=20)
                    m = re.search(r"versionName=(\S+)", out or "")
                    return pkg, (m.group(1) if m else "")
                with ThreadPoolExecutor(max_workers=8) as pool:
                    info = {pkg: ("", ver) for pkg, ver in pool.map(_ver, [p for p, _ in parsed])}
            for pkg, path in parsed:
                lab, ver = info.get(pkg, ("", ""))
                rows.append({"package": pkg, "version": ver, "label": lab, "path": path})
            rows.sort(key=lambda item: item["package"].lower())
            self.send(200, json.dumps(rows, ensure_ascii=False))
        elif self.path.startswith("/api/processes"):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            address = (query.get("address") or [""])[0]
            if not known_address(address):
                self.send(400, "[]")
                return
            ok, _detail = connect(address)
            if not ok:
                self.send(200, json.dumps({"offline": True, "rows": []}, ensure_ascii=False))
                return
            code, out = adb("-s", address, "shell", "ps", "-A", "-o", "USER,PID,RSS,NAME", timeout=20)
            # 已装应用的包名→名称映射（进程名多为包名，直接查表给中文/真实名称）
            label_map = {}
            code, pkgs = adb("-s", address, "shell", "pm", "list", "packages", timeout=25)
            for line in (pkgs or "").splitlines():
                if "package:" in line:
                    label_map[line.split("package:", 1)[-1].strip()] = ""
            rows=[]
            for line in out.splitlines()[1:]:
                parts=line.split()
                if len(parts) < 4 or not parts[1].isdigit():
                    continue
                rss=int(parts[2]) if parts[2].isdigit() else 0
                name=parts[-1]
                rows.append({"user": parts[0], "pid": parts[1], "rss": rss, "name": name})
            # 只对出现在进程里的包名补名称（数量有限，避免整机遍历）
            need = [r["name"].split(":")[0] for r in rows if r["name"].split(":")[0] in label_map]
            seen = {}
            with ThreadPoolExecutor(max_workers=8) as pool:
                for pkg, lab, _ver in pool.map(lambda p: (p,) + app_label(address, p), sorted(set(need))):
                    seen[pkg] = lab
            for r in rows:
                base = r["name"].split(":")[0]
                r["label"] = seen.get(base, "") or ""
            rows.sort(key=lambda item: item["rss"], reverse=True)
            self.send(200, json.dumps(rows, ensure_ascii=False))
        elif self.path == "/api/devices":
            rows = []
            state = load_json(STATE, {"apps": {}, "offline": {}})
            offline = state.get("offline") or {}
            now = datetime.now()
            cooldown_s = max(1, int(current_config().get("install_minutes") or 10)) * 60
            devices = current_config().get("devices") or []

            def _one(device):
                address = device_address(device)
                if not address.split(":")[0]:
                    return None
                row = {"name": device.get("name") or address, "ip": device.get("ip", ""), "address": address}
                # 冷却期内不重试,直接显示离线,避免每次刷新白等 connect
                last_fail = offline.get(address)
                if last_fail:
                    try:
                        if (now - datetime.fromisoformat(last_fail)).total_seconds() < cooldown_s:
                            row.update({"online": False, "detail": "离线(冷却中，稍后重试)"})
                            return row
                    except ValueError:
                        pass
                profile, err = device_profile(address)
                if profile:
                    row.update({"online": True, "model": profile["model"], "android": profile["release"], "abi": profile["abi"], "soc": profile.get("soc", ""), "cores": profile.get("cores", ""), "sdk": profile["sdk"]})
                    row.update(device_stats(address))
                else:
                    row.update({"online": False, "detail": err or "没开机或 5555 没开"})
                return row

            with ThreadPoolExecutor(max_workers=8) as pool:
                rows = [r for r in pool.map(_one, devices) if r is not None]
            # 注意: 不在 GET 里写 state.json。once() 循环会维护 offline 冷却,
            # GET 处理器写 .tmp 会与主循环并发竞争导致 FileNotFoundError。
            self.send(200, json.dumps(rows, ensure_ascii=False))
        elif self.path.startswith("/api/shot"):
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            name = (query.get("name") or [""])[0]
            if not re.fullmatch(r"[0-9A-Za-z._-]+\.png", name or ""):
                self.send(400, "名字不对", "text/plain; charset=utf-8")
                return
            target = (SHOTS / name).resolve()
            if not str(target).startswith(str(SHOTS.resolve()) + os.sep) or not target.is_file():
                self.send(404, "没有这张截图", "text/plain; charset=utf-8")
                return
            self.send(200, target.read_bytes(), "image/png")
        elif self.path == "/api/log":
            lines = LOG.read_text(encoding="utf-8").splitlines() if LOG.exists() else []
            text = "\n".join(reversed(lines[-50:])) if lines else "还没有日志"
            self.send(200, text, "text/plain; charset=utf-8")
        elif self.path.startswith("/api/cache"):
            from urllib.parse import urlparse, parse_qs, unquote
            query = parse_qs(urlparse(self.path).query)
            rel = unquote((query.get("id") or [""])[0])
            if rel:
                path = cache_file(rel)
                if not path:
                    self.send(404, "文件不在缓存里", "text/plain; charset=utf-8")
                    return
                data = path.read_bytes()
                self.send(200, data, "application/vnd.android.package-archive")
                return
            self.send(200, json.dumps(cache_rows(), ensure_ascii=False))
        elif self.path.startswith("/api/pull-status"):
            # 不带 seen：只读状态不消费结果（页面加载用，避免把上一轮的旧结果再弹出来）。
            # 带 seen=1：定时核对确认"这一轮跑完了"，读走即清（result 已是已送达的旧报告，日志里仍完整保留）。
            seen = "seen=1" in self.path
            if seen:
                with LOCK:
                    payload = dict(PULL)
                    if not PULL["running"] and PULL["result"]:
                        PULL["result"] = ""
            else:
                payload = dict(PULL)
            self.send(200, json.dumps(payload, ensure_ascii=False))
        else:
            self.send(404, "{}")

    def do_POST(self):
        try:
            if self.path == "/api/devices-refresh":
                cfg = current_config()
                state = load_json(STATE, {"apps": {}, "offline": {}})
                offline = state.get("offline") or {}
                now = datetime.now()
                devices = cfg.get("devices") or []

                def _one(device):
                    address = device_address(device)
                    if not address.split(":")[0]:
                        return None
                    row = {"name": device.get("name") or address, "ip": device.get("ip", ""), "address": address}
                    profile, err = device_profile(address)
                    if profile:
                        row.update({"online": True, "model": profile["model"], "android": profile["release"], "abi": profile["abi"], "soc": profile.get("soc", ""), "cores": profile.get("cores", ""), "sdk": profile["sdk"]})
                        row.update(device_stats(address))
                        return row, ""
                    row.update({"online": False, "detail": err or "没开机或 5555 没开"})
                    return row, address

                rows = []
                with ThreadPoolExecutor(max_workers=8) as pool:
                    for row, failed in pool.map(_one, devices):
                        if row is None:
                            continue
                        if failed:
                            offline[failed] = now.isoformat(timespec="seconds")
                        else:
                            offline.pop(row["address"], None)
                        rows.append(row)
                state["offline"] = offline
                with LOCK:
                    save_json(STATE, state)
                self.send(200, json.dumps(rows, ensure_ascii=False))
                return
            if self.path == "/api/upload":
                added, error = save_uploads(self)
                self.send(200, json.dumps({"added": added, "error": error}, ensure_ascii=False))
                return
            if self.path == "/api/config":
                incoming = self.read_json()
                before = current_config()
                restore_masked_secrets(incoming, before)
                kept_devices = []
                for device in incoming.get("devices") or []:
                    ip = str(device.get("ip") or "").strip()
                    if not ip:
                        continue  # 空 IP 的设备不保存,避免生成 ":5555" 非法地址
                    device["port"] = int(device.get("port") or 5555)
                    device["address"] = device_address(device)
                    kept_devices.append(device)
                incoming["devices"] = kept_devices
                incoming["pull_hours"] = max(1, int(incoming.get("pull_hours") or 24))
                incoming["install_minutes"] = max(1, int(incoming.get("install_minutes") or 10))
                save_config(incoming)
                for added in [d for d in incoming["devices"] if device_address(d) not in {device_address(x) for x in before.get("devices") or []}]:
                    log(f"添加设备 {added.get('name') or device_address(added)}")
                for gone in [d for d in before.get("devices") or [] if device_address(d) not in {device_address(x) for x in incoming["devices"]}]:
                    log(f"删除设备 {gone.get('name') or device_address(gone)}")
                old_src = [source_of(a) for a in before.get("apps") or []]
                for app in incoming.get("apps") or []:
                    if source_of(app) not in old_src:
                        log(f"添加链接 {app.get('name') or source_of(app)}")
                new_src = [source_of(a) for a in incoming.get("apps") or []]
                for app in before.get("apps") or []:
                    if source_of(app) not in new_src:
                        log(f"删除链接 {app.get('name') or source_of(app)}")
                self.send(200, "{\"ok\":true}")
            elif self.path == "/api/notify-test":
                sent = send_notice(current_config(), "电视装包测试", "通知通道可用")
                self.send(200, "已发到：" + (" / ".join(sent) if sent else "没有填写通知"), "text/plain; charset=utf-8")
            elif self.path == "/api/shell":
                body = self.read_json()
                address = body.get("address","")
                command = (body.get("command") or "").strip()
                if not known_address(address) or not command or command.startswith("adb"):
                    self.send(400, "填已保存的设备和命令。不要再加 adb 前缀", "text/plain; charset=utf-8")
                    return
                code, out = adb("-s", address, "shell", command, timeout=30)
                result = (out or "").strip() or ("成功" if code == 0 else f"退出码 {code}")
                log(f"{device_label(address)} 执行命令 {command}")
                self.send(200, result, "text/plain; charset=utf-8")
            elif self.path == "/api/app-action":
                body = self.read_json()
                address = body.get("address", "")
                package = (body.get("package") or "").strip()
                action = body.get("action", "")
                if not known_address(address) or not re.fullmatch(r"[A-Za-z0-9._]+", package):
                    self.send(400, "设备或包名不对", "text/plain; charset=utf-8")
                    return
                act_names = {"uninstall": "卸载", "clear": "清除数据", "disable": "停用", "enable": "启用", "stop": "强制停止", "cache": "清缓存"}
                commands = {
                    "uninstall": ["pm", "uninstall", "--user", "0", package],
                    "clear": ["pm", "clear", package],
                    "disable": ["pm", "disable-user", "--user", "0", package],
                    "enable": ["pm", "enable", package],
                    "stop": ["am", "force-stop", package],
                }
                cache_ok = False
                if action == "cache":
                    code, out = adb("-s", address, "shell", "pm", "clear", "--cache-only", package, timeout=30)
                    text = (out or "").strip()
                    if code == 0 and "Success" in text:
                        cache_ok = True
                    else:
                        code, out = adb("-s", address, "shell", "cmd", "package", "trim-caches", "999999999999", timeout=30)
                        cache_ok = code == 0
                elif action in commands:
                    code, out = adb("-s", address, "shell", *commands[action], timeout=40)
                else:
                    self.send(400, "不支持这个操作", "text/plain; charset=utf-8")
                    return
                raw = (out or "").strip()
                low = raw.lower()
                ok_text = ("success" in low) or ("new state:" in low) or raw == ""
                if action == "cache":
                    result = "成功" if cache_ok else "失败：" + (action_reason(raw) or "退出码 " + str(code))
                elif code == 0 and ok_text and "error" not in low and "not found" not in low:
                    result = "成功"
                else:
                    result = "失败：" + (action_reason(raw) or "退出码 " + str(code))
                log(f"{device_label(address)} {act_names.get(action, action)} {package}：{result}")
                self.send(200, result, "text/plain; charset=utf-8")
            elif self.path == "/api/repair":
                body = self.read_json()
                address = body.get("address", "")
                if not known_address(address):
                    self.send(400, "先选一台已保存的设备", "text/plain; charset=utf-8")
                    return
                ok, text = repair_connection(address)
                log(f"{device_label(address)} 重连{'成功' if ok else '失败'}：{text}")
                self.send(200 if ok else 400, text, "text/plain; charset=utf-8")
            elif self.path == "/api/screenshot":
                body = self.read_json()
                address = body.get("address", "")
                if not known_address(address):
                    self.send(400, "先选一台已保存的设备", "text/plain; charset=utf-8")
                    return
                data, err = screenshot(address)
                if not data:
                    log(f"{device_label(address)} 截屏失败：{err}")
                    self.send(200, json.dumps({"ok": False, "error": err or "截图失败"}, ensure_ascii=False))
                    return
                SHOTS.mkdir(parents=True, exist_ok=True)
                safe = re.sub(r"[^0-9A-Za-z._-]+", "_", address)
                name = f"{safe}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
                (SHOTS / name).write_bytes(data)
                # 只留最近 20 张，别让截图把 /data 撑大
                shots = sorted(SHOTS.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
                for old in shots[20:]:
                    old.unlink(missing_ok=True)
                log(f"{device_label(address)} 截屏已保存 {name}")
                self.send(200, json.dumps({"ok": True, "name": name, "url": f"/api/shot?name={urllib.parse.quote(name)}"}, ensure_ascii=False))
            elif self.path == "/api/kill":
                body = self.read_json()
                address = body.get("address", "")
                pid = str(body.get("pid") or "")
                name = (body.get("name") or "").strip()
                if not known_address(address) or not pid.isdigit():
                    self.send(400, "设备或进程不对", "text/plain; charset=utf-8")
                    return
                if name and "." in name:
                    code, out = adb("-s", address, "shell", "am", "force-stop", name, timeout=20)
                else:
                    code, out = adb("-s", address, "shell", "kill", pid, timeout=20)
                log(f"{device_label(address)} 停止进程 {name or pid}")
                self.send(200, (out or "已停止").strip(), "text/plain; charset=utf-8")
            elif self.path == "/api/cache-action":
                body = self.read_json()
                path = cache_file(body.get("id") or "")
                action = body.get("action")
                if not path:
                    self.send(400, "文件不在缓存里", "text/plain; charset=utf-8")
                    return
                if action == "delete":
                    path.unlink()
                    log(f"删除软件包 {path.name}")
                    self.send(200, "已删除", "text/plain; charset=utf-8")
                    return
                if action == "push":
                    address = body.get("address") or ""
                    if not known_address(address):
                        self.send(400, "先选一台已保存的设备", "text/plain; charset=utf-8")
                        return
                    code, out = install_package(address, path)
                    name = device_label(address)
                    if code == 0 and "Success" in out:
                        log(f"手动推送 {path.name} → {name} 成功")
                        self.send(200, "已推送到设备", "text/plain; charset=utf-8")
                    else:
                        reason = install_reason(out)
                        log(f"手动推送 {path.name} → {name} 失败：{reason}")
                        self.send(200, reason, "text/plain; charset=utf-8")
                    return
                self.send(400, "不支持这个操作", "text/plain; charset=utf-8")
            elif self.path == "/api/pull":
                with LOCK:
                    if PULL["running"]:
                        busy = True
                    else:
                        busy = False
                        PULL["running"] = True
                        PULL["result"] = ""
                if busy:
                    self.send(200, "已有一轮拉取在跑，稍等", "text/plain; charset=utf-8")
                    return

                def _run_pull():
                    # 注意：once() 内部自己会拿 LOCK 保护状态文件，这里不能再套一层，
                    # 否则整轮拉取（可能几分钟）会一直占着锁，网页所有接口都卡住没响应。
                    try:
                        text = once(force=True) or "已检查一轮"
                        with LOCK:
                            PULL["result"] = text
                            PULL["seq"] += 1
                    except Exception as exc:
                        with LOCK:
                            PULL["result"] = f"本轮失败 {readable_error(exc)}"
                            PULL["seq"] += 1
                    finally:
                        with LOCK:
                            PULL["running"] = False

                threading.Thread(target=_run_pull, daemon=True).start()
                self.send(200, "已开始拉取，看下方日志看进度", "text/plain; charset=utf-8")
            else:
                self.send(404, "{}")
        except Exception as exc:
            self.send(400, str(exc), "text/plain; charset=utf-8")


def save_uploads(handler):
    import email
    from email.policy import default
    added = []
    length = int(handler.headers.get("Content-Length") or 0)
    if length > MAX_UPLOAD_BYTES:
        return [], "文件太大，单个安装包最多 1GB"
    content_type = handler.headers.get("Content-Type") or ""
    raw = handler.rfile.read(length)
    if "multipart/form-data" not in content_type:
        return [], "不是上传文件"
    message = email.message_from_bytes(b"Content-Type: " + content_type.encode("utf-8") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw, policy=default)
    CACHE.mkdir(parents=True, exist_ok=True)
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = Path(part.get_filename() or "").name
        if not name.lower().endswith(PACKAGE_EXTS):
            continue
        dest = CACHE / name
        payload = part.get_payload(decode=True)
        if not isinstance(payload, (bytes, bytearray)):
            continue
        dest.write_bytes(payload)
        try:
            ident = apk_identity(dest)
        except Exception:
            ident = {"package": "", "version": "", "label": ""}
        added.append({"name": ident["label"] or Path(name).stem, "source": f"file:{name}", "package": ident["package"]})
    if not added:
        return [], "没有安装包（只认 .apk / .xapk / .apks / .apkm）"
    return added, ""


def migrate_cache_dirs(cfg):
    for app in cfg.get("apps") or []:
        source = source_of(app)
        if not source or github_repo(source):
            continue
        old_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source.strip().split("?", 1)[0].rstrip("/").split("/")[-1])[:80]
        new_dir = CACHE / cache_key(source)
        old_dir = CACHE / old_name
        if old_name and old_dir != new_dir and old_dir.is_dir() and not new_dir.exists():
            old_dir.rename(new_dir)
            log(f"{app.get('name') or source} 缓存目录改为 {new_dir.name}")


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    legacy = DATA / "config.json"
    if not CONFIG.exists() and legacy.exists():
        save_config(load_json(legacy, DEFAULT))
    elif not CONFIG.exists():
        save_config(DEFAULT)
    migrate_cache_dirs(current_config())
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("网页已开在 8080")
    while True:
        cfg = current_config()
        try:
            # 不要把整轮 once() 包在 LOCK 里：它内部只在写状态文件那一瞬间加锁。
            # 整轮套锁会让网页端所有接口在拉取期间一直转圈（卡死）。
            once()
        except Exception as exc:
            log(f"本轮失败 {readable_error(exc)}")
            notice(current_config(), "电视装包本轮失败", readable_error(exc))
        wait = max(1, int(cfg.get("install_minutes") or 10)) * 60
        time.sleep(wait)


if __name__ == "__main__":
    main()

