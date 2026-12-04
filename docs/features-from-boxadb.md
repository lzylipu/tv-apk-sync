# 从 wukongdaily/boxadb 借来的功能（只加功能，UI 不动）

参考项目：[wukongdaily/boxadb](https://github.com/wukongdaily/boxadb)（MIT，网页版 ADB 助手，专为电视盒子 / Android TV 设计）。
它跑在浏览器里走 WebUSB/WebSocket 桥，我们这边是 Python + 服务端 adb，形态不同，所以只借「能力」，不搬代码。

## 已经补进来的

| 功能 | boxadb 的做法 | 我们的实现 |
|---|---|---|
| 分包装安装（XAPK / APKS / APKM） | 浏览器里 fflate 解包，流式 `pm install-create/write/commit`，obb 单独推 | `unpack_package()` 用 `zipfile` 解到 `/data/unpack/<名-大小-时间>/`（带 `.ok` 标记，只解一次），`adb install-multiple -r` 一次提交，obb 推到 `/sdcard/Android/obb/<包名>/` |
| 装前架构预检 | 读 apk 里的 `lib/<abi>/` 与 `config.<abi>.apk`，和设备 abilist 比，对不上直接中文拦截 | `apk_required_abis()` + `abi_conflict()`，同款判定；读不出结构时放行交电视裁决 |
| 无线调试配对 | 桥接端跑 `adb pair`，成功后固定 5555 | `/api/pair` → `adb pair host:port code`，成功再 `connect host:5555`；失败按 `protocol fault / failed to connect / Failed to authenticate` 分三种中文提示 |
| 截屏 | sync 通道读二进制，避开 shell 把 `\r\n` 改坏 | `screencap -p` 走 `exec-out`（不落地）；拿到的不是 PNG 时退回「落文件 + pull」，都不改二进制 |
| 连接修复 | 修复连接按钮 | `/api/repair`：`adb disconnect` 后重连，不改 adb server |
| 安装失败人话 | `INSTALL_FAILED_*` / 厂商限制逐条翻译 | `install_reason()` 补了 `MISSING_SPLIT`、`INSUFFICIENT_STORAGE`、TCL/雷鸟这类 `install_switch_flag` 限制 |

坏处是分包装要落盘一份拆解结果（安装完即删），换来的是不依赖浏览器、不依赖 ws 桥。

## 看过但没搬的

- **ADB 终端（xterm.js）**：我们已有「命令行」面板，够用；再引 xterm 等于重做前端。
- **遥控器 / 按键注入**：`input keyevent` 在「命令行」里能敲，单独做一屏需要新面板，违背「不改 UI」。
- **实时 logcat**：「日志」面板现在是程序自己的同步日志，混进去会把两种日志搅在一起。
- **自动发现（`adb mdns services`）**：容器是 bridge 网络（`-p 8088:8080`），收不到 mDNS 广播，要开 host 网络才有意义，暂不做。
- **APK 图标抽取**：boxadb 从设备上 `pm path` + unzip 抽图标，需要把图标缓存到服务端再发前端，成本高、收益一般。

## 验收怎么做

- 离线单测：`python3 tests/test_install_features.py`（27 项，adb/aapt 全用替身，验证命令序列与判定，不连电视）
- 容器实测（2026-12-05）：拿真实 APK（F-Droid 1.21.1，11.9 MB）打成 xapk → `/api/cache` 能读出 `org.fdroid.fdroid / 1.21.1 / F-Droid`；
  64 位设备 → `install-multiple -r base.apk config.arm64_v8a.apk`；32 位设备 → 直接中文拦截且**不发安装命令**
- 界面回归：`node docs/deploy/verify-ui.cjs` 全 PASS（液态玻璃部分没被影响）
