<div align="center">

<img src="docs/images/logo.png" alt="cloudautostrm logo" width="92" />

# cloudautostrm

**Open-Core 一体化云盘影视自动化中心：10 大网盘追剧转存 · 自适应监控整理 · NFO 刮削 · STRM 生成 · 302 秒播 / WebDAV / CAS 多盘灾备 · AI 运维助手**

[![Version](https://img.shields.io/badge/Version-v3.0.0-15803d?style=flat-square)](./CHANGELOG.md)
[![License](https://img.shields.io/badge/License-AGPL--3.0%20(Shell)%20%2B%20Compiled%20Core-blue?style=flat-square)](./LICENSE)
[![Multi-Arch](https://img.shields.io/badge/Docker-linux%2Famd64%20%7C%20linux%2Farm64-0f766e?style=flat-square)](https://github.com/hufangchao123/cloudautostrm/pkgs/container/cloudautostrm)
[![Official Wiki](https://img.shields.io/badge/Official%20Wiki-hfchfc.top-111315?style=flat-square&logo=googlechrome&logoColor=white)](https://www.hfchfc.top/)
[![Telegram Group](https://img.shields.io/badge/Telegram-%E4%BA%A4%E6%B5%81%E7%BE%A4%20%40cloudautostrm-229ED9?style=flat-square&logo=telegram&logoColor=white)](https://t.me/cloudautostrm)

🌐 **官方主页与交互式详细教程（Wiki）**：**[https://www.hfchfc.top/](https://www.hfchfc.top/)**（备用：[https://hfchfc.top/](https://hfchfc.top/)） ｜ 💬 **官方交流群**：**[https://t.me/cloudautostrm](https://t.me/cloudautostrm)**  
📖 **仓库完整功能手册**：**[docs/WIKI.md](docs/WIKI.md)** ｜ 📋 **版本迭代日志**：**[CHANGELOG.md](CHANGELOG.md)**

</div>

---

## ✨ 项目简介

**cloudautostrm** 是一款面向个人与家庭影音库的**多网盘影视自动化管理中心**。

它可将 **115、天翼、夸克、UC、移动、123、阿里、百度、光鸭、迅雷** 等 10 大网盘接入 **Emby / Jellyfin / Plex / Infuse / VidHub / 飞牛影视**：原片保留在网盘，本地仅生成几十字节的 `.strm` 索引，实现 **几乎零硬盘占用、真 302 直连秒播、全自动追更洗版、智能刮削整理与多盘灾备**：

- **🌐 10 大网盘统一接入**：支持扫码 / 短信 / Cookie / 开放平台一键登录与每日自动签到，云盘目录与宿主机本地媒体目录统一托管。
- **⚡ 真 302 秒播 & 8M 满速代理**：天翼 / 115 / 阿里 / 123 / 移动及夸克·UC TV 走真 302 直链不占本地带宽；夸克 / UC / 光鸭支持 8 MiB 窗口流式代理绕开限速；内置片头缓存、只读 `/dav/` WebDAV 与可选 `:8097` 透明反代。
- **🔄 自动追剧、等 4K 与智能洗版**：聚合多源搜片、豆瓣 / TMDB 榜单与七日追剧周历；支持「黄金观影时间前先等 4K、超时自动兜底」及「后续出真 4K 自动洗版升级」。
- **🗂️ 智能整理 & 乱库一键重整**：无状态解析引擎 + TMDB 匹配 + AI 兜底三阶识别；强制先 `dry_run` 预览再执行，支持同作品自动归并与整批一键回滚。
- **🛡️ CAS 多盘秒传灾备 & 防误删**：支持同盘主/子号播放分流、同哈希算法跨盘零流量秒传备份、主盘故障透明切源、10 盘防误删保护与三端回收站联动。
- **🤖 离线下载 & 多端运维助手**：支持 115 磁力 / RSS 自动离线并清洗广告文件，联动 Telegram Bot / 个人号抓链、企业微信与内置 AI 运维助手（高危删除需 Web 审批）。

> 💡 **快速部署提示**：日常使用请直接拉取官方多架构镜像 `ghcr.io/hufangchao123/cloudautostrm:latest`（开箱即用、零联网本地运行）；Open-Core 架构分工、开源壳自构建说明与使用注意事项请见[第三节快速启动](#三3-分钟快速启动推荐直接拉取官方镜像)。

---

## 一、界面预览与架构一览

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/official-home-daylight.png" alt="官方主页 - 晨曦浅色模式" />
      <sub><b>官网首页 · 晨曦模式</b>（<a href="https://www.hfchfc.top/">hfchfc.top</a>，随系统深浅色与昼夜自动切换）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/official-home-cinema.png" alt="官方主页 - 影院黑金模式" />
      <sub><b>官网首页 · 影院黑金模式</b>（夜间或系统深色模式自动切换）</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/official-showcase.png" alt="控制台仪表盘与七日追剧周历" />
      <sub><b>控制台总览 & 七日横排追剧周历</b>（实时追更进度、302 播放次数与多盘容量分布）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/official-drives.png" alt="10 大网盘能力矩阵" />
      <sub><b>10 大网盘全原生适配矩阵</b>（真 302 直连 / 8M 窗口流式反代 / 扫码与短信登录）</sub>
    </td>
  </tr>
</table>

> 💡 **想体验交互式 302/STRM 原理对照、场景化部署生成器与完整避坑手册？** 请访问官方网站 👉 **[https://www.hfchfc.top/](https://www.hfchfc.top/)**

```mermaid
flowchart LR
    Client["Emby / Jellyfin / Infuse / 浏览器"] --> Dataplane["Go 原生数据面 :5115<br/>入口网关 · /dl2/ 真 302 & 8M 流代 · /dav/"]
    Dataplane <-- "双向 UDS (/run/cloudautostrm)" --> Control["Python 控制面 (FastAPI + 编译核心)<br/>调度 / 扫盘 / 整理 / STRM / CAS / AI"]
    Client -. "可选 :8097 透明反代 (默认 auto)" .-> RevProxy["Go 透明反代 :8097<br/>PlaybackInfo 0-RTT + 302 劫持 + WS"]
    RevProxy <-- "UDS" --> Control
    Edge["可选外部边缘网关 (Edge v1.1)"] -. "HMAC-SHA256 /api/dl2/edge/*" .-> Dataplane
    Control --> DB[("SQLite / MySQL 8.0")]
    Control --> STRM[("/strm 本地 STRM + NFO/字幕")]
```

---

## 二、核心功能与 10 大网盘支持矩阵

### 1. 10 大网盘全原生适配一览

| 网盘 | 每日签到 | 登录方式 | 播放链路 | 扫盘 / 监控加速 | 跨盘秒传备份 | 备注 |
|:---:|:---:|:---:|:---:|:---:|:---:|---|
| **115 网盘** | ❌ | 扫码 / Cookie / 开放平台 | ✅ **真 302**（按客户端分流） | 扁平极速建库 + 生活事件增量 | **双向秒传**（可作源盘备份，也可接收秒传） | 离线目录默认走轻量轮询（115 离线不触发生活事件） |
| **天翼云盘** | ✅ | 扫码 / 短信 / 账密 | ✅ **真 302**（>1GB 回退） | 目录时间戳剪枝 + 软回收站 | **双向秒传**（可作源盘备份，也可接收秒传） | 支持大文件分片流式直传与 30 天安全回收站 |
| **夸克网盘** | ✅ | **网页扫码拿 Cookie** / TV | ✅ **8 MiB 代理** / TV 302 | 标准目录缓存 + 云解压（SVIP） | **双向秒传**（可作源盘备份，也可接收秒传） | 支持内外网分码率；网页扫码自动取全量 Cookie |
| **UC 网盘** | ❌ | **网页扫码自动拿 Cookie** / TV | ✅ **8 MiB 代理** / TV 302 | 标准目录缓存 + 云解压（SVIP） | **双向秒传**（可作源盘备份，也可接收秒传） | 绕过无终点限速，支持播放中途自动续链与 TV 真 302 |
| **移动云盘** | ✅ | **网页短信自动换令牌** | ✅ **真 302** | 目录时间戳剪枝 | **双向秒传**（可作源盘备份，也可接收秒传） | 支持免挂载原生直传与旧版灾备小文件迁移 |
| **123 云盘** | ❌ | 短信 / 账密 / 开放平台 V2 | ✅ **真 302** | 开放平台 V2 游标直列 | **双向秒传**（可作源盘备份，也可接收秒传） | 支持开放平台密钥按文件 ID 直取直链 |
| **阿里云盘** | ❌ | App 扫码 / 开放平台 | ✅ **真 302** | 目录时间戳 + 官方文件检索 | **双向秒传**（可作源盘备份，也可接收秒传） | 支持跨进程令牌刷新锁，防止多任务互踢掉线 |
| **百度网盘** | ✅ | 扫码 / Cookie | 需代理 / 同步 | 二级目录分治列举 | 暂不支持秒传 | 完整支持每日签到、转存、监控整理与跨盘同步 |
| **光鸭云盘** | ❌ | 手机短信 / 令牌 | ✅ **8 MiB 窗口流式代理** | 标准目录缓存 | **仅作备份源**（支持供其他盘读取备份） | 支持跨进程令牌刷新锁与自动代理续链 |
| **迅雷云盘** | ❌ | 扫码 / 令牌 | 同步 / 转存 | 标准目录缓存 | 暂不支持秒传 | 支持跨进程令牌刷新锁与追剧转存 |

### 2. 六大核心自动化板块

- **🎬 三种播放接入 & 全平台首播秒开**：支持本地 `/strm` 挂载直连 Emby/Jellyfin/Plex、内置零 API 扫库只读 WebDAV `/dav/`（适配 Infuse / VidHub / Kodi / SenPlayer）、以及默认 `auto` 就绪的 `:8097` 透明 302 反代（配目标即热启、支持 `PlaybackInfo` 0-RTT 与 WebSocket 转发）；内置新入库增量 MediaInfo 预探测（落盘 `*-mediainfo.json`）、3 层片头首段缓存与一键 **302 播放链路 4 阶段探针**。
- **🔄 智能追剧、高画质等待窗口与自动洗版**：内置多源发现（`CloudSaver` / `PanSou` / `聚影` / `RE0`）、豆瓣/TMDB 榜单与七日追剧周历；支持按剧集/电影/动漫/综艺配置「黄金观影时刻前先等 4K、超时自动兜底」及「后续发现真 4K 自动洗版升级」（4 道安全护栏 + 10 盘先落地校验再安全回收，Web 与 TG Bot 支持一键「⚡ 立刻转存」）。
- **🗂️ 云盘 & 本地监控整理 + 统一无状态解析引擎**：同时托管网盘目录与宿主机 `/media:ro`，由全站唯一无状态 `media_parser/` 引擎（常规影视单遍 Token 状态机 + 动漫/国漫双通道 + 三层路径透明穿透 + 5 级确定性定季 + MPv2 内嵌标签与 `<> >>` 偏移词）驱动「规则解析 → TMDB 匹配（90 天缓存）→ AI 兜底」三阶识别；强制先 `dry_run` 预演再 `apply`，支持按云盘账号自定义冗余区目录并四方联动防误伤；自带「库内重整」一键梳理历史乱库并支持历史整批回滚。
- **⚡ CAS 2.0 多盘灾备 & 跨盘搬运**：纯 Python 原生 CAS 引擎统一 `media_replicas` 副本账本与 `.cas` 合并写；各盘按原生算法（`123/189`=MD5、`quark/uc`=MD5+SHA1、`115`=SHA1+128KiB `pre_sha1`、`aliyun`=SHA1+8B `proof_code`、`139`=SHA256）优先复用 `content_hash` 实现同算法零流量秒传（如 `123 ↔ 189` MD5 跨盘零流量秒传与免重算严格去重），支持删片/4K 洗版自动孤儿回收、整库备份纳管与主盘 `403/429/5xx` 全链路透明容灾切源；支持夸克 → 天翼 / 115 / 139 原生流式跨盘同步搬家。
- **🧲 115 磁力离线 + Telegram / 企业微信 / AI 助手**：支持 Torznab（Prowlarr/Jackett）与 RSS 自动离线并清洗广告视频（绝不误删字幕/NFO）；支持 TG Bot、MTProto 个人号实时抓链、企业微信双向收发以及内置 **AI 智能体（32 项业务工具，删除操作仅限 Web 审批）** 与可视化工作流编排。
- **🛡️ 全方位安全加固与双库运维**：Go 原生数据面与 Python 控制面双向 UDS 隔离、全 10 盘凭据 Fernet 加密、全 10 盘跨进程 Token 刷新零竞态、三波次错峰开机编排防锁库、可选非 `root` `PUID/PGID` 降权、11 项系统探针自检、一键导出脱敏诊断包与 SQLite → MySQL 8.0 无损迁移。

---

## 三、3 分钟快速启动（推荐直接拉取官方镜像）

> [!NOTE]
> **镜像定位与安全提醒**
> - **官方完整镜像**：日常部署请直接拉取 `ghcr.io/hufangchao123/cloudautostrm:latest`（`linux/amd64` / `linux/arm64`，国内支持南大 / DaoCloud 加速源），内置 Go 原生数据面与编译核心引擎，开箱即用、零联网本地运行；本公开仓包含 AGPL-3.0 开源控制面（`backend/`）、Web 控制台（`frontend/`）与编排脚本，**直接用本仓库 `Dockerfile` 构建不含播放核心**（`/dl2/*` 与 `/dav/*` 返回 `503 CORE_ENGINE_UNAVAILABLE`，可按 [docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md) 对接外部核心边车）。
> - **运维与安全建议**：请合理设置扫盘与定时任务频率防网盘风控；网盘凭据均在本地采用 Fernet 加密存储，切勿向公网裸露未鉴权端口；升级容器前务必保留 `./data`（含 `app.db` 与密钥文件 `secrets.json`）。

### 方式 1：Docker Compose（推荐 · 直接复制 `docker-compose.yml` 启动）

无论是 Linux 终端还是 **1Panel / 飞牛 fnOS / 群晖 / 极空间 / Portainer** 的 Compose 面板，直接新建目录（提前创建 `data` 和 `strm` 文件夹）并粘贴下方 `docker-compose.yml` 即可启动，**无需 `git clone` 仓库**：

```yaml
name: cloudautostrm
services:
  cloudautostrm:
    image: ghcr.io/hufangchao123/cloudautostrm:latest
    # 国内机器直连 GHCR 较慢时，可注释上一行，改用下方任一国内加速源：
    # image: ghcr.nju.edu.cn/hufangchao123/cloudautostrm:latest
    # image: ghcr.m.daocloud.io/hufangchao123/cloudautostrm:latest
    container_name: cloudautostrm
    restart: unless-stopped
    ports:
      - "5115:5115"     # Web 管理台、API、/dl/ 与 /dl2/ 播放、/dav/ 只读 WebDAV 均走此端口
      # - "8097:8097"   # 可选：开启 Emby/Jellyfin 外网透明 302 反代时取消注释（需与后台监听端口一致）
    extra_hosts:
      - "host.docker.internal:host-gateway"
    environment:
      TZ: Asia/Shanghai
      # PUID: "1000"  # 可选：以非 root 用户运行（仅调整容器目录与 ./data，绝不递归改写 /strm）
      # PGID: "1000"
    volumes:
      - ./data:/app/backend/data     # 必须持久化：数据库与加密主密钥 secrets.json 均在此目录
      - ./strm:/strm                 # .strm 与 NFO/海报输出目录（需同步挂载给 Emby/Jellyfin）
      # - /你的本地媒体目录:/media:ro # 可选：需整理宿主机本地硬盘视频时取消注释
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5115/api/health', timeout=4)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 25s
```

SSH 终端启动命令：
```bash
mkdir -p data strm
docker compose pull && docker compose up -d

# 约 15~25 秒后查看健康状态（返回 ok 即启动完成）
curl -s http://127.0.0.1:5115/api/health
```

> 提示：若你本身已完整拉取了仓库，也可直接参考仓库内自带的 [`docker-compose.yml`](docker-compose.yml) 与 [`.env.example`](.env.example)，但切勿在公开壳仓库目录执行 `--build`（公开壳源码不含闭源核心引擎）。

### 方式 2：Docker CLI 一行命令启动（SQLite）

```bash
mkdir -p ~/cloudautostrm/data ~/cloudautostrm/strm

docker run -d \
  --name cloudautostrm \
  --restart unless-stopped \
  -p 5115:5115 \
  -e TZ=Asia/Shanghai \
  -v ~/cloudautostrm/data:/app/backend/data \
  -v ~/cloudautostrm/strm:/strm \
  ghcr.io/hufangchao123/cloudautostrm:latest
```
> 如需开启 Emby/Jellyfin 透明反代额外追加 `-p 8097:8097`；如需整理宿主机本地目录追加 `-v /你的媒体目录:/media:ro`；国内机可将镜像前缀替换为 `ghcr.nju.edu.cn/` 或 `ghcr.m.daocloud.io/`。

### 方式 3：MySQL 8.0 生产版（大库 / 高并发推荐）

媒体库超过数万文件或经常多任务并发写库时，建议直接用下方带 `mysql:8.0` 的 `docker-compose.yml` 避开 SQLite 写锁排队（启动前请先创建 `data`、`strm`、`mysql-data` 三个目录并替换强密码）：

```yaml
name: cloudautostrm-prod
services:
  mysql:
    image: mysql:8.0
    container_name: cloudautostrm-mysql
    restart: unless-stopped
    command:
      - --character-set-server=utf8mb4
      - --collation-server=utf8mb4_unicode_ci
      - --max-connections=200
    environment:
      TZ: Asia/Shanghai
      MYSQL_ROOT_PASSWORD: 请替换为强密码_ROOT
      MYSQL_DATABASE: cloudautostrm
      MYSQL_USER: cloudautostrm
      MYSQL_PASSWORD: 请替换为强密码_APP
    volumes:
      - ./mysql-data:/var/lib/mysql
    healthcheck:
      test: ["CMD-SHELL", "mysqladmin ping -h 127.0.0.1 -u root -p\"$$MYSQL_ROOT_PASSWORD\" --silent"]
      interval: 10s
      retries: 10

  cloudautostrm:
    image: ghcr.io/hufangchao123/cloudautostrm:latest
    container_name: cloudautostrm
    restart: unless-stopped
    depends_on:
      mysql:
        condition: service_healthy
    ports:
      - "5115:5115"
      # - "8097:8097" # 可选：开启 Emby/Jellyfin 外网透明 302 反代时取消注释
    environment:
      TZ: Asia/Shanghai
      DB_DRIVER: mysql
      DATABASE_URL: mysql+pymysql://cloudautostrm:请替换为强密码_APP@mysql:3306/cloudautostrm?charset=utf8mb4
      # PUID: "1000"  # 可选：按需设为非 root 用户 UID/GID
      # PGID: "1000"
    volumes:
      - ./data:/app/backend/data
      - ./strm:/strm
```
> 已有 SQLite 历史数据？启动 MySQL 版容器后可一键无损迁移：`docker exec -it cloudautostrm /app/migrate-to-mysql.sh --dry-run` → `docker exec -it cloudautostrm /app/migrate-to-mysql.sh -y`。

### 核心环境变量速查

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WEB_PORT`（Compose） | `5115` | 管理台 + API + `/dl2/` 302 + `/dav/` WebDAV 对外映射端口（容器内固定 `5115`） |
| `PROXY_PORT`（Compose） | `8097` | 可选 Emby/Jellyfin 透明反代对外映射端口 |
| `SETUP_TOKEN` | 自动随机生成 | 首次初始化管理员口令，打印在首启容器日志中 |
| `ALLOW_OPEN_SETUP` | `0` | 设为 `1` 允许免口令初始化（仅限纯受信任内网） |
| `CREDENTIAL_ENCRYPTION_KEY` | 自动生成落盘 | Fernet 凭据加密主密钥；留空时自动生成并保存在 `./data/secrets.json` |
| `RUN_MIGRATIONS` | `1` | 开机自动执行数据库结构升级（`alembic upgrade head`），推荐保持开启 |
| `SCHEDULER_ENABLED` | `true` | 后台定时任务总开关（追剧、自动签到、定时整理、每日备份等） |
| `DRIVE_CREDENTIALS_ENCRYPT_ALL` | `1` | 全部 10 大网盘凭据经 Fernet 加密落库（读时兼容历史明文） |
| `PUID` / `PGID` | `0` / `0` | 可选非 `root` 运行 UID/GID（仅调整运行目录与 `./data`，不递归 `/strm`） |
| `DB_DRIVER` / `DATABASE_URL` | `sqlite` | 数据库驱动（`sqlite` / `mysql`），`DATABASE_URL` 优先级最高 |
| `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY` | `2` | 后台并发目录扫描上限（SQLite 默认/上限 `2`，MySQL 最高 `4`） |
| `DRIVE_ACCOUNT_LSDIR_SCAN_RATE_LIMIT_PER_SECOND` | `1.0` | 网盘目录扫描全局限速（请求/秒），调低可防网盘风控 |
| `APP_TELEGRAM_GROUP_URL` | `https://t.me/cloudautostrm` | Web 界面与 TG 机器人展示的交流群链接（设为 `none` 可隐藏） |
| `LOG_LEVEL` | `INFO` | 日志级别（可在「运维与日志 → 探针与诊断」一键临时开启 DEBUG 并导出脱敏诊断包） |
| `DL2_GUANGYA_TRANSPORT` | `proxy` | 光鸭云盘 `/dl2/guangya/` 传输策略：`proxy`=服务端 Range 流式反代（历史行为，全部流量过本机）；`redirect`=真 302 直连 `guangyacdn.com`（服务器零播放流量，客户端需能直连 CDN；直链带签名会暴露给播放器，且光鸭 Token 失效时返回错误而非流式重试）。改完重建容器生效，`.strm` 无需重新生成 |

<details>
<summary>🧩 进阶：独立构建纯开源控制面外壳（仅开发者 / 外部核心接入）</summary>

本仓库根目录 `Dockerfile` 为**纯开源控制面构建文件**（单进程控制面模式，不含编译版核心 `.so`）：
```bash
docker build -t cloudautostrm-oss:latest .
```
启动后控制面全功能可运行，播放相关端点（`/dl2/*`、`/dav/*`、`/api/dl2/*`）将返回 `503 CORE_ENGINE_UNAVAILABLE`，支持按 [docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md) 挂载外部核心边车。

</details>

---

## 四、5 分钟上手指南与常见问题

### 1. 初始化五步曲

1. **获取口令并创建管理员**：首次启动容器会自动生成一次性口令 `SETUP_TOKEN`：
   ```bash
   docker logs cloudautostrm | grep -i SETUP_TOKEN
   ```
   浏览器打开 `http://<宿主机IP>:5115`，在 `/setup` 页面粘贴口令注册首位管理员（若纯内网部署，也可预先在 `.env` 配 `SETUP_TOKEN` 或 `ALLOW_OPEN_SETUP=1`）。系统会在 `data/secrets.json` 自动生成加密主密钥，**升级迁移务必保留 `data/`**。
2. **添加网盘账号**：进入「网盘 → 账号管理」添加账号：夸克与 UC 支持「网页扫码」自动取完整 Cookie，115 扫二维码，天翼 / 139 / 光鸭支持页面发短信直登，123 支持账密或 OpenAPI；填写「缓存路径」与「STRM 扫描路径」（两者保持一致最不容易踩坑）。
3. **配置 TMDB 与媒体库目标**：在「系统设置 → TMDB、搜源与 AI」填入 TMDB API Key（网络受限可在出站代理仅勾 TMDB 走代理）；在「媒体库目标」添加 Emby / Jellyfin / Plex / 飞牛地址与 Token 并测试连通。
4. **打开 STRM 并写对播放前缀**：在「网盘 → STRM 同步」开启 STRM，**`StrmPrefixURL` 务必填播放器可访问的 `http://<宿主机IP>:5115`**（若改了映射端口请填实际宿主机端口，**切勿填 `127.0.0.1` 或 `8097` 反代端口**）。
5. **接入 Emby / Infuse 验证起播**：将宿主机 `./strm` 目录挂进 Emby/Jellyfin 扫库，或用 Infuse/VidHub 直连内置只读 WebDAV `http://<宿主机IP>:5115/dav/`；可在「系统设置 → 播放与 302」点击 **一键 302 播放链路探针**确认全阶段绿灯。

### 2. 常见用法速查

- **场景 A · 贴分享链接几分钟进 Emby**：「追剧任务 → 新建」粘入分享链接（含提取码 `&pwd=xxxx`），选好账号与目标目录，点预览确认命名后保存运行，1～3 分钟自动转存、出 `.strm` 并刷库。
- **场景 B · 追连载新番自动补集**：新建追剧任务仅填剧名（或在「影视发现」榜单直接点追更），开启「自动搜源 + 自动补新集」（建议 Cron `>= 2` 小时），已入库集数自动跳过，可设高画质等待窗或「完结自删」。
- **场景 C · 目录托管全自动洗版整理**：在「监控整理」建监控源（如 `/转存目录`）和整理任务，先跑一遍 **`dry_run` 预演**核对计划表，再切 **`apply`**，全自动洗名归档 + 出 STRM/NFO + 刷库。
- **场景 D · 乱库一键挽救**：访问「库内重整（`/tools/library-repair`）」扫描历史杂乱目录，核对计划后一键重整，不满意可从历史批次回滚。

### 3. 高频踩坑排查（FAQ）

1. **Emby / 电视 / 手机端无法播放 `.strm`？**
   - 检查 `StrmPrefixURL` 是否仍为 `http://127.0.0.1:5115` 或误填了 `:8097` 反代端口，请改为 `http://<NAS或宿主机IP>:<Web端口>` 后执行 STRM 前缀重写。
2. **夸克 / UC 播放报 403 或被限速 100 KB/s？**
   - 保持夸克传输模式为「自动（8 MiB 窗口反代）」可绕开限速；若需免 Cookie 真 302 可补充夸克 TV 扫码凭据。
3. **115 播放报 403 或离线目录新增文件没有触发监控整理？**
   - 115 直链强绑定 User-Agent，用「一键 302 播放链路探针」核对客户端 UA；115 离线下载不产生生活事件，离线目录保持默认「轻量轮询（`recent_poll`）」。
4. **本地自己 `docker build` 启动后播不了片、提示 `503 CORE_ENGINE_UNAVAILABLE`？**
   - 公开仓源码不含核心播放引擎（`Dockerfile` 仅构建开源控制面壳），请直接运行 `docker pull ghcr.io/hufangchao123/cloudautostrm:latest` 使用官方完整镜像。
5. **NAS 内存较小（如 512MB~1GB）如何控制资源占用？**
   - `v3.0.0` 起官方镜像已改由低内存 Go 单二进制原生数据面 + 单 Python 控制面运行；建议将 `.env` 中的 `DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY` 设为 `1`，并保持单路串行刮削。

---

## 五、文档、自动化 CI 与开源声明

- 📖 仓库完整功能指南：[docs/WIKI.md](docs/WIKI.md) ｜ 📋 版本变更记录：[CHANGELOG.md](CHANGELOG.md)
- 🛠️ 部署、MySQL 迁移与运维手册：[deploy/DEPLOYMENT.md](deploy/DEPLOYMENT.md)
- 🔌 Open-Core 双向回环协议（Core Protocol v1）：[docs/CORE_PROTOCOL.md](docs/CORE_PROTOCOL.md)
- 🌐 外部边缘播放网关协议（Edge v1）：[docs/EXTERNAL_EDGE_PROTOCOL_V1.md](docs/EXTERNAL_EDGE_PROTOCOL_V1.md)

仓库内置 GitHub Actions 4-Job 质量门禁（`.github/workflows/ci.yml`）：涵盖 `backend-linux-sqlite`（LF 校验、6+1 道 AST 与结构棘轮门禁、单 Alembic 头与全量 `pytest`）、`backend-mysql8-real`（真实 `mysql:8.0` 迁移往返与 7 场景零 Mock 集成）、`frontend-openapi-drift`（`openapi.json` 零漂移 + Vitest + 构建）与 `docker-build-smoke`；本机可执行 `sh scripts/run_tests.sh` 运行完整门禁。

```text
cloudautostrm/
├── README.md                 # 项目总览、架构说明、10 盘矩阵与快速上手
├── ORIGIN.md                 # 早期历史起点与开源归属说明
├── LICENSE                   # GNU Affero General Public License v3.0 (AGPL-3.0)
├── CHANGELOG.md              # v2.0.0 ~ v3.0.0 全版本详细变更日志
├── Dockerfile                # 纯开源控制面构建文件（官方完整镜像由 CI 发布至 GHCR）
├── backend/                  # FastAPI 控制面后端源码、Alembic 迁移、门禁脚本与 pytest
├── frontend/                 # Vue 3 + Tailwind CSS + Radix-Vue 管理控制台源码
├── deploy/                   # Docker Compose 编排（SQLite / MySQL 8.0）、.env.example 与运维文档
├── docs/                     # 详细功能 Wiki、内部协议文档与预览配图
└── scripts/                  # 部署、隔离验证与防泄露公开同步脚本
```

本项目严格遵循 **[GNU Affero General Public License v3.0 (AGPL-3.0)](./LICENSE)** 开源发布（早期历史起点归属见 [`ORIGIN.md`](./ORIGIN.md)）；官方完整镜像内含的独立编译核心引擎随官方镜像**开箱即用、零联网本地运行**。本项目仅供个人技术学习与家庭个人媒体库整理研究，严禁用于商业盈利或侵权用途。
