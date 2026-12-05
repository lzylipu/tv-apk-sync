# 📺 TV APK Sync

> 🌐 English | [简体中文](./README.md)

<p align="center"><img src="./assets/logo.png" alt="TV APK Sync" width="160"></p>

A local web console for the Android TVs and projectors on your LAN: browse installed apps, sort processes by memory, and push APKs to a device. A GitHub release line (or a direct link) is checked once a day, and packages are installed when the device is on.

![status](https://img.shields.io/badge/status-active-success)
![license](https://img.shields.io/badge/license-MIT-blue)
![language](https://img.shields.io/badge/language-Python-yellow)

## 📖 Overview

The navigation is on the left; the right side is one working page at a time. Devices, sources and notices are saved first, and the apps page can import several local APKs in one go. Cached packages can be downloaded, deleted, or pushed to a selected device. Installed apps can be force-stopped, have their cache or data cleared, be disabled, enabled or uninstalled. Processes are ordered by memory, largest first. When a device is off, the apps and processes pages show「offline」.

## ✨ Features

- 📺 See at a glance whether a device is online, with model, Android version and CPU
- 🎨 Liquid-glass UI (macOS 27 style): a WebGL refraction layer paints the shell, with separate light and dark materials and the same lens on mobile
- 📦 Give it a GitHub repository, or a single APK direct link — no package name needed up front
- 🗂️ Packages: `.apk`, `.xapk`, `.apks`, `.apkm`. Split packages are unpacked automatically and installed with `install-multiple` (base first); a bundled `.obb` goes to `/sdcard/Android/obb/<package>/`
- 🧬 ABI pre-flight: a 64-bit package on a 32-bit box is rejected with an explanation before any install command runs. If the archive cannot be read, it is allowed through and the TV decides
- 📱 Wireless debugging pairing: Google TV and newer Sony units need a one-time pairing. Pick the wireless-debugging mode on that device row, enter the pairing port and the 6-digit code, and the row turns back into a plain ADB device
- 📸 One-click screenshot of an online device, kept server-side (latest 20)
- 🔌 One-click reconnect for a dropped device
- 🔁 Release lines are tracked by filename shape, so `1.8.1 → 1.8.2 → 1.9.1` stays on the same line
- 🧠 Package name and version are read from the downloaded APK with `aapt`, then compared against what is installed on the TV
- 🌐 Version checks and downloads fall back across built-in free proxies, so public repositories need no token and no longer stall on 403 rate limits
- 🎯 Optional `apps[].min_sdk`: devices below that Android version are skipped instead of failing an install
- 💬「Pull once now」returns the result of that run: how many packages were fetched, whether anything was updated, what installed and what failed
- ⏰ Version checks run every 24 h by default; while a device is on, the shorter device interval only installs packages already downloaded
- 🔔 Feishu, PushPlus or Bark — fill one. With none filled, results only go to the page log
- 📤 The notify page can export and import devices, apps, notices and both intervals; the file is just `config.yaml`. Press save after importing
- 📥 Drag several APKs onto the apps page. They land in the `apk` folder and can be viewed, pushed, downloaded or deleted there
- 🧾 The log page shows the latest 50 lines, newest first
- 🧹 Only the current version of each app is kept per ABI — both 64-bit and 32-bit are kept, older ones are removed
- 🛑 Signature mismatches are never auto-uninstalled, so app data is not wiped

## 🚀 Quick Start

### Prerequisites

The TV needs developer options, USB debugging, and network debugging on port `5555`. The machine running Docker must be on the same LAN.

Google TV and newer Sony units need a one-time wireless-debugging pairing first: on the TV go to Settings → Developer options → Wireless debugging → Pair device with pairing code, then enter the pairing port and the 6-digit code on that device row (wireless-debugging mode) and press pair-and-connect. The row turns into a plain ADB device once paired.

On Android 11 and newer the wireless-debugging port changes. To pin it to `5555`, connect once and run:

```bash
adb tcpip 5555
```

### docker run

No need to clone the repository. Create an empty directory for configuration and downloaded packages, then pull the image.

```bash
mkdir -p /volume1/docker/tv-apk-sync/data
docker pull lzylipu/tv-apk-sync:latest
docker run -d \
  --name tv-apk-sync \
  --restart unless-stopped \
  --log-opt max-size=10m --log-opt max-file=3 \
  -e TZ=Asia/Shanghai \
  -p 8088:8080 \
  -v /volume1/docker/tv-apk-sync/data:/data \
  lzylipu/tv-apk-sync:latest
```

On machines other than Synology, replace `/volume1/docker/tv-apk-sync/data` with your own path, e.g. `/opt/tv-apk-sync/data`.

| Flag | Meaning | Why it is there |
|---|---|---|
| `-p 8088:8080` | Browser opens `8088`; the page listens on `8080` inside | `8080` is often taken, so the host side is fixed at `8088` |
| `-v .../data:/data` | Config, state and downloaded APKs live here | Removing the container or changing images keeps your config and packages |
| `-e TZ=Asia/Shanghai` | Log time is Beijing time | Matches the timestamps shown in the UI |
| `--restart unless-stopped` | Comes back after a crash unless you stopped it | No babysitting |
| `--log-opt max-size=10m --log-opt max-file=3` | Logs capped at roughly 30 MB | Long-running deployments will not fill the disk |

Add `-e GITHUB_TOKEN=your-token` only for private repositories. Public ones need nothing.

Open `http://<host-ip>:8088`. On first visit fill in the TV IP and `5555` on the devices page, the name and link on the apps page, and push settings plus intervals on the notify page, then save. Configuration is written to `config.yaml` in the mounted directory — you do not edit it by hand.

### What is in `data`

| File | Purpose |
|---|---|
| `config.yaml` | Devices, source links, notices, version-check interval, device-check interval. Created on first start |
| `state.json` | Last version-check time and the installed version per device |
| `apk/` | Downloaded or uploaded packages. Downloads are grouped per app and only the current version per ABI is kept; manually imported APKs sit directly in this folder |
| `sync.log` | The file behind the log page; only the latest 50 entries are shown |

`config.example.yaml` is a repository example only — the container does not read it. An empty `config.yaml` is generated on first start.

### Compose

```bash
git clone https://github.com/lzylipu/tv-apk-sync.git
cd tv-apk-sync
docker compose up -d
```

The compose file already maps `8088:8080` and `./data:/data`. Open `http://<host-ip>:8088`.

### Usage

Public repositories need no token. For private ones add `GITHUB_TOKEN` to `docker run` or compose.

When the TV is off a run only records「offline」and sends no failure notice. A new version is downloaded into `data/apk` first; while the device is on, packages that are already downloaded and newer are installed on the device-check interval. GitHub checks follow the version-check interval and are independent of device polling.

## ⚙️ Configuration

Everything is editable in the web console. The file lives in the mounted directory's `config.yaml` — not a copy inside the container that disappears.

| Field | Meaning |
|---|---|
| `devices[].ip` / `port` | TV address; port defaults to `5555` |
| `devices[].mode` | `adb` (default, connects straight to 5555) or `pair` (this row has not done wireless pairing yet) |
| `apps[].name` | Name shown on the page |
| `apps[].source` | `owner/repo`, a GitHub URL, or a direct `.apk` URL |
| `apps[].min_sdk` | Optional. Skip devices with an Android version below this (e.g. 21 = Android 5.0) |
| `notify.feishu` | Feishu bot webhook |
| `notify.pushplus` | PushPlus token |
| `notify.bark` | Bark address, e.g. `https://api.day.app/<your-key>` |
| `pull_hours` | How often to look for a new version. Default 24 |
| `install_minutes` | Device check interval from the notify page. Status refresh and installs both use it |
| `GITHUB_TOKEN` | Private repositories only. Set it in the environment |

A GitHub release URL is tracked by filename shape, so `1.8.1` changing to `1.8.2` stays on the same line. A non-GitHub URL downloads that one file only.

## 🧪 Testing

```bash
python3 -m unittest tests.abi_select tests.config_cache tests.install_packages -v
```

`tests/install_packages.py` uses stand-in `adb` / `aapt` binaries to cover split-package unpacking and caching, the ABI pre-flight, `install-multiple` argument order, `.obb` push, reinstall on signature conflict, the three pairing error paths, both screenshot paths, and path-traversal rejection.

## 📁 Project Structure

```
tv-apk-sync/
├── app.py
├── index.html
├── Dockerfile
├── docker-compose.yml
├── config.example.yaml
├── assets/                 # liquid-glass library, wallpapers, icons
├── docs/
│   ├── design/             # the four-layer glass model
│   ├── features-from-boxadb.md
│   └── deploy/verify-ui.cjs # UI regression check (Playwright)
├── tests/
│   ├── abi_select.py
│   ├── config_cache.py
│   └── install_packages.py
└── .github/workflows/docker-publish.yml
```

## 🔧 Troubleshooting

| Issue | Fix |
|---|---|
| Device offline | The TV is off, or port 5555 is closed. If the IP changed, pin it in your router's DHCP bindings |
| Signature mismatch | Nothing is auto-uninstalled. To switch signatures, uninstall once on the TV by hand |
| Direct link shows no update | The new filename shape differs from the original, or the new version sits outside the repository's latest 30 releases |
| Version check returns 403 | Unauthenticated GitHub is limited to 60 requests/hour. Built-in proxies already fall back automatically and public repositories need no token. If it persists, raise `pull_hours` or check whether your egress IP is shared and over quota |
| Private repository fails | Add `GITHUB_TOKEN` in compose |
| Pull does nothing | Open the page log. When everything is current,「Pull once now」reports nothing to update — that is normal, not a failure |

## 🤝 Contributing

Issues and changes go to this repository.

## 📄 License

[MIT](./LICENSE)
