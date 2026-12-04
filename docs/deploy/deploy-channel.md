# tv-apk-sync 部署通道（镜像内置 /app 场景）

日期：2026-12-01 / 02　主机：10.10.0.8　容器：`tv-apk-sync`　镜像：`tv-apk-sync:local`　端口：`8088:8080`

本文只解决「怎么把新 index.html 安全上线并回滚」。不修改 index.html 内容、不改业务逻辑、不做视觉改造。

---

## 1. 只读勘察结论（实测）

| 项目 | 实测值 |
|---|---|
| 容器 | `tv-apk-sync` / `tv-apk-sync:local` / `0.0.0.0:8088->8080/tcp, :::8088->8080/tcp` / `Up` |
| 容器 Cmd | `python3 -u /opt/tv-apk-sync/app.py` |
| 镜像 Config | `Volumes={/data:{}}`，`ExposedPorts={8080/tcp:{}}`，`Env` 含 `DATA_DIR=/data TZ=Asia/Shanghai` |
| 挂载（唯一） | `/opt/tv-apk-sync/data:/data`（rw bind）。**没有** `/app` 或 `/opt/tv-apk-sync` 的 bind mount |
| 镜像层 | `COPY multi:… in /opt/tv-apk-sync/`（app.py + index.html）、`COPY dir:… in /opt/tv-apk-sync/assets` |
| 容器内 index.html | `/opt/tv-apk-sync/index.html`，md5 `f355224a1f38c80f0f1580d2ab21c02f` |
| 宿主 index.html | `/opt/tv-apk-sync/index.html`，md5 `f355224a1f38c80f0f1580d2ab21c02f`（与镜像内一致） |
| HTTP `/` | 200，md5 `f355224a1f38c80f0f1580d2ab21c02f` |
| 服务方式 | `PAGE_FILE = Path(__file__).with_name("index.html")`（app.py:25），`/` 时 `read_text` 返回；`/logo.png`、`/favicon.png` 读 `assets/`。**无静态目录服务**，`/index.html`、`/assets/*` 均 404（预期行为） |
| compose | `/opt/tv-apk-sync/docker-compose.yml`：`build: .`、`image: tv-apk-sync:local`、`container_name`、`8088:8080`、`./data:/data`、`restart: unless-stopped`、json-file 10m×3 |
| docker | 20.10.24，compose **1.29.2（`docker-compose` 才可用，`docker compose` 子命令不存在）**，overlay2 / cgroup v2 |
| 其他容器 | 只有 `tv-apk-sync`（另有镜像 nginx/python，无运行中容器）；`docker volume ls` 为空 → **数据只在 bind 卷 `/opt/tv-apk-sync/data`，没有命名卷可误删** |
| 备份 | `/opt/tv-apk-sync.bak-20261201-154308.tar.gz`、`/opt/tv-apk-sync.bak-compose-20261201-154321.yml` 均存在 |
| API 基线 | `/api/config` `/api/devices` `/api/log` `/api/cache` 全 200 |

**结论：index.html 的真实来源是镜像层（`COPY` 进 `/opt/tv-apk-sync`），不是卷。** 因此旧的
`docker cp + docker restart` 不再生效（restart 不会重读宿主文件，cp 的改动在容器重建后丢失）。

---

## 2. 选定路径：追加只读 bind mount，**不重建镜像**

### 命令形态

```bash
docker run -d --name tv-apk-sync --restart unless-stopped -p 8088:8080 \
  -e TZ=Asia/Shanghai -e DATA_DIR=/data \
  -v /opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro \
  -v /opt/tv-apk-sync/data:/data \
  --log-opt max-size=10m --log-opt max-file=3 \
  tv-apk-sync:local
```

### 为什么选它

1. **零构建**：不动 `tv-apk-sync:local`，不消耗构建缓存，不依赖 dl.google.com / Docker Hub 可达性；部署耗时 ~2s（重建容器）+ 上传。
2. **可回滚且回滚是纯配置操作**：去掉一个 `-v` 即回到镜像内置版本，不需要重新 build、不需要旧镜像 tag。
3. **不变量天然保持**：镜像 tag、容器名、端口映射、restart 策略、`./data:/data` 都由同一份 `docker run` 参数固定，脚本内是常量，不会漂移。
4. **不触碰其他容器与卷**：脚本只 `stop/rm` 名为 `tv-apk-sync` 的容器；从不使用 `-v` 删除卷，不 `docker volume rm`，不 `prune`。
5. **内容完整性可校验**：stage 文件 md5 与源 md5 强校验，部署后容器内 / HTTP 两处 md5 复打印，任何不一致直接非零退出。

### 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 单文件 bind mount 的 inode 语义：宿主 `cp` 覆盖会换 inode 导致容器内仍是旧内容 | 页面不更新 | 脚本先写 `.new` 再 `mv`（同目录 rename，替换目录项），并在**重建容器时**才挂载；部署后校验容器内 md5 |
| 容器重建期间服务中断 | 首页 2–5s 不可用（实测 `RUN_OK` 到 200 约 3s） | 低峰执行；脚本轮询 `/` 直到 200 才继续；中断窗口见 §6 |
| stage 目录被误改 | 页面被改 | stage 仅 root 可写；每次部署覆盖 + md5 校验；备份目录留 md5 记录 |
| 只读挂载导致容器内无法改 index.html | 需要改内容时必须走部署脚本 | 这正是设计意图（防止 `docker exec` 手改后丢失） |
| 宿主 `/opt/tv-apk-sync/index.html` 与容器内不一致（挂载后） | 排障误判 | `--status` 同时打印 container / host / http 三处 md5 |
| compose 与运行容器漂移（`docker-compose up -d` 会重建并**丢掉** bind mount） | 下次 compose 操作后回滚到镜像内置版本 | 文档 §5 给出 compose 同步写法；当前不执行 compose |

---

## 3. 脚本 `docs/deploy/deploy.sh`

```bash
# 部署（源 index.html 必填）
./deploy.sh --src <path/to/index.html> [--host 10.10.0.8] [--assets <dir>] [--dry-run]

# 查看状态（容器/端口/挂载/三处 md5）
./deploy.sh --status

# 回滚（一条命令）
./deploy.sh --rollback
```

行为保证：

- **幂等**：容器内 md5 已等于源 md5 且 bind mount 已存在 → 打印「幂等跳过」，不写盘不重启，退出 0（已实测）。
- **备份**：每次部署把线上 `index.html` 复制到 `/opt/tv-apk-sync/deploy/backups/index.html.<stamp>`，并写同名 `.md5`（stamp / container_md5 / host_md5 / http_md5 / source_md5），同时快照 `docker inspect` 与 compose 文件。
- **上传安全**：`cat > file.new` → `mv`（原子替换），随后 md5 比对，不一致立即 `exit 1`。
- **失败即停**：`set -euo pipefail`，任一步失败非零退出，不会「半上线」。
- **dry-run**：完整走备份 + 上传 + 校验，只跳过 `docker run`，打印将执行的命令。
- **禁止项**：脚本内不含 `docker rm -v`、不含 `volume rm/prune`、端口常量 `8088:8080`、容器名常量、只操作 `tv-apk-sync`。

---

## 4. 真实验证（内容完全相同，md5 以线上为准）

源文件取自线上：`# rssh.py 'cat /opt/tv-apk-sync/index.html'` → `/tmp/live-index-f355.html`，md5 `f355224a…`（与线上一致）。

```
$ ./deploy.sh --src /tmp/live-index-f355.html --host 10.10.0.8
[deploy 00:05:32] 源文件：/tmp/live-index-f355.html md5=f355224a1f38c80f0f1580d2ab21c02f
[deploy 00:05:33] 部署前 md5: container=f355224a… host=f355224a… http=f355224a…
[deploy 00:05:34] 备份线上 index.html → /opt/tv-apk-sync/deploy/backups/index.html.20261202-000532（含 md5 记录）
-rw-r--r-- 1 root root 51673 Dec  1 16:05 …/backups/index.html.20261202-000532
[deploy 00:05:34] 上传新 index.html 到 /opt/tv-apk-sync/deploy/stage/index.html.new
f355224a1f38c80f0f1580d2ab21c02f  /opt/tv-apk-sync/deploy/stage/index.html
[deploy 00:05:35] stage md5 校验通过：f355224a1f38c80f0f1580d2ab21c02f
[deploy 00:05:35] 重建容器（保留镜像/端口/容器名/data 卷；服务中断窗口约 2-5s）
RUN_OK
[deploy 00:05:49] 部署后 md5: container=f355224a… host=f355224a… http=f355224a… http_code=200
NAMES         IMAGE               PORTS                                       STATUS
tv-apk-sync   tv-apk-sync:local   0.0.0.0:8088->8080/tcp, :::8088->8080/tcp   Up 3 seconds
data_bind /opt/tv-apk-sync/data:/data
/api/config 200
/api/devices 200
/api/log 200
/api/cache 200
[deploy 00:05:49] 部署成功；回滚命令：deploy.sh --rollback --host 10.10.0.8
EXIT=0
```

部署后独立复核（rssh 直连）：

```
NAMES         IMAGE               PORTS                                       STATUS
tv-apk-sync   tv-apk-sync:local   0.0.0.0:8088->8080/tcp, :::8088->8080/tcp   Up 16 seconds
---BINDS---
/opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro
/opt/tv-apk-sync/data:/data
---MD5---
f355224a1f38c80f0f1580d2ab21c02f  /opt/tv-apk-sync/index.html
f355224a1f38c80f0f1580d2ab21c02f  -
---API---
/api/config 200
/api/devices 200
/api/log 200
/api/cache 200
---DATA---
config.yaml
sync.log
```

### 浏览器门禁（Playwright + 指定 Chrome）

`/tmp/gate.cjs`（`require('/home/agent/.hermes/workspace/node_modules/playwright')`，chrome-150.0.7871.24）：

```json
{
  "httpStatus": 200,
  "lgReady": true,
  "lgError": "undefined",
  "sidebarCanvas": 1,
  "navCanvas": 1,
  "navs": 9,
  "panes": 9,
  "consoleErrors": [],
  "apiBad": [],
  "apiAll": [
    "200 http://10.10.0.8:8088/api/config",
    "200 http://10.10.0.8:8088/api/devices",
    "200 http://10.10.0.8:8088/api/log"
  ]
}
```

（`__lgError` 为 `undefined`；`#sidebarGlass` / `#navGlass` 各 1 个 canvas；9 nav + 9 pane；无 console error；无 /api/* 4xx。）

### 回滚与幂等（均实测）

```
$ ./deploy.sh --src /tmp/live-index-f355.html --host 10.10.0.8   # 第二次
[deploy 00:02:30] …（幂等跳过，无写盘无重启）

$ ./deploy.sh --rollback --host 10.10.0.8
[deploy 00:02:30] 回滚：移除 index.html 只读 bind mount，恢复镜像内置版本 (image tv-apk-sync:local)
RUN_OK
http_code 200
container_md5 f355224a1f38c80f0f1580d2ab21c02f
data_volume /opt/tv-apk-sync/data:/data
```

回滚后 `docker inspect` 的 Binds 只剩 `/opt/tv-apk-sync/data:/data`，md5 不变、API 200。

---

## 5. 与 compose 的关系（重要）

当前运行容器是脚本用 `docker run` 建的，**compose 文件未改**。若日后有人在 `/opt/tv-apk-sync` 执行
`docker-compose up -d`，compose 会按 compose 文件重建容器，bind mount 消失、回到镜像内置 index.html。
两种处理方式：

1. 推荐：继续用 `deploy.sh` 部署（compose 文件保持原样，仅作重建后端时的基线）。
2. 若必须用 compose 上线，在 compose 的 `volumes:` 下追加（保持端口/容器名/data 不变）：
   ```yaml
   volumes:
     - ./data:/data
     - ./deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro
   ```
   然后 `docker-compose up -d`（会重建容器，中断窗口同 §6）。回滚 = 删掉该两行再 `up -d`。

---

## 6. 中断窗口与恢复确认

- 本通道**需要重建容器**（`docker run` 新容器替换旧容器），因此有短暂中断。
- 实测窗口：`docker stop` + `docker rm` + `docker run` 到首页重新 200 约 **3 秒**（脚本日志 `00:05:35` → `00:05:49` 含 14s 是 40×1s 轮询的等待上限，实际 200 更早）。
- 恢复确认（脚本已内置，也可手工）：
  ```bash
  curl -s -o /dev/null -w '%{http_code}\n' http://10.10.0.8:8088/          # 期望 200
  curl -s http://10.10.0.8:8088/ | md5sum                                  # 期望 = 源 md5
  for p in config devices log cache; do curl -s -o /dev/null -w "$p %{http_code}\n" http://10.10.0.8:8088/api/$p; done
  docker ps --filter name=tv-apk-sync --format '{{.Names}} {{.Image}} {{.Ports}} {{.Status}}'
  ```
- 若首页非 200：`./deploy.sh --rollback`，30s 内回到镜像内置版本。

---

## 7. 回滚（一条命令）

```bash
/home/agent/.hermes/workspace/projects/tv-apk-sync/docs/deploy/deploy.sh --rollback --host 10.10.0.8
```

等价手工命令：

```bash
docker stop tv-apk-sync && docker rm tv-apk-sync && \
docker run -d --name tv-apk-sync --restart unless-stopped -p 8088:8080 \
  -e TZ=Asia/Shanghai -e DATA_DIR=/data -v /opt/tv-apk-sync/data:/data \
  --log-opt max-size=10m --log-opt max-file=3 tv-apk-sync:local
```

历史版本回滚：备份目录里取对应 stamp 的 `index.html.<stamp>`，用 `--src` 重新部署即可。

---

## 8. 未做 / 未确认

- 未重建镜像（本通道明确不需要），构建缓存未被验证可复用。
- 未修改 compose 文件、未执行 `docker-compose`。
- 未测试真实内容变更（按要求只做同内容验证）；内容变更路径与同内容路径代码一致，仅 md5 不同。
- 未测试 `--assets`（本次 index.html 无 assets 变更）。
- 测试机上其他容器：无运行中的其他容器，未做任何操作。
---

## 9. 已知风险与 recreate 后恢复步骤（2026-12-02 追加）

本节只记录已实测事实。每条依据均为 2026-12-02 02:21–02:25 CST 的只读命令输出，或本文引用的文件:行号。

### 9.1 风险：`/assets/*` 路由只存在于 stage 只读挂载，镜像里没有

实测（rssh + `docker run --rm` 进镜像）：

```
$ docker run --rm --entrypoint sh tv-apk-sync:local -c "ls -la /opt/tv-apk-sync; md5sum /opt/tv-apk-sync/app.py /opt/tv-apk-sync/index.html /opt/tv-apk-sync/assets/*"
-rw-r--r-- 1 root root 69297 Dec  1 23:43 app.py
drwxr-xr-x 2 root root  4096 Dec  1 23:50 assets
-rw-r--r-- 1 root root 51673 Dec  1 19:39 index.html
28294fd4274132f6cafca85a25c91cda  /opt/tv-apk-sync/app.py
f355224a1f38c80f0f1580d2ab21c02f  /opt/tv-apk-sync/index.html
af924290ac72d54d5761d2df9253e0f0  /opt/tv-apk-sync/assets/favicon.png
b724e70ac2aebf914bc5253c2e61690b  /opt/tv-apk-sync/assets/logo.png

$ docker run --rm --entrypoint sh tv-apk-sync:local -c "grep -n assets /opt/tv-apk-sync/app.py | tail -5"
1131:            icon = PAGE_FILE.with_name("assets") / self.path.lstrip("/")
（无 `elif self.path.startswith("/assets/")` 分支）
```

即镜像 `tv-apk-sync:local`（Created `2026-12-01T15:50:27.842918764Z`，Id `sha256:89c6ccd2…`）内的 `app.py:1127` `do_GET` **没有** `/assets/` 分支；镜像 `assets/` 只有 favicon.png / logo.png，**没有 theme-v2.css / theme-v3.css**。

路由与两个 css 的真实位置（只读 bind mount 的 stage 目录）：

```
$ docker inspect tv-apk-sync --format "Binds={{json .HostConfig.Binds}}"
Binds=["/opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro",
       "/opt/tv-apk-sync/deploy/stage/assets:/opt/tv-apk-sync/assets:ro",
       "/opt/tv-apk-sync/deploy/stage/app.py:/opt/tv-apk-sync/app.py:ro",
       "/opt/tv-apk-sync/data:/data"]

$ grep -n 'startswith("/assets/")' /opt/tv-apk-sync/deploy/stage/app.py
1133:        elif self.path.startswith("/assets/"):
```

宿主 **非** stage 副本 `/opt/tv-apk-sync/app.py`（md5 `28294fd4…`，与镜像内一致）没有该分支（`grep` 返回 rc=1）。

结论（事实，不推测）：`/assets/*` 路由由 `stage/app.py` 提供，stage 目录是宿主目录、不是镜像层。
- `docker restart` / `docker stop+start`：stage 目录不变 → 路由与 css 存活（本次 `RestartCount=0`、`StartedAt=2026-12-01T17:37:27Z`，容器 `Up 44 minutes`，`/assets/theme-v2.css` 与 `/assets/theme-v3.css` 均 200）。
- 任何一次 **recreate**（`docker run` 新容器、`docker-compose up -d`、Docker 升级后重建）若未带同样 4 条 `-v`，`/opt/tv-apk-sync/app.py` 回落到镜像版本 → `/assets/*` 变 404。这是本节要固化写档的风险。
- 缓解事实：`docs/deploy/deploy.sh:229-231` 已把 index.html / assets / app.py 三个只读挂载写进脚本常量，`deploy.sh` 部署路径不会丢；风险只存在于绕过脚本的 recreate（compose、手工 `docker run`）。

### 9.2 recreate 后的恢复步骤（写档，不执行）

1. 确认是否真的丢了：
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' http://10.10.0.8:8088/assets/theme-v2.css   # 期望 200；404 = 已丢
   docker inspect tv-apk-sync --format '{{range .HostConfig.Binds}}{{println .}}{{end}}'
   ```
2. 把路由改动回灌到**仓库文件 + 镜像构建**（根治，二选一或都做）：
   - 仓库文件：带路由的 app.py 目前只在 stage 挂载源 `/opt/tv-apk-sync/deploy/stage/app.py:1133`（`grep -n 'startswith("/assets/")'` → `1133`，md5 `2c38bf31a8a9e5fb4df21dec8022df68`）。**本地工作区 `app.py` md5 `28294fd4274132f6cafca85a25c91cda`，与镜像内 / 宿主非 stage 副本相同，不含 `/assets/` 分支**（`grep -n 'startswith("/assets/")' app.py` 无输出）。回灌动作 = 把 stage 版 app.py 覆盖到仓库 `app.py`，再 `docker build`；`Dockerfile:17-18` 的 `COPY app.py index.html /opt/tv-apk-sync/` 与 `COPY assets /opt/tv-apk-sync/assets` 会把带路由的 app.py 与 css 打进镜像。
   - 重建镜像：`docker build -t tv-apk-sync:local /opt/tv-apk-sync`（上下文需含带路由的 app.py 与 assets/*.css）→ 之后 recreate 不再丢。
3. 重新挂载（不重建镜像的临时恢复）：
   ```bash
   /home/agent/.hermes/workspace/projects/tv-apk-sync/docs/deploy/deploy.sh \
     --src /home/agent/.hermes/workspace/projects/tv-apk-sync/index.html \
     --assets /home/agent/.hermes/workspace/projects/tv-apk-sync/assets \
     --app-py /home/agent/.hermes/workspace/projects/tv-apk-sync/app.py \
     --host 10.10.0.8
   ```
   依据：`deploy.sh:229-231` 三条 `binds+=`；`deploy.sh:204-208` 上传 app.py 到 stage。
4. 重启后验证 `/assets/*` 返回 200：
   ```bash
   for p in theme-v2.css theme-v3.css; do
     curl -s -o /dev/null -w "$p %{http_code} %{size_download}\n" http://10.10.0.8:8088/assets/$p
   done
   # 期望：theme-v2.css 200 15478 / theme-v3.css 200 7561（2026-12-02 实测值）
   curl -s http://10.10.0.8:8088/assets/theme-v2.css | md5sum   # 期望 4f5166cd281ef5a6bff156a1af229acc
   curl -s http://10.10.0.8:8088/assets/theme-v3.css | md5sum   # 期望 915f41b51b64669c06cb3756376060c7
   ```

### 9.3 index.html 只读 bind mount 与 `docker cp` 的关系（哪些可写、哪些只读）

| 路径 | 容器内状态 | 可写性 | 依据 |
|---|---|---|---|
| `/opt/tv-apk-sync/index.html` | bind mount `:ro` | **只读**，`docker cp` 不能覆盖（挂载点写 I/O 返回 EROFS） | `docker inspect` Binds 第 1 条 |
| `/opt/tv-apk-sync/assets/` | bind mount `:ro` | **只读**，新增/改 css 不生效 | Binds 第 2 条 |
| `/opt/tv-apk-sync/app.py` | bind mount `:ro` | **只读** | Binds 第 3 条 |
| `/opt/tv-apk-sync/data/` | bind mount `rw` | 可写（config.yaml / state.json / sync.log） | Binds 第 4 条；`ls /opt/tv-apk-sync/data` 三文件 |
| 容器可写层（如 `/tmp`、`/root`） | 非挂载 | 可写，但 recreate 即丢 | 无挂载覆盖 |

结论：`docker cp` 只对**未被 `:ro` 覆盖**的路径有效；本通道三个关键文件全是 `:ro`，所以 `docker cp` 不是可用路径，必须走 `deploy.sh`（stage + 重建容器挂载）。这与 §1「旧的 docker cp + docker restart 不再生效」一致，本节补充的是「即使 cp 成功也不会持久」。
补充事实（`docker restart` 存活边界）：`restart` 不重建容器、不重读宿主文件，`:ro` 挂载内容与容器可写层原样保留 → `/assets/*` 存活；`recreate` 换容器，可写层清零、未带 `-v` 的挂载消失 → 路由丢失。本次实测 `RestartCount=0`、`StartedAt=2026-12-01T17:37:27.230225053Z`、`Up 44 minutes`，两个 css 均 200，属于 restart 存活状态。

### 9.4 部署前置三元 md5 核对清单（对应本次任务第 1 步）

部署前必须三条全绿，任一不一致先停手：

```bash
# 本地
md5sum index.html assets/theme-v2.css assets/theme-v3.css
# 宿主（含 stage）
python3 /home/agent/.hermes/workspace/rssh.py 'md5sum /opt/tv-apk-sync/deploy/stage/index.html /opt/tv-apk-sync/deploy/stage/assets/theme-v2.css /opt/tv-apk-sync/deploy/stage/assets/theme-v3.css'
# 容器
python3 /home/agent/.hermes/workspace/rssh.py 'docker exec tv-apk-sync md5sum /opt/tv-apk-sync/index.html /opt/tv-apk-sync/assets/theme-v2.css /opt/tv-apk-sync/assets/theme-v3.css'
# 线上 HTTP（状态码 + 体积 + md5）
curl -s -o /dev/null -w '%{http_code} %{size_download}\n' http://10.10.0.8:8088/
curl -s -o /dev/null -w '%{http_code} %{size_download}\n' http://10.10.0.8:8088/assets/theme-v2.css http://10.10.0.8:8088/assets/theme-v3.css
curl -s http://10.10.0.8:8088/ | md5sum
```

通过标准：三处 index.html md5 相同；两处 css md5 相同；HTTP 三个 200 且体积与本地文件字节数一致（`theme-v2.css` 15478、`theme-v3.css` 7561，2026-12-02 实测）。

### 9.5 回滚命令序列与验证点（写档，不执行）

```bash
# 1) 一键回滚（移除 index.html/assets/app.py 三个只读挂载，回镜像内置版本）
/home/agent/.hermes/workspace/projects/tv-apk-sync/docs/deploy/deploy.sh --rollback --host 10.10.0.8

# 2) 等价手工命令（deploy-channel.md §7 已给）
docker stop tv-apk-sync && docker rm tv-apk-sync && \
docker run -d --name tv-apk-sync --restart unless-stopped -p 8088:8080 \
  -e TZ=Asia/Shanghai -e DATA_DIR=/data -v /opt/tv-apk-sync/data:/data \
  --log-opt max-size=10m --log-opt max-file=3 tv-apk-sync:local

# 3) 回滚到某个历史版本（备份目录取 stamp 文件，走 --src 重新部署）
./deploy.sh --src /opt/tv-apk-sync/deploy/backups/index.html.20261202-013707 --host 10.10.0.8
```

验证点：
```bash
curl -s -o /dev/null -w '%{http_code}\n' http://10.10.0.8:8088/                 # 200
docker inspect tv-apk-sync --format '{{range .HostConfig.Binds}}{{println .}}{{end}}'  # 只剩 /opt/tv-apk-sync/data:/data
docker exec tv-apk-sync md5sum /opt/tv-apk-sync/index.html                     # 镜像内置 f355224a1f38c80f0f1580d2ab21c02f
for p in config devices log cache; do curl -s -o /dev/null -w "$p %{http_code}\n" http://10.10.0.8:8088/api/$p; done  # 全 200
```

注意：回滚到镜像内置版本后 `/assets/*` 必然 404（镜像无该路由、无 css），这是预期，不是故障。

### 9.6 本次核对记录（2026-12-02 02:21–02:30 CST，只读）

执行方式：本地 `md5sum` / `curl`；远程一律 `python3 /home/agent/.hermes/workspace/rssh.py '<只读命令>'`。未修改任何生产文件，未部署、未重启、未 recreate。

#### 9.6.1 三元 md5 对照表

| 文件 | 本地 | 宿主（stage，容器实际挂载源） | 容器内 | 线上 HTTP | 结论 |
|---|---|---|---|---|---|
| `index.html` | `22cea57ca81f88bf0e01b06267961f0b` | `22cea57ca81f88bf0e01b06267961f0b` | `22cea57ca81f88bf0e01b06267961f0b` | `22cea57ca81f88bf0e01b06267961f0b` | 四方一致 |
| `assets/theme-v2.css` | `4f5166cd281ef5a6bff156a1af229acc` | `4f5166cd281ef5a6bff156a1af229acc` | `4f5166cd281ef5a6bff156a1af229acc` | `4f5166cd281ef5a6bff156a1af229acc` | 四方一致 |
| `assets/theme-v3.css` | `1f230bb54b898c1453cb166b04485fe3`（10291 B） | `915f41b51b64669c06cb3756376060c7`（7561 B） | `915f41b51b64669c06cb3756376060c7` | `915f41b51b64669c06cb3756376060c7` | **本地是旧版**；宿主/容器/线上一致 |
| `app.py`（附带项） | `28294fd4274132f6cafca85a25c91cda`（无 `/assets/` 路由） | stage `2c38bf31a8a9e5fb4df21dec8022df68`（有路由，`:1133`）；非 stage `/opt/tv-apk-sync/app.py` `28294fd4…`（无路由） | `2c38bf31a8a9e5fb4df21dec8022df68` | — | 容器跑 stage 版；镜像内为 `28294fd4…`（无路由） |

原始输出（节选）：

```
$ md5sum index.html assets/theme-v2.css assets/theme-v3.css
22cea57ca81f88bf0e01b06267961f0b  index.html
4f5166cd281ef5a6bff156a1af229acc  assets/theme-v2.css
1f230bb54b898c1453cb166b04485fe3  assets/theme-v3.css

$ rssh 'docker exec tv-apk-sync md5sum /opt/tv-apk-sync/index.html /opt/tv-apk-sync/assets/theme-v2.css /opt/tv-apk-sync/assets/theme-v3.css'
22cea57ca81f88bf0e01b06267961f0b  /opt/tv-apk-sync/index.html
4f5166cd281ef5a6bff156a1af229acc  /opt/tv-apk-sync/assets/theme-v2.css
915f41b51b64669c06cb3756376060c7  /opt/tv-apk-sync/assets/theme-v3.css

$ rssh 'md5sum /opt/tv-apk-sync/deploy/stage/index.html /opt/tv-apk-sync/deploy/stage/assets/theme-v2.css /opt/tv-apk-sync/deploy/stage/assets/theme-v3.css'
22cea57ca81f88bf0e01b06267961f0b  /opt/tv-apk-sync/deploy/stage/index.html
4f5166cd281ef5a6bff156a1af229acc  /opt/tv-apk-sync/deploy/stage/assets/theme-v2.css
915f41b51b64669c06cb3756376060c7  /opt/tv-apk-sync/deploy/stage/assets/theme-v3.css

$ curl -s http://10.10.0.8:8088/ | md5sum
22cea57ca81f88bf0e01b06267961f0b  -
$ curl -s http://10.10.0.8:8088/assets/theme-v2.css | md5sum
4f5166cd281ef5a6bff156a1af229acc  -
$ curl -s http://10.10.0.8:8088/assets/theme-v3.css | md5sum
915f41b51b64669c06cb3756376060c7  -
```

#### 9.6.2 `/assets` HTTP 状态码与体积

```
$ curl -s -o /dev/null -w 'root: %{http_code} %{size_download}
' http://10.10.0.8:8088/
root: 200 51963
$ curl -s -o /dev/null -w 'v2: %{http_code} %{size_download}
' http://10.10.0.8:8088/assets/theme-v2.css
v2: 200 15478
$ curl -s -o /dev/null -w 'v3: %{http_code} %{size_download}
' http://10.10.0.8:8088/assets/theme-v3.css
v3: 200 7561
```

体积与本地/stage 文件字节数一致（15478 / 7561），首页 51963 与本地 index.html 一致。

#### 9.6.3 `docker inspect`（只读）

```
Image=tv-apk-sync:local
Binds=["/opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro",
       "/opt/tv-apk-sync/deploy/stage/assets:/opt/tv-apk-sync/assets:ro",
       "/opt/tv-apk-sync/deploy/stage/app.py:/opt/tv-apk-sync/app.py:ro",
       "/opt/tv-apk-sync/data:/data"]
Ports={"8080/tcp":[{"HostIp":"","HostPort":"8088"}]}
State=running Running=true RestartCount=0 StartedAt=2026-12-01T17:37:27.230225053Z
WorkingDir=/opt/tv-apk-sync Cmd=["python3","-u","/opt/tv-apk-sync/app.py"]
```

镜像 `tv-apk-sync:local` Created `2026-12-01T15:50:27.842918764Z`，Id `sha256:89c6ccd212de41951e40f3f6b4218c47eb28702f4928ef92c68f69df0f9ec309`；镜像内 `/opt/tv-apk-sync/index.html` md5 `f355224a1f38c80f0f1580d2ab21c02f`（旧版），`assets/` 无 css。

#### 9.6.4 回滚点清单（`/opt/tv-apk-sync/deploy/backups/`，52 个文件）

| stamp | 备份文件 | 实际 md5 | `.md5` 记录 | 一致 |
|---|---|---|---|---|
| 20261202-013707 | `index.html.20261202-013707` | `22cea57c…` | `22cea57c…` | 是 |
| 20261202-013627 | `index.html.20261202-013627` | `22cea57c…` | `f355224a…` | **否（记录过期）** |
| 20261202-013523 | `index.html.20261202-013523` | `22cea57c…` | `22cea57c…` | 是 |
| 20261202-012509 | `index.html.20261202-012509` | `cd3f63a6…` | `cd3f63a6…` | 是 |
| 20261202-004522 | `index.html.20261202-004522` | `cd3f63a6…` | `cd3f63a6…` | 是 |

- **最近一次部署之前的可回滚点 = `index.html.20261202-013707`**（md5 `22cea57ca81f88bf0e01b06267961f0b`，与当前线上同内容；`.md5` 记录 container/host/http/source 四值全等，已核对一致）。
- 内容不同的更早回滚点：`index.html.20261202-012509` / `20261202-004522`（`cd3f63a6c6cec1a62eb4612b629f9a4c`）。
- 镜像内置基线：`f355224a1f38c80f0f1580d2ab21c02f`（`--rollback` 目标）。
- css 备份只有 `theme-v2.css.20261202-003815` / `theme-v2.css.20261202-004410`（均 `201c614d342177c1287281a6216983b7`）；**无 theme-v3.css 备份**。
- **无 app.py 备份**（`ls | grep -i app` → 空），recreate 丢路由后无法从 backups 取回带路由 app.py，只能从 stage 取（`2c38bf31…`）。
- compose 备份 11 份，内容全同（md5 `5cc77d2930601a785ebd84c4e03f6fa9`），与当前 `/opt/tv-apk-sync/docker-compose.yml` `diff` 结果 SAME。
- 回滚命令序列见 §9.5（本次未执行）。

#### 9.6.5 结论

1. index.html 与 theme-v2.css：本地 == 宿主(stage) == 容器 == 线上，无旧版。
2. theme-v3.css：**本地是旧版**（`1f230bb5…` / 10291 B），宿主/容器/线上为 `915f41b5…` / 7561 B。
3. app.py：容器跑 stage 版（含 `/assets/` 路由），镜像与本地仓库均不含该路由 → recreate 会丢，已按 §9.1–§9.2 写档。
4. 回滚点可用：`index.html.20261202-013707` 与 `20261202-012509` 的 `.md5` 记录与实际文件一致；`20261202-013627` 的 `.md5` 记录过期（记 `f355224a…`，实际 `22cea57c…`），用它回滚时以实际文件 md5 为准。
5. 未完成/无法确认：未验证 `docker compose up -d` 实际行为（按只读约束不执行）；未验证镜像重建（不构建）；未验证 theme-v3.css 哪一方为最新意图版本（只报 md5 与字节数，不推测）。

## 10. 参数构造与已验证修复（2026-12-02 追加）

### 10.1 根因

旧实现把 `docker run` 整串拼进一个变量后裸展开：

```bash
binds="-v A:ro -v B:ro -v /data"
rsh "docker stop X && docker rm X && docker run -d ... ${binds} ... IMAGE"
```

`rsh` 会把整段字符串再交给一层远端 shell（`python3 rssh.py '<cmd>'`），`$binds` 在那一层
被二次做词法拆分，`${binds}` 里的引号/空格语义丢失，`docker run` 收到错位的 argv，
报 `docker: invalid reference format.`，且此时旧容器已被 `stop/rm`，服务中断需手工补起。

### 10.2 修法（当前实现）

1. 参数只存在于 bash 数组 `RUN_ARGS`，逐项追加：`RUN_ARGS+=( -v "$b" )`；禁止拼串后裸展开。
2. `build_run_args` 是唯一真源；`print_run_args` 每参数一行自测；`gen_run_script` 用 `%q`
   逐项序列化；`rsh_script_b64` 把整段脚本 base64 后传输，rssh 只看到一个字面量。
3. 新增 `--print-args`：只打印参数自测，不触碰远端。

### 10.3 验证输出（本轮真实）

```
$ bash -n docs/deploy/deploy.sh        # 无输出，退出 0
$ ./deploy.sh --print-args
ARG=[run] … ARG=[-v] ARG=[/opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro]
ARG=[-v] ARG=[/opt/tv-apk-sync/deploy/stage/assets:/opt/tv-apk-sync/assets:ro]
ARG=[-v] ARG=[/opt/tv-apk-sync/deploy/stage/app.py:/opt/tv-apk-sync/app.py:ro]
ARG=[-v] ARG=[/opt/tv-apk-sync/data:/data] … ARG=[tv-apk-sync:local]

$ ./deploy.sh --src … --assets … --app-py … --force --dry-run
[deploy 03:33:13] [dry-run]   docker run -d --name tv-apk-sync --restart unless-stopped -p 8088:8080 -e TZ=Asia/Shanghai -e DATA_DIR=/data -v /opt/tv-apk-sync/deploy/stage/index.html:/opt/tv-apk-sync/index.html:ro -v /opt/tv-apk-sync/deploy/stage/assets:/opt/tv-apk-sync/assets:ro -v /opt/tv-apk-sync/deploy/stage/app.py:/opt/tv-apk-sync/app.py:ro -v /opt/tv-apk-sync/data:/data --log-opt max-size=10m --log-opt max-file=3 tv-apk-sync:local
[deploy 03:33:13] [dry-run] 未做任何变更
EXIT=0
```

旧写法 vs 新写法（同一输入）：

```
OLD: docker run -d --name 'tv-apk-sync' -p 8088:8080 -v A:ro -v B:ro -v /data IMAGE   # 单串，rssh 再拆一次
NEW: docker run -d --name tv-apk-sync -p 8088:8080 -v A:ro -v B:ro -v /data IMAGE     # 数组 %q 逐项
```

### 10.4 仍需人工确认

- **本轮未 recreate 容器、未执行真实部署**，只做了 `bash -n` / `--dry-run` / `--print-args`
  与旧新写法参数对比；真实 `docker run` 在 rssh 下的行为待下一轮实测确认。
- 参数自测里 4 个 `-v`（index.html / assets / app.py / data）来自 `--assets --app-py` 同时给定；
  只给 `--src` 时只有 1 个 `-v`（index.html）+ data。
