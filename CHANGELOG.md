# 更新日志（CHANGELOG）

本文档记录 **cloudautostrm** 相比上游归档基线（`20260823_media_post`）的全部版本变动、新增功能、数据库迁移、安全修复与升级说明。  
后续每次版本迭代或重要功能变更均同步维护本文件与 `deploy/DEPLOYMENT.md`。

---

## [v3.0.1] - 2026-12-13（本机在生产环境实际运行的三项改动汇总：光鸭 302 开关 / 媒体落盘权限 / 光鸭适配器修复）

> **数据库迁移**：零新迁移（保持单一 Alembic head `20261211_v3000_merge_dl302_cas_tables`）；零新增路由、零 OpenAPI 变更。
>
> 本条目是**家里生产环境（armbian aarch64，镜像 v2.62.0）以只读 bind 补丁跑了数天的改动**汇总归档。为不打散评审，改动分成三块，各自也可独立上游：光鸭 302 对应 PR #18、媒体权限对应 PR #14、光鸭适配器对应 PR #13。

---

### 一、光鸭云盘可选用真 302 直连（`DL2_GUANGYA_TRANSPORT`）

**问题**：`DL2_DRIVE_SPECS["guangya"].mode` 硬编码 `"proxy"`，全部播放字节过服务端。同一条 `.strm`、同一客户端网络真机实测：

| 链路 | 实测速度 |
|---|---|
| CAS 反代（`x-dl2-mode: proxy`，206 流式） | **2.4–3.8 MB/s** |
| CDN 直连（`x-dl2-mode: redirect`，302 → `*.guangyacdn.com`） | **18.8–26.9 MB/s**（单连接 400MB 稳态 24.9 MB/s） |

反代上限就是家庭宽带上行（cloudflare `__up` 100MB/14.84s ≈ 6.7 MB/s），调 `DL2_PROXY_WINDOW_MB` / `DL2_PROXY_PARALLEL` 到不了这个量级。

**修复**：`settings.dl2_guangya_transport`（`DL2_GUANGYA_TRANSPORT`，默认 `proxy`）+ `playback_contract.DL2_TRANSPORTS` / 纯函数 `normalize_dl2_transport()`（大小写与空白归一，空值/非法值回落 `proxy`），`DL2_DRIVE_SPECS["guangya"].mode` 改由该函数解析。默认值不变即零行为变化。

**已知约束**：302 依赖光鸭 Token 有效（失效时报 4xx/5xx，不再有流式重试兜底）；带签直链对客户端可见（与 MediaFlux 一直的做法一致）；`.strm` 无需重新生成。

**顺带实测结论**（免得后来人重复踩）：光鸭 CDN 对**单出口 IP 是总量限速**，多连接不聚合——同一 URL 4 段并行合计 7.8 MB/s；同 URL 单连接 96MB 21.8 MB/s vs 3×32MB 并行合计 7.9 MB/s；3 个不同文件 3 节点各 32MB 并发合计 23.1 MB/s（≈单连接上限，不叠加）；16 并发 9 个 503 + 7 个 206 合计 26.7 MB/s。遍历 17 个 CDN 节点，多数 19–29 MB/s，仅 `hssh02` / `hssh03` 只有 1.9–2.7 MB/s（劣质节点，但签名绑节点，换 host 会 404，服务端无法指定）。账号本身是 SVIP（总空间 549TB），不是会员档位限速。**所以 302 只解决「流量过本机」，解决不了「单 IP 上限」，别指望它到 90 MB/s。**

---

### 二、媒体落盘权限不再被凭据硬化 umask 077 削成 0600

**问题**：`docker-entrypoint.sh` 自 v2.19.0（凭据硬化第 22 条）起以 `umask 077` 启动整棵进程树。该掩码对 `/app/backend/data` 是必要的，但同时作用于 `/strm` 媒体卷：`os.open(..., 0o644)` 被削成 `0600`，`Path.write_bytes()` / `Path.mkdir(parents=True)` 同理落成 `0600` 文件与 `0700` 目录；Emby / Jellyfin 官方镜像内扫描器以非 root（Emby 是 `bin`，uid 2）运行，读到 `-rw------- root:root` 直接被拒。

现象：`.strm` / `.nfo` 已全量生成、CAS 侧「刷新成功」HTTP 204，但媒体库扫描 **0 秒「完成」**、条目不再增加，容器日志刷 `Permission denied`（实测单日 64,151 条）。问题不在 STRM 生成、不在 TMDB 刮削、也不在 Emby 刷新接口。

**修复**：新增 `app/core/media_permissions.py`（文件 `0644` / 目录 `0755`，幂等、跳过符号链接、失败只告警不抛）；6 类落盘点显式 fchmod（`.strm` 原子写 3 处 + `_SafeDirCache` 新建目录 + NFO/封面 3 处 + 侧车）；`docker-entrypoint.sh` 把 `umask 077` 收窄到只作用于凭据面，媒体面 `exec` 前回归 `STRM_UMASK`（默认 `022`）；新增 `backend/scripts/check_media_permissions.py` 并接入 `scripts/run_tests.sh`。

**真机验证**：放开权限后 Emby 三个库 29 秒扫描完成，条目数与磁盘 `.strm` 完全一致，海报/Logo/Thumb 全部抓取成功，`Permission denied` 归零。

**运维提醒**：已有历史文件仍是 0600，需一次性 `chmod -R a+rX /strm`，或用定时任务兜底（家里用的是 5 分钟一次的 `cas-strm-perms.timer`）。

---

### 三、光鸭适配器三处修复

1. **`init()` 的 `no_login` 不再无条件短路**：「添加账号」抽屉调 `POST /api/drive-accounts/auth/sms/start` 时用 `no_login=True` 造适配器，而 `guangya_adapter.init()` 首行 `if self.no_login: return False` 直接返回 False、既不抛 `DriveAuthRequired` 也不发短信，路由落进 else 分支报 `400 该凭据已有效，无需短信重新登录`——短信登录死路。现在带 token 时只做静默探活（`_try_user_info` → `_validate_token_via_fs`），绝不触发短信。
2. **新增 `start_sms_login`**：让 `/auth/sms/start` 走与 pan123 / cloud189 / cloud139 一致的入口。
3. **`_extract_items_strict` 识别空目录**：光鸭对空目录返回 `{"msg":"success","data":{}}`（无 `list` 键），旧实现判为 `ProtocolDriftError`，导致 `/Mediary Scout/Movies` 这类空目录让 lsdir 扫描与 STRM 全量同步整批失败。现在成功响应 + 无列表字段 + data 内无复合结构 → 返回 `[]`。
4. **signin 的 captcha token 按 `meta.username` 单独签发**：光鸭 `captcha_token` 绑定 `(action, meta)` 且不可跨步骤复用；旧实现只在 `login_sms_init` 用 `meta.phone_number="+86 …"` 申请一次，再复用于 verification + signin，signin 必报 `captcha_invalid: meta.username expect … but got map[phone_number:+86 …]`，路由未捕获 `HTTPError` → 前端「填验证码后点验证 500」。现在 `submit_sms()` 在 signin 前用 `{"username": 纯数字}` 单独换新 token（失败回退旧 token）。

实测矩阵已排除：`meta` 用 `{}` / `phone_number` / `VERIFICATION_PHONE` 都会被拒；`+86` 或纯数字均可，只要 key 是 `username`。`sms/send` 对真实手机号返回 200，说明发码步骤本身没问题。

**实现位置**：这四项逻辑放在新文件 `app/extensions/adapters/guangya_login_support.py`，`guangya_adapter.py` 只留薄委托（`init` / `start_sms_login` / `submit_sms` / `captcha_init` / `_extract_items_strict`）。原因是 `structure_ratchet_baseline.json` 把该文件冻结在 1681 行（只许降不许增），直接加实现会被 `GROWN_OVERSIZED_FILE` 拦下。顺带把 3 处重复的列表键元组收成 `_ITEM_KEYS` 常量，文件从 1681 行降到 1668 行。

---

### 验证（本条目全量）

```
$ for v in "" redirect REDIRECT " redirect " bogus proxy; do DL2_GUANGYA_TRANSPORT="$v" python -c '...'; done
''           -> guangya: proxy    | 189/115/139/123/aliyun:redirect, quark/uc:proxy
'redirect'   -> guangya: redirect | 其余同上
'REDIRECT'   -> guangya: redirect | 其余同上
' redirect ' -> guangya: redirect | 其余同上
'bogus'      -> guangya: proxy    | 其余同上
'proxy'      -> guangya: proxy    | 其余同上

LINE_ENDINGS_OK (checked=1032 files, violations=0)
F823_F821_STATIC_CHECK_OK (backend/app)
ERROR_CATALOG_OK (used=374, catalog=433, missing=0)
ARCHITECTURE_BOUNDS_OK (eager_grpc=0, core_import_service=0, shell_import_core=0, cython_unsafe_async=0, service_import_api=0, route_raw_thread=0, route_raw_session=0)
SWALLOW_BASELINE_OK (baseline=0, current=0, new=0)
STRUCTURE_RATCHET_OK (oversized_functions=99/117, oversized_files=38/38, fat_route_db_calls=0/0)
MEDIA_PERMISSIONS_OK (files=0644, dirs=0755, idempotent, symlink-safe, data=0700/0600)
```

`check_cross_module_calls.py` 报 62 issues，与本条目无关：在干净 `main` 上 `git stash -u` 后复跑同样 62 issues（其中 15 条是 `services/playback_sync.py` 引用 OSS 私有模块 `dl2_redirect` / `uds_control_service` / `edge_gateway` / `dl2_playback_probe` / `dl2_redirect_parts.router`，开源外壳里本就不存在）。未顺手改。

---

## [v3.0.0] - 2026-12-12（v3.0.0 正式公开发布：Go 单二进制原生数据面 + 同盘多账号主/子号分流 + `media_parser/` 统一解析 + PB 级 DB Manifest + 全站 UX 第一公里闭环与 6 项真机收口打磨）

> **数据库迁移**：包含 `v2.63.0` → `v3.0.0` 期间全部双库幂等迁移（单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 对齐 **`v3.0.0`** / **`523`** 条路径零漂移；Open-Core 架构为 **Go 单二进制原生数据面 `cloudautostrm-dataplane` + 37 个纯服务/核心 Cython 模块（0 路由 Cython）+ 开源控制面**，`NO_SHELL_IMPORT_CORE=0`、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套 8 道静态/吞错/错误码/跨模块/结构棘轮/换行/OSS 门禁全 **`0`**〔`fat_route_db_calls=0/0`、`oversized_functions=113/117`、`oversized_files=38/38`〕；Go 12/12 包 `-race` + `goleak` 全绿；全量 219 个后端隔离库套件 `0 failed`；前端 `vue-tsc` + 全量 Vitest + `vite build` 全绿；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.0.0-r6`）。
>
> ### 核心版本亮点（汇总 `v2.63.0` → `v3.0.0` 完整演进）
>
> 1. **Go 单二进制原生数据面 & 单 Python UDS 控制面（`:5115`/`:8097`/`/dav/`）**：
>    - 全新 12 包净室 Go 单二进制 `cloudautostrm-dataplane` 原生承载 `:5115` 入口网关、`/dl2/` 真 302 与 8 MiB 流代、多端口 `:8097` Emby/Jellyfin 透明反代与只读 `/dav/` WebDAV，官方完整镜像彻底退场 Nginx 与 `:8001` 播放子进程，经双向 UDS 与单 Python 控制面 `<10ms` 协同并精准拆分首包延迟（TTFB）与流传输时长；
>    - 归并原 `dl302.db` 3 张 CAS 表至主库（Wave 2 分块回填 0-diff 原子切主），4 大巨石服务全面拆薄 `<800L`，解锁 UC TV 真 302 与多码率，新增 `ManagedJobRegistry` 与全仓路由直查 DB 归零棘轮（`0/0`）。
> 2. **同网盘多账号主/子号分流 & 零流量播放副本池**：
>    - 落地 `standalone` / `master` / `sub_player` 角色体系与三态主号保护策略（`master_fallback_only` / `master_storage_only` / `master_active`）、单事务原子主子号升格、`client_ip`/`device_id` 会话粘性与天翼 189 家庭云零拷贝；
>    - 新增 `playback_replica/` 零流量秒传、单文件加密分享 JIT 转存、下集预热与配额安全 LRU 自净，支持 115 分批镜像与全 10 盘协议/续期锁/代理稳定化。
> 3. **统一无状态影视解析引擎 `media_parser/` & 智能识别增强**：
>    - 收口 15 套解析逻辑与 20 份扩展名清单至纯无状态 `media_parser/`，实现 5 级确定性定季与 `dir_path` 全链透传（万级语料 Shadow Parity P99 < 1ms）；
>    - 落地自动累计集号偏移 6+1 刚性门控、TMDB 剧集组（Episode Groups）绑定、多版本/`CD1-CD2`/`{edition-...}` 保真、`BDMV`/`VIDEO_TS`/`.iso` 原子保护、低分 AI 兜底二次实证、复合/双语字幕同步与全盘监控并发线程安全快照。
> 4. **PB 级大库 DB Manifest、缓存调度与高危防护矩阵**：
>    - `strm_manifest_entries` 与 `drama_episode_progress_index` 双库底座配合 16B `WITHOUT ROWID` 流式写盘（峰值 RAM `<80 MB`、无变更 0 写 DB）、单账号 4 级缓存调度器与 24/24 `StorageMutationEvent` 变动总线；
>    - 落地 10 盘受保护根与安全回收矩阵（`delete_protection.py`）、Emby + 神医助手 `deep.delete` 三端回收站联动、SQL 化整理记录分页与整部作品全量查询、冗余区三态幽灵销账与手动整理 `partial` 批次续跑回滚；
>    - 追剧全面支持零链接动态搜源、三态频道信用分、115 磁力离线闭环方案 A 与同名洗版保 Emby 已看进度，支持 OpenList 只读逃生舱与可选非 `root` `PUID/PGID`。
> 5. **全站 UX 第一公里闭环、单盘→多盘渐进式统一与防黑话护栏**：
>    - 全站 54+ 处业务弹窗统一居中毛玻璃 `<BaseModal>`，新增 `<CronPresetInput>`、单用户单行 UI 偏好、O(1) 抽样测速探针、顶栏 Omnibox 混合搜索、`useDriveTopologyMode` 单盘→多盘渐进式界面自适应、双栏平衡重排的 `Dl302RoutingPanel`、iOS Safari 顶栏根治与 L1 文案卫生护栏。
> 6. **正式版收口 6 项真机体验打磨与安全加固**：
>    - **监控整理「冲突策略 ↔ 洗版去重」彻底合流单一入口**：`monitor_organize/runner.py` 在 `conflict_policy == "upgrade"` 时自动以 `keep_best` 联动同批择优，并修复 `_dedupe_same_target_paths` 误将已标 `action="redundant"` 的低质淘汰副本与优胜高画质版本互比的问题；`OrganizeTasksSection.vue` 彻底合并「冲突策略」与「洗版去重」为单一「冲突与洗版策略」下拉（重排双列布局零留白），选中「智能洗版」自动联动同批择优并展开洗版规则与冗余区设置；
>    - **追剧自动洗版 ↔ 监控整理联动体检与一键升级**：新增共享检测 `lib/washLinkage.ts`，在 `DramaQualityPolicyPanel.vue` 与 `OrganizeTasksSection.vue` 双端检测全局洗版已开启但监控目录仍为 `skip`/`redundant` 的任务（严格放过 `coexist`/`replace`/`upgrade`），提供「一键升级为智能洗版」（完整保留存量冗余配置并保底非空根目录），并对含 `{resolution}`/`{quality}`/`{video_codec}`/`{codec}` 的洗版模板展示温和提示；
>    - **整理记录「待确认」直达校对确认**：`OrganizeRecordsPage.vue` 挂载 `<OrganizeRunDrawer>`，在「按作品」卡片与「单条」桌面/移动菜单上为监控来源待确认项直出香槟金「去校对确认」按钮，关闭或保存后自动刷新总账；
>    - **STRM 控制卡减法与第一公里防呆**：彻底移除 `StrmControlCard.vue` 中冗余的「局部刷库」与「包含 CAS 文件目录」开关（保留后端字段与存量值兼容，内置目录级局部刷库常驻展示，「进阶联动选项」精简为「CAS 源优先级」）；首次未配目录/前缀时自动展开配置卡一次，新增「填入当前地址」快捷按钮；点击「全量同步 / 增量同步 / 按本地缓存快速重写」前强制拦截未填或未保存的目录/前缀（自动展开并聚焦缺失输入框），并在局域网/公网访问却填写 `localhost`/`127.0.0.1` 前缀时给出友好提醒；
>    - **Go `:8097` 反代脱敏扩面**：`core-go/internal/revproxy/handler.go` 扩展拦截顶层 `/Items`、`/Shows/NextUp`、`/Users/{uid}/Items/(Resume|Latest)` 与省略 `Fields` 的 `/Users/{uid}/Items` 列表接口，全面剥离响应中的内网 `/dl2/` IP 与 `?token=`/`&sig=` 凭据并补齐 Go `-race` 单测；
>    - **实机高频防误判与静音加固（音轨声道保护 + 0 入库禁整库刷库 + 待确认防刷屏/防重烧 AI/自动核销 + `dl2` Facade 透传）**：`media_parser/_video_markers.py` 保护全部音轨声道后缀（`DDP 5.1` / `DD+5.1` / `TrueHD 7.1` / `AAC 2.1` / `5.1ch` 等）不再被误解析为综艺日期导致电影卡死待确认；`media_post/pipeline.py` 在 0 入库且 0 冗余迁移时强制跳过 STRM 扫描、NFO 写入与 Emby 刷新（杜绝回退 `paths=None` 触发整库刷库）；`media_post/notify.py` 与 `notifications/sender.py` 为纯待确认项启用独立模板 `organize_needs_confirm`（告别「已整理入库 · 共 0 个文件」）及定时轮询同指纹 6 小时内存 + 跨重启 DB 冷却防刷屏；`monitor_organize/runner.py` 与 `organize_records_query.py` 定时轮询对未变化待确认项免重调 AI，并在重复待确认或成功入库时自动核销更早轮次的重复待确认行（同时查询层自动过滤已入库 `MonitorFileRecord` 的陈旧待确认行，彻底根治单文件累积数十条待确认与体积虚胖）；`dl2_redirect_parts/*` 全链路补齐 `_resolve_dl2_facade` 与 `_is_hop_method_patched`，保障无代理 Linux CI 真实 DNS 下零穿透；`DocsPage.vue` 增补「同盘主/子号分流 × CAS 跨盘灾备 3 级嵌套播放优先级」说明并清理已移除的「包含 CAS 文件目录」参数行与内部旧版本号标签；`setup.py` 修复新装空库在 Alembic 预置占位行下 `_init_fresh_dl302_defaults` 提前返回导致默认落入旧版「跨盘自动」的缺陷（确保全新安装默认即为「按账号分目录（推荐）」并自动生成 `Dl2UrlToken`）；`SetupPage.vue` 补全首次引导单行 4 步进度条、Step 2 一次配齐「媒体库根目录 + 默认转存目录 + 已有大库/全新空库分流 + STRM 前缀与输出目录」及 Step 4 一键发起首次 STRM 全量同步；`ResourceSearchDialog.vue` 与 `MediaDiscover.vue` 在无可用搜索源时新增「去配置搜索源 →」一键直达按钮，`ResourceSearchSection.vue` 明确标注 `网络搜索 (net)` 为第三方公共聚合接口并在启用时提示其 3–5 秒延迟与结果偏杂风险；`SetupPage.vue` 与 `DriveAccountSheet.vue` 对新建 115 主账号默认预选「标准定时增量（每 5 分钟）」监听 115 App 站外操作（严格跳过存量老账号、`sub_player` 播放子号与纯开放平台无 Cookie 账号，并在折叠头直出当前监听模式与站内 0 秒同步分工说明）；`internal_hook.py` / `cache_freshness_coordinator.py` / `media_refresh.py` / `sidecar_mirror.py` / `main.py` / `tests/conftest.py` 补全进程内停机哨兵对称复位，杜绝跨分片顺序污染。

---

## [v3.3.2] - 2026-12-11（全站 UX 打磨与第一公里闭环 + 单盘到多盘渐进式统一体验 + STRM/302/媒体库高 ROI 减法与双栏平衡重排）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.3.2`** / **`523`** 条路径零漂移〔新增 `GET/PATCH /api/system-settings/ui-preferences` 与 `GET /api/dl2/probe/sample-strm`，零路由直查 DB〕；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、37 Cython 服务/核心模块 + Go 单二进制原生数据面、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套 8 道静态/吞错/错误码/跨模块/结构棘轮/换行/OSS 门禁全 **`0`**〔`fat_route_db_calls=0/0`、`oversized_functions=113/117`、`oversized_files=38/38`〕；登记不变量 **`UX-INV-1` ~ `UX-INV-5`** 与 **`UNI-INV-1` ~ `UNI-INV-4`**；新增零 Mock 隔离库套件 `test_v3320_ux_and_unified_drive.py` 与前端 Vitest 矩阵 `v332UxAndTopology.spec.ts`；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.3.2-r2`）。
>
> 1. **后端薄服务与 API 契约（`user_ui_preferences.py` + `sample_strm.py` + `system_overview.py` + `drive_account_roles.py` + `playback_sync.py`）**：
>    - 新增单用户单行 `GET/PATCH /api/system-settings/ui-preferences`（`user_ui_preferences:{uid}`，`GET` 纯只读零 `INSERT`/零写锁，`PATCH` 强白名单 `extra="forbid"` + `<= 8,192 B` UTF-8 限额 + `begin_nested()` 并发重试，任意登录用户自隔离读写，删用户自动联动清理，不入声明式备份白名单并登记 `INV-27`）；
>    - 新增 O(1) 只读 `GET /api/dl2/probe/sample-strm`（短会话查 `strm_manifest_entries LIMIT 8` + `Path.resolve()` + `is_path_within` + `is_file()` 跳过幽灵行，兜底 `iter_safe_strm_files` 最多扫 64 条，0 `planned_tree` / 0 后台任务，空库返 `empty: true`）；
>    - `/api/system/overview` 补齐 `onboarding.webdav_ready`、`tasks_banned_count`（`Text` 非空 SQL）与 `organize_needs_confirm_count`（与 `organize_records_query.py` 全表 SQL 100% 同源）；
>    - `POST /api/drive-accounts` 新增单事务原子升格参数 `promote_master_account_id`（`standalone -> master` + 强制覆写 `master_playback_policy="master_fallback_only"` + 保留原号 `id`/`name`/目录零 STRM 抖动 + 创建 `sub_player`，任一步失败 `begin_nested()` 整笔回滚）；`POST /api/drive-accounts/preview-browse` 改短会话 `require_permissions_scoped`；`probe_drive_account` 成功时经白名单桥接 `playback_sync.clear_account_error_cooldown_on_probe_ok` 真清短期错误冷却且不动日配额上限；
>    - `strm_auto_refresh_media` 出厂默认改为 `True`（仍 100% 尊重显式关闭态）；未设 `ENABLE_LIBRARY_HEALTH_PLUGIN=1` 时调度与日历双路径静音 `library_health_weekly`，自检 `data.library_health` 跳转指向 `/settings?section=media_library&sub=dedup`。
> 2. **前端第一公里闭环、Omnibox 混合搜索、异常一步自愈与高 ROI 减法（`SetupPage` / `HomePage` / `Dl2PlaybackProbeCard` / `Header` / `TasksPage` / `DriveAccountsSection` / `StrmControlCard` / `MediaLibrarySettingsSection` / `DocsPage`）**：
>    - `SetupPage` 扫码确认后先落库实号 + 静默探活，再原地展开影视目录选择（居中 `<BaseModal>` 仅写 `default_library_root`，拦截中转/宿主机路径，UC TV 模式优雅降级手填）；
>    - 首页 5 步引导升级第 4 步 Emby/WebDAV 双路线胶囊与第 5 步一键抽样测速闭环（`?focus=probe` 滚入 + 2s 香槟金高亮 + 空库双 CTA + 探针通过持久化 `onboarding_probe_passed`）；健康彩带接入失效追剧与待确认整理直达，剥离未探测态，异常网盘卡片提供白话恢复条（日配额耗尽禁渲染假恢复按钮）；移动端 `<768px` 右下角 FAB 减负并在页头常驻自定义入口防锁死；
>    - 抽离 `quickCommands.ts` 合并全局命令单一真相源；`Header.vue` 顶栏 Omnibox 实现 `TASK_READ` 守卫懒查询、`activeIndex=-1`、IME `isComposing` 守卫与切路由自动收起；
>    - `StrmControlCard` 精简为「内置目录级局部刷库」状态行并彻底移除重复的 115 外部实时删源大开关块与冗余请求；`MediaLibrarySettingsSection` 与 `DocsPage` 摘除已移交插件化的库健康周报入口与旧手册段落。
> 3. **单盘 → 多盘渐进式统一体验、`Dl302RoutingPanel` 双栏平衡重排与 L1 文案卫生护栏（`useDriveTopologyMode` / `Dl302RoutingPanel` / `ShareAndAccountSection` / `Dl302CasPanel` / `OrganizeRecordsPage` / `SecondDriveIntentWizard` / `SecondDriveNextStepModal`）**：
>    - 新增 `useDriveTopologyMode`（含 `isReady` 防闪屏）；`Dl302RoutingPanel` 顶部新增可折叠「我是哪种播放场景？」三卡速查条，删除 8 盘 `/dl2/` 勾选网格改为只读已接入徽章条 + 旧版未全选恢复条，将 `/dl2/` 安全 Token 挪入左栏卡 A 底部平衡高度且防单盘藏死，123 传输策略无 123 账号时温和折叠，右栏单盘默认态收拢为极速直连摘要卡（任一非默认配置自动展开），`<Dl2PlaybackProbeCard>` 100% 独立常驻不折，路由表全部中文盘名；
>    - `ShareAndAccountSection` 保持卡片 1 常驻、卡片 2 单盘折叠防藏死（完整沿用 `SavepathAutoMeta` 守 `INV-08`）；新增 `<SecondDriveIntentWizard>` 与 `<SecondDriveNextStepModal>` 居中弹窗覆盖同盘原子升格与跨盘主力/灾备引导；升级 `jargonAndHygieneGuard.spec.ts` 全源码封杀口语禁用词与路由表裸枚举键。
> 4. **上线前红队 CI 阻断闭环与真机实测热修（`v3.3.2-fix1`）**：
>    - **全盘监控整理并发线程安全根治**：`monitor_organize/classify.py` 新增不可变 `CategoryRuleSnapshot` 值对象使 `load_rules()` 返回零 ORM Session 引用快照，`planner.py` 在进 `ThreadPoolExecutor` 前亦防御性快照化 `config.rules_by_type`，彻底消除进度提交并发触发的 `DetachedInstanceError`；
>    - **混放根目录防误标 `疑似错配`**：`monitor_organize/runner.py::_compute_quality_flags` 透传 `source_dir_path`，顶层混放根目录平铺电影与剧集时跳过同目录占比错配规则，仅对作品子目录生效；
>    - **移动端弹窗折行、看板中文化、零链接自动选号展示与 SPA 切号偏好刷新**：`<BaseModal>` 头部在 `<sm` 窄屏下第一行固定全宽「标题 + 副标题 + 关闭按钮」、`#header-extra` 自动优雅折行到第二行（桌面端保持单行不变）；`OrganizeRunDrawer.vue` 触发来源与文件明细状态胶囊全量中文化；`TaskCard.vue` / `TaskListRow.vue` / `TasksPage.vue` 对零链接自动选号任务改为清爽展示 `自动选号 · 按全局网盘顺位匹配`（不再误显 `未知类型 / 未识别账号`）；`useUiPreferences.ts` 改为按 `syncedUserId` 跟踪用户，同标签页 SPA 切号自动重置并拉取新用户偏好；PWA `sw.js` 递增至 `cloudautostrm-shell-v3.3.2-r2`；
>    - **CI 与存量边界卫生**：`Dockerfile` / `Dockerfile.oss` 对齐 `ARG BUILD_TAG=v3.3.2`；`dl302_strm._truncate_component_utf8` 对齐伴生文件 `240B/216B` 主干早退对称阈值；`platform_migrate.py` 补齐 facade 动态代理透传并零泄漏清理；清理 `scheduler_calendar.py` 重复 `continue` 死代码并同步历史套件断言至 `v3.0+` / 523 路由 / 37 `.so` 基线。

---

## [v3.3.1] - 2026-12-11（高危删源防护矩阵 + 文件管理/整理记录/冗余区/回滚全栈打磨 + 开机空操作免干等 + 追剧零链接动态搜源/频道信用分/115 磁力闭环方案 A/同名洗版保 Emby 进度）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.3.1`** / **`521`** 条路径零漂移〔新增 `GET /api/organize-hub/records/work-items`，零路由直查 DB〕；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、37 Cython 服务/核心模块 + Go 单二进制原生数据面、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套 8 道静态/吞错/错误码/跨模块/结构棘轮/换行/OSS 门禁全 **`0`**〔含升级后的 `check_static_f823.py` 通用局部变量先读后写 AST 门禁、`fat_route_db_calls=0/0`、`oversized_functions=114/117`、`oversized_files=38/38`〕；登记不变量 **`INV-51` ~ `INV-55`**；新增 5 套零 Mock 隔离库回归套件 `test_v3310_delete_protection.py` / `test_v3310_file_manager_and_startup.py` / `test_v3310_organize_records.py` / `test_v3310_redundant_and_rollback.py` / `test_v3310_drama_search_115_loop.py` 与 4 套前端 Vitest 套件；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.3.1-r2`）。
>
> 1. **WP-A · 站内彻底删除高危防护、10 盘删除安全矩阵与 O(1) STRM 命中预检（`INV-51` & `INV-52` · `delete_protection.py` + `incremental_ops.py` + `core_client.py` + `drive_trash.py` + `ThoroughDeleteDialog.vue`）**：
>    - 新建 `services/delete_protection.py` 动态汇总云盘/本地受保护根（监控源/整理目标/STRM 输出/账号业务根/CAS/冗余根目录，支持 10 盘 `profile.root_fid` 含 `"/"` 拦截），在 `drive_trash.trash_drive_files` 入口与 `fids` 反解后双处复检（未命中缓存且无法反解路径的裸 `fid` 在存在受保护根时 Fail-Closed 拦截）；
>    - `dl302_strm_parts/incremental_ops.py` 新增 `preview_strm_hits_for_cloud_targets` 经 `core_client` 暴露，按 `StrmManifestEntry` 索引 O(1) 预估本地 `.strm` 清理数并遵循 `flat` 布局跨盘副本保护（`INV-45`）；
>    - 对齐 10 盘安全回收矩阵：`requires_permanent_confirm` / `will_soft_delete` 与 `allow_permanent_delete` 双端强一致（`cloud189` 展示 30 天 `/_回收` 软删、`guangya`/`xunlei` 勾选确认解锁不死锁）；`ThoroughDeleteDialog.vue` 补齐 `reqSeq` + `AbortController` + `onBeforeUnmount`、>50 项批量上限拦截与非空目录二次确认。
> 2. **WP-B1 · 文件管理 8 路由短会话、百度路径型重命名子树写穿与开机三波次空操作免干等（`profiles.py` + `file_manager.py` + `organize_hub_short_session.py` + `startup_sequencer.py` + `FileManagerPage.vue`）**：
>    - `123pan` 浏览风险级别调整为 `moderate`（15s 刷新 / 6s 搜索冷却）；消除 `file_manager.py` 4 处硬编码 `"0"` 根 `fid`；`rename_in_storage` 捕获新 `data.fid` 且在百度 `dir_id_mode=="path"` 重命名目录时同步写穿子孙 `full_path`/`fid`/`parent_fid` 前缀（`ESCAPE '\'`）；
>    - 文件管理与整理中心 8 条长 I/O 路由（含 `POST /manual-organize/apply` 同步分支）全部改走 `require_permissions_scoped` 三段式短会话；`media_sync_hooks.sync_after_storage_mutation` 支持 `db=None` 自开短事务；
>    - `startup_sequencer.py` 新增 `<1ms` 只读 `should_run` 预判（无待迁移/无断点续扫时直接 `skipped_noop` 免干等闹钟，真正等待错峰时诚实展示倒计时）；前端 `FileManagerPage.vue` 15s 刷新缓存耗时、可点击说明浮层、柔化风险文案、切源重置搜索并取消在途请求、写锁禁用多选写按钮并按 `stats.roots` 数组匹配冗余横幅。
> 3. **WP-B2 · 整理记录 SQL 化分页与整部作品全量查询（`organize_records_query.py` + `OrganizeRecordsPage.vue`）**：
>    - 新建纯只读 `services/organize_records_query.py`，采用 `func.coalesce(MonitorFileRecord.size, 0)` + 主键外连接防笛卡尔积翻倍、2 条索引 `GROUP BY` 保留全局未过滤分面 `counts`/`accounts`、上海零点转 UTC naive `today` 比较、`UNION ALL` 精确 `LIMIT/OFFSET` 分页与当前页切片惰性媒体名解析；
>    - 新增 `GET /api/organize-hub/records/work-items`（上限 500 条附 `total`/`truncated`）彻底消除整部重整截断在 8 条的问题；前端补齐「已跳过」状态筛选、10 盘标签映射及跨账号/本地混选批量重整拦截。
> 4. **WP-C · 冗余区三态幽灵销账、手动整理 `partial` 批次续跑回滚与刮削日志 `#9946` 修正（`INV-52` · `redundant.py` + `manual_rollback_helper.py` + `manual_organize_ops.py` + `strm_scrape/scraper.py` + `RedundantSection.vue` + `FileManagerPage.vue`）**：
>    - `purge_redundant_items` 云盘统一走 `drive_trash.trash_drive_files`、本地走 `Path.resolve()` + `is_path_within` + `unlink()`，`item_ids=[]` 保守返回 0 条，修复 `ok == (len(errors) == 0)` 与 `status` 推导；`cleanup_missing_ghosts` 直调 `adapter.ls_dir` 仅 `code==0` 确认消失才双写 `purged=True`+`purged_ghost=True`（429/超时绝不误销账）；`restore_redundant_item` 校验 `rename` 返回码并在 `move_files` 失败时回滚原名；`RedundantSection.vue` 补齐预览候选列表/总体积、分页、单/批量清理、幽灵台账清理与所属账号列；
>    - `manual_rollback_helper.py` 与 `manual_organize_ops.py` 双处解锁 `partial` 批次继续回滚并按单条回写 `rolled_back`/`rollback_error`，补 `origin_dir` 同名覆盖保护、百度路径 `fid` 重解析、`posixpath.dirname` 与 CAS 副本联动；`FileManagerPage.vue` 内联历史弹窗支持展开完整明细与「重试失败项」；
>    - 修正 NFO 刮削日志 `#9946`：部分成功记为 `partial`，写入真实 `duration_ms` 与 `failed_samples[:10]`。
> 5. **WP-D · 追剧零链接动态搜源、频道信用分、115 磁力闭环方案 A、同名洗版保 Emby 进度与表单卡片重塑（`INV-53` ~ `INV-55` · `drama_source_reputation.py` + `drama_magnet_fallback.py` + `resource_grouping.py` + `task_body_prep.py` + `task_transfer_plan.py` + `post_hooks.py` + `CreateTaskSheet` / `TaskCard`）**：
>    - 新建 `drama_source_reputation.py` 实现全局 `priority` 自动继承（排除 `sub_player`）与频道信用分（`<=128` 频道、key `<=48` 字/96B、写入前 LRU 淘汰至 UTF-8 `<=28,000 B` 严守 MySQL `TEXT` 64KiB 上限、三态归因仅对 `content_mismatch`/404 等确定性缺陷扣分、全降权保留 Top 3 半开试探，登记 `INV-27` / `backup_restore` 白名单）；
>    - `resource_grouping.py` 落地 115 闭环方案 A：`"magnet|"` vs `"share|"` 模态分桶隔离（绝不吞噬备选网盘分享链），桶内与跨桶统一按 `(priority, is_default_rank, acc_id, delivery_tier, -rank_score, eff_src_rank, idx)` 同构排序；
>    - 新建 `drama_magnet_fallback.py` 实现 115 磁力/RSS 离线兜底（Base32→40Hex BTIH 归一化、单剧在途上限 `=1`、`waiting_quality` 与画质策略门控、优先受监控 `recent_poll` 离线目录、自动透传 `ad_filter_enabled`、排除 `failed` 任务去重）；`task_body_prep.py` 落地 `dynamic_search_each_run` 前置门控（已追平 0 外网请求秒过，软探测必持久化 `last_caught_up_probe_at`）；`POST /api/tasks/{id}/plan-transfer` 切短会话并支持零链接纯只读候选预演；修复 `update_task(shareurls=[])` 清空主备链与 `clone_existing_task` 剥离运行态字段；
>    - `post_hooks.py` + `orchestrator.py` + `transfer_runner.py` 落地同名/跨目录洗版保进度：按 `planned_target_name` 识别延迟碰撞同名洗版，跳过删除 `.strm` 保 Emby 已看进度、经 `DL2_DRIVE_SPECS` 短 `drive_key` 以 keyword-only 调用 `evict_playback_path_cache` 驱逐 Go/Python 直链缓存并触发定向元数据刷新（若后续延迟重命名失败则补删防坏链）；跨目录且 `_ingest_owner=="monitor"` 移交监控整理替换；
>    - 追剧弹窗置顶作品名 + TMDB 关联、物理分卡「智能搜源与画质策略」与「账号选择与保存路径」、0ms 渲染全局生效网盘顺位胶囊、移除新建主视图多源大表、底部折叠单条固定分享链接，卡片与行视图动态搜源任务展示清晰状态胶囊并向零链接任务开放「转存预演」。
> 6. **上线前红队对抗热修闭环（`v3.3.1-fix1`）**：
>    - 修复 `drama_share_autoupdate.resolve_drama_shareurl_update` 局部变量 `task_media_type` 赋值晚于读取导致的 `UnboundLocalError`，并将通用函数体内局部变量先读后写 AST 静态扫描下沉至 `check_static_f823.py`（L1 0 误报）及零 Mock 动态搜源闭环回归（L3）；
>    - 修复 `services/tasks.py::update_task(shareurls=[])` 误写 `shareurl_ban = False` 落库 `'0'` 触发假封禁的问题（改为 `None` 并清空 `startfid = None`）；
>    - 修复第 3 档 `mode="thorough"` 对云盘目标二次调用 `rglob("*.strm")` 击穿 `flat` 跨盘共存副本保活与云删失败误删的问题（云盘彻底归口 `apply_instant_cloud_delete_strm_sync`，本地仅对成功项走 `is_cloudautostrm_owned_strm_url()` 保护清理）；
>    - 加固 `rename` 返回码校验阻断失败写穿污染缓存，并将 7 条短会话长 I/O 入口（云端搜索、文件/记录删除、手动整理同步、回滚、手动刮削、`plan-transfer`）拆为真三段式短会话（外网/网盘/TMDB I/O 期间 SQLAlchemy `active_conns == 0`）；
>    - 补齐 `drama_magnet_fallback` 与 `resource_search` 过滤 `sub_player` 只读子号（`INV-38`）、`backup_restore` 导入接入 `drama_source_reputation` 清洗裁剪、`organize_records._resolve_records_by_ids` O(1) 主键反查以及 `RedundantSection.vue` 无回收站网盘二次确认勾选透传 `allow_permanent_delete`。

---

## [v3.3.0] - 2026-12-11（全链路核心体验与 PB 级工程化大跃迁：资源搜源 5 项增强 + 影视识别 7 项增强 + Emby/神医 `deep.delete` 三端回收站 + 1 PB STRM 流式写盘 + 独立同步删源自动发现 + 监控策略重构与 3 项 Bug 根治 + 网盘账号交互/夸克 UC TV 扫码恢复/子栏防重影/流代拆时 + OpenList 逃生舱 UI & Go `:8097` 详情页脱敏）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.3.0`** / **`520`** 条路径零漂移〔新增 `GET /api/media-organize/tmdb/tv/{tmdb_id}/episode-groups` 与 `POST /api/openlist/test-escape-hatch`，零路由直查 DB〕；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、37 Cython 服务/核心模块 + Go 单二进制原生数据面、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套 8 道静态/吞错/错误码/跨模块/结构棘轮/换行/OSS 门禁全 **`0`**〔`fat_route_db_calls=0/0`、`oversized_functions=116/117`、`oversized_files=38/38`〕；新增错误码 `INVALID_EMBY_WEBHOOK_CONFIG`、`OPENLIST_CROSS_ORIGIN_TOKEN_REQUIRED`；登记不变量 **`INV-46` ~ `INV-50`**；新增零 Mock 隔离库回归套件 `test_v3300_search_dedup_and_recognition.py` / `test_v3300_emby_deep_delete_and_strm_1pb.py` / `test_v3300_monitor_strategies_and_openlist.py` / `test_v3300_drama_run_once_live_fix.py`、Go `-race` 单测与前端 Vitest 套件；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.3.0-r2`）。
>
> 1. **WP-1 · 追剧弹窗三来源去重 + 资源站搜索 5 项增强（`INV-46` · `services/resource_share_identity.py` + `ShareAndAccountSection.vue` + `ResourceSearchDialog.vue`）**：
>    - 清理 `ShareAndAccountSection.vue` 冗余三格引导条并全量改用 `getDriveTypeLabel()` 中文展示；
>    - 落地保留非根子目录 `fid` 的规范分享身份去重 `(drive_type, share_code, subdir_fid)`（优先留带提取码 URL、不同提取码不误并）；画质 × 集数覆盖 × 时效透明综合排序 `rank_score`（修复 `resource_grouping.py` 与前端排序覆盖）；聚影单请求本地 TMDB 提权（省 50% 配额）& RE0 TMDB 透传；`drama_share_autoupdate.py` 严格拆离季感知 `search_queries` 与原名 `match_names`；前端 `ResourceSearchDialog.vue` 仅首轮自动预验 Top 8 并区分 `verifying` / `verified` / `unverified` 静态徽章。
> 2. **WP-2 · 影视文件识别引擎 7 项增强（`INV-47` · `media_parser/_edition_and_disc.py` + `monitor_organize/{episode_groups,identify_enhancements}.py` + `api/routes/tmdb_episode_groups.py` + `IdentifyWordsSection.vue`）**：
>    - 自动累计集号偏移（硬守无文件名显式 `Sxx`、`dir_max > target_season.episode_count` 与历史 `applied` 冲突 6+1 刚性门控）+ 实装 TMDB Episode Group 6h/24h 缓存、薄路由与识别词 UI 绑定；
>    - 多版本/`CD1-CD2`/`{edition-...}` 保留与防误洗版（不覆写 `media_tags["edition"]`、消除 `CD1` 双拼、保护 *The Final Cut* 主标题）；`BDMV`/`VIDEO_TS`/`.iso` 本地+云盘原子保护；`86`/`24` 白名单 + 8-hex CRC32 剥离（保 `20YYMMDD` 日期）+ `Ver1.1a` 护栏；
>    - 低分 `tmdb_score < 0.70` 副本 AI 兜底 + TMDB 可用时二次实证硬锁（不破坏 `use_tmdb=False` 纯 AI 模式）；`tvshow.nfo` 安全上溯一层 + `.ignore`/`.nomedia` 零额外 API 请求整棵跳过；`{season_episode}` 输出 `S01E01-E02`（保 `{episode}` 模板兼容）+ 复合/双语字幕 stem 同步防重名与跨集串号。
> 3. **WP-3 · Emby + 神医助手（`StrmAssistant`）`deep.delete` 三端回收站联动 + 站内 3 步指南与手册（`INV-48` · `services/emby_webhook_deep_delete.py` + `api/routes/inbound.py` + `EmbySyncAndDriftCard.vue` + `DocsPage.vue`）**：
>    - `POST /api/inbound/emby/{token}` 移除 `Depends(get_db)` 改为三段短会话异步执行，保留 `handle_emby_event` 同步签名兼容既有单测；
>    - 7 元 HMAC 锚点恒定时间验签 + `DriveAccountLsdirCache.full_path` 反查云盘绝对路径（未命中/篡改/多盘歧义一律 Fail-Closed）；固定传参 `require_safe_trash=True, permanent=False, confirm=(not dry_run), sync_strm_delete=False` 杜绝迅雷/光鸭物理强删与全量重建；线程锁原子去抖防并发双删；O(1) 单集三端清理并经 `playback_sync.evict_playback_path_cache` 非空断言驱逐 Go 直链缓存；配置硬化严格校验 `isinstance(v, bool)` 与 `path_mappings` 沙箱边界；前端新增 3 步配置指南、路径映射编辑与最近回调明细。
> 4. **WP-4 · 1 PB 级 STRM 全量同步 3 项高 ROI 写盘优化（`INV-49` · `dl302_strm_parts/{seen_index,streaming_writer,manifest_store}.py`）**：
>    - DB Manifest 模式启用临时 16B `WITHOUT ROWID` SQLite `_StreamingSeenIndex`（峰值 RAM `<80 MB`，兼跨 chunk 去重，`finally` 无条件销毁临时目录）；
>    - Phase A 按批点查 `get_manifest_url_hashes_by_hash`，无变更条目 0 写 DB、`dry_run=True` 全程 0 写 DB；Phase B 5,000 行游标分页同步清扫磁盘已删幽灵 DB 清单行，精确维护 `stats["generated_files"]` 语义守恒；万级大库（`>=10,000` 或 `scan_disk_orphans=False`）跳过例行全盘 `os.scandir`（小库 100% 保持 `STAGING-B2`）；保留 `.strmtmp.<12hex>` + `os.replace` 100% 原子写盘，新文件省去前置冗余 `os.lstat`。
> 5. **WP-5 · 独立「同步后删除源文件」同步任务防追剧重复转存自动发现（`INV-46` · `library_episode_dedup_targets.py` + 全 6 处调用点）**：
>    - 无条件运行 Stage 3 按 `/` 段边界（含根 `"/"` 防 `"//"`）自动发现并去重合并已启用且开启 `delete_source_after_sync` 的非 `local`/`openlist` 同步任务，自动启用目标盘 `lsdir_cache` + `SyncFileSnapshot` + 本地目录三重判重。
> 6. **WP-6 · 监控整理分网盘策略重构 + 3 项底层 Bug 根治（`INV-50` · `monitor_organize/{scanner,strategies,strategy_scanners,internal_hook,runner}.py` + `OrganizeTasksSection.vue`）**：
>    - 根治 `list_children` 对异常码/非 dict/缺 `data.list` Fail-Closed 抛错防误驱逐；云盘分支真实消费 `dirty_rel_dirs` 定向快扫（不因 `internal_hook` 退化全树 BFS）；`internal_hook`/`offline_complete` 豁免 `settle_scans`，外部事件复用 `internal_hook._TIMERS`/`shutdown_internal_hook` 承载 20s 延迟复检（`XXM_TESTING=1` 默认关闭守 `INV-44`）；
>    - 阿里 OpenAPI `openFile/search` 按 `parent_file_id` 定向查、百度 `listall` 时间水位早停（6h 全量对账拉全树）、115 专属「此目录含 115 离线下载」复选框；前端下拉收口 2 项（兼容存量 7 枚举回显）并彻底清理误导「倒序轮询」文案改称「站内直推 + 定时兜底」。
> 7. **WP-7 · 网盘账号交互升级 + 全部 4 项实机顺手修（`DriveAccountSheet.vue` + `alibaba_web_tv_base.py` + `SettingsSubRail.vue` + `PlaybackTelemetryTab.vue` + `DocsPage.vue`）**：
>    - 新建与编辑态均将「默认业务目录」置顶于「高级：自定义扫盘与 STRM 路径」正上方，编辑态已配凭据默认折叠，统一 4 级字号，明确区分「转存与主备顺序（越小越先）」与「302 播放分流权重（越大越多，填 0 = 不主动播）」（`master_storage_only` 自动灰置禁用权重）并内嵌 3 个典型配法案例卡（全仓清除口语词）；
>    - **恢复夸克 / UC「TV 扫码获取令牌」双通道切换**（在 `AlibabaWebTvBase` 零净增扩展子类与路由，确认回写仅更新 TV 令牌绝不清空已有网页 Cookie）；
>    - **`SettingsSubRail.vue`** 将桌面端 `<nav>` 与 `#rail-footer`（「刷新配置」）合入同一 `lg:sticky lg:top-4` 滚动容器根治浮压重叠；
>    - **`PlaybackTelemetryTab.vue`** `proxy` 模式耗时拆分为 `首包 xxx ms · 传流 xx.xs`（302 模式保持单值 `xxx ms`）。
> 8. **WP-8 & WP-9 · OpenList 形态①前端逃生舱 UI & 探测接口 + Go `:8097` 详情页脱敏 & `Hijack()` & 配置值差驱逐（`INV-50`）**：
>    - 新增 `POST /api/openlist/test-escape-hatch`（强制 `TASK_WRITE`、零 `Depends(get_db)`、跨源禁复用库内旧 Token、SSRF + 10s 超时 + 脱敏响应）及 `OpenListSection.vue` 可视化映射编辑器与最小只读子账号指引；
>    - `dl302_settings.py` 委托 `playback_sync.sync_dl302_config_change` 按实际键值变化精准驱逐 Go `LinkCache`（补齐 `intranet_cidrs`、`dl2_strm_drives`、`uc_*`）与 `<10ms` 推送 `block_download_endpoints`/`strm_first_play_guard` 快照；
>    - Go 数据面 `core-go/internal/gateway/gateway.go` 补齐 `ttfbResponseWriter.Hijack()` 支持 101 WebSocket 升级；`core-go/internal/revproxy/handler.go` 拦截 `/Users/{uid}/Items/{id}`、`/Items/{id}`、`/Shows/{id}/Episodes` 及带 `Fields` 列表响应（含 `/Users/{uid}/Items/Latest` 顶层 JSON 数组），对 `/dl2/` URL 的 `MediaSources[].Path`/`Item.Path` 脱敏内网 IP 与 `?token=`/`&sig=`（不触碰本地 `/media/` 路径）。
> 9. **v3.3.0 红队复审与实机热修（9 项全量收口）**：
>    - **Emby `deep.delete` 双通道归并 & 纯通道 A 反查（`INV-48`）**：`emby_webhook_deep_delete.py` 进入去抖前先在单次事件内按 `(account_id, fid or cloud_full_path)` 归并通道 A（`/dl2/` URL）与通道 B（本地 `.strm`）杜绝同事件自去抖漏删，并为纯通道 A 补齐 `StrmManifestEntry`/`StrmScrapeItem`/`strm_root` O(1) 沙箱反查清理；
>    - **累计集号历史冲突门控接线 & 24 集整季折算（`INV-47`）**：`identify.py` 与 `planner.py` 全链路透传 `source_id`/`current_fid` 且 `need_confirm` 尊重冲突门控，放宽 `siblings_by_dir` 上限至 256（AI 兜底处仍切片 `[:5]`），同时透传 `read_tmdbid_from_local_nfo(..., root_boundary=path_hint)`；
>    - **剪辑版分隔符 & 多级子目录去重 & 直链缓存驱逐 & 备份导入校验**：`_edition_and_disc.py` 支持 `.`/`_`/`-` 词间分隔剪辑版（保 *The Final Cut* 保护）；`resource_share_identity.py` 支持多级 `/list/share/...` 末级段提取并剥离夸克/UC `<fid>-<目录名>` 后缀；`_MemoryTTLCache.evict_path` 对齐 `playback_sync.evict_playback_path_cache` 实降 Python `dl2_link_cache` 与负缓存；`backup_restore.py` 导入 `emby_webhook` 对齐传入 `strm_root` 边界校验；
>    - **追剧运行一次 `NoneType.execute` 根治 & SSE 失败态 & 预览弹窗层级**：`DatabaseAccountManager(..., no_login=True)` 短会话纯读脱钩，修复 `TaskExecutor(None)` 运行一次与执行全部追剧任务崩溃；`StreamLogDialog.vue` 正确将 `done` 事件中 `status=failed/error` 或 `ok=false` 标为红色失败态；`SharePreviewDialog.vue` 映射静态 `z-[110]`/`z-[100]`/`z-[90]` 并在 `CreateTaskSheet.vue` 主预览传 `:z-index="110"` 防弹窗被遮挡。

---

## [v3.2.2] - 2026-12-11（播放质量与遥测全链路精准修复 + 302 路由/加速真实指标与即时缓存失效 + CAS 秒传「网盘账号」统一响应式网格重构）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.2.2`** / **`518`** 条路径零漂移；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、37 Cython 服务/核心模块 + Go 单二进制原生数据面、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套 8 道静态/吞错/错误码/跨模块/结构棘轮/换行门禁全 **`0`**；新增 Go `-race` 遥测拆时与 `head_cache` 单测、后端隔离库回归 `tests/test_v322_playback_telemetry_and_dl302.py` 与前端 Vitest 套件 `PlaybackQualityTab.spec.ts` / `Dl302CasPanel.spec.ts`；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.2.2`）。
>
> 1. **播放质量与遥测全链路 4 项精准修复（Go 数据面 + Python 控制面 + 前端看板）**：
>    - **Go 数据面拆清首包延迟（TTFB）与流传输时长并上报转码标记（`core-go/internal/{config/snapshot,stream/proxy,gateway/gateway,revproxy/handler,webdav/handler,cache/head_cache,uds/admin_server}.go`）**：`OutcomeReport` 新增向后兼容字段 `resolve_ms` / `ttfb_ms` / `stream_ms` / `is_streaming_link`；`stream.StreamRequest` 新增 `OnFirstByte` 单次回调并在 `ServeStream` 全部响应分支首次 `WriteHeader` 前触发；`/dl2/`、`:8097` 反代与 `/dav/` WebDAV 精准拆分 `resolveMs`/`ttfbMs`/`streamMs`（302 分支记 `resolveMs = ttfbMs = totalMs, streamMs = 0`）并透传 `is_streaming_link`；`Gateway.ServeHTTP` 通过 `ttfbResponseWriter`（兼容 `Flusher`/`Unwrap`）及 `revproxy` 确保 `Metrics.ObserveLatencyMs` 仅观测首包延迟而非整段视频流时长；`HeadCache` 新增 `Has()` 与 `Stats()` 并接入 `/go-admin/v1/metrics` 返回 `head_cache` 实时计数；
>    - **控制面 Outcome 精准落库与账号延迟防污染（`services/{uds_control_service,playback_records}.py`）**：`OutcomeItemIn` 兼容接收新字段，`record_outcomes_payload()` 仅向 `dl2_account_router.record_outcome()` 传入 `resolve_ms`（缺省回退 `ttfb_ms`/`latency_ms`），彻底杜绝流传输时长污染账号延迟权重；`persist_dataplane_outcomes()` 精准落库 `link_ms`、`resolve_ms`、`stream_ms`、`total_ms` 并在 `is_streaming_link=True` 时记 `proxy_mode="hls_proxy"`/`"hls_302"`，恢复「转码播放占比」与「播放日志 → 平均换链」真实数值；`get_playback_quality_summary()` 改为最小列投影 + `.limit(50000)`，首包延迟优先取 `total_ms - stream_ms`；
>    - **修复 `PlaybackQualityTab.vue` 硬 Bug 与体验**：`<ResourceSearchDialog>` 改为 `v-model:visible="searchOpen"` 根治「去换链」弹窗无法关闭；改为单次 `fetchPlaybackQualitySummary` 请求并在前端本地派生 Top 20（切换「按错误 / 按慢响应」零重复扫库）；补齐 `reqSeq` + `AbortController` + `onBeforeUnmount` 竞态保护与 `min-w-[640px]` 防挤压；文案白话化为「平均起播耗时（首包延迟）」与「转码播放占比」；
>    - **同组播放日志与统计收口（`OperationLogsPage.vue` / `PlaybackTelemetryTab.vue`）**：更新侧栏 `playback` 副标题为「播放统计、播放会话日志与播放质量」；移除旧 Nginx 时代失效的「采集 302 日志」按钮（保留 `POST /api/playback/ingest` 向后兼容）并明确提示「Go 播放引擎实时自动记录」。
> 2. **302 路由与加速面板 4 项修复（Backend + Frontend）**：
>    - **真实 Go 数据面指标合并（`dl2_redirect_parts/route_handlers.py` / `dl2_playback_probe.py` / `uds_control_service.py`）**：`handle_dl2_stats()` 与 `build_internal_playback_stats_snapshot()` 合并 Go 数据面真实的 `link_cache_size`、`cache_hits`/`cache_misses`/`cache_hit_rate`、`p50_ms`/`p95_ms` 与 `head_cache`（`hits`/`misses`/`files`/`total_bytes`）至状态栏与片头缓存卡，彻底告别恒为 0 的旧 Python 缓存计数；
>    - **补齐策略变更即时缓存失效（`api/routes/dl302_settings.py`）**：`PATCH /api/dl302/config` 将 `pan123_transport`、`dl2_prefer_cached_account` 及全部 8 个夸克播放策略键纳入 `clear_dl2_cache` 判定集合，修改任意策略即刻驱逐 Go 直链缓存并 `<10ms` 推送最新快照；
>    - **清理摆设开关与文案/动态徽章打磨（`Dl302RoutingPanel.vue`）**：移除前端无后端读取逻辑的「自动均衡（历史兼容开关）」（保留后端字段兼容旧备份）；修正「复用片头缓存」笔误；123 云盘传输策略文案白话化并补充外网 `/dav/` WebDAV 需开启「允许服务端流代回退」提示；左上 8 盘卡片中 123 云盘模式徽章随 `pan123_transport` 实时动态联动；右侧主/子号下拉选项白话化为「按访问 IP 固定子号」「按播放器设备固定子号」「临时转存等待超时 (3–30 秒)」。
> 3. **CAS 秒传「网盘账号」统一响应式网格重构（`Dl302CasPanel.vue`）**：
>    - 标题与文案统一去「驱动」黑话改为「网盘账号」；`< 8` 账号取消按全部 7 盘循环输出空虚线占位框，改为仅对实际已绑定账号的网盘展示轻量筛选药丸，全部真实账号直接平铺在同一 `grid gap-4 md:grid-cols-2 xl:grid-cols-3` 响应式网格中，卡片头部清晰标识网盘类型标签与账号信息，未绑定支持网盘仅在底部以单行浅灰提示收尾并附快捷跳转按钮；同步将确认弹窗内的 `fast_compute` 原始参数名替换为白话「快速计算模式」。

---

## [v3.2.1] - 2026-12-11（全站人性化交互与白话打磨专项：新手引导/订阅/通知/网盘建号零阻力流程 + 302/反代/WebDAV/CAS/离线/追剧/健康/备份 9 大页面体验升级 + iOS Safari 顶栏根治 + 统一 `<CronPresetInput>` 与全站防黑话静态门禁）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.2.1`** / **`518`** 条路径〔新增 `POST /api/tmdb/test`、`POST /api/subscriptions/extended/create-task`、`POST /api/media-targets/probe-draft`、`POST /api/backup/upload`、`POST /api/dl302/cas/assets/batch-delete` 5 条受权接口，零路由直查 DB〕；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、37 Cython 服务/核心模块 + Go 原生数据面、`scripts/sync_public_oss.py --dry-run` `8/8` 全绿；全套静态/吞错/错误码/跨模块/结构棘轮门禁全 **`0`**〔`fat_route_db_calls=0/0`、`oversized_functions=117/117`、`oversized_files=38/38`〕；新增错误码 `BACKUP_UPLOAD_INVALID`、`BACKUP_UPLOAD_TOO_LARGE`、`CAS_BATCH_DELETE_INVALID`、`SUB_ITEM_TITLE_REQUIRED`、`SUB_SOURCE_INVALID`；新增零 Mock 隔离库回归套件 `tests/test_v3210_humanized_ux_apis.py` 与前端 Vitest 防黑话/剪贴板/链接护栏测试 `jargonAndHygieneGuard.spec.ts`；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.2.1`）。
>
> 1. **核心上手高频流程人性化（`SetupPage` / 订阅中心 / 通知中心 / 网盘建号）**：
>    - **初始化向导（`SetupPage.vue` + `SetupDriveAuthBox.vue`）**：网盘步骤直接复用预创建扫码/短信登录，手填原始 Cookie 与高级参数折叠进「手动填写 / 高级选项」；修复 `hasAnyConfigValue` 仅校验真实凭据键；新增可选 TMDB API Key 步骤（支持明/暗切换、v3/v4 格式提示、连通性测试与一键跳过）；
>    - **订阅中心（`CreateSubscriptionModal` / `EditSubscriptionModal` / `SubscriptionItemsPreviewModal` / `SubscriptionsHubPage`）**：新建订阅默认开启 `auto_create_task = true`；接入现有 `PATCH` 接口提供居中 `<BaseModal>` 编辑弹窗与卡片内快捷「自动建任务」开关；新增可点击「已匹配剧集预览」弹窗并打通豆瓣/关键词/RSS/TMDB 未建任务条目一键转为追剧任务；
>    - **通知中心（`NotificationsSection.vue`）**：首次完整保存任一通知渠道自动启用 `__channel_enabled[id] = true`；全部渠道弹窗补齐 `[保存并发送测试]`；企业微信 `+加入白名单` 点击后自动落库保存；修正弹窗内品牌自称 `CloudSaver` → `cloudautostrm`（保留对外部搜片引擎 CloudSaver / PanSou 的引用）；
>    - **网盘新建流（`DriveAccountSheet.vue`）**：重排为 **① 选网盘即自动出扫码/短信登录（手动 Cookie 折叠） → ② 默认目录 → ③ 角色与高级（同网盘已有账号时自动展开主/子号分流设置）**；选网盘与扫码确认自动生成唯一默认账号名，避免未填名称导致保存按钮静默置灰。
> 2. **302 / 反代 / WebDAV / CAS / 离线 / 追剧 / 健康 / 备份 & iOS 顶栏根治**：
>    - **播放加速、反代与未保存脏态守卫（`Dl302RoutingPanel` / `Dl302ReverseProxyPanel` / `useDl302State` / `useSettingsDirtyGuard` / `SettingsPage`）**：合并「播放加速与首播秒开」双保存按钮为统一保存并保护 `loadFirstPlayConfig` 在脏态不覆写未保存改动；反代保存按钮移入左侧主卡底栏，新增 `[从已配媒体服务器一键带入]` 下拉；将 `拦截原始下载（403）` 改名为白话 **`禁止客户端离线下载原片（防拖库）`** 并内联展示全盘适用说明，将路径偏移/例外旁路网段/容器路径映射折叠进「高级参数（通常留空）」；为设置页与 302 子标签增加 `onBeforeRouteLeave` 与切换脏态拦截提醒；
>    - **TMDB 连通性实测 & 媒体库草稿探测（`TmdbSection` / `MediaTargetDialog` / `POST /api/tmdb/test` / `POST /api/media-targets/probe-draft` / `media_post/drivers/safe_http.py`）**：`TmdbSection` 新增明/暗切换、v3/v4 提示与无锁短会话连通性测试；`MediaTargetDialog` 在新建与编辑两模式均支持草稿态 `[测试连接并拉取媒体库]`，媒体库全 4 驱动统一逐跳 `allow_redirects=False` SSRF 校验 + 跨源剥除认证头/Cookie（含飞牛 JS 发现同源过滤），严格零落库、跨源改 URL 禁止继承顶层及嵌套 `extra_config` 旧密钥、同源编辑自动保留存量嵌套凭据；
>    - **离线下载、追剧表单与 WebDAV（`OfflineTasksSection` / `useCreateTaskForm` / `PluginsAndAdvancedSection` / `Dl302WebDavPanel`）**：115 离线下载自动继承 `default_transfer_dir`，若未被已启用监控整理任务覆盖则黄条提示并提供「一键切换到已监控目录」，任务名可选（自动提取磁力 `dn=` 或文件名）且支持多行批量磁力提交，删除补二次确认；统一追剧创建/编辑 `isDirty` 关闭拦截并补充星期排班白话说明；WebDAV 自检前自动保存脏态表单，开启且 0 子账号时展示引导条，子账号卡片新增 `[复制 WebDAV 连接地址]`；
>    - **备份定时计划与本地 `.zip`/`.json` 上传下载（`OperationLogsPage` / `BackupScheduleCard` / `services/backup_upload.py` / `POST /api/backup/upload`）**：前端接入 `GET/PUT /api/backup/schedule` 定时自动备份计划卡；后端新增长 I/O 零 `get_db` 受权本地 `.zip` 备份快照上传接口（线程池落盘、严检 `.zip` 扩展名、`PK\x03\x04` 魔数、`<=50MB` 上限、分块流式核验真实解压体积、`manifest.json` `<=2MB` 与合法备份结构防炸弹/ZipSlip/软链、随机安全命名落盘并记审计日志，列表读取 `manifest.json` 同步加 2MB 有界保护）；配置导入/导出新增 `.json` 文件直接下载与文件选择导入自动预检；
>    - **STRM 生成方式清晰化与 `flat` 扁平合并增量护栏（`StrmControlCard` / `strmStrategyMeta.ts` / `dl302_strm_parts/flat_guard.py` / `incremental_ops.py` / `DocsPage.vue`）**：对非 `auto` 用户隐藏旧版「跨盘自动」仅展示「按账号分目录（推荐）」与「扁平合并」（存量 `auto` 老用户展示温和升级提醒，`/dl/auto/` 持续兼容），改为清晰换行说明框并在手册补白话对比表；修复 `flat` 增量引擎跨网盘同名副本删源保护（不限 `drive_type` 检查全部已启用其他账号，保留 `.strm` 并置 `needs_full_rebuild=True`）及低优账号写入不得篡位覆盖高优主力盘 `.strm`；
>    - **库健康一键修复与 CAS 资产运维增强（`LibraryHealthSection` / `StrmScrapeSection` / `Dl302CasAssetsCard` / `Dl302CasAutoCard` / `services/cas_asset_ops.py` / `api/routes/dl302_cas_batch.py`）**：库健康摘要与明细行补一键跳转修复链接（缺海报带 `dir_prefix` 直达刮削、重复影片直达去重、命名异常直达文件管理）；CAS 资产表新增多选勾选框 + `批量删除已选（N 条）`（预演 → `<BaseModal>` 确认 → 执行；空数组严返 0 条、单批上限 200、阻断迅雷/光鸭物理强删、绝不碰主盘原片）、已停用/已删账号源灰标删除线 `xxx (已停用)` 与每行「复制播放链」（`/dl2/cas/...`）；
>    - **iOS Safari 顶栏卡死根治（`AppLayout.vue` / `globals.css`）**：`.cinema-topbar-wrap` 移除 `position: sticky` 改 `position: relative; z-index: 40; flex-shrink: 0` 与 `env(safe-area-inset-top)` 安全区动态 padding；`AppLayout` 壳体改 `fixed inset-0`（移除 `.mp-app-bg` 覆盖性 `position: relative`）并监听 `visualViewport.resize`、`focusout`（120ms 归零）与路由切换自动 `window.scrollTo(0, 0)`。
> 3. **统一 `<CronPresetInput>`、全站零黑话打磨与防回归门禁**：
>    - 新增统一组件 `components/ui/CronPresetInput.vue`（常用快捷预设 + 中文人话解析预览 + 折叠自定义 5 段表达式），替换 `DriveAccountsSection`、`TmdbCachePanel`、`DramaSchedulerModal` 手填 Cron 并全仓移除 `tool.lu/crontab` 外部死链；
>    - 全站可见 UI 文案白话化（清理 `lsdir` / `Go 数据面` / `dry_run` / `rematerialize` / `cas_root_dir` / `TTL` / `防抖聚合` / `fast_compute_only` / `supported_rapid_drives` / `startfid` / `sort_index` / `update_subdir` 等代码变量与历史术语，修复错乱占位符，为 `CategoryRulesSection` 增加 TMDB 题材类型 ID / 语种一键速查点选）；新增 Vitest 静态防黑话与剪贴板/链接/文案卫生护栏测试 `jargonAndHygieneGuard.spec.ts`。
> 4. **全站真实浏览器巡检后置收口（并发幂等 / 全新空库默认 STRM 模式 / WebDAV 脏态守卫 / 6 处文案打磨）**：
>    - **并发读 `/api/system-settings/login-background` 500 根治（`services/system_settings.py` / `services/login_background.py` / `api/routes/{system_settings,auth}.py`）**：`get_or_create_system_config()` 改用 `db.begin_nested()` 捕获 `IntegrityError` 重查返回已有行（兼容 SQLite / MySQL 8.0）；`get_login_background_config()` 改纯只读 `SELECT`（缺失直接返回归一化默认配置，GET 零写锁、零并发冲突）；
>    - **全新空库首次初始化默认独立按账号模式（`services/setup.py`）**：`ensure_permissions_and_roles()` 补 `db.flush()` 修复 `autoflush=False` 下新建角色查询为 `None` 的边界；`create_initial_admin()` 在库内尚无 `DL302Setting` 行时显式初始化 `StrmMode=independent;StrmLayout=account`（不影响已有存量老库与历史单测）；
>    - **WebDAV 子标签接入未保存脏态守卫（`Dl302WebDavPanel` / `useDl302State` / `Dl302Section` / `useSettingsDirtyGuard` / `SettingsPage`）**：支持子面板注册脏态检测与放弃还原回调，在 WebDAV 改动未保存时切换 CAS/反代/其他设置分区或路由均弹窗拦截并支持一键放弃还原；
>    - **6 处浏览器实测文案收口**：修复 1440px 顶栏搜索框 placeholder 截断（`Header.vue`）、对齐 `DriveAccountSheet` 选目录提示方向（下方→上方）、全量中文化 `TmdbCachePanel` 列表/筛选/详情字段（`过期时间`/`失败`/`剧集`/`电影`/`状态`）、`DiagnosticsSection` 外部探测域中文标签映射（`TMDB 元数据`/`网盘搜源`/`磁力/RSS 订阅`/`分享链接预览`）、对齐 `OperationLogsPage` 配置文本框 placeholder 与上方按钮文案、同步 `DocsPage` 副标题至 `v3.2.1`。

---

## [v3.2.0] - 2026-12-11（架构清债终局与核心用户体验优化：全仓路由直查 DB 归零棘轮 + `drive_accounts` 双轨合一与传输/插件去重 + `<BaseModal>` 全站统一与首批 7 项 UX 升级 + `API-7` OpenList 只读播放逃生舱与可选非 `root` `PUID/PGID`）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v3.2.0`** / **`513`** 条路径零漂移；Open-Core 边界严格保持 `NO_SHELL_IMPORT_CORE=0`、`compile_route_modules=[]`〔36 服务 + 0 路由 + 1 核心 = `37` Cython `.so` 模块 + Go 单二进制原生数据面〕、`scripts/sync_public_oss.py --dry-run` `8/8` 防泄密全绿；7 道本地静态、换行与结构棘轮门禁全 **`0`**，全仓路由直接 DB 查询棘轮扩面至 `app/api/routes/**/*.py` 并锁死 **`fat_route_db_calls=0/0`**，超大函数基线单调下降至 **`117/117`**、超大文件维持 **`38/38`**；新增 `OPENLIST_URL_INVALID` 错误码并移除废弃 `MONITOR_APPLY_NEEDS_DRYRUN` / `MONITOR_TASK_DRY_RUN`；新增 `test_v3200_final_debt_cleanup_and_openlist.py` 与前端 Vitest 11 套件锁定 **`INV-41`–`INV-43`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.2.0`）。
>
> 1. **WP-1 · 全仓路由直接 DB 查询彻底清零与终局棘轮（`INV-41` · `api/routes/**/*.py` + `services/{health_probes,media_targets,metrics_export,system_overview,sync_tasks_queries}.py` + `services/monitor_organize/route_queries.py` + `services/strm_scrape/item_ops.py` + `services/telegram_bot/logs.py` + `scripts/check_structure_ratchet.py`）**：
>    - 将全仓 13 个路由文件内残留的 148 处直接 DB 查询（`db.execute`/`db.query`/`db.scalar`/`db.scalars` 与 `select`/`delete`/`update`）按业务域全部下沉至 `app/services/`（每个新模块 `<800L`、函数 `<180L`、严守长 I/O 路由零 `get_db` 与 `NO_SHELL_IMPORT_CORE=0`），保持全部 513 条 OpenAPI 路由与响应 Schema 零漂移；
>    - 升级 `check_structure_ratchet.py` 扫描范围覆盖全仓 `app/api/routes/**/*.py`（同步纳入 `select/delete/update` 检测），并将 `structure_ratchet_baseline.json` 中 `fat_route_db_calls` 上限锁死为 **`0`**。
> 2. **WP-2 · `drive_accounts` 草稿/实号双轨合一 + 双胞胎同步插件基类与公共传输流水线（`INV-41` & `INV-42` · `services/drive_account_runtime_context.py` + `extensions/sync_plugins/_base_media_server.py` + `services/transfer_pipeline_common.py`）**：
>    - 新增 `build_account_runtime_context(..., is_ephemeral_draft: bool)` 与 `open_account_runtime_adapter(...)` 统一网盘草稿预览/探测与已落库实号的构造管线；**硬约束 `INV-41`**：仅当 `is_ephemeral_draft=True and account_id is None` 时才启用 `ephemeral_preview_credential_guard()`，已落库实号（`account_id is not None`）绝不套用守卫，确保旋转 `refresh_token`/`__puus`/`SSON` 100% 落库；
>    - 抽离 `BaseMediaServerSyncPlugin`（`_base_media_server.py`，下划线前缀不被 `SyncPluginLoader` 误扫描）承接 `Emby` 与 `Plex` 同步插件公共配置/HTTP/刷新逻辑；抽离 `transfer_pipeline_common.py` 统一 `sync_executor.py`、`sync_executor_dl302.py` 与 `library_migrate.py` 的跨盘目录遍历、短会话读写、限速器、重试策略与进度刷新器（100% 兼容定时同步与 `SyncTaskDramaLink`）。
> 3. **WP-3 · `<BaseModal>` 全站统一收口与首批核心用户体验升级（`INV-42` · `components/ui/BaseModal.vue` + `lib/clipboard.ts` + 监控整理 / Emby Webhook / 同步任务 / 追剧卡片）**：
>    - 封装统一居中毛玻璃弹窗 `<BaseModal>`（`.modal-surface`、`rounded-[24px] sm:rounded-[28px]`、`<Teleport to="body">`、`sm/md/lg/xl/full`、`max-h-[90dvh]`、引用计数嵌套 Body 滚动锁、顶层 ESC 栈、脏态关闭拦截与无障碍 `role="dialog" aria-modal="true"`），全站 54+ 处手写业务弹窗一次性收口迁移；
>    - **监控整理去“运行模式”与取消强制首次试运行**：移除表单「模式」下拉与顶部「全部模式」筛选（保留 DB `mode` 列实现 0 迁移，新建默认 `mode="apply"`、`conflict_policy="redundant"`、`post_actions=["strm","refresh"]`）；后端 `apply_task` 移除 `MONITOR_APPLY_NEEDS_DRYRUN` / `MONITOR_TASK_DRY_RUN` 硬拦截（保留 `POST /tasks/{id}/plan` 供手动试运行与 AI Agent 只读预演），`monitor_organize_scheduler.py` 启用任务统一按 `apply` 执行确保老 `mode='dry_run'` 存量任务不哑火；卡片底栏低频「扫描」移至右侧图标区，左侧精简为 **`[编辑]` `[试运行]` `[执行]`**（「试运行」直跑免二次确认，「执行」弹居中 `<BaseModal>` 确认框支持「立即执行 / 改为先试运行」并在首跑 + `replace` 时给出琥珀风险提示）；`OrganizeRunDrawer` 顶栏新增一键「立即执行」；
>    - **全站高频体验修复**：`EmbySyncAndDriftCard` 新配置默认 `dry_run: false`（`trash_drive` 显示风险提示）且未保存 Token 点击「复制 URL」时自动先保存再复制；新增 `lib/clipboard.ts`（HTTPS Clipboard API + 局域网 HTTP `execCommand('copy')` 回退）清零全站 17 处裸 `navigator.clipboard.writeText`；修复 `ManualOrganizeDrawer` AI 引擎配置死链（`/settings?section=engines&sub=ai`）；`CreateSyncSheet` 在下拉选项前置标注/禁用不支持组合（保留编辑老任务兼容）；`TaskCard` 底栏降噪，将「自动搜源换链 / 克隆副本 / 删除任务」折叠进 `⋯` 轻量更多菜单。
> 4. **WP-4 · `API-7` OpenList 只读播放逃生舱、SSRF/跨源隔离、可选非 `root` `PUID/PGID` 与实机 UDS/115/守护加固（`INV-43` · `extensions/plugins/openlist.py` + `thirdparty/openlist_client.py` + `services/{openlist_settings,openlist_escape_hatch,backup_restore}.py` + `dl2_redirect_parts/resolve_pipeline.py` + `core/{internal_token,net_safety}.py` + `base_adapter.py` + `playback_replica/lifecycle.py` + `Dockerfile` + `Dockerfile.oss` + `docker-entrypoint.sh`）**：
>    - 加固 `openlist.py` 与 `thirdparty/openlist_client.py`：全部外发请求过开启 DNS 校验的 `validate_openlist_outbound_url`（放行局域网 OpenList，严禁域名解析至云元数据 IP 与非法协议）、显式 `timeout`、`allow_redirects=False` 逐跳校验并跨源剥除 `Authorization`/`Cookie`；`/api/openlist/browse` 改短会话释放 DB 后出网；`update_openlist_setting` 与 `backup_restore` 声明式导出/导入同步支持 `fallback_mappings`（存 `SystemConfig("openlist.fallback_mappings")`）与跨源改 URL 自动清空旧 Token；新增物理隔离的 `OpenListEdgeReadonlyDriver` 与短只读会话 `openlist_escape_hatch.py`，原生盘解析失败或全账号禁用时均可只读回退（含 `Cookie`/`Referer`/`Authorization` 头自动切 `mode="proxy"`），绝不污染原生盘 `lsdir_cache` 或 `fid`；
>    - `Dockerfile` / `Dockerfile.oss` 预装 `su-exec` 并为 `[supervisord]` 显式配置 `/var/log/supervisor/supervisord.log` 与 `/run/cloudautostrm/supervisord.pid`，`docker-entrypoint.sh` 实现向下 100% 兼容的可选 `PUID`/`PGID` 降权（默认 `PUID=0/PGID=0` 无感兼容老 `chmod 700/600` 卷；非零时仅对 `/app/backend/data`〔含 `/app/backend/data/head_cache`〕、`/var/log/supervisor`、`/run/cloudautostrm` 及 OSS Nginx 目录调整属主，严禁对大体积 `/strm` 挂载卷做递归 `chown -R`），并在 `deploy/DEPLOYMENT.md` 补全《非 `root` 权限验证矩阵》；
>    - 同步收口 4 项真 Linux NAS 实机回流修复：`core/{internal_token,net_safety}.py` 与 `middlewares/timing.py` 统一 `is_verified_local_uds_scope()` 兼容 `uvicorn --uds` 下 `client/server` 双 `None`（UDS 强制非空 `CORE_INTERNAL_TOKEN` Fail-Closed，并恢复 `X-Forwarded-For` 真实客户端 IP 解析）；`base_adapter.py::safe_json_dict` 放行 115 PHP 接口 `Content-Type: text/html` 下的合法 `{...}` JSON（含 UTF-8 BOM）同时继续拦截真 HTML/空页；`playback_replica/lifecycle.py` 60s 周期维护改走独立 `daemon=True` 守护线程释放 `BackgroundJobManager` 槽位，并补齐全仓后台作业命名空间中文标签；`uds_control_service.py` + `playback_records.py` + Go 数据面补齐 `OutcomeReport` 批量持久化至 `playback_records`（含 `latency_ms`/`method`/`cache_hit` 与解析失败上报），恢复 `v3.0+` STRM 播放申请日志与异常会话追踪。

---

## [v3.1.0] - 2026-12-11（同网盘多账户主/子号分流专项：三态主号播放保护与路由 4 断层根治 + Go `cache_scope` 会话粘性对齐 + 天翼 189 家庭云零拷贝 + Core 专有 `playback_replica/` 零流量秒传 / 单文件 JIT / 下集预热 / `ManagedJobRegistry` LRU 自净 + 多盘短效加密分享与 115 分批镜像）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261211_v3000_merge_dl302_cas_tables`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；直复用 `media_replicas`、主库 `cas_hash_cache`、`DriveAccount.config_json` 与 `DL302Setting.config_kv`；OpenAPI 升级至 **`v3.1.0`** / **`513`** 条路径零漂移；Open-Core 边界新增专有核心包 `backend/app/services/playback_replica/`〔36 服务 + 0 路由 + 1 核心模块 = `37` Cython `.so` 断言，同步 `core_manifest.json`、`setup_cython.py`、`sync_public_oss.py`、`Dockerfile.oss`、`check_architecture_bounds.py` 与 `.github/workflows/ci.yml` Job 4，`NO_SHELL_IMPORT_CORE=0`〕；Go 原生数据面零返工直接驱动 `DownloadSpec.cache_scope`、`virtual_scope_index`、`account_id` 倒排驱逐与 `dataplane.sock` `<10ms` 推送；新增错误码 `DL2_MASTER_PLAYBACK_BLOCKED` 与运行态白名单键 `playback_replica_active_shares`；7 道本地静态、换行与结构棘轮门禁全 **`0`**〔新增模块均 `<800L`，棘轮只降不升〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄密全绿；新增 `test_v3100_multi_account_offload_and_properties.py`〔`Hypothesis` 属性测试 + 零 Mock 隔离库闭环〕与前端 Vitest 锁定 **`INV-37`–`INV-40`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.1.0`）。
>
> 1. **WP-1 · 账号角色模型、三态主号播放保护、路由 4 断层根治与天翼 189 家庭云零拷贝（`INV-37` & `INV-38` · `core/{playback_contract,error_catalog}.py` + `services/{drive_account_roles,drive_accounts,dl302_settings,dl302_strm,account_selector,backup_restore,uds_control_service}.py` + `services/dl2_redirect_parts/{pool_cache,policy_config,router,resolve_pipeline,resolve_helpers,primitives}.py` + `extensions/adapters/{base_adapter,cloud189_family_ops,cloud189_adapter}.py`）**：
>    - **零迁移账号角色模型与强校验**：`DriveAccount.config_json` 新增 `account_role`（`standalone` / `master` / `sub_player`）、`master_account_id`（强校验同 `drive_type`、目标为 `master`、防自指/成环）、`master_playback_policy`（`master_fallback_only` 默认 / `master_storage_only` / `master_active`）、`offload_mode`（`auto` / `post_ingest_mirror` / `jit` / `mirror_only`）、`replica_cache_dir`（默认 `"/_cloudautostrm_play_cache"`，严禁 `"/"` 且不得与 `lsdir_cache_path` / `default_library_root` 重叠）、`replica_quota_gb`（默认 `200`）与 `storage_space`（`personal` / `family`），统一登记进 `_NON_CREDENTIAL_CONFIG_KEYS` 与 `_drive_account_cache_signature` 忽略列表；`sub_player` 全面排除出 `list_strm_source_accounts`（0 重复 `.strm`）、`account_selector.py` 与前端追剧选号池；删除 `master` 默认阻断或显式 `demote_sub_players=True` 安全降级 `standalone` 并同步清理 `media_replicas` 与 Go 缓存；
>    - **全局策略、路由 4 断层根治与 Go `cache_scope` 对齐**：`DL302Setting.config_kv` 新增 `dl2_default_master_policy`、`dl2_sticky_scope`（`auto` / `client_ip` / `client_ip_path` / `device_id`）与 `dl2_jit_timeout_sec`（`3..30`，同步 `backup_restore`），策略/角色/删除变更经 `dataplane.sock` `<10ms` 推送快照并按 `account_id` 驱逐缓存；根治 4 大路由断层：① 按 `master_account_id` + `account_group` 划池；② 先策略裁剪与分层排序再查缓存（`master_storage_only` 全子号故障返 `503 DL2_MASTER_PLAYBACK_BLOCKED` 且主号热缓存绝不绕过；`master_fallback_only` 先 Tier-1 子号池后 Tier-2 主号兜底）；③ `client_ip` HRW 粘性禁混裸 UA 且用配置权重抗 EWMA 抖动、JIT 池禁用 `prefer_cached` 坍缩、严格对齐 Go `cache_scope`；④ 跨号私有 `fid`/`pc` 零透传；
>    - **天翼 189 Tier-0 家庭云零拷贝隔离**：显式 `storage_space="family"` 与非空 `family_id` 空间隔离（严禁使用个人云 `-11` `fileId` 查家庭云），同 `family_id` 主子零拷贝直通，`>1 GB` 大文件 PC/Open-API 换链且不可用时严格 Fail-Closed。
> 2. **WP-2 · Core 专有 `playback_replica/` 零流量秒传、单文件 JIT、下集预热与 `ManagedJobRegistry` LRU 自净（`INV-40` · `services/playback_replica/{__init__,share_pool,materialize,lifecycle}.py` + `services/dl2_redirect_parts/{resolve_helpers,prewarm}.py` + `services/{core_client,uds_control_service}.py` + `main.py` + 6 处 Open-Core/Cython/CI 边界）**：
>    - **进程内零流量秒传 + 单文件 JIT 物化**：零 `:8001→:8000` 环回 HTTP，基于 `(sub_id, master_id, origin_path_hash)` `SingleFlight` + `acquire_account_write` + `dl2_jit_timeout_sec` 约束；Tier-1 `123pan`/`cloud139` 直查 Master `lsdir_cache.content_hash` + 主库 `cas_hash_cache` 零流量秒传；Tier-2 `quark`/`uc`/`guangya`/显式 `jit` `115` 严保单文件 `fids=[master_fid]` 短效加密分享转存（绝不分享父目录）；写入 `media_replicas(replica_role="sub_player", state="active")`，播放命中与 `report-outcome` 内存聚合每 60s 批刷 `last_accessed_at`；
>    - **下集单文件预热 + 安全 LRU 自净 + 源片联动**：`prewarm.py` 播第 N 集落子号时查 Master `lsdir_cache` 定位同目录第 `N+1` 集单文件 `next_master_fid` 异步预转存 + 预热直链（严禁裁掉 Master）；Wave 2 接入 `ManagedJobRegistry` 子号配额 LRU 守护（6h 保护窗，>95% 缩至 30m，强验 `is_replica_path_within_cache_dir`，仅按 `fids=[replica_fid]` 删除，阻断光鸭/迅雷远端强删并驱逐 Go 缓存）；订阅 `StorageMutationEvent` 源片删改/4K 洗版同步清子号副本；全 6 处 Open-Core 门禁同步保护 `playback_replica/`，Shell 仅经 `core_client.py` 桥接。
> 3. **WP-3 · 多盘 `create_share`/`delete_share` + 115 分批镜像 + 前端配置/拓扑 UI + `INV-37`–`INV-40` 属性测试（`INV-37`–`INV-40` · `extensions/adapters/{base_adapter,alibaba_web_tv_base,drive_share_ops,guangya_adapter,cloud189_adapter,cloud115_adapter}.py` + `services/{diagnostics,dl2_redirect_parts/route_handlers}.py` + `frontend/src/**` + `tests/test_v3100_multi_account_offload_and_properties.py`）**：
>    - **统一短效加密分享契约与 115 分批镜像**：`BaseCloudDriveAdapter` 声明 `supports_create_share` / `create_share` / `delete_share`；`AlibabaWebTvAdapterBase` 一次落地 `quark` & `uc` 共享实现；`drive_share_ops.py` 落地 `guangya`、`cloud189`（个人云兜底）与 `115`（`<=50` 文件/批 `post_ingest_mirror`）；`aliyun`（`mirror_only`）与 `cloud139`（Tier-1 秒传）保持 `supports_create_share=False`；单文件 5 分钟缓存 + `active_transfer_refs` 防撤链竞态 + `SystemConfig` 运行态持久化供 Wave 2 宕机补撤 + 独立 `_SHARE_COOLDOWN` 不污染播放健康分；
>    - **监控透出与居中毛玻璃交互**：`/api/dl2/stats` 与 `/api/diagnostics/status` 经 `core_client` 脱敏透出主/子号拓扑与 JIT/分享池指标；`DriveAccountSheet.vue` 与 `DriveBatchRoutingModal.vue`（严格居中 `.modal-surface` 弹窗）支持单号/批量角色、三态主号策略、子号绑定/配额/目录、189 空间隔离与 `standalone → sub_player` 孤儿 STRM 对账提醒；`Dl302RoutingPanel.vue` 新增 `dl2_sticky_scope` / `dl2_default_master_policy` / `dl2_jit_timeout_sec` 与主/子号分流拓扑卡；`ShareAndAccountSection` 自动排除 `sub_player`；同步 `DocsPage.vue` 与 `invariants_catalog.md`。

---

## [v3.0.0-rc.1] - 2026-12-11（Go 单二进制原生数据面 `:5115`/`:8097`/`/dav/` 换代 + 单 Python UDS 控制面与 0 路由 Cython + 双库归并 `dl302.db` 3 表与 Wave 2 0-diff 切主 + 4 大巨石 `<800L` 拆薄 + 解锁 UC TV 真 302 + `ManagedJobRegistry` 与通用播放护栏）

> **数据库迁移**：新增 **1** 个 SQLite / MySQL 8.0 双库幂等迁移 **`20261211_v3000_merge_dl302_cas_tables`**（`down_revision = "20261210_v2660_biglib_manifest_progress"`，单一 Alembic head，可升降级再升级且与 `Base.metadata` 零差异；将原独立 `data/dl302.db` 3 张表 `cas_hash_cache` / `dl302_cas_tasks` / `dl302_cas_task_items` 归并入主库，遵循 `file_path = String(2048).with_variant(String(750), "mysql")` 无索引、唯一约束 `(account_id, file_path_hash VARCHAR(64))`、`file_size BIGINT` 与零 `TEXT server_default` 红线，Wave 2 每 2,000 条分块回填 + 双读/写透 + 3 表 0-diff 原子切主并归档 `dl302.db.migrated.bak`；OpenAPI 升级至 **`v3.0.0`** / **`513`** 条路径零漂移；Open-Core 路线 A 升级为 **Go 单二进制原生数据面（`core-go/` 100% 宽松协议零 GPL/AGPL 依赖）+ 33 个纯服务 Cython `.so` + `compile_route_modules = []`（0 路由 Cython，4 个 `<50L` 纯 Python 控制面路由薄壳）** 且 `NO_SHELL_IMPORT_CORE=0`；7 道本地静态、换行与结构棘轮门禁全 **`0`**〔`structure_ratchet_baseline.json` 单调下调：`oversized_functions` 由 `131` 降至 **`119`**（-12），`oversized_files` 由 `44` 降至 **`38`**（-6），`native_cas.py`（5,845L）、`dl2_redirect.py`（2,650L）、`edge_gateway.py`（2,286L）、`platform_migrate.py`（2,102L）、`dl2_redirect_parts/primitives.py`（1,104L）与 `dl2_redirect_parts/router.py`（981L）全部彻底除名〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄密全绿（含 `core-go/` 零泄密与 `go.mod` 零 GPL/AGPL 校验）；`core/setup_cython.py --dry-run`（`service_modules=33, route_modules=0, core_modules=1`）全绿；Go 11/11 包 `-race` + `goleak` + `:8097` 8 场景端到端协议对拍全绿、`BenchmarkHot302Redirect` `~3.0µs/op`、`linux/amd64` & `linux/arm64` 交叉编译通过；新增 `test_v3000_go_dataplane_and_arch.py` 锁定 **`INV-33`–`INV-36`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v3.0.0`）。
>
> 1. **Phase 7A-1 · Go 单二进制原生数据面 `core-go/`（`INV-33` · 12 包 `cmd` + 11 `internal` 全净室宽松协议、`--mode=local` + `--mode=edge`）**：
>    - **`:5115` 统一入口网关与 5 大强制护栏（`internal/gateway/`）**：原生承载静态前端 `frontend/dist`（`/sw.js` `no-store`）、`/dl2/`、`/dav/` 及控制面反向代理，内建 `*/internal/*` 硬返 404、SSE `FlushInterval=-1`/禁压缩/免 `WriteTimeout`、按 `trusted_proxies` 清洗 `XFF`/`X-Real-IP` + `/api/auth/login` 429 限流、分级 `http.MaxBytesReader`（50 MiB/64 KiB/16 KiB）与 PID 1 `SIGTERM` 优雅退场（退出码 0）；
>    - **鉴权感知热缓存与多端口 `:8097` Emby/Jellyfin 透明反代（`internal/cache/` + `internal/revproxy/`）**：支持 `DownloadSpec.cache_scope`（`path`/`client_ip`/`device_id`/`no_cache`）、`account_id` 倒排驱逐与 `/dl2/cas/*` & `/dl2/auto/*` `virtual_scope_index` 查写键对齐；`coder/websocket` 透传、按 `proxy_target` 增量热启停不踢未变端口流、`GAP-10` `block_download_endpoints` 403（豁免 `IsInfiniteStream`）、`PB-15` `.m3u8` MIME、`GAP-14` `/Audio/` 302 + UNC 剥离 + `Referrer-Policy: no-referrer` + STRM 首播 `PositionTicks<=1s` 保护，并通过独立 `:8097` 8 场景端到端协议对拍套件；
>    - **8 MiB 窗口流式代理 + 只读原生 WebDAV `/dav/` + 双向 UDS（`internal/{stream,transport,security,webdav,uds,edge,metrics}/`）**：按归一化 `proxy_url` 键控有界 LRU `*http.Transport` 池（上限 32，变/删/逐出调 `CloseIdleConnections()`）、`SafeDialContext` 二次 SSRF IP 锁定（放行配置局域网/本机代理入口，仍校验隧道内目标域名并跨源剥认证头）、`sync.Pool` 64 KiB、多 Range `singleflight`、123 `HTTP 210` 与非 `.m3u8` `200 JSON/HTML` 错页 Fail-Closed 转错、`PB-16` `octet-stream` 视频 MIME 规范化、Tier-1/Tier-2 片头缓存与 2 MiB 外网片头抢跑预热；只读 WebDAV 硬拦写方法 405、bcrypt+429、`allowed_roots`、`allow_proxy_fallback=False` 403、`EvalSymlinks` 防逃逸与 HMAC 锚点 0-DB 秒回；双向 UDS（`/run/cloudautostrm/{control,dataplane}.sock` + `X-Core-Internal-Token`，兼容 `tcp://` 本机跨进程联调）透传 `ua_present`（严格区分 `absent_ua` vs `empty_ua`，`device_id` 不混裸 UA）。
> 2. **Phase 7A-2 & 7A-3 · 单 Python UDS 控制面 + 0 路由 Cython + 退场 Nginx/`:8001` 与 6 旧模块 + `dl302.db` 3 表归并主库（`INV-34` & `INV-36`）**：
>    - **单控制面与 0 路由 Cython 彻底消除反射风险**：新增 `services/uds_control_service.py` 与 4 个 `<50L` 纯 Python 控制面路由薄壳（`uds_control.py`、`dl2.py`、`dl2_edge.py`、`dl2_probe.py`），`core/core_manifest.json` 置 `compile_route_modules = []`（`EXPECTED_ROUTE_MODULE_COUNT = 0`）；物理退场官方镜像 Nginx、`:8001` 播放子进程及 6 个旧 Python 数据面模块（`dl2_reverse_proxy.py`、`dl2_stream_proxy.py`、`webdav_service.py`、`playback_accel.py`、`routes/webdav.py`、`routes/core_internal.py`），`playback_sync.py` 改走反向 UDS `dataplane.sock` `<10ms` 推送/驱逐，`/api/diagnostics/status` 透出 Go 数据面实时指标；`Dockerfile` 多阶段编译 Go 单二进制 + 纯服务 Cython `.so` + runtime 零源码硬断言，`Dockerfile.oss` 独立保留 `nginx + default.oss` 并物理 `rm -rf` 剥离 `core-go/`、`core/` 与专有目录/薄壳；
>    - **双库归并 `dl302.db` 3 表与 Wave 2 0-diff 原子切主**：`alembic/versions/20261211_v3000_merge_dl302_cas_tables.py` + `models/cas_store.py` + `services/cas_db_migration.py` 落地写透主库 + 只读回退双读 + Wave 2 每 2,000 条独立事务分块回填 + 3 表 0-diff 校验原子切主归档 `dl302.db.migrated.bak`，并移除 `backup_restore.py` 活 `dl302.db` 独立分支。
> 3. **Phase 7B · 4 大巨石 `<800L` 拆薄 + 解锁 UC TV 真 302 + `ManagedJobRegistry` + 通用播放护栏与前端减负（`INV-35` & `INV-36`）**：
>    - **4 大巨石按职责拆薄**：`native_cas.py`（5,845L）→ 13 个 `<800L` 子模块、`dl2_redirect.py`（2,650L）→ 230L 门面 + 12 个 `<800L` `dl2_redirect_parts/`、`edge_gateway.py`（2,286L）→ 6 个 `<800L` `edge_gateway/`、`platform_migrate.py`（2,102L）→ 115L 门面 + 7 个 `<800L` `platform_migrate_parts/`，保留完整向后兼容导出与结构棘轮单调下调（`131→119` 函数 / `44→38` 文件）；
>    - **共享基类解锁 UC TV 真 302 与全盘护栏**：抽离 `AlibabaWebTvAdapterBase` 下沉 `tv_get_download_info`/`tv_get_streaming_info` 并解锁 **UC TV (`open-api-drive.uc.cn`) 真 302 与多码率流**；落地 `GAP-05` `quark_m3u8_policy`（`auto`/`allow`/`fallback_raw`）与 `"plf_invalid"` 识别降级、`PB-13` 139 运行期 401 自动 `_refresh_authorization_token()` 单次重放且原样保留 401/429 并移除重复限速、统一 `PB-05b` 115 `ua_present`；
>    - **`P2-1` `ManagedJobRegistry` 与前端配置露出/拆薄**：`background_jobs.py` 新增 `ManagedJobRegistry`（严格拒绝 `ISOLATED_DAEMON_NAMESPACES` 长驻守护/沙箱入池，经 `Hypothesis` 验证随机交错终态零僵尸锁）；前端拆薄 `useDl302State.ts`（抽离 `dl302Guides.ts`）与 `useCreateTaskForm.ts`（抽离 `createTaskHelpers.ts`），并在反代/夸克面板露出 `block_download_endpoints` 与 `quark_m3u8_policy`（同步 `backup_restore` 与 `DocsPage.vue`）。

---

## [v2.66.0] - 2026-12-11（百万文件级大库架构底座 DB Manifest + 进度物化索引 + 1,000 行方言批写与 115 预建树 + 单账号 4 级缓存调度器与 24/24 变动总线消灭全服扫描 + `IngestOwnership` / `DramaRunOrchestrator` 与两大巨石执行器 `<800L` 拆包）

> **数据库迁移**：新增 **1** 个 SQLite / MySQL 8.0 双库幂等迁移 **`20261210_v2660_biglib_manifest_progress`**（`down_revision = "20261210_v2630_perf_indexes"`，单一 Alembic head，可升降级且与 `Base.metadata` 零差异；新增 `strm_manifest_entries` 与 `drama_episode_progress_index` 两张表，遵循 `rel_path = String(2048).with_variant(String(750), "mysql")` 无索引、`file_size BIGINT` 与零 `TEXT server_default` 红线，**绝不在 Wave 0 对百万行 `drive_account_lsdir_cache` 执行 `ALTER TABLE` 或同步导入旧清单**；OpenAPI 升级至 **`v2.66.0`** / **`513`** 条路径零漂移；Open-Core Cython `.so` 边界保持 **`19`** 个编译模块不变且 `NO_SHELL_IMPORT_CORE=0`；7 道本地静态、换行与结构棘轮门禁全 **`0`**〔`structure_ratchet_baseline.json` 单调下调：`oversized_functions` 由 `137` 降至 **`131`**（-6），`oversized_files` 由 `46` 降至 **`44`**（-2），`drama_executor.py`（2,776L → 56L 门面 + `<800L` 子包 `drama_orchestrator/`）与 `task_executor.py`（957L → 246L + `<800L` 子包 `task_executor_parts/`）彻底除名〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；新增 `test_v2660_biglib_events_and_orchestrator.py`（含 `Hypothesis` 双 FID 消歧、Wave 2 分块续传、24/24 总线、零全服扫描、`IngestOwnership` 与全天候通知聚合）锁定 **`INV-31` & `INV-32`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v2.66.0`）。
>
> 1. **WP-1 · 百万文件级大库架构底座、Wave 2 分块迁表与 `lsdir_cache` 批写/双 FID 消歧/115 预建树（`INV-31` · `alembic/versions/20261210_v2660_biglib_manifest_progress.py` + `models/{strm_manifest_entry,drama_episode_progress_index}.py` + `services/dl302_strm_parts/{manifest_store,incremental_ops,streaming_writer,audit}.py` + `services/{dl302_strm,drama_progress_index,drama_update_progress,task_drama_ops,drama_quality_policy,drive_account_lsdir_cache,startup_sequencer}.py` + `services/lsdir_engine/cloud115_fast.py` + `scripts/convert_mysql_lsdir_collation.py`）**：
>    - **数据库表化 STRM 清单与 `GAP-09` Wave 2 可中断分块回填**：新增 `strm_manifest_entries`（唯一约束 `(root_key, mode, rel_path_hash)`）与 `manifest_store.py` 1,000 行方言 SQL Upsert；废除 `incremental_ops.py` 每次变动全量重写几十 MB `.manifest.json`，接入 `/api/overview` 与前缀审计 O(1) 查表；旧 `.manifest.json` 绝不在 Wave 0 / `yield` 前同步导入，改由 Wave 2（`startup_sequencer.py` T+35s）按每 2,000 条独立事务分块迁移 + 持久化进度断点续传，迁完前只读回退旧清单、迁完后原子切主并保留 `.migrated-bak` 备份；
>    - **追剧进度物化索引与 `GAP-08` `content_variant` 一等语义隔离**：新增 `drama_episode_progress_index`（唯一约束 `(task_id, season, episode, content_variant)`，`content_variant DEFAULT 'main'`）与 `drama_progress_index.py`，消灭 `drama_update_progress.py` 与 `task_drama_ops.py` 列表页多次全表 `LIKE` 扫；落地 `GAP-08` 严格隔离：同变体画质洗版可覆盖，衍生内容变体（如 `plus`/`pure`/`preview`）严禁与正片互删或占正片进度坑位；
>    - **`lsdir_cache` 方言批写、`GAP-07` 双 FID 消歧、`P3-2` 动态排序规则探测与 115 预建目录树**：Phase-1 写入升级为 SQLite `ON CONFLICT` / MySQL `ON DUPLICATE KEY UPDATE` 1,000 行批写并硬保 Phase-2 `next_jump = f"{first_child_path}0"` B-Tree 跳扫；批内按 `(account_id, canonical_path_key)` 确定性去重（目录优先 > 体积较大 > `mtime` 较新 > `fid` 字典序较大）并记 `duplicate_path_skipped` 诊断计数；新增离线脚本 `scripts/convert_mysql_lsdir_collation.py`，运行时通过 MySQL `information_schema` 动态探测真实 `COLLATION_NAME`（仅 `*_ci` 启用 `_ci_path_key`，已切 `utf8mb4_bin` 自动关闭）；`cloud115_fast.py` 全量扁平冷扫前先 3–5 次 `show_dir=1` 分页预建内存中 `cid -> full_path` 字典。
> 2. **WP-2 · 单账号 4 级缓存调度器 + 全站 `StorageMutationEvent` 24/24 变动总线 + 消灭 5 处全服扫描 + `GAP-13` Emby/fnOS 修复（`INV-31` · `services/{cache_freshness_coordinator,storage_mutation_bus,static_library_probe,drama_linked_pipeline,offline_downloads,drive_trash,file_manager,manual_organize_ops,library_delete,library_migrate}.py` + `services/library_repair/helpers.py` + `services/monitor_organize/renumber.py` + `services/lsdir_engine/{delta_115,wave_runner,cloud115_fast}.py` + `services/media_post/{refresh,drivers/emby,drivers/fnv_refresh_v2}.py`）**：
>    - **单账号 4 级优先级缓存调度器与 `static_library_probe` 三连修复**：`cache_freshness_coordinator.py` 升级为 `P0 302 急诊 > P1 115 实时/写透 > P2 脏目录父子合并 > P3 静态探针/全量扫` 调度器，支持同 `(account_id, path)` 在途 SingleFlight 复用、统一 `delta_115` 锁域与全量扫页间 P0 让步插队，业务显式脏目录 100% 透传 `allow_static_path_rescan=True`；修复 `static_library_probe.py` 真实列名 `enabled`（杜绝探测禁用账号）、先刷脏目录再增量算 STRM 并接入总线；移除 `drama_linked_pipeline.py` 冗余 `sleep(2)` 双扫；
>    - **全站 24/24 `StorageMutationEvent` 总线与 5 处全服扫描清零**：新增 `storage_mutation_bus.py`（含 24 路台账与标准订阅点 `register_mutation_subscriber` 预留给后续下游），补齐追剧 `run_all`/直存媒体库、无匹配监控源离线下载、`static_library_probe`、`drive_trash:restore`、综艺重编号 `renumber`、本地文件重命名 `file_manager`、手动刮削与孤儿 STRM 对账及 `delete_then_resave` 全部 7 大盲区；`media_post/refresh.py` 局部刷新成功即终止，`library_delete.py`/`library_migrate.py`/`library_repair/helpers.py` 彻底移除局部刷新后裸调全服 `POST /Library/Refresh`；
>    - **`GAP-13` Emby/fnOS 局部查询与鉴权容错**：`media_post/drivers/emby.py::search()` 优先绑定目标可见 `UserId`（`/Users/{uid}/Items` 回退 `/Items`）；`fnv_refresh_v2.py` 对 `code=10003` 或缺 `data` 空值容错并清晰提示检查 `Trim-MC-token`。
> 3. **WP-3 · `IngestOwnership` 所有权契约 + `DramaRunOrchestrator` + 两大巨石执行器 `<800L` 拆包 + 全天候通知聚合与棘轮下调（`INV-32` · `services/{ingest_ownership,task_stream_runner,drama_share_autoupdate,drama_share_repair}.py` + `services/notifications/{sender,sync_notify}.py` + `services/monitor_organize/runner.py` + `extensions/runtime/{drama_executor,task_executor,task_scheduler}.py` + `extensions/runtime/drama_orchestrator/**` + `extensions/runtime/task_executor_parts/**` + `tests/test_v2660_biglib_events_and_orchestrator.py`）**：
>    - **两大巨石按职责拆薄与统一编排**：`drama_executor.py`（2,776L）拆为 7 个 `<800L` 模块的 `drama_orchestrator/`（保留 56L 兼容门面零破坏全部历史导入）；`task_executor.py`（957L）拆为 6 个 `<800L` 模块的 `task_executor_parts/`（主调度器 246L）；`DramaRunOrchestrator` 与 `task_stream_runner.py` 补齐 `run_all` / `stream_run_all` 后置联动与“运行一次” `keep_runtime_tree=True`，合并 `drama_share_repair` 入口进 `drama_share_autoupdate`，修复 `transferred_history_json` 在重命名落地后写入最终文件名与规范 `(season, ep)` 与 UTC+`Z`，收敛同步结果至 `drama_episode_progress_index`；
>    - **`IngestOwnership` 双向闭环与通知全天候聚合**：新增 `ingest_ownership.py`，追剧落入活跃监控源目录时将整理/重命名/刷库/入库通知权移交监控整理（取消 `run_single_task` 冗余技术日志通知），监控整理完成后反向回调 `on_work_ingested()` 刷新追剧进度与 `quality_state`；消除 `offline_downloads.py` 同步触发+延迟双唤醒竞争；全部通知绕道入口强制传标准 `event_key`；修复 `notifications/sender.py` 使 `aggregate_window_s`（15–30s）全天候按 `(event_key, work_key)` 合并摘要，并单调下调 `structure_ratchet_baseline.json`。

---

## [v2.65.0] - 2026-12-11（全链路统一无状态影视解析引擎 `media_parser/` + 5 级确定性定季根治追剧/预览盲猜最新季 + `dir_path` 全链透传与 15 套解析器/20 份 `VIDEO_EXTS` 收口 + 万级 Shadow Parity 对拍与 P99 < 1ms 门禁）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261210_v2630_perf_indexes`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v2.65.0`** / **`513`** 条路径零漂移〔`SharePreviewIn` 新增可选 `dir_path` 字段〕；Open-Core Cython `.so` 边界保持 **`19`** 个编译模块不变且 `NO_SHELL_IMPORT_CORE=0`；引入纯 Python 零 C 扩展依赖 `anitopy==2.1.1`，中文数字解析纯 Python 实现不引入 `cn2an`；7 道本地静态、换行与结构棘轮门禁全 **`0`**〔`structure_ratchet_baseline.json` 单调下调：`oversized_functions` 由 `140` 降至 **`137`**（消除 `guessit_episode_target`/`identify_file`/`parse_media_name` 3 个超长函数），16 个超长文件同步压薄，其中 `identify.py` 由 `2795` 行压薄至 **`1701`** 行，`guessit_fallback.py` 由 `1499` 行压薄至 **`965`** 行，`identify_normalizers.py` 由 `510` 行压薄至 **`72`** 行〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；新增 `real_world_corpus.json`（131 条脱敏样本）与 `test_v2650_media_parser_shadow_parity.py`〔10,000 条 12 形态 Shadow Parity 正常样本一致率 **100.00%**、单条 P99 **< 0.30ms**、总耗时 **< 1.0s**、`Hypothesis` 同目录同季守恒〕锁定 **`INV-30`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v2.65.0`）。
>
> 1. **WP-1 · 100% 无状态纯函数 `app/services/media_parser/` 核心子包（`INV-30` · `services/media_parser/{__init__,types,normalizers,_tech_tags,_video_markers,anime_channel,video_channel,info_path,season_resolver,words_bridge}.py` + `requirements.txt`）**：
>    - **不可变 `ParsedMedia` IR 与全仓唯一媒体常量（`types.py`）**：定义 100% 冻结 `@dataclass(frozen=True)` `ParsedMedia`、`DirEpisodeSummary` 与单一真相源 `VIDEO_EXTS`/`VIDEO_EXTS_WITH_CAS`/`ARCHIVE_EXTS`/`SUBTITLE_EXTS`/`STOP_ROOT_DIRS`/`TRANSPARENT_WRAPPER_DIRS` 及安全后缀剥离 `strip_known_media_ext`（防 `.加更版` / `. 第 05 集` 误截断）；
>    - **规范化与纯 Python 中文数字（`normalizers.py`）**：前置 `html.unescape`、港台/日漫高频繁简映射、零 C 扩展纯 Python `parse_cn_number(0..9999)`、扩充防和谐拆字还原（`示刀`/`衤刀`→`初`、`耳东`→`陈`）、透明包装目录防误拼接与多季合集/新番前缀（含无空格 `★10月新番[Sakurato]`/`【7月新番】[ANi]`）精准剥离；
>    - **双通道分离解析（`anime_channel.py` + `video_channel.py` + `_video_markers.py` + `_tech_tags.py`）**：动漫通道支持 `is_anime` 判定、纯 Python `anitopy==2.1.1` 与国漫多方括号中文主标题防吞快路径；常规影视通道采用单遍顺序 Token 状态机 + 双停机硬守卫（保护 `1923`/`2001`/`Mad Max`、`庆余年2.01` 排除 `2.5.1`/`EVA 3.0+1.01`/`歌手 5.10`、番外 `2160p` 边界保护）、1–4 位集号与 `E01-E04` 区间、以及带位置硬守卫的一等 `content_variant`（绝不误伤《上海滩》《中国好声音》《Extras》与英文正片名）；
>    - **三层路径融合与 5 级确定性定季（`info_path.py` + `season_resolver.py` + `words_bridge.py`）**：自底向上三层 `MetaInfoPath` 融合支持透明包装目录穿透（`正片`/`4K`/`HDR`/`合集`/`未删减`）与外层多季合集（`一人之下.1-5季全`）绝不覆写内层单季（`第1季`）；5 级确定性 `resolve_season_single/batch` 彻底替代盲猜最新季，Tier 4 强化 `S00` 剥离、平铺多篇章（`arc_key`）分桶、分割放送防洗版、全目录 `ep_set`/`dir_max_ep` 守恒防裂季与多季绝对集号折算；`words_bridge.py` 支持 MPv2 `{[tmdbid=...;type=...;g=...;s=...;e=...]}` 内嵌标签及基于 `ast.parse` 白名单的 `<> >>` 安全算术求值（严禁 `eval`）。
> 2. **WP-2 · 全链路 `dir_path` 透传、4 处盲猜最新季彻底拔除与 15 套解析器/20 份 `VIDEO_EXTS` 收口（`schemas/task_browse.py` + `services/{task_share_preview,task_savepath_snapshot,resource_grouping}.py` + `extensions/runtime/{drama_executor,guessit_fallback}.py` + `extensions/plugins/auto_unarchive.py` + `services/monitor_organize/{identify,identify_normalizers,identify_words}.py` + 18 份 `VIDEO_EXTS` 调用点 + `frontend/src/{api/tasks.ts,components/business/drama/SharePreviewDialog.vue}`）**：
>    - **全链路目录路径与全目录集号摘要透传**：`SharePreviewDialog.vue` `buildParams` 将 `dirStack` 拼成 `dir_path` 传给 `previewShare()`，`SharePreviewIn` 新增可选 `dir_path: str | None = Field(default=None, max_length=1024)`；`task_share_preview.py` 在 `raw_items[:payload.max_items]` 切片**之前**对全目录视频调用 `summarize_directory_episodes` 算出完整 `dir_ep_set`/`dir_max_ep`（防 >200 文件截断翻季）；`drama_executor.py`、`auto_unarchive.py`、`task_savepath_snapshot.py` 同步接入 `media_parser/` 与同目录上下文；
>    - **彻底消灭盲猜最新季与重复解析巨石**：彻底删除 `guessit_fallback.py` 4 处 `_pick_latest_season`（全仓搜索 0 命中），修复 `resource_grouping.py` 调用不存在 `identify.clean_title` 的缺陷，将 `identify.py`、`identify_normalizers.py`、`identify_words.py` 与 `guessit_fallback.py` 重复解析逻辑收口委托 `media_parser/`（保留全部向后兼容薄门面、净删 2,200+ 行重复代码），并统一 18+ 模块重复定义的 `VIDEO_EXTS` 至 `media_parser.types`。
> 3. **WP-3 · 131 条真实语料、万级 12 形态 Shadow Parity 对拍与 P99 < 1ms 性能门禁 + 棘轮下调与文档同步（`tests/fixtures/media_parser/real_world_corpus.json` + `tests/test_v2650_media_parser_shadow_parity.py` + `scripts/structure_ratchet_baseline.json` + `DocsPage.vue` + `invariants_catalog.md`）**：
>    - **全量回归与对抗性能门禁（`INV-30`）**：沉淀 131 条真实脱敏样本（覆盖《信号》16 集整目录、《一人之下.1-5季全/第1季》12 集整目录及全部对抗反例）、固定种子 10,000 条 12 种真实库形态文件名 Shadow Parity 对拍（正常样本一致率 100.00%、已知修复差异 100% 白名单归因、0 未归因退化、单条 P99 < 0.30ms、纯解析总耗时 < 1.0s）、5,000 字符目录/文件名 ReDoS 防护（`<20ms`）、3 组 `Hypothesis` 性质测试（同目录同季守恒、中文数字 0..9999 往返、AST 算术零异常/防注入）及 250 文件 `max_items=50` 防截断翻季实测；
>    - **站内手册与基线收口**：`DocsPage.vue` `#identify-words` 补齐 MPv2 `{[tmdbid=...]}` 与 `<> >>` 偏移词语法指南；单调下调 `structure_ratchet_baseline.json` 并同步 `v2.65.0` 全套构建脚本与版本文档。

---

## [v2.64.0] - 2026-12-11（多网盘 API 防护 Wave 2 + 全 10 盘协议/续期锁/代理与 Cookie 稳定化 + 追剧删源去重/跨季门控 + CAS 主动删除与备盘移除运维闭环）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261210_v2630_perf_indexes`**，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v2.64.0`** / **`513`** 条路径零漂移〔新增 `POST /api/dl302/cas/assets/delete` 与 `POST /api/dl302/cas/assets/remove-account`〕；Open-Core Cython `.so` 边界保持 **`19`** 个编译模块不变；7 道本地静态、换行与结构棘轮门禁全 **`0`**〔`structure_ratchet_baseline.json` 单调下调：`oversized_functions` 由 `144` 降至 **`140`**，12 个超长文件同步压薄〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；新增 `test_v2640_adapters_protocol_and_cas_ops.py` 与前端 Vitest 锁定 **`INV-29`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v2.64.0`）。
>
> 1. **WP-1 · `API-4` 公共基座压薄 + `API-5` 非敏感协议热覆写 + `API-6` 脱敏 Fixture 契约与防泄密元测试（`INV-29` · `adapters/{base,cloud115,pan123,quark,cloud189}_adapter.py` + `services/lsdir_engine/profiles.py` + `services/{backup_restore,diagnostics}.py` + `routes/diagnostics.py` + `tests/fixtures/adapters/**` + `tests/test_adapter_contracts.py`）**：
>    - **`API-4` 适配器基座原语与 Tier 1 四盘压薄**：`base_adapter.py` 下沉三类有界分页迭代器（`_paginate_by_page` / `_paginate_by_offset` / `_paginate_by_cursor`，强制页上限与停滞断路防死循环）、`_safe_json_dict`、`parse_remote_timestamp_ms` / `parse_remote_timestamp_s`（统一拒 `<=0`/`bool`、10 位秒转毫秒、无时区东八区 `UTC+8` 转 UTC）与 `_build_proxy_dict` / `create_proxy_session` / `_request_with_account_proxy` / `request_with_proxy` 代理复用原语；增量重构 `115`（-94 行）、`123`（-92 行）、`quark` 与 `189`（-96 行，消除 `Cloud189Adapter.ls_dir` 超长函数）；
>    - **`API-5` 非敏感协议参数热覆写**：`profiles.py` 新增 `drive_protocol_overrides` 配置管理，支持按网盘热覆写 `user_agent` / `app_version` / `page_size` / `min_interval_ms` 与受官方域名后缀白名单 + `https://` + `validate_outbound_url` 三重约束的 `base_url`（拒绝任意私网、回环及非官方域名）；纳入 `P2-2` `SystemConfig` 白名单与 `backup_restore` 声明式导入强校验，并在 `/api/diagnostics/status` 暴露脱敏 `active_overrides`；
>    - **`API-6` 脱敏抓包 Fixture 与 CI 防泄密门禁**：新增 `tests/fixtures/adapters/{115,123pan,quark,cloud189,aliyun}/*.json` 脱敏真实协议夹具，接入 `test_adapter_contracts.py` 合约验证与 `test_api6_adapter_fixtures_zero_secret_leak` 扫描门禁（拦截真实 Cookie/Token/私网 IP/手机号/签名参数入仓）。
> 2. **WP-2 · 全 10 盘协议/续期锁/`__puus` 缓存稳定/7 盘代理全继承 + 2 项 `v2.63.0` P3 收口（`adapters/{aliyun,cloud189,quark,uc,guangya,cloud139,xunlei,baidu,cloud115}_adapter.py` + `services/{dl2_redirect,dl2_stream_proxy,playback_sync}.py` + `deploy/scripts/verify-mysql8-isolated.sh`）**：
>    - **阿里云盘动态模式与新域名迁移**：`AliyunAdapter` 新增 `get_download_info_by_fid` 动态区分 OpenAPI（`mode="redirect"`）与 v2 回退（`mode="proxy"` + `Referer: https://www.alipan.com/`），`dl2_redirect` 透传非 proxy 规格真实实现的 `get_download_info_by_fid`，并将默认主机迁至 `api.alipan.com` / `auth.alipan.com`；
>    - **天翼 189 链接规范化、2 跳 302 与跨进程重登双检锁**：`Cloud189Adapter._extract_url` 增加 `html.unescape()` 与 `//`/`http://` → `https://` 升级；`dl2_redirect._resolve_189_final_cdn_url` 升级支持最多 2 跳 302（每跳 SSRF 校验）；密码重登分支接入 `token_refresh_lock_context` 跨进程锁并在锁内回读 DB `SSON`/`cookiejar` 双检避免并发撞车，保留上游 `errorCode`；
>    - **夸克/UC 旋转 Cookie 节流落库 + `:8001` 缓存防误驱逐 + 其余 7 盘统一收口**：夸克与 UC `_send_request` 捕获 `Set-Cookie` 新 `__puus`/`__pus` 仅值变更且节流 `>=60s` 持久化；`PlaybackStateWatcher` 计算账号 `stable_sig` 时剥离 `__puus`/`__pus` 与 139 `authorization`，彻底避免 5s 巡检因 Cookie/Token 正常轮换误清 `:8001` 302 缓存；UC 补齐 `_tv_refresh_lock` 并压薄 `ls_dir`；光鸭直链请求头固定使用 `self._client.USER_AGENT`；139 自动刷新窗口由 `<5` 天放宽至 `<15` 天；阿里/迅雷改名保留 `account_name`；7 盘（115/阿里/189/夸克/UC/百度/迅雷）登录、分享与续期临时 Session 全面继承 `API-4` 账号代理原语；
>    - **`v2.63.0` P3 两项收口**：`deploy/scripts/verify-mysql8-isolated.sh` 移除已删 `--target test` 改用 `--target backend-builder`；`dl2_stream_proxy.py` 未知文件大小 `HEAD 200` 命中 `_is_unexpected_error_page_response`（HTML/JSON 错页）时自动回退 1 字节 `GET Range: bytes=0-0` 探测真实长度。
> 3. **WP-3 · 追剧删源去重与跨季门控 + CAS 单条删除/按备盘移除运维闭环 + 棘轮下调（`services/{library_episode_dedup,library_episode_dedup_targets,task_transfer_plan,cas_asset_ops,native_cas,core_client}.py` + `extensions/runtime/task_executor.py` + `schemas/dl302_cas.py` + `routes/{core_internal,dl302_settings}.py` + `frontend/src/components/business/{drama/createTask/*,settings/dl302/Dl302CasAssetsCard.vue}`）**：
>    - **追剧删源去重与 `only_after_season` 联动**：拆薄 `library_episode_dedup.py`（-422 行，消除 2 个超长函数）至 `library_episode_dedup_targets.py`，当追剧任务经 `SyncTaskDramaLink` 绑定下游跨盘/本地同步任务（含 `delete_source_after_sync=True` 删源场景）时自动并入目标云盘账号与本地路径判重，杜绝删源后反复重存；`task_transfer_plan.py` 与前端 `ShareAndAccountSection.vue`/`useCreateTaskForm.ts` 补齐 `only_after_season`（S + E 跨季门槛）联动落库，并收敛移除冗余 115 专属快速换链复选框；
>    - **CAS 资产单条删除与按备盘一键移除（彻底杜绝复活）**：抽离非核心 `cas_asset_ops.py`（`native_cas.py` 压薄 -204 行并消除 `cleanup_orphan_cas_manifests` 超长函数，保持 `NO_SHELL_IMPORT_CORE=0` 与 `19` 个 Cython 模块不变），新增 `POST /api/dl302/cas/assets/delete`、`POST /api/dl302/cas/assets/remove-account` 与对应内部契约；强制支持 `dry_run` 预览 → 居中毛玻璃弹窗二次确认，严禁触碰主盘原视频，远端 `/cas/` 回收校验路径严格落于 `cas_root_dir` 内、仅按 `fids` 移入回收站（`paths=None`）并阻断迅雷/光鸭物理强删；按备盘移除多备盘资产时写入 `excluded_account_ids` 并接入 `rematerialize_cas_manifest_sources` 排除集，彻底杜绝已移除备盘在播放自愈时复活。

---

## [v2.63.0] - 2026-12-10（全链路性能调优、SQLite 有界池与纯索引迁移 + CAS 冷起播/28 集并发提速 + 前端 7 项减负与 UX 修复 + Docker 分层缓存与 4.1 万行死代码清理 + 结构棘轮与安全加固）

> **数据库迁移**：新增 **1** 个双库幂等纯索引迁移 **`20261210_v2630_perf_indexes`**（基于 `20261210_add_media_replicas`，为 `drive_account_lsdir_cache` 新增 `ix_lsdir_cache_is_dir_name` 与 `ix_lsdir_cache_acc_dir_scanned`、为 `task_executions` 新增 `ix_task_exec_task_started`、为 `monitor_file_records` 新增 `ix_monitor_file_records_source_status`、为 `monitor_organize_plan_items` 新增 `ix_monitor_plan_items_run_status`，零删列、零语义变更，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v2.63.0`** / **`511`** 条路径零漂移；Open-Core Cython `.so` 边界保持 **`19`** 个编译模块不变；6+1 道本地静态、换行与结构棘轮门禁全 **`0`**〔新增 `check_structure_ratchet.py --baseline`〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；新增 `test_v2630_perf_ratchet_and_security.py` 与前端 Vitest 锁定 **`INV-25`–`INV-28`**；PWA `sw.js` 升级至 `cloudautostrm-shell-v2.63.0`）。
>
> 1. **WP-1 · 全链路性能提速、SQLite 引擎收口与 CAS 冷起播/并发重建止血（`INV-25`–`INV-26` · `db/drivers/sqlite.py` + `alembic/versions/20261210_v2630_perf_indexes.py` + `services/{webdav_service,dashboard_drama,playback_records,playback_collector,dl302_settings,dl302_cas,scheduler_calendar,diagnostics,offline_downloads,edge_gateway,share_preview_batch,dl302_strm,mediainfo_sync,cas_rapid_upload,native_cas,dl2_redirect,core_client}.py` + `monitor_organize/{identify_cache,identify,tmdb_season_matcher,runner}.py` + `adapters/cloud139_adapter.py` + `routes/{playback,diagnostics,core_internal}.py`）**：
>    - **SQLite 引擎 PRAGMA、有界小池与纯索引迁移（`WP-1.1` / `WP-1.2`）**：生产文件 SQLite `connect` 钩子统一配置 `synchronous=NORMAL`、`cache_size=-8192`（8 MiB/连接）、`mmap_size=134217728`、`temp_store=MEMORY`、`busy_timeout=15000` 与 `foreign_keys=ON`；禁止在存量非空库 Wave 0 切换 `auto_vacuum` 或触发 `VACUUM`（仅全新 0 页空库建表前设 `INCREMENTAL`）；生产双进程强制启用有界 `QueuePool`（`:8000` `4+4`、`:8001` `2+2`，合计 `<=12` 连接），测试隔离环境维持 `NullPool`；落地双库纯索引迁移 `20261210_v2630_perf_indexes` 加速高频列目录、任务执行与整理明细查询；
>    - **WebDAV 0-`lsdir` 快路径与 `identify_cache` + `GAP-03` 防毒化（`WP-1.3` / `WP-1.4`）**：`webdav_service.parse_strm_file` 校验 `.strm` 内有效 HMAC `?fid=&sz=&aid=&sig=` 后，`HEAD`/`GET`/`PROPFIND` 与目录列表直接 0 `DriveAccountLsdirCache` 查询秒返；回退路径利用 `(is_dir, name)` 索引与字典查表替代 `O(N×M)` 双层循环；`identify_cache` 内存 LRU 键纳 `engine_id` 实现跨引擎隔离、内存命中 0 DB 连接与 0 `fsync`、`hits` 改为 60 秒批量异步 flush，同目录补齐进程内 `SingleFlight`，并在 `[GAP-03]` 严禁将 `needs_confirm`、`no_year_ambiguous` 或硬年份偏差 `>1`（非多季续作）结果写入 90 天持久缓存；
>    - **遥测 SQL 聚合、读路径零写锁与调度空转短路（`WP-1.5`）**：`dashboard_drama.build_drama_overview` 与 `playback_records.get_playback_stats` 升级为 SQL 聚合与最小列投影（不拉取 `run_log`/`error_reason` 大字段，`recent_failures` 严格 `LIMIT 12`）；移除 `GET /api/playback/{records,stats,analytics,sessions}` 同步采集写锁，采集统一走 `db.add_all()` 单次 `flush()` 与 `os.stat()` 元数据短路；`dl302_settings.list_supported_dl302_drivers` 改为单次批量查询 CAS 任务；`edge_nodes_health_check`、`poll_offline_downloads`、`flush_quiet_notifications` 落地 O(1) 空转短路；`scheduler_calendar._collect_oplog_stats` 改走 SQL `GROUP BY module` 并标注 `"job_tier": "light"/"heavy"`；`routes/diagnostics.py` 切用短 `session_scope()` 释放连接后再跨 `:8001` 请求；
>    - **4 项中型热路径与 `GAP-02` / `GAP-12`（`WP-1.6` / `WP-1.7`）**：`tmdb_season_matcher` 优先探测 `by_date` 索引桶缩小候选集；`monitor_organize/runner.py` 节流进度与停止检查至 `>=2.0s` 或每 10 文件批写；`share_preview_batch` 跨网盘并行预览并单事务批量回写 `hit_count`；`audit_strm_prefixes_cached` 升级 `stale-while-revalidate` 后台刷新；全部 `.strm` 与侧车命名收口走 `truncate_component_utf8(240B, uniform_budget=207B)` 锁死 `<=255` UTF-8 字节与前缀对齐；`mediainfo_sync` 新增持久化单条目连续 3 次失败 7 天冷却退避（`mtime` 变动或人工重扫自动复位）；
>    - **CAS 冷起播与 28 集并发重建极速止血（`WP-1.8`）**：`dl2_redirect_parts/primitives.py` 扩充确定性英文 404 关键词；`cloud139_adapter._personal_kd_post` 保留上游 `code`、`get_download_url_by_fid` 遇明确缺失快抛 `FileNotFoundError` 不回退旧链路、`_find_child_folder` 强验 `code==0`、新增线程安全有界 `_dir_fid_cache`（TTL `300s`、上限 `512`）使 `mkdir`/`get_fids` 从最长缓存前缀起步（E02+ `ls_dir == 0`）；`cas_rapid_upload._ensure_remote_dir` 加进程内 `SingleFlight`、`RapidUploadResult` 全 7 盘透传 `parent_fid`、`_rapid_cloud139` 遇外部删目录失效缓存自愈重试 1 次；`native_cas` 回填 `parent_fid` 且秒传成功保留 `AdapterFactory` 热适配器并收窄 `D-17` 前缀剥离自愈 `<剧名>/Season 01/` 层级；`dl2_redirect` 两处 CAS 入口禁用 `allow_lsdir_self_heal` 并启用 `fast_fail_on_fid_not_found`，同时移除 `600s` `cas_ttl` 硬钳改为对齐 `DL2_DRIVE_SPECS.default_ttl` 与 `expires_at`；
>    - **123 云盘第 1 层 `auto_redirect=1` 真 302 直出与抗 VIP `50006` 403 闭环（`WP-1.9`）**：`pan123_adapter.py` 新增 `_PAN123_DISPATCHER_HOST_SUFFIXES`（`123295.com`）与 `_PAN123_FINAL_EDGE_HOST_SUFFIXES`（`cjjd19.com`/`123684.com`/`123865.com`/`123912.com`/`123592.com`/`123242.com`），`_is_123_wrapper_url` 首行对 `xmfcid`/边缘域短路返 `False` 绝不补发第 2 跳；OpenAPI V2 与 Web `download_info` 解包命中 `*.123295.com` 调度链时保序改写 `auto_redirect=1` 并过公网 SSRF 校验后 0 次探测 GET 直接返回；`dl2_redirect._should_evict_adapter_on_error` 排除 123 CDN 403/`50006`/`1010`/`forbidden realc` 杜绝假 Cookie 失效重登风暴；`primitives.probe_redirect_head_meta` 对 123 冷态优先逐跳 `HEAD` 读 `Content-Length`、回退 `GET Range: bytes=0-1023` 避开 `bytes=0-0` 触雷；同步将 `docker-publish.yml` 自动 Release 标题收口为「开箱即用」。
> 2. **WP-2 · 前端 7 项减负与 UX 修复 + Docker 分层缓存提速 + 4.1 万行死代码清理（`frontend/**` + `routes/{monitor_organize,tasks}.py` + `services/{task_drama_ops,drive_accounts,library_migrate,sync_execution_recovery,sync_tasks}.py` + `Dockerfile` + `.dockerignore` + `core/setup_cython.py`）**：
>    - **前端 7 项减负与 UX 收口（`WP-2.1`）**：`OrganizeRunDrawer` 与后端详情接口支持 `?include_items=false&log_tail=20` 轻量轮询；`TaskOut` 批量投影缓存 `tmdb_poster_path`/`tmdb_next_air_date` 消除首页瀑布流并移除重复 `/api/overview`；`GET /api/tasks` 默认不返回 `run_log` 且 `TasksPage` 延迟挂载加载 `/progress-summary`；`Dl302Section`/`useDl302State`/`PlaybackTelemetryTab` 在 `analytics` 模式下跳过冗余驱动/配置请求、移除重复刷新按钮、翻页仅拉明细不重算统计并补齐 `reqSeq` + `AbortController` 与加载态骨架；`OrganizeTasksSection` 在 `apply` 模式保留「计划」按钮、中文化 `MONITOR_APPLY_NEEDS_DRYRUN` 提示、修复 3 列网格首行默认展开（`idx < 3` + `items-start` +「全部展开/全部收起」）；`Dl302StrmOpsPanel` 多账号常显范围选择并提供 0 `lsdir` 缓存新账号一键同步；清理 `Dl302RoutingPanel` 裸露 Markdown 反引号；
>    - **Docker 构建缓存隔离与 40,932+ 行死代码清理（`WP-2.2` / `WP-2.3`）**：`.dockerignore` 排除 `tests/` 与文档；`Dockerfile` 拆分 `backend-deps`、`core-builder`（仅拷贝 `core/` 与 18 个核心源码，控制面/前端改动零失效）与 `core-verify`（配合 `setup_cython.py --verify-only`）并启用 BuildKit cache mount；删除 38,710 行 `frontend/src/types/api.gen.ts` 与 `gen-types.mjs`（保留 `openapi.json` 零漂移校验）、删除 Go `dl302` gRPC 遗留（`dl302_grpc_client.py`、`dl302_rpc/` 与不可达分支），并合并去重 `utils/cron.ts` 与 `useConfirm.ts`/`ConfirmDialog.vue`。
> 3. **WP-3 · 单一真相源收口（`P2-2`）、结构棘轮门禁（`P2-3`）与安全加固（`P3-3`）（`INV-27`–`INV-28` · `core/{net_safety,path_utils}.py` + `scripts/check_structure_ratchet.py` + `middlewares/timing.py` + `routes/media_discovery.py` + `services/auth.py`）**：
>    - **`P2-2` 单一真相源收口**：新增 `app/core/path_utils.py` 统一 `escape_like` 与 `normalize_parent_path` 替换十余处重复拷贝；将 `is_secret_key`、`mask_url_credentials`、`has_real_115_web_cookie` 统一收口至 `app/core/net_safety.py`；新增 `SystemConfig` AST 写键白名单元测试与核心零 Mock 闭环清单元测试；
>    - **`P2-3` 结构棘轮门禁**：新增 `backend/scripts/check_structure_ratchet.py` 与基线快照 `structure_ratchet_baseline.json`（接入 `run_tests.sh` 与 CI Job 1），冻结存量并拦截新增 `>180` 行函数、新增 `>1,500` 行文件及向胖路由新增直接 `db.execute`/`db.query`；
>    - **`P3-3` 安全纵深加固**：`middlewares/timing.py` 全量请求日志脱敏 `/api/inbound/emby/<TOKEN>`；`/api/media/proxy-image` 严格白名单校验豆瓣图片 URL、丢弃无关 query 参数并封堵 `.svg`/SSRF；`services/auth.py` 将刷新 Cookie `path` 收窄至 `"/api/auth"` 并在登录/刷新/登出响应统一下发 `Path=/; Max-Age=0` 清除存量根路径旧 Cookie。

---

## [v2.62.0] - 2026-12-10（CAS 2.0 统一 `media_replicas` 副本底座与生命周期 GC + 7 项 CAS P0 止血 / 4 盘原生哈希 / 全链路 8 状态容灾 + Jellyfin 12 `ApiKey` 与光鸭 `uTime`/鉴权/限速诊断）

> **数据库迁移**：新增 **1** 个双库幂等迁移 **`20261210_add_media_replicas`**（基于 `20261208_mysql_dedup_unique_indexes`，创建统一副本账本表 **`media_replicas`**，同时服务 `v2.62.0` `cas_backup` 与 `v2.63.0` `sub_player`，`SQLite` / `MySQL 8.0` 双库与 `Base.metadata` 零差异；OpenAPI 升级至 **`v2.62.0`** / **`511`** 条路径零漂移；Open-Core Cython `.so` 边界保持 **`19`** 个编译模块不变；6 道本地静态与换行门禁全 **`0`**〔含 `SWALLOW_BASELINE=0/0`、`NO_SHELL_IMPORT_CORE=0`、`NO_CYTHON_UNSAFE_ASYNC_HANDLER=0`〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；新增 `test_v2620_cas2_invariants_and_lifecycle.py` 锁定 **`INV-20`–`INV-24`** `Hypothesis` 性质与零 Mock 生命周期闭环；`Dockerfile` 与 `Dockerfile.oss` `BUILD_TAG=v2.62.0`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.62.0`）。
>
> 1. **WP-A · 7 项 CAS P0 缺陷清零与防毒化闭环（`INV-20`–`INV-23` · `services/{cas_rapid_upload,native_cas,cloud115_upload,dl2_redirect,backup_restore,drama_linked_pipeline,core_client}.py` + `dl2_redirect_parts/primitives.py` + `Dl302CasPanel.vue` + `useDl302State.ts`）**：
>    - **全盘秒传适配器对齐与零裸 `requests`（`CAS-P0-1` / `INV-20`）**：`123pan` 秒传移除不存在的 `adapter._access_token` 与硬编码 `duplicate=0` 的裸 `_reuse_file`，改为经 `_request("POST", "/b/api/file/upload_request", duplicate=2)` 或 `_openapi_request("POST", "/upload/v1/file/create")` 继承代理与真实鉴权，严格校验 `Reuse is True` 并兼容顶层 `FileId`/`Info.FileId`（`fid == ""` 一律 Fail-Closed 拒写），解析 `duplicate=2` 重命名结果并修复 `probe_rapid_upload_readonly`；`aliyun` 经 `_ensure_token_valid()` 读取 `_token.access_token`/`default_drive_id`，修复 `"/" → "root"`、`file_size > 0` 无 `proof_code` Fail-Closed 及 `auto_rename` 写回；`115` 试算前经 `cloud115_upload.ensure_user_id(adapter)` 懒初始化 `user_id` 并消除 `cloud115_upload.py` 9 处裸 `requests.*` 全面复用 `auth_session` 继承 `proxy_url`；`native_cas` 创建目标适配器后强制调用 `ad.init()`；`quark`/`uc` 与 `_fetch_bounded_range` 改走适配器/代理感知 Session、`Accept-Encoding: identity` 与有界手动重定向（逐跳 `validate_outbound_url` + `strip_cross_origin_redirect_headers`）；
>    - **流式哈希防 HTTP 200 拼接污染与截断断言（`CAS-P0-2` / `INV-21`）**：`_iter_source_stream_chunks` 在 `cursor > 0` 遇上游忽略 `Range` 返回 HTTP `200` 时立即抛 `RuntimeError` 中止（绝不把 `[0..N]` 拼在 `[0..cursor-1]` 后），为全部网盘（含 `115`/`123`/`189`/`139`/`aliyun`）开启分块 Range + 401/403/412/过期链接 `refresh_fn` 自动续链、`Accept-Encoding: identity` 与逐跳 SSRF 校验；`compute_stream_hashes` 强制断言 `total_bytes == expected_size` 防 TCP 截断或超长毒化 `cas_hash_cache`；
>    - **`dedupe_strict=True` 严格去重与多算法对齐（`CAS-P0-3` / `INV-22`）**：`_find_existing_remote_replica` 接收完整 `FileHashes` 按目标盘权威哈希比对（`123/189/quark/uc`=`md5`，`115/aliyun`=`sha1`，`139`=`sha256`），移除 `raw_size is None and not name` 绕过路径，哈希为空/缺失或体积不一致（含 `None`/`0`）一律 Fail-Closed 返回 `None`；
>    - **透明 CAS 容灾缓存命中、真实记账与精准驱逐（`CAS-P0-4` / `INV-23`）**：CAS 容灾命中备号 `B` 时以**主路由查找键**（带备号 `ua_bound`、`resolved_drive_key` 与 `account_id = B.id`）写入 `dl2_link_cache`（覆盖 Leader、SingleFlight Follower 与空 `raw_accounts` 兜底），`_record_served` 前重绑 `resolved_acc_obj` 至真实履约备号 `B`；`_MemoryTTLCache.evict_account(aid)` 同时清理 `k[0] == aid` 与 `val.account_id == aid`，彻底清扫 `("cas", ...)` 与主路由容灾条目；
>    - **`backup_restore` 完整纳管 `dl302.db` 与 `cas_store/*.cas`（`CAS-P0-5` / `INV-24`）**：`create_backup_snapshot`（零 `native_cas` 导入）使用 `sqlite3.Connection.backup()` 一致性快照 `dl302.sqlite3` 并归档 `cas_store/*.cas` 计入 `manifest.json` `sha256`；仅在 `mode == "full_database"` 下校验 `sha256`、Zip-Slip/符号链/后缀/沙箱边界并原子替换（清理 `-wal`/`-shm`、兼容历史无 CAS 备份包及 MySQL `sqlite_target=None`），完成后经 `playback_sync`/`core_client` 通知 `:8001` 刷新 `local_cas_files` 与缓存；
>    - **追剧联动防绕过与 OSS/离线前端修复（`CAS-P0-6` / `CAS-P0-7`）**：`drama_linked_pipeline` 在 `cas_automation.enabled == True` 时统一走 `enqueue_cas_auto_paths` 护栏队列（零双次提交），`cas_automation.enabled == False` 且已配 `cas_root_dir` 时保留直提分支并强制 `fast_compute=True` 兼容存量用户；对齐 `core_client.get_cas_engine_stats()` 降级返回字段、`Dl302CasPanel.vue` 状态徽章与可选链防 `TypeError`，并将 `useDl302State.ts` 生成 CAS 默认改为 `fast_compute: true`（新增「强制重新流式算哈希」显式勾选项）。
> 2. **WP-B & WP-B.5 · 4 盘原生哈希、扫描/RPC/DB 性能加固、全链路 8 状态容灾与基准急修（`services/{drive_account_lsdir_scan,cas_automation,dl302_cas,native_cas,dl2_stream_proxy,webdav_service,dl2_reverse_proxy,dl2_playback_probe,dl2_redirect,core_client}.py` + `dl302_strm_parts/{streaming_writer,preview}.py` + `routes/{core_internal,dl2}.py` + `media_post/drivers/emby.py` + `adapters/{aliyun,cloud139,cloud189,guangya,cloud115}_adapter.py`）**：
>    - **4 盘补齐原生 `content_hash` 与实事求是收益口径（`WP-B.1` / `P0-4c`）**：为 `aliyun`（SHA1）、`cloud139`（`contentHash` SHA256）、`cloud189`（`md5`）与 `guangya`（保留上游返回哈希）补齐列表 `content_hash`。因各盘底层秒传哈希算法存在天然差异（`123/189`=MD5、`quark/uc`=MD5+SHA1、`115`=SHA1+128KiB `pre_sha1`、`aliyun`=SHA1+8B `proof_code`、`139`=SHA256，不作“跨异盘 >70% 零流量秒传”等失实宣传），本次补齐的真实收益为：① 解锁 **`123 ↔ 189` 跨盘零流量 MD5 秒传**；② 奠定 **`v2.63.0` 同盘多账号 0 流量秒传 JIT（`123→123`、`139→139`）** 底座；③ 为 `aliyun` / `139` / `189` 启用权威 `dedupe_strict=True` 去重与免重算命中；
>    - **消除 `include_cas_root_dir` 扫描风暴、N+1 环回 RPC 与跨进程裸连 `dl302.db`（`WP-B.2`）**：`drive_account_lsdir_scan` 默认 `include_cas_root_dir=False`；`core_internal.py` 新增 `POST /internal/v1/cas/manifests/exists-batch`（`<=500`/批、`include_in_schema=False` + `verify_internal_loopback_request`）覆盖 `cas_automation` / `streaming_writer` / `preview` 批量查表；新增 `DELETE /internal/v1/cas/tasks/{task_id}` 与 `POST /internal/v1/cas/tasks/purge`，移除 `dl302_cas.py` 中 `:8000` 直连 `dl302.db` 的 `_delete_tasks_in_sqlite`；
>    - **`dl302.db` 与探针性能硬化（`WP-B.3`）**：`dl302.db` DDL 初始化改进程锁保护按路径仅执行一次，进度落库节流至 `>=2.0s` 或阶段切换；`_collect_target_files` / `collect_cas_target_files` 改用转义前缀 `LIKE`（`escape="\\"`）+ 列投影 + 主键游标分页（`LIMIT 2000`）；新增 O(1) 内存 `local_cas_files` 计数缓存消除 `rglob("*.cas")`；`dry_run_native_cas_rapid_probe` 透传 `account_id` 与 `already_decoded=True`；`_write_back_rapid_replica_to_lsdir_cache` 回填真实 `parent_fid` 并接入 `rematerialize` / `migrate-legacy`；
>    - **全链路 8 状态容灾与 WebDAV `redirect` CAS 兜底（`WP-B.4`）**：`dl2_stream_proxy` / `routes/dl2.py` / `webdav_service` / `dl2_reverse_proxy` 对 `(401, 403, 405, 412, 429, 502, 503, 504)` 统一触发上游刷新、`record_outcome(..., ok=False)` 与 `exclude_account_ids={old_account_id}` 切号；`dl2_redirect` 按 `DL2_DRIVE_TYPE_TO_KEY` 归一化并降权冷却账号，全源 404 回退 `rematerialize_cas_manifest_sources`；`webdav_service._find_cas_302_backup_sources` 放开 `redirect` 主盘（如 115/189）CAS 容灾并按 `account_id + fid` 直解避免 `/cas/` 重入；
>    - **`[GAP-01 / GAP-04 + PB-16 / PB-11b / PB-14]` Jellyfin 12、光鸭、123 探针与 4 盘体积补齐（`WP-B.5`）**：`dl2_reverse_proxy` `_extract_emby_token` 补入 `"apikey"` 查询键，`_complete_direct_stream_url` 与 `rewrite_emby_playback_info_payload` 支持 `target_type="jellyfin"` 输出大写 `ApiKey` 彻底修复 Jellyfin 12（`10.12`/`12.4`）401，`media_post/drivers/emby.py` 双带 `X-Emby-Token` 与 `Authorization: MediaBrowser Token="..."`；`guangya_adapter.py` `_pick_updated_at` 优先读取 `"uTime"`/`"u_time"`、剥离 CDN 下载响应头中的 `Authorization: Bearer ...`、6 处裸 `requests.post` 切 `self._session.post` 继承代理并加续期双检锁；`dl2_playback_probe.py` 识别光鸭 `ms=1024`（`>10 MB` 4 KB/s 限速档）输出诊断提醒并预留 `direct_link`，Stage 3/5 接入 `pan123_transport`（`should_proxy_pan123`）；`115/189/139/aliyun` `resolve_download_by_path()` 补返 `"size"` 保障冷播首帧 `HEAD` 精确 `Content-Length`。
> 3. **WP-C · 统一 `media_replicas` 账本、生命周期 GC、自愈配额与 CAS 2.0 前端打磨（`INV-24` · `models/media_replica.py` + `alembic/versions/20261210_add_media_replicas.py` + `services/{native_cas,file_manager,library_delete,monitor_organize/runner,drive_accounts,startup_sequencer,cas_automation,dl302_cas,core_client}.py` + `extensions/runtime/drama_executor.py` + `routes/{core_internal,dl302_settings}.py` + `schemas/dl302_settings.py` + `frontend/.../dl302/*`）**：
>    - **统一副本账本与双库迁移（`WP-C.1`）**：新增 `media_replicas` 表与单一幂等迁移 `20261210_add_media_replicas`（`SQLite` + `MySQL 8.0`，路径列使用 `String(2048).with_variant(String(750), "mysql")`、唯一约束建于 `origin_path_hash`、非空 `replica_fid` 护栏），同步承载 `v2.62.0` `cas_backup` 与 `v2.63.0` `sub_player` 双角色；
>    - **`.cas` 合并写、全生命周期失效与远端孤儿回收（`WP-C.2`）**：`.cas` 同哈希二次写入合并 `sources`（按 `(drive, account_id)` 去重并标 `"role": "rapid_replica"`）并短会话 upsert `media_replicas`；`file_manager`（删/改名）、`library_delete`、`monitor_organize` 与追剧 4K 洗版替换钩子同步标 `orphaned` 并经 `core_client` 通知 `:8001` 失效 `cas_hash_cache`/`.cas`/`dl2` 缓存；`drive_accounts.delete_drive_account` 同步级联清理关联 `media_replicas` 并驱逐核心缓存；`cleanup_orphan_cas_manifests(..., include_remote_replicas=False)` 支持 `dry_run=True` 预览与 `is_path_within(..., cas_root_dir)` 安全远端清理（维持阻断迅雷/光鸭物理强删）；
>    - **Wave 0 自愈、退避配额预检与设置/前端收口（`WP-C.3`）**：Wave 0 清理 `dl302.db` 残留 `pending`/`running` 僵尸任务，修复 `cas_automation` 错查 `"queued"` → `"pending"`；接入 `retry_count`（上限 2 次）网络/`429`/`5xx` 指数退避与 Fail-Open 目标 `profile_json` 余量预检（`>= file_size + reserve_gb`）；`DL302SupportedAccountOut` 补 `supports_cas_source`/`supports_cas_target`；修正 `CAS_BACKEND=native` 提示；`routes/dl302_settings.py` 移除跨 `:8001` I/O 的 `Depends(get_db)` 改用 `*_scoped` 鉴权与短 `session_scope()`；前端 `dl302.ts` 对 `failed` 隐藏恢复/取消按钮、`Dl302CasTaskDialog.vue` 展示 `rapid_results` 失败明细并修正文案、`Dl302CasAssetsCard.vue` 补 `reqSeq`/`AbortController`、`Dl302CasAutoCard.vue` 限定 `supported_rapid_drives` 目标与更新 `DocsPage.vue`。

---

## [v2.61.3] - 2026-12-10（全 8 盘播放彻底止血与同厂商 CDN 保头/Cython AST 门禁 + 追剧固定 ID 排序 / 115 单集多链补存队列 / `when_outdated` 双速软门控 + 5 处追剧状态机缺陷根治，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.61.3`** / **`511`** 条路径零漂移；6 道本地静态与换行门禁全 `0`〔含 `SWALLOW_BASELINE=0/0`、`NO_SHELL_IMPORT_CORE=0`、新增 `NO_CYTHON_UNSAFE_ASYNC_HANDLER=0`〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露全绿；`core/setup_cython.py --dry-run` 19 模块校验通过；后端新增 `INV-13`–`INV-19` `Hypothesis` 性质测试与全 8 盘/追剧对抗矩阵；前端 `vue-tsc -b` + `Vitest` 全绿；`Dockerfile` 与 `Dockerfile.oss` `BUILD_TAG=v2.61.3`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.61.3`）。
>
> 1. **全 8 大可播网盘播放缺陷根治（`INV-13`–`INV-15`、`INV-18` · `core/playback_contract.py` + `services/{dl2_redirect,dl2_stream_proxy,dl2_reverse_proxy,webdav_service,playback_accel}.py` + `dl2_redirect_parts/{primitives,router}.py` + `routes/dl2.py` + `adapters/{quark,uc,aliyun,cloud115,pan123}_adapter.py`）**：
>    - **天翼 189 探链 Fail-Closed（`PB-01` / `INV-13`）**：`_resolve_189_final_cdn_url` 遇 HTTP `>= 400`（含 `401/403/404/412/429/5xx`）不再返回原死链，遇小体积 `text/html`/`application/json`/`application/xml` 非媒体 200 错页直接抛 `Dl2UpstreamError`；`_resolve_drive_link._finalize` 仅对 `401/403/412` 允许单次驱逐重试，耗尽或任意其他 `>= 400` 立即抛 `Dl2UpstreamError` 拒绝污染 30 分钟 `dl2_link_cache` 并正常触发备号切换；同步在 fast-fid 异常块补 `except Dl2Error: raise`；
>    - **夸克 Web & UC 代理 UA 强制与签链一致 + 夸克 401/31001 鉴权修复 + UC 纯 TV 号诚实标记（`PB-02`/`PB-04`/`PB-10`）**：修复夸克 Web 与 UC 未定义 `self.headers` 导致播放器 UA 覆写签链 UA 的问题，强制锁定 `self.USER_AGENT`；夸克 HTTP `401` 或登录态消息命中 `code=31001` 不再误译为「空间不足」，`download()` 安全处理非 JSON 4xx/5xx 错页不裸爆 `JSONDecodeError`；UC `_safe_json` 保留真实 HTTP 状态码，纯 TV 账号不再伪装可播 Web 活跃态，`get_download_info_by_fid` 拒绝空 Cookie 请求上游且路由优先过滤无 Web Cookie 账号；
>    - **全盘 Tier-1 / Tier-2 缓存键加入画质与文件大小维度（`PB-03` / `INV-14`）**：`dl2_stream_proxy.proxy_stream_response` 新增 `quality` 参数（`/dl2/`、`:8097`、`/dav/` 全三入口透传），Tier-1 `range_block_cache` 升格 5 元组含 `variant_tag`（`quality:file_size`，全空时附路径摘要），Tier-2 `playback_accel.make_head_cache_key` 同步纳入 `quality`，彻底杜绝外网转码 MP4 与内网原画 MKV 串字节；
>    - **阿里云盘并发续期单次化 + 401 重放 + 禁 `internal_url` + 冷却词表 + 115 pickcode 风控直抛 + 123 探测 SSRF 校验（`PB-05`/`PB-07`/`PB-11`）**：阿里云盘 `_do_refresh_token(force=...)` 持锁二次核验消灭同进程刷新风暴，`_request()` 遇 401/`AccessTokenInvalid`/`AccessTokenExpired` 强制续期重放 1 次，删除 `internal_url` 假绿兜底，扩充 `TooManyRequests`/`BlockException`/`ParamFlowException` 429 映射与冷却词表；115 `_lookup_pickcode_by_fid` 遇 401/403/405/429/99 风控直抛禁退化扫盘放大 405；123 `_probe_123_download_url` 对入口/3xx/JSON 全程 `validate_outbound_url` 拦截内网与云元数据 SSRF 并复用 `_is_123_wrapper_url`；
>    - **跨子域同厂商 CDN 重定向精准保头 + 代理 401 先驱逐再刷链与按真实落点盘驱逐（`PB-06`/`PB-08`/`PB-09` / `INV-15`）**：`playback_contract.py` 新增 `strip_cross_origin_redirect_headers`（跨源恒剥 `Authorization`，仅严格 `.suffix` 命中显式同厂商 CDN 域族才保留 `Referer`/`Cookie`，仿冒域名全剥）并接入 `dl2_stream_proxy` 与 `primitives.probe_redirect_head_meta`；`dl2_redirect` 驱逐后清空局部死适配器引用；`/dl2/`、`:8097`、`/dav/` 三处统一记录 `active_account["drive_key"]` 并在 `_refresh_upstream` 先驱逐内存适配器再刷链，仅二次重试仍 401/403/412 才计鉴权冷却；
>    - **L1 Cython `.so` 不安全 `async def` 静态 AST 门禁（`PB-17` / `INV-19` · `scripts/check_architecture_bounds.py`）**：`HARD_ZERO_RULES` 新增 `NO_CYTHON_UNSAFE_ASYNC_HANDLER = 0`，自动读取 `core/core_manifest.json` 18 个后端编译模块并拦截本地 `async def` 裸传入 `Depends`/`Route`/`WebSocketRoute`。
> 2. **追剧列表固定 ID 排序 + 115 单集多链缺集升序补存队列 + `when_outdated` 双速软门控（`INV-17` · `frontend/src/utils/taskSort.ts` + `TasksPage.vue` + `services/{drama_share_autoupdate,drama_update_progress,tasks}.py` + `extensions/runtime/task_executor.py`）**：
>    - **追剧列表默认按固定 ID 排序**：抽离 `taskSort.ts` 纯模块，保留 `cloudautostrm_tasks_sort_mode_v1` 键，默认排序切换为 `'created'`（固定 ID 倒序，执行任务不再跳位），新增 `'id_asc'`（固定 ID 正序），同步补 `taskSort.spec.ts` Vitest 单测；
>    - **115 单集多链一次更新多集缺集升序补存队列**：`evaluate_share_candidate_upgrade` 新增合法单集增量放行（`upgrade_single_episode`，严守 `new_se > cur_se`、`>=150 MiB` 与单集体积/分辨率护栏）；新增 `build_pending_episode_share_queue`（同轮存在覆盖全包时全包绝对优先并清空队列，否则过滤库内已存与旧集、按集择优升序入队 `extra.pending_episode_share_queue`）；`TaskExecutor._execute_drama_all_links` 有界消费队列（单次 `<=6` 条、跳已存与 >7 天过期、单条失败不死锁、每条持久化并停留在最后成功集）；人工修改 `shareurl` 自动清空旧队列；
>    - **`when_outdated` 北京时区修复与 TMDB 滞后双速软门控**：`drama_update_progress.py` 启用 `_SH_TZ`（`Asia/Shanghai`）修复次日 00:00–07:59 UTC 误判；`resolve_drama_shareurl_update` 补齐 `not quality_recheck` 穿透；完结且集齐剧集保持硬跳过，连载中剧集按 `tmdb_lag_probe_hours`（默认 12h）与 `last_caught_up_probe_at` 放行慢速保底搜源。
> 3. **追剧状态机 5 处确定性缺陷一次收口（`INV-16` · `extensions/runtime/{task_executor,drama_executor}.py` + `services/{drama_quality_policy,task_stream_runner,drama_update_progress,drama_share_autoupdate}.py`）**：
>    - `task_executor.py` 在判重与洗版前从本地 `TMDBMediaCache` 预加载 `tmdb_series_title`（零外网 I/O），修复带自定义后缀任务名判重/洗版失效；
>    - `drama_quality_policy.py` 统一写入 `wait_deadline` 并在 `normalize_quality_state` 兼容迁移历史 `deadline_at`；
>    - `task_stream_runner.py` 新增 `_resolve_execution_saved_count` 替换幽灵字段 `execution.saved_count`，修复手动执行吞 `drama_saved` 通知与直存媒体库跳过 STRM/Emby 刷新；
>    - `drama_executor.evaluate_drama_schedule_skip_reason` 在 `force_bypass_quality_wait=True` 时无条件穿透星期排班，修复非播出日点击「立刻转存」被跳过；
>    - `drama_update_progress.py` 将库内进度与完结判定升级为 `(season, ep)` 维度，杜绝 `S01` 集数混充 `S02` 触发活跃续季任务自动误删；顺手补齐电影自动搜源按 `media_type="movie"` 取 `title`/`original_title` 且不被 `(season, episode)` 误过滤。
> 4. **123 云盘外网播放根治与起播提速（`WP-4` · `INV-11`/`INV-15` · `core/playback_contract.py` + `dl302_settings.py` + `schemas/dl302_settings.py` + `dl2_redirect*.py` + `routes/dl2.py` + `dl2_reverse_proxy.py` + `webdav_service.py` + `pan123_adapter.py` + `Dl302RoutingPanel.vue` + `useDl302State.ts`）**：
>    - **`pan123_transport` 默认值升级为 `wan_proxy` + 账号出站代理强制穿透**：在 `playback_contract.py` 定义单一真相源 `DEFAULT_PAN123_TRANSPORT = "wan_proxy"`，`should_proxy_pan123()` 新增 `has_account_proxy: bool = False`（`wan_proxy` 下即使内网但账号配独立代理亦强制穿透单跳流代，返回 `pan123-account-proxy`）；全后端回退、OpenAPI Schema、`api.gen.ts` 与前端「302 路由与加速」卡片同步对齐默认 `wan_proxy`（严格保留用户已显式保存的 `redirect`/`proxy`/`wan_proxy` 零覆写），使存量客户升级即自动生效「内网真 302 + 外网单跳流代」，根治外网直出 `cjjd19.com` 触发 `realc != arg_c (1010)` 与 `Referer` 防盗链失败；`:8097` 反代劫持 DEBUG 日志同步补录 `intranet=%s`；
>    - **补全 123 同厂商 CDN 信任域族 & `_probe_123_download_url` 有界多跳（最多 4 跳）解包**：`_SAME_VENDOR_CDN_FAMILIES` 123 域族补入 `123295.com`、`cjjd19.com`、`123592.com`、`123242.com`，确保 `123295.com ↔ cjjd19.com` 边缘节点跳转精准保留 `Referer`、恒剥 `Authorization` 且严拦仿冒域；`_probe_123_download_url` 升级为有界 4 跳循环（每跳 SSRF 校验 + 同厂商保头 + 嵌套 `210`/`auto_redirect=0` 自动续解，超 4 跳 Fail-Closed 抛跳数超限）；
>    - **123 Web `known_parent_fid` 单层快捷寻址 + 120s 短 TTL 目录缓存（12 次 `ls_dir` → 0–1 次）**：`Pan123Adapter` 新增线程安全有界 `_resolve_dir_cache`（120s / 256 项，仅缓存 `code==0` 有效目录，写操作与鉴权刷新失败自动失效）与 `resolve_download_by_path(..., known_parent_fid=...)`（命中叶目录直接取链、缓存漏找穿透刷新 1 次自愈、未命中无缝回退逐级缓存寻址）；`dl2_redirect.py` 批量查询 `DriveAccountLsdirCache` 透传父目录 `fid` 并优先排命中前缀候选，根治起播串行 12 次 `ls_dir` 触发 123 限流 600s 冷却。

---

## [v2.61.2] - 2026-12-10（零链接追剧×自动选号与保存路径重锚/反串剧守卫 + 123 云盘探测 Fail-Closed 与三模式传输策略 + 双进程 `:8001` 诊断日志同步与 TG Token 脱敏 + CI 跨测试 `SessionLocal` 防污染门禁，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 保持 **`v2.61.2`** / **`511`** 条路径〔`SharePreviewBatchItemOut` 新增可选只读字段 `share_title`/`root_dir_names`，`DL302ConfigOut`/`DL302ConfigUpdateIn` 新增可选字段 `pan123_transport`〕；6 道本地静态与换行门禁全 `0`〔含 `SWALLOW_BASELINE=0/0`、`NO_SHELL_IMPORT_CORE=0`〕；`scripts/sync_public_oss.py --dry-run` 8/8 防泄露门禁全绿；前端 `Vitest`〔7/7〕+ `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误；`Dockerfile` 与 `Dockerfile.oss` `BUILD_TAG=v2.61.2`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.61.2`）。
>
> 1. **零链接追剧 × 自动选号状态机根治（`INV-07` · `extensions/runtime/task_executor.py`）**：
>    - 新增 `_prepare_zero_link_drama_backfill()`，将零链接追剧任务的自动搜源回填前移至 `validate_schedule` 之后、`account_manager.init_for_tasks()` / `get_adapter_for_task()` 之前，命中后立即同步 `shareurl`、`account_name`、重锚 `savepath` 并按真实网盘类型初始化匹配适配器，彻底根治「自动选号 + 零链接」直接报错 `FAIL: 没有可用的驱动账号` 及多盘优先队列回落次盘时适配器错配隐患；
>    - 搜源未命中可用链接时，开启 `auto_search` 的任务优雅返回 `status="skipped"`（`stage="auto_search_backfill"` 附明确原因），未开启则返回「没有可用的分享链接」，不再误报缺驱动账号。
> 2. **推荐保存路径锚定防逃逸 + 跨盘自动重锚全栈闭环（`INV-08` · `services/savepath_reanchor.py` + `frontend/.../createTask/{savepathRecommend.ts,useCreateTaskForm.ts}`）**：
>    - 前端抽离纯逻辑模块 `savepathRecommend.ts`：自动选号（`dt === null`）无链无优先队列时自动回退默认最高优先级启用账号，确保首选「📥 落转存目录」准确命中账号默认转存目录/监控源目录；「🎬 直达媒体库」强制将相对 `category_rules.target`（如 `电视剧/国产剧`）锚定到账号默认媒体库/监控目标库（如 `/媒体库`、`/Emby`，无配置时保底 `/媒体库` 并防尾段重名套娃），杜绝逃逸至云盘根目录 `/电视剧/国产剧/...` 导致监控任务失盲；完整监听 `preferred_accounts` 变更与账号异步加载，并在 `extra.savepath_auto` 记录推荐模式/受管根/相对子路径与 `user_customized` 标志；
>    - 后端新增 `services/savepath_reanchor.py` 并接入 `drama_share_autoupdate.resolve_drama_shareurl_update()`：自动搜源或零链接回填跨盘命中另一网盘时，若用户未手改自定义路径，自动按同模式（转存目录→转存目录 / 媒体库→媒体库）重锚至目标网盘受管根（如夸克 `/转存目录/云初令(2026)` → 115 `/CMS/待转存目录/云初令(2026)`）；手改路径或编辑器改动路径严格保守不动。
> 3. **年份误判季号根治 + 标题清洗增强 + 新剧动态搜源门槛与双层反串剧守卫（`INV-09` · `extensions/runtime/guessit_fallback.py` + `services/{title_match,drama_content_guard,drama_share_autoupdate,share_preview_batch}.py` + `adapters/cloud115_adapter.py` + `schemas/task_browse.py`）**：
>    - `guessit_fallback.py` 全部 4 处季号提取接入 `_sanitize_guessit_season()`，拦截年份区间 `[1900, 2100]` 误入季号（如 `(2026)` 变 `S2026E05` 淘汰全部 `S01E05` 真源并锁死后续升级），若 TMDB 显式存在年季号仍正常保留；
>    - `title_match.py` 支持尾部截断未闭合括号（如 `【虞书欣/张云龙`）、`杜比音效`/`环绕声`/`全景声` 等中文音频噪词与“更新至 . 第 05 集”点号间隔进度提取；
>    - `share_preview_batch.py` / `cloud115_adapter.py` / `SharePreviewBatchItemOut` 提取并返回网盘真实 `share_title` 与顶层目录名 `root_dir_names`；
>    - 新增纯服务模块 `services/drama_content_guard.py` 落地：① TMDB 已播集数感知动态初始门槛（刚开播 ≤10 集新剧与电影按预期集数放宽文件数下限并校验均集体积 ≥80 MiB 防预告广告，老剧多集维持原门槛）；② 预览分档择优防单条假全集霸榜挤掉真实连载源；③ 双层反串剧硬拦（包内集数与宣称/已播严重背离如 24 集冒充 5 集直接拦截，同时放行多切条综艺如 8 期 38 文件；网盘真标题/目录出现连续 ≥2 字无关中文剧名且与 TMDB 简繁/去声调拼音/GB2312 首字母零重叠时硬拦，完整保护 `Y-云-C-令`/`YUNCHU`/`【Y】ún丨示刀丨今丶-1209`/`Y-雲-衤刀-另` 等防和谐混淆真源）；④ 候选排序将「集数一致度 + 标题/目录正相关度」置于原始文件数之前，并写入 `skip_content_mismatch` 可观测运行日志。
> 4. **7 层验证金字塔自动化基建接入 CI（`requirements-dev.txt` + `test_v2612_drama_fixes_and_properties.py` + `frontend/vitest.config.ts` + `.github/workflows/ci.yml` + `scripts/run_tests.sh`）**：
>    - 后端开发依赖引入 `hypothesis==6.170.36`（零侵入生产 `requirements.txt`），落地 `INV-07` `RuleBasedStateMachine` 状态机、`INV-08` 跨盘重锚性质、`INV-09` 年份季号/标题清洗/反串剧性质与真实对抗夹具，以及历史高危不变量 `INV-06`（`is_path_within` 路径穿越与同前缀兄弟目录 fuzz）样板；
>    - 前端引入 `vitest`（`pnpm test`）交付 `savepathRecommend.spec.ts` 7 项矩阵不变量测试并焊入 4-Job CI Job 3 与 `scripts/run_tests.sh`（顺手修复 `useDl302State.ts` 与 `Dl302CasTaskDialog.vue` `window.setTimeout` 句柄类型为 `number | null`）。
> 5. **123 云盘 `media load failed` 根治：探测 Fail-Closed + `params` Base64 解包加固 + 三模式传输策略（`INV-11` · `pan123_adapter.py` + `playback_contract.py` + `dl302_settings.py` + `dl2_redirect*.py` + `routes/dl2.py` + `dl2_reverse_proxy.py` + `webdav_service.py` + `backup_restore.py` + `Dl302RoutingPanel.vue`）**：
>    - **探测严格 Fail-Closed 与故障切换闭环**：`Pan123Adapter._decode_123_download_params` 兼容标准、无 `=` padding、URL-safe `-`/`_` 及 `parse_qs` 将 `+` 变空格的变体并拒绝非 HTTP(S) / 控制字符；探测请求清除 `Authorization`/`content-type`/`platform`/`LoginUuid` 等 API 污染头并携带 `Range: bytes=0-0`、`Accept-Encoding: identity`、`Referer: https://www.123pan.cn/`，对 `4xx/5xx`、HTTP 200 无 `redirect_url` 的 JSON 错页（`code=1010 forbidden realc` / `steal link v6`）与 HTML 拦截页一律抛 `RuntimeError`（杜绝伪绿返死链并毒化 20 分钟缓存）；同步修复 `dl2_redirect._dl2_exc_text()` 合并 `Dl2Error.detail` 透传至 `dl2_account_router` 冷却与适配器驱逐，并扩充 `steal link`/`realc`/`解包失败`/`非媒体响应` 冷却关键词；`resolve_download_by_path()` 补齐 `size` 与 `headers`，`probe_redirect_head_meta()` 对 123 附带 `Referer`；
>    - **123 三模式播放传输策略（零迁移）**：新增 `pan123_transport`（`redirect` 默认 / `wan_proxy` 仅外网单跳流代 / `proxy` 全局单跳流代），在 `/dl2/123/`、`:8097` 反代与 `/dav/` WebDAV 三入口统一经 `should_proxy_pan123()` 生效并经 `ensure_upstream_playback_headers()` 补齐 `Referer` 与 `User-Agent`；接入 `backup_restore` 声明式白名单与严格枚举校验，不触发 `:8097` 重载踢断在播流；前端「302 路由与加速」卡片内置三选项按钮组并在 `:8097` 劫持路径补充仅记主机名的脱敏 DEBUG 日志。
> 6. **双进程 `:8001` 播放面诊断日志独立落盘与热同步 + Telegram Bot Token 安全脱敏修复（`INV-10` · `net_safety.py` + `diagnostics.py` + `playback_sync.py` + `routes/dl2.py` + `main.py`）**：
>    - **P1 安全脱敏修复**：`net_safety.mask_secrets()` 与 `diagnostics._DIAG_EXTRA_MASK_PATTERNS` 同步补齐 URL 路径型（`/bot<id>:<token>/getUpdates`）与裸 Telegram Bot Token 正则脱敏，杜绝开启诊断模式后 `urllib3` DEBUG 日志泄露明文 Bot Token；
>    - **播放面 `:8001` 诊断日志全链路同步**：播放面按角色独立写入 `logs/diagnostic_playback.log`（彻底避免双进程争抢轮转损坏），冷启自动调用 `restore_diagnostic_mode_on_startup()`；控制面 `set_diagnostic_mode()` / `clear_diagnostic_logs()` 经 `/api/dl2/internal/sync` 实时同步（纯诊断同步提前短路，绝不重启 `:8097` 或清空直链缓存），`PlaybackStateWatcher` 增补向后兼容 5-tuple `diag_sig` 5 秒自动收敛，诊断包 ZIP 自动打包双进程日志。
> 7. **CI 跨测试 `SessionLocal` 污染根治与 `conftest.py` 永久不变量门禁（`INV-12` · `tests/conftest.py` + `test_v2455`/`test_v2480`/`test_v2481`/`test_v2490`/`test_audit_v2570_p0` + `test_v2612_123pan_diag_and_isolation.py`）**：
>    - 根治 `test_v2480 -> test_v2530` 及全仓另外 4 处测试在 monkeypatch `app.db.session.SessionLocal` 期间首次惰性导入服务模块导致临时库工厂跨测试泄漏的根因；在 `tests/conftest.py` teardown 落地 `INV-12` 机器门禁，扫描全部已加载 `app.*` 模块校验 `SessionLocal is _CANONICAL_SESSION_LOCAL`（发现泄漏立即自愈并当场 `pytest.fail` 精准指向污染源）；新增 `test_v2612_123pan_diag_and_isolation.py` 覆盖 5 项 `Hypothesis` 属性测试与 3 项零 Mock 隔离库闭环测试。

---

## [v2.61.1] - 2026-12-10（4K 画质等待识别与立刻转存后置联动全链修复 + 跨盘同步类 CASX 单文件实时进度细节闭环 + `:8097` HTTPS Brotli / 115 空 UA 防 403 / 零配置 STRM 自适应路径与客户端兼容加固，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.61.1`** / **`511`** 条路径；6 道本地静态/换行门禁全 `0`〔含 `NO_SHELL_IMPORT_CORE=0`〕；`scripts/sync_public_oss.py --dry-run --version v2.61.1` 8/8 防泄露门禁全绿；12 套隔离库联跑回归全绿〔含 `test_v2611_quality_sync_and_proxy.py` 17 项全绿〕；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误；`Dockerfile` 与 `Dockerfile.oss` `BUILD_TAG=v2.61.1`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.61.1`）。
>
> 1. **4K 画质等待识别全面加固与预演/执行完全对齐（`services/drama_quality_policy.py` + `extensions/runtime/drama_executor.py` + `services/task_transfer_plan.py`）**：
>    - **连写/中文超高清词 + 就近父目录优先 + 否决继承**：扩展识别 `4KHDR`、`4K60FPS`、`2160P60`、`4K高码`、`臻彩超高清` 等连写与中文分辨率标签（严格排除 `4kids`、`2024k` 等负例）；父目录解析改为自底向上就近优先，子目录显式分辨率（如 `/剧名 4K/1080P/EP01.mp4`）不被祖先 4K 反盖，子目录或文件名含「非杜比 / SDR」时自动否决祖先 DV/HDR 继承；统一将分享标题（`share_title`）规范前置进父路径，并补齐任务名上下文兜底，确保子目录场景下分享预演与真实执行判定 100% 一致；
>    - **无标识单集体积保守兜底（零假 4K 洗版）**：等待窗口内仅当文件分辨率为 `unknown`（无任何文本分辨率标识）且单集体积达到保守阈值（TV ≥ 2.0 GiB、Movie ≥ 8.0 GiB）时直接放行转存，显式标为 `1080p` 的大文件仍正常等待，且自动洗版路径绝不将无标识大文件误判为 4K 洗版。
> 2. **「⚡ 立刻转存」与全部追剧后置联动全链修通（`services/{task_drama_ops,drama_linked_pipeline,tasks}.py` + `extensions/runtime/task_executor.py`）**：
>    - `should_trigger_linked_sync_for_drama_execution` 放行 `status == "partial"` 且存在真实新增转存文件（`_has_new_files=True`）的任务；统一抽取账号解析逻辑支持 `task.account_name == ""` 自动回退默认启用账号，彻底解决「立刻转存」后未触发目录缓存刷新、关联同步、STRM 更新与 Emby 刷库的问题；
>    - `drama_linked_pipeline.run_cas_strm_stage` 遇 `rebuild_dl302_strm` 返回 `reason="strm_sync_running"` 时自动转入 `PostIngestPipeline.enqueue` 排队衔接，杜绝 STRM 并发占锁时静默丢弃后置刷新。
> 3. **跨盘同步类 CASX 单文件实时进度全栈闭环（`services/{sync_executor_dl302,sync_executor,sync_stream_runner}.py` + `frontend/src/lib/syncFile.ts` + `SyncFileRow.vue` + `SyncLogDialog.vue`）**：
>    - **后端统一主键、实时节流与中止收口**：原生同步与 `SyncExecutionFile` 统一以 `full_dst` 为唯一键并携带 `rel_path`、`done_bytes`、`progress_percent`、`speed_bps`、`elapsed_s`、`transfer_mode`、`stage_label`；进度流以 `active_files` + 去重 `recent_events` 防大量进度事件挤掉已完成项，传输中节流短事务落库、中止/异常保留已完成计数并强制清空 `active_files` 与收口残留 `syncing` 行，原生同步中途停止仍精准刷出已成功目录缓存；`GET /log/stream` 首帧即时推送消除 2s 空等；
>    - **前端类 CASX 实时进度详情 UI**：`SyncLogDialog.vue` 双源融合 SSE 与轮询（不让 DB 轮询擦除活跃态高精度字节/速率/百分比，终态锁定收口），新增顶部「正在传输」实时进度焦点区与「进行中」筛选胶囊（活跃项置顶），补齐 `reqSeq` 竞态防回写、`onBeforeUnmount` 清理与局域网 HTTP `execCommand('copy')` 复制回退；`SyncFileRow.vue` 升级为移动端零横向溢出的响应式双行卡片。
> 4. **`:8097` HTTPS Brotli 反代 P0 根治 + 115 空 UA 防 403 + 零配置 STRM 自适应路径与全客户端加固（`core/playback_contract.py` + `extensions/adapters/cloud115_adapter.py` + `routes/dl2.py` + `services/{dl2_redirect,dl2_redirect_parts/primitives,dl2_reverse_proxy,dl2_stream_proxy,webdav_service}.py` + `Dl302ReverseProxyPanel.vue` + `DocsPage.vue`）**：
>    - **HTTPS Brotli / 304 / HEAD / 多值响应头 / Emby 双前缀与 Cython `.so` Starlette 路由根治**：修复 `v2.61.0` Cython 编译后 `cython_function_or_method` 使 Starlette `Route`/`WebSocketRoute` 内部 `inspect.isfunction()` 判 `False` 引发 `:8097` 500 `TypeError` 的 P0 缺陷（以 `_AsgiAppWrapper(request_response/websocket_session)` 统一纯 Python 与 `.so` 包装行为，并在 `core/setup_cython.py --verify` 补齐真实 `:8097` ASGI 冒烟铁闸）；动态计算运行时 `httpx` 可解压编码集并在转发 `Accept-Encoding` 时收敛为受支持编码（Alpine 无 `brotli` 下自动收敛为 `gzip, deflate`，根治 HTTPS 经反代打开 Emby 网页黑屏与播放异常）；若上游强返未安装解码器的编码则完整保留 `Content-Encoding` 不剥头防裸吐乱码；改用 `multi_items()` + `resp.headers.append` 完整保留多条 `Set-Cookie` / `Vary`；`204`/`304` 及透传 `HEAD` 均直出空体 `Response`（保留未压缩真实 `Content-Length`、避免压缩 `HEAD` 伪造 0 长度与 HTTP/2 异常分块）；清理重复 `Date`/`Server` 头；兼容 `/emby/emby/` 与 `/jellyfin/jellyfin/` 双前缀 302 劫持及透传归一化防 404；
>    - **115 空/缺失 `User-Agent` 全入口防 403 + 流式代理 `Accept-Encoding: identity`**：统一 `DEFAULT_115_DOWNLOAD_UA` 单一真相源，`/dl2/115/`、`:8097`、`/dav/` 与 `HEAD` 探测遇到空/缺失 UA（如原生 Emby `:8096` 内置 `CoreHttpClientManager` 拉 `.strm`）自动切换单跳流式代理并携带与签发一致的 `User-Agent` 回源防 115 阿里云 OSS `403`（正常带 UA 客户端 100% 保持真 `302` 不变）；`dl2_stream_proxy` 出站默认显式声明 `Accept-Encoding: identity` 防 CDN 压缩破坏 Range 偏移；
>    - **零配置全自动自适应 `strm_path_map` + 原生客户端白名单补齐 + 脱敏/手册同步**：`map_emby_strm_path()` 在 `fallback_strm_root` 沙箱内（严守 `Path.resolve()` + `is_path_within` 防穿越与软链逃逸）新增有界 O(1) 前缀学习缓存、最长后缀逐级剥离（如 Emby 挂 `/media/strm/cloudautostrm/115/...` 自动命中 `/strm/115/...`）、填偏显式映射自动兜底以及单盘子目录偏移匹配（多盘同名冲突保守拒猜），真正留空即可开箱即用；`_NATIVE_PLAYER_UA_TOKENS` 补齐 `Yamby`/`Hills`/`Forward`/`HamHub`/`OKEmby`/`Swiftfin`/`Findroid`/`Streamyfin`/`AppleCoreMedia`/`AVFoundation`/`libmpv`/`media3`/`okhttp`/`MXPlayer`/`DanDanPlay` 防误拉回服务器中转；同步更新 `Dl302ReverseProxyPanel.vue`（脱敏提示与零配置路径说明）与 `DocsPage.vue`（全量 `307→302`、Lucky 禁改 UA、零配置映射及画质等待/排除关键词/同步实时进度条目）。

---

## [v2.61.0] - 2026-12-09（Open-Core 核心边车解耦 + Cython 原生 .so 编译保护 + 纯开源壳独立构建 + 自动化防泄露双仓发布流水线，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.61.0`** / **`511`** 条路径，全部内部与兜底路由 `include_in_schema=False`；6 道本地静态/换行门禁全 `0`〔含新增硬零架构红线 `NO_SHELL_IMPORT_CORE=0`〕；`scripts/sync_public_oss.py --dry-run --version v2.61.0` 8/8 防泄露门禁全绿；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误；`Dockerfile` 与 `Dockerfile.oss` `BUILD_TAG=v2.61.0`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.61.0`）。
>
> 1. **Batch A1–A3 · 双向回环契约、控制面全面解耦与 `NO_SHELL_IMPORT_CORE = 0` 硬零红线（`docs/CORE_PROTOCOL.md` + `core/{playback_contract,internal_token,error_catalog}.py` + `services/{core_client,playback_config,drive_provider_service}.py` + `routes/{core_internal,drive_provider_internal}.py` + 23 个控制面触点）**：
>    - **双向内部协议与鉴权加固**：沉淀 `docs/CORE_PROTOCOL.md`（Shell ↔ Core HTTP v1 标准契约）；抽取零服务依赖的 `core/playback_contract.py`（常量、异常、URL 锚点 HMAC、端口与 `rel_media_path`）；新增 `core/internal_token.py` 强制回环来源 + 恒定时间比对 `X-Core-Internal-Token`，`docker-entrypoint.sh` 启动自动生成随机 `CORE_INTERNAL_TOKEN` 注入双进程，Nginx 补齐 5 条内部前缀 `404` 外网封锁（`/api/dl302/internal/`、`/api/dl2/internal/`、`/api/notifications/internal/`、`/internal/`、`/api/internal/`）；
>    - **`core_client` 三态门面与开放驱动代理**：新增 `services/core_client.py` 统一封装 `external / inprocess / absent` 三态（禁用系统代理、零长 DB 会话、精确透传上游 `ApiError`、`absent` 态返回 `503 CORE_ENGINE_UNAVAILABLE` 或安全降级）；新增 `services/drive_provider_service.py`（独立 8 线程高优池 `drive-provider`、短会话释放 DB 后调适配器、冷适配器按账号加锁自动 `init()`、全 10 盘物理/逻辑 `root_fid` 防落根、原始 Cookie/分号分段凭据脱敏）与 `/api/internal/drive-provider/v1/*`；
>    - **控制面零直连与架构门禁锁死**：`routes/core_internal.py` 暴露 `/internal/v1/{prewarm,resolve,webdav/*,reverse-proxy/*,cas/*}` 内部通道，全部控制面播放/反代/WebDAV/预热/CAS/`library_migrate` 触点彻底迁至 `core_client`，并在 `scripts/check_architecture_bounds.py` 的 `HARD_ZERO_RULES` 锁死 `NO_SHELL_IMPORT_CORE = 0` 硬零门禁。
> 2. **Batch B / B-R · 纯开源壳独立冷启、Manifest 驱动 Cython `.so` 编译流水线与离线 Ed25519 钩子（`core_absent_fallback.py` + `api/router.py` + `main.py` + `services/diagnostics.py` + `core/` + `Dockerfile` / `Dockerfile.oss` / `default.oss` + `docker-entrypoint.sh`）**：
>    - **纯开源壳零核心独立启动**：新增 `routes/core_absent_fallback.py` 对 `/dl2/*`、`/dl/*`、`/dav`、`/dav/*`、`/api/dl2/*` 统一返回 `503 CORE_ENGINE_UNAVAILABLE`；将 `dl2` / `dl2_probe` 从 `api/router.py` 移至 `main.py::create_app()` 按 `is_local_core_available()` 动态挂载消除单例粘滞，`diagnostics.py` 解除顶层 `edge_gateway` 耦合；新增无 `core/` 依赖的 `Dockerfile.oss` 与单进程 `default.oss`，`docker-entrypoint.sh` 自动检测缺失核心并安全退回单进程控制面；
>    - **Cython 3.1.x 原生 `.so` 编译与永久免费离线钩子**：新增单一真相源 `core/core_manifest.json`（13 服务 + 5 路由 + 1 核心模块 = 19 模块）与 `core/setup_cython.py`（FastAPI/Pydantic 兼容指令集 + `CythonOptions.docstrings = False` + Linux `-O1 -fno-var-tracking-assignments` 与 `--jobs 2` 防 QEMU arm64 超时 OOM + `strip --strip-unneeded` + 删源码零残留断言 + 真 `TestClient` 异步路由 `--verify` 冒烟，同步修复 `dl2_stream_proxy.py` Cython 3.1.8 条件元组类型推断）；新增零联网纯离线 Ed25519 扩展位 `core/cloudautostrm_core/license_hook.py`（`FREE_ALL_FEATURES = True`，损坏/非 UTF-8 授权文件安全回落社区全功能免费版，只读挂载至 `/api/dl2/internal/health`）；`Dockerfile` 新增 `core-builder` 阶段与 `runtime` 层 19 `.so` / 0 源码硬断言。
> 3. **Batch C · 白名单防泄露开源壳同步器与双仓 CI/CD 流水线升级（`scripts/sync_public_oss.py` + `.github/workflows/{docker-publish,ci}.yml` + `Dockerfile` / `Dockerfile.oss`）**：
>    - **8 项零泄露阻断门禁同步器**：新增纯标准库 `scripts/sync_public_oss.py`，受控清空公开仓历史残留并保留 `deploy/`、`docs/WIKI.md`、`docs/images/`、`.github/ISSUE_TEMPLATE/`，按白名单导出并映射 `Dockerfile.oss → Dockerfile`、`default.oss → default`、自动清洗 `CHANGELOG.md` 本机路径并内置 8 项防泄露硬阻断门禁与 `--extract-release-notes`；清理 `rewrite_strm_prefix.py` 示例地址为 RFC 5737 文档 IP；
>    - **CI/CD 双镜像与防误推加固**：`Dockerfile` 与 `Dockerfile.oss` 补齐第 3 个 PyPI 官方回退源 `https://pypi.org/simple`；`docker-publish.yml` 固定目标镜像名 `ghcr.io/hufangchao123/cloudautostrm`（杜绝私有仓名误推 `-private`），新增 `sync-public-oss` Job 仅在完整镜像构建成功后经 `http.extraheader` 无落盘凭据同步公开仓 `main` + Tag 并幂等创建/更新 GitHub Release；`ci.yml` 接入 `sync_public_oss.py --dry-run`、完整镜像 `.so == 19` 断言及 `Dockerfile.oss` 实机冷启自动降级冒烟。

---

## [v2.60.4] - 2026-12-09（监控整理实时进度条与识别/校对提速 + 校对弹窗层级遮挡根治 + TMDB 缓存 50s 超时与切页取消 + 三端统一排除关键词与 `tmdb_season` 跳过未匹配 + `post_ingest` 无目标归为 skipped + 3 条网盘适配器尾项收口，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.60.4`** / **`511`** 条路径；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=386, catalog=424, missing=0`、`files=503, imports=5782, calls=7596, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；隔离库回归联跑全绿〔含 `test_v2604_batch1_progress_exclude_and_cache.py` 与全部 `test_v2590*.py` 等 **`61 passed, 0 failed`** + 13 套联跑 **`86 passed, 0 failed`**〕；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.60.4`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.60.4`）。
>
> 1. **监控整理实时进度落库、识别/批量校对安全提速与校对弹窗遮挡根治（`services/monitor_organize/{runner,planner}.py` + `routes/monitor_organize.py` + `MonitorModal.vue` + `OrganizeRunDrawer.vue` + `types/monitorOrganize.ts`）**：
>    - **实时进度落库与可视化进度条**：`runner.py` 新增 `_flush_run_progress`（`>= 1.2s` 节流、阶段切换强制落盘，纯节流遇 SQLite 锁错立即 `rollback()` 绝不毒化主会话，`force=True` 照常上抛），复用 `stats_json`/`message`/`log_text` 实时写入 `progress_phase`/`progress_label`/`progress_done`/`progress_total`/`progress_file`；前端 `OrganizeRunDrawer.vue` 运行中顶部展示实时进度卡片（精确百分比/脉冲条 + 阶段徽章 + 当前文件 + 实时增量日志），轮询提速至 `1500ms` 且运行期跳过空转 `/board`、脱离 `running` 终态时一次性拉取 `/board` + `/overrides`；
>    - **识别与批量校对提速**：识别前一次性预加载 `global_words`；仅非 `:memory:`/`StaticPool`/单 `Connection` 且 `len(todo) >= 4 & use_tmdb` 时启用 3 并发（工作线程读纯 Python 快照 + 独立短 `Session` + `fetch_override_details` 带锁批内去重缓存，按原 `todo` 索引确定性还原并支持协作 `should_stop()`）；`batch_override_plan_items` 批内共享规则/模板/魔法正则并去重查 TMDB 详情，循环外仅重算 1 次质量标与统计；
>    - **校对弹窗遮挡与上下文失效修复**：`MonitorModal.vue` 新增 `zClass`（默认 `z-[80]`），看板内单条与批量校对弹窗均传 `z-class="z-[90]"`（高于看板 `z-[82]`）；打开锁定 `runId`、`reset()` 同步重置全部子弹窗，缺失上下文显式 `toast.error` 提示，保存按钮补 `Loader2` 并在保存中禁关闭。
> 2. **TMDB 缓存 `/tmdb/cache/list` 50s 超时根治 + 切页取消（`services/tmdb_cache.py` + `api/tmdbCache.ts` + `TmdbCachePanel.vue`）**：
>    - `list_cache()` 改为直接 `COUNT(TMDBMediaCache.id)` + 两步轻量主键投影分页 + `defer(payload_json, update_weekdays_json)`，彻底消除巨型 JSON 溢出页扫表；前端接入 `AbortSignal`、`listAbort`/`schedulerAbort` 与递增 `reqSeq`，切换筛选/翻页及 `onBeforeUnmount` 自动取消在途请求并静默忽略 `ERR_CANCELED`。
> 3. **三端统一任务级「排除关键词」+ `tmdb_season` 跳过未匹配（`episode_seq.py` + `tmdb_season_matcher.py` + `system_settings.py` + `drama_executor.py` + `task_executor.py` + `tasks.py` + `task_share_preview.py` + `task_transfer_plan.py` + `planner.py` + `runner.py` + `routes/monitor_organize.py` + `backup_restore.py` + `routes/organize_hub.py` + `manual_organize_ops.py` + `organize_records.py` + 三端前端表单）**：
>    - **单一真相源与精准防误杀**：`episode_seq.py` 新增 `normalize_exclude_keywords`（中英文逗号/换行切分、去重保序、上限 50 条/64 字符）与 `match_exclude_keyword`（纯子串不区分大小写匹配文件名 `stem`，独立于 `variety_extra_policy` 与 `conv_pattern`）；`tmdb_season_skip_unmatched` 严格布尔校验，仅在最终生效模式为 `tmdb_season` 且 TMDB 分季剧集表非空且真正 **0 候选**未匹配时跳过（`ambiguous` 有候选待确认正片、上游空数据 Fail-Safe、压缩包 `allow_archives=True` 均严禁误跳）；
>    - **三端全分支闭环**：追剧（根目录 + 子目录 + 分享预览 + 转存预演，尊重手勾 `selected_fids`）、监控整理（命中排除词早退省 API、`locked_ov` 人工锁定优先、`clone_task` 完整克隆、`delete_task` 清理残留键、`backup_restore` 导出/严格布尔导入往返）、手动整理（云端 + 本地预览与执行，复用 `excluded`/`excluded_reason` 契约）；三端前端按最终生效模式（含继承全局 `tmdb_season`）所见即所得显隐并完整保留未触碰存量字段；`system_settings.py` 全部只读 `get_*` 切换为纯只读 `_read_monitor_organize_payload(db)` 根治隐式写库引发 SQLite 自死锁。
> 4. **`post_ingest_pipeline` 无媒体库目标归为 `skipped` + `v2.60.2` 3 条适配器尾项收口（`post_ingest_pipeline.py` + `cloud189_adapter.py` + `quark_adapter.py` + `uc_adapter.py` + `cloud139_adapter.py` + `guangya_adapter.py`）**：
>    - `post_ingest_pipeline` Stage 4 将 `no_enabled_target` 归为 `skipped`（不计入 `failed_stages`，不动 `media_post/refresh.py` 返回结构）；天翼 `CLEAR_RECYCLE` 接入 `_raise_if_batch_failed` 防 `failedCount > 0` 伪绿；夸克/UC `recycle_list()` 补 HTML 实体反转义；139/光鸭区分真实账号名与占位名（无真实账号名传 `None` 触发单号回退锁），光鸭刷新改走 `self._session.post(...)` 复用代理与长连接池。

---

## [v2.60.3] - 2026-12-09（STRM 首播全链路深度加固〔Batch 1 MediaInfo 两阶段局部查新/熔断解耦与 Tier-2 全形态片头续传 + Batch 2 `:8097` 反代/流式多窗落盘/189 SSRF·OOM 防护/声明式备份与前端观测收口〕，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.60.3`** / **`511`** 条路径；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=386, catalog=424, missing=0`、`files=503, imports=5756, calls=7557, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；12 套隔离库回归 **`73 passed, 0 failed`**；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.60.3`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.60.3`）。
>
> 1. **MediaInfo 预探测实机命中、熔断解耦与侧车联动（Batch 1 & 1-R：`services/mediainfo_sync.py` + `services/post_ingest_pipeline.py` + `services/dl302_strm.py` + `services/media_post/{strm,pipeline}.py` + `routes/library_health.py` + `telegram_bot/handlers_ai.py`）**：
>    - **两阶段局部查新 + 子目录/非管理员兼容**：`_find_emby_items_locally` 改为「无 `SearchTerm` 有界单页查新（`SortBy=DateCreated&Limit=100`）+ 老/原地替换条目净片名/剧集父 ID 回退」，支持 `strm_path_map` 反向映射、中文季目录识别、非管理员 `401/403` 自动降级 `/Users/Me` 与 `ok=False` 反伪绿；遇 HTTP `401/403/429` 或连续 2 次超时立即熔断当前目标，`.strm` `mtime > sidecar.mtime` 时刷新旧侧车；
>    - **独立并发槽与零状态毒化取消**：异步入库管线将 Stage 7 `mediainfo_preprobe` 投递至独立 `"mediainfo_preprobe"` 命名空间（`max_concurrency=1`）并通过 `_CombinedCancelEvent` 隔离单作业取消与全站 `_shutdown_event`，避免 Emby 超时阻塞 STRM/刷新；`media_post` 含 `REFRESH` 时延迟至刷新完成后入队预探测；多集目录清理孤儿 `.strm` 同步清理同 stem 侧车；手动 `/sync-mediainfo` 路由与 TG Bot 同步均兼容 Jellyfin 并切换短会话。
> 2. **Tier-2 全形态片头前缀续传、O(1) 多窗流式落盘与双进程清理聚合（Batch 1 & 2：`services/playback_accel.py` + `services/dl2_stream_proxy.py` + `routes/{playback,dl2}.py`）**：
>    - `dl2_stream_proxy` 统一覆盖无 Range、`bytes=0-` 与跨边界 Range 的 Tier-2 磁盘片头前缀秒回 + 上游尾段零缝续传；`prefetch_chunks`（`1..4`）在 `DL2_PROXY_PARALLEL` 未设时自动驱动并行窗口预取；新增 `HeadCacheStreamWriter` 以 O(1) 内存跨多窗口增量写 `.strmtmp.<12hex>` 并原子替换落盘（异常 `abort()` 自动清理）；上游带 `Content-Encoding` 或 chunked 时剥离 `Content-Length` 且不写块缓存，5 处错误返回补齐 CORS 与 `Access-Control-Expose-Headers`；
>    - 双进程模式下 `DELETE /api/playback/stream-cache` 经 `/api/dl2/internal/clear-head-cache` 转发至 `:8001` 真实清理片头缓存，并在 `:8001` 不可达时经 `stats_source="unreachable"` 与 `stats_error` 显式透出降级状态；单进程 `docker-entrypoint.sh` 同步补齐 `--timeout-keep-alive 75 --backlog 2048`。
> 3. **`:8097` 反代协议与安全边界深度加固（Batch 2：`services/dl2_reverse_proxy.py` + `services/dl2_redirect.py` + `services/dl2_redirect_parts/{primitives,prewarm}.py` + `services/playback_sync.py` + `routes/dl302_settings.py` + `services/webdav_service.py` + `core/net_safety.py`）**：
>    - **防误劫持渐进式转码与烧录字幕**：`/stream` 路径遇 `Static=false/0`、`SubtitleMethod=Encode`、非空 `TranscodeReasons` 或未显式 `Static=true/1` 且含编解码参数时透传 Emby（不凭 `MaxStreamingBitrate` 误拦直连），`PlaybackInfo` 仅对非转码源写 0-RTT 缓存并仅 `MediaSources[0]` 标记 `is_primary=True`；
>    - **协议与真实盘驱动收口**：兼容 `X-Emby-Authorization` 提取 Token/`DeviceId` 并注入 `DirectStreamUrl`；`DirectLink` 补 `resolved_drive_key` 驱动 `/dl2/cas/` 与 `/dl2/auto/` 浏览器 CORS 兜底、认证失效精准清理及下集预热；115 UA 记忆规范化 IPv4-mapped IPv6 且防同 NAT 跨设备串 UA；`effective_bypass_nets` 改为全局与目标 CIDR 并集；`Dl2PathNotFoundError` 主动逐出 `_pb_source_cache`；`302-head` 与 WebDAV 补 RFC 5987 `Content-Disposition` 及 `.m3u8` MIME；WebDAV 屏蔽底层原始异常细节；`_is_trusted_proxy` 解包 `::ffff:`；
>    - **189 跳转 SSRF/OOM 与非反代配置免重载**：`_resolve_189_final_cdn_url` 补 SSRF 校验、`Range: bytes=0-0`、`stream=True`（遇 200 大文件不读内存防 OOM）及禁用跨账号 Cookie；`PATCH /api/dl302/config` 与 `PlaybackStateWatcher` 拆分 `proxy_sig` 与 `dl_opt_sig` 并本地失效后刷新戳，修改非反代参数零重载 `:8097`；`find_next_episode_path` 切 `(account_id, parent_fid)` 索引与连续集号过滤（平铺电影目录不误预热），2 MiB 预取补 15s 截止与 3 跳安全重定向且不污染命中率。
> 4. **声明式备份恢复校验与 302 设置页前端收口（Batch 2：`services/backup_restore.py` + `services/dl302_settings.py` + `schemas/playback.py` + `routes/playback.py` + `services/audit.py` + `Dl302RoutingPanel.vue` + `Dl302ReverseProxyPanel.vue` + `useDl302State.ts` + `opsCenter.ts`）**：
>    - `backup_restore` 纳入 `dl302_settings.proxy_targets`（导出脱敏 `target_url` 凭据、导入保留脱敏旧凭据并经 `validate_proxy_targets` 校验与触发 `:8097` 重载）及 `dl302_settings`/`playback_accel_config` 严格布尔校验，导入后同步刷新播放加速缓存；`PUT /api/playback/accel-config` 启用 `StrictBool` 并记审计日志 `playback.accel_config.update`；
>    - 前端 302 路由页新增 `:8001` 统计不可达琥珀降级横幅、宽表 `min-w-[640px]`、未加载态禁点保存与刷新不覆写未保存表单草稿；反代卡片适配移动端单列与 `path_offset` 数值归零；Token 复制补 `execCommand('copy')` 兼容局域网 HTTP。

---

## [v2.60.2] - 2026-12-09（全 10 盘协议、限流与双进程 Token 刷新锁防坑热修〔天翼 189 批量失败校验与反转义 + 189/139/123 时间戳横向对齐 + 夸克/UC HTML 实体反转义 + 百度 31034 及高频限流精准接入 + 139 CDN `e`/`exp` 过期解析 + 139/光鸭跨进程刷新锁〕，纯后端零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；零前端业务组件改动；OpenAPI 升级至 **`v2.60.2`** / **`511`** 条路径；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=386, catalog=424, missing=0`、`files=503, imports=5727, calls=7511, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；4 套目标隔离库回归 **`37 passed, 0 failed`**；`Dockerfile` `BUILD_TAG=v2.60.2`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.60.2`）。
>
> 1. **天翼 189 批量任务防静默吞失败（`cloud189_adapter.py`）**：
>    - 新增 `_extract_batch_failures()` 与 `_raise_if_batch_failed(j, action_label)`：在 `delete`、`move_files` 与 `query_task`（`SHARE_SAVE`）轮询到 `taskStatus in (4, "4")` 后显式检查 `failedCount`/`failCount`（`>0`）与 `failedFileIdList`/`failedList`；
>    - `delete()` 遇 `failedCount > 0` 或 verify 后仍有 `remaining` 残留一律返 `code=1` 并透出失败详情（杜绝伪绿）；`move_files()` 遇批量失败抛异常转入单文件 `moveFile.action` 兜底（有 `failedFileIdList` 时优先仅对失败项单移）；`query_task()`（`SHARE_SAVE`）全败直接返 `code=1`，部分失败显式透出告警与失败数。
> 2. **三盘（天翼 189 / 移动 139 / 123 云盘）时间戳解析横向对齐 + 天翼文件名反转义（`cloud189_adapter.py` + `cloud139_adapter.py` + `pan123_adapter.py`）**：
>    - 三盘统一拒收 `bool`、非有限浮点与 `<=0`（防落库 `1970-01-01`），13 位毫秒级整数/纯数字串（`> 10_000_000_000`，修复天翼 `n if n > 1e12 else n` 笔误及 139 毫秒未除 1000）统一 `// 1000` 转 UTC 秒，带时区 ISO 串保留原 `tzinfo`，无时区字符串（含 139 14 位 `%Y%m%d%H%M%S` 与 8 位 `%Y%m%d`）统一按东八区 `UTC+8` 转 UTC 秒（消除 Docker UTC 容器 8 小时偏移）；
>    - `cloud189_adapter` 新增 `_normalize_cloud189_name()` 对列表/详情/分享/回收站及路径查找统一做 `html.unescape()` 并将转义单引号 `\'` 规范为 `'`。
> 3. **夸克 / UC 文件名 HTML 实体反转义与路径查找口径对齐（`quark_adapter.py` + `uc_adapter.py`）**：
>    - 两盘 `ls_dir`、`get_detail`（分享列表）与下载元数据提取（含夸克 TV download/streaming）对含 `&` 的 `file_name` 统一做 `html.unescape()`，并确保 `get_fids` 双向路径规范化与 `resolve_download_by_path` 按同一口径匹配防失配。
> 4. **百度 31034 / 110 错误码与全局高频限流精准接入（`baidu_adapter.py` + `drive_op.py`）**：
>    - `BaiduAdapter.ERROR_CODES` 补齐 `31034: "命中接口频控限制（31034），请稍后重试"` 与 `110: "Access Token 无效或已过期"`；
>    - `drive_op._RATE_LIMIT_TOKENS` 补齐精确词元（`"频控"`、`"errno=31034"`、`"code=31034"`、`"hit interface limit"`、`"访问上限"`、`"40140121"`、`"code=23018"`、`"errno=23018"`、`"http 405"`、`"status=405"`、`"code=405"`），并在 `classify_drive_error` 中确保 `"40140121"` 不被 `_AUTH_TOKENS` 中的 `"401"` 抢占（仍保留 `40140125` 鉴权与 `code=40501` 风控分类，绝不写裸数字防误伤文件名或 `fid`）。
> 5. **移动 139 / CDN 直链过期时间解析增强 + 139 / 光鸭双进程刷新锁闭环（`dl2_redirect_parts/primitives.py` + `cloud139_adapter.py` + `guangya_adapter.py`）**：
>    - `_parse_url_expiry()` 在 `("expires", "expire", "x-oss-expires", "t")` 基础上补齐 `"e"`, `"exp"`，同时支持 10 位秒级与 13 位毫秒级并严格忽略短整数（如 `e=1`），自动收紧短效直链缓存 TTL 预留 60s 缓冲；
>    - `GuangyaClientLite.refresh_token()` 与 `Cloud139Adapter._refresh_authorization_token()` 接入 `token_refresh_lock_context(drive_type, account_name)` 跨进程分布式锁 + DB 最新凭据双检复用 + `__lock_timeout__` 保护（100% 遵循 `ephemeral_preview_credential_guard` 沙箱守卫），实现全 10 盘 `:8000`/`:8001` 双进程 Token 刷新零竞态；补齐 `tests/test_v2602_netdisk_protocol_fixes.py` 全 6 项隔离回归测试。

---

## [v2.60.1] - 2026-12-09（全三端打通「我的自定义模板方案」+ 彻底消除高级正则双入口 + 清零 v2.60.0 终审两项后端微优化〔`stream-cache-stats` DB 配置覆写顺序 + CAS 404 按需秒传网络 I/O 零长 DB 连接占用〕，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；后端 `magic_regex` API/表与 TG Bot 保持 100% 不动以静默兼容历史老任务；OpenAPI 升级至 **`v2.60.1`** / **`511`** 条路径〔向后兼容扩展 `SharePreviewIn.custom_naming_template_id` 与 `GET /api/organize-hub/manual-organize/options` 返回 `custom_naming_templates`〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=386, catalog=424, missing=0`、`files=503, imports=5725, calls=7509, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；目标隔离库回归 **`40 passed, 0 failed`**；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.60.1`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.60.1`）。
>
> 1. **全三端打通「识别与命名中心 → 我的自定义模板方案（`custom_naming_templates`）」（`services/system_settings.py` + `extensions/runtime/task_executor.py` + `schemas/task_browse.py` + `services/task_share_preview.py` + `services/manual_organize_ops.py` + `TransferAndRenameSection.vue` + `useCreateTaskForm.ts` + `TmdbAndNamingSection.vue` + `SharePreviewDialog.vue` + `OrganizeTasksSection.vue` + `ManualOrganizeDrawer.vue`）**：
>    - **后端单一真相源 + 追剧执行/分享预览 + 手动整理选项**：`system_settings.resolve_custom_naming_template(db, template_id)` 精确解析自定义模板；`task_executor.py` 消费 `task.extra["custom_naming_template_id"]` 覆写剧集/电影模板（自动惠及 `drama_executor` 与 `auto_unarchive`，模板被删安全回退全站默认绝不报错）；`SharePreviewIn` 与 `task_share_preview._resolve_tmdb_preview_meta()` 同步透传并解析 `custom_naming_template_id`，确保预览与执行 100% 一致；`manual_organize_ops.get_manual_organize_options()` 向后兼容返回 `custom_naming_templates`；
>    - **三端联动 UI + 共享缓存失效**：新增共享 `useNamingCenterAdvancedQuery()`，设置页增删改自定义模板后实时失效 `['naming-center', 'advanced']` 与 `['manual-organize', 'options']`；追剧弹窗「命名与识别」主下拉框动态列出 `✨ 自定义模板：<name>`（选中写入 `extra.custom_naming_template_id` 并清空 `pattern`/`replace`、实时预览剧集/电影模板、完整保留 `extra` 存量键、引用已删模板安全回显不卡保存并透传分享预览），末项单任务手写正则更名为「自定义正则筛选 / 改名（仅当前任务 · 高级）」并明示定位；监控整理弹窗「单任务模板覆写」新增「套用自定义模板...」一键填入并刷新样例目录树预览；手动整理抽屉「输出命名模板」支持直选已存自定义模板并切为 `custom` 允许本次微调。
> 2. **设置页彻底消除高级正则双入口 + 监控/手动整理去重（`TransferAndRenameSection.vue` + `MagicRegexSection.vue` + `OrganizeTasksSection.vue` + `ManualOrganizeDrawer.vue` + `CommandPalette.vue` + `DocsPage.vue`）**：
>    - **平时隐藏、仅老数据或深链按需浮现维护**：`TransferAndRenameSection.vue` 侧栏 `specials_policy` 描述精简为「综艺槽位与 S00 特别篇策略」，仅当库内存在用户历史自定义正则或手工覆盖内置项（`!built_in || overridden`）或经 `?section=magic_regex&sub=magic_regex` 历史深链访问时，才在「3. 分版与特别篇」底部渲染默认收起（深链自动展开）的「历史高级正则规则（仅兼容维护，常规改名请用「2. 输出命名风格」）」维护区，普通用户在设置页只见「2. 输出命名风格」唯一入口；`MagicRegexSection.vue` 主卡仅显「自定义规则」（外包 `overflow-x-auto` + `min-w-[640px]`），7 条内置规则收进默认折叠二级区并带「已覆盖 N 条」徽章与 `canWrite` 门禁；
>    - **监控整理与手动整理去重**：`OrganizeTasksSection.vue` 移除电影/剧集文件名模板旁的「套用 `$规则...`」下拉框与多余 `useMagicRegexRulesQuery()` 请求，保留 `renderSampleTemplate` 对历史 `$XXX` 的实时预览兼容，并在编辑仍以 `$` 开头的老任务时展示温和只读提示（不静默改写）；`ManualOrganizeDrawer.vue` 移除 `magic_regex` 选项与无用状态；同步统一 `CommandPalette.vue` 与 `DocsPage.vue` 口径。
> 3. **清零 v2.60.0 终审两项后端微优化（`routes/playback.py` + `services/dl2_redirect.py` + `services/native_cas.py` + 隔离库回归测试）**：
>    - **`stream-cache-stats` 配置覆写顺序修正**：`routes/playback.py::get_stream_cache_stats` 将 `"config": cfg` 置于 `**head_stats` 与 `**playback_accel.get_cache_stats()` 之后，确保单/双进程下 DB 最新加速配置均不被 `:8001` 或本地缓存中的过期 `config` 覆盖；
>    - **CAS 404 按需秒传网络 I/O 零长 DB 连接占用**：`dl2_redirect._resolve_cas_manifest_link()` 不再将 `native_cas.rematerialize_cas_manifest_sources()` 包裹在 `_cas_short_db(...)` 内；`rematerialize_cas_manifest_sources(..., session_bind=...)` 在 `db=None` 时仅于快照启用账号纯字典及缺失 `hashes` 回退云端两处按需开启只读短会话，单路径锁等待与 `attempt_rapid_upload` 网络 I/O 全程零 DB 连接占用，并 100% 向后兼容传 `db` 的调用方与单测；补齐 `test_v2601_custom_naming_templates.py`、`test_stream_cache_stats_db_config_overrides_stale_remote_and_local_config` 与 `test_cas_rematerialize_no_db_connection_held_during_rapid_upload_io` 回归测试。

---

## [v2.60.0] - 2026-12-09（STRM 全平台客户端首播秒开优化〔自动增量 MediaInfo 预探测 + `:8097` 反代深度升级 + 302 `no-store` / 片头缓存三层协同〕+ 按云盘账号自定义整理冗余区目录 + 三波次轻量开机编排与 4 大守护防锁退 + 前端死代码清理与操作日志动态映射，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；自定义冗余目录与首播 MediaInfo 预探测配置分别落于既有 `SystemConfig("monitor_organize.redundant_account_dirs")` 与 `SystemConfig("playback_first_play_config")`，均纳入 `backup_restore` 声明式白名单，默认安全向后兼容；OpenAPI 升级至 **`v2.60.0`** / **`511`** 条路径〔新增 `GET/PUT /api/monitor-organize/redundant/settings`、`GET/PUT /api/playback/first-play-config`，双进程增强 `GET /api/playback/stream-cache-stats` 聚合 `:8001` 真实片头缓存与 `:8097` 反代指标〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=386, catalog=424, missing=0`、`files=503, imports=5724, calls=7504, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；隔离库核心回归全绿；前端 `gen-types`〔`511` paths〕+ `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.60.0`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.60.0-r1`）。
>
> 1. **按云盘账号自定义「整理冗余区」目录 + 四方联动防误伤（Stage 1 & 1-R：`services/monitor_organize/{redundant,runner,applier}.py` + `services/{drive_trash,library_dedup,library_episode_dedup,backup_restore}.py` + `routes/monitor_organize.py` + `RedundantSection.vue` + `OrganizeTasksSection.vue`）**：
>    - 新增 `SystemConfig("monitor_organize.redundant_account_dirs")`（`{ custom_enabled: false, accounts: { "<account_id>": "/自定义路径" } }`）与 `GET/PUT /api/monitor-organize/redundant/settings`（`TASK_READ`/`TASK_WRITE` + `MONITOR_REDUNDANT_PATH_INVALID` 强校验 + 审计标签），默认关闭对存量零影响；开启后按账号强接管整理任务冗余根目录，严格校验拒绝 `"/"`/`".."`/相对路径/控制字符/保留路径及与任意 `MonitorSource.dir_path` / `MonitorOrganizeTask.target_root` 的重叠（含重复斜杠折叠与云盘大小写不敏感）；
>    - **冲突 Fail-Closed 与四方联动**：`applier.py` 与 `runner.py` 在冲突策略为 `redundant`/`upgrade` 但未解析到合法冗余根时直接保守跳过绝不穿透覆盖；`drive_trash`、`library_dedup`、`library_episode_dedup`（防止洗版把自定义冗余区旧片误当在库正片）与 `backup_restore`（严格 `isinstance(..., bool)` 导入校验）四方同步感知自定义冗余目录；前端 `RedundantSection.vue` 新增总开关与按账号目录选择器，`OrganizeTasksSection.vue` 对已接管账号给出明确提示。
> 2. **前端低风险废弃死代码清理 + 操作日志动态模块映射（Stage 1：`services/operation_logs.py` + `OperationLogsPage.vue` + `api/opsCenter.ts`）**：
>    - 全仓核验 0 引用后清理 7 份前端孤立组件（`ItemTemplatesSection.vue`、`IdentifyTestSection.vue`、`OrganizeBoardSection.vue`、`SecuritySection.vue`、`NetworkAndConnectionsSection.vue`、`LibraryRepairSection.vue`、`HeaderLogButton.vue`）及 `opsCenter.ts` 废弃 `/templates` 包装（保留后端 `item_template` 表/路由零迁移与 `/notifications/templates`）；补齐 `drama_quality_policy`、`drive_trash`、`monitor_organize`、`strm_scrape`、`edge_gateway` 等中文模块映射与动态下拉枚举。
> 3. **STRM 全平台客户端首播秒开优化（Stage 2 & 2-R1/R2/R3：`services/mediainfo_sync.py` + `services/post_ingest_pipeline.py` + `services/dl2_reverse_proxy.py` + `services/playback_accel.py` + `services/dl2_stream_proxy.py` + `services/dl2_redirect_parts/{primitives,prewarm}.py` + `services/webdav_service.py` + `services/dl302_strm_parts/incremental_ops.py` + `fork-full/default`）**：
>    - **自动增量 MediaInfo 预探测（Emby + Jellyfin 双兼容）**：`mediainfo_sync.py` 抽出 `/emby/... → /...` 404 自动回退封装与局部增量预探测 `preprobe_recent_strm_items()`（`SortBy=DateCreated` 按变更父目录检索 + 严格路径段匹配彻底阻断跨剧侧车投毒 + 软链越界/`NAME_MAX=255`/原子临时文件清理护栏 + `AutoOpenLiveStream=False, IsPlayback=False, EnableTranscoding=False`）；在 `PostIngestPipeline` 中排于 `cas`/`prewarm` 之后并支持 `cancel_event` 0ms 停机取消，受 `changed_strm <= 50`、单批 `<= 15`、延迟 `10s`、115 `>= 3s`/其他 `>= 2s` 单并发低优避让门控，零额外流量顺手落盘 `*-mediainfo.json`（同步打通 115 实时增量 `incremental_ops` 触发口，上限 64 条）；
>    - **`:8097` 透明反代深度升级**：`REVERSE_PROXY_302_ENABLED` 默认升级为 `auto`（零目标零开销，配置有效目标即自动热启，仅显式设 `0/false/off` 强制关闭；同步对齐 `deploy/` compose 与 `.env.example`）；目标配置新增 `bypass_intranet`（默认 `false` 内外网统一 302，根治 Docker bridge `172.17.0.1`/Tailscale 被误判内网跳过 302）与 `bypass_cidrs`；`PlaybackInfo` 改写尊重 HLS Remux/纯转码决策并强制脱敏写回内网路径与 `dl2_url_token`，补全缺失 `api_key`/`MediaSourceId`/容器扩展名，建立按用户 Token 隔离的 0-RTT `_pb_source_cache`（与 `_emby_item_cache` 共享 epoch 失效），详情页浏览（`IsPlayback=false`）跳过抢跑预热，放行 `OPTIONS` CORS 预检并为 `HEAD` 补 CORS 头；新增双工 WebSocket 透明转发（`/embywebsocket`、`/socket`）、记忆非探针真实流 UA 赋能 115 抢跑、浏览器 Web 端 CORS/Mixed Content 及代理盘单跳直出（透传客户端 `User-Agent` 防 115 403）与下集自动预热；
>    - **全端 302 `no-store` 协议统一 + 3 层片头缓存闭环**：`/dl2/`、`:8097` 与 `/dav/` 统一发 `302 Found` + `Cache-Control: no-store, no-cache, must-revalidate` + RFC 5987 安全 `Content-Disposition`（修复纯中文文件名回退 `video{ext}`、消除重复头）；Nginx `/dl2/` 与 `/dav/` 补齐 `proxy_buffer_size 32k; proxy_buffers 4 32k;`；`probe_redirect_head_meta` 补有界进程缓存并拒收 HTML/JSON 投毒；`playback_accel` 重构为 `(drive_key, fid, file_size)` 绑定键 + 锁外随机原子写盘并接入 `dl2_stream_proxy` 与夸克/UC/光鸭 2 MiB 独立 Session 防毒预取；双进程下通过 `PlaybackStateWatcher._last_accel_sig` 与 `accel_only` 轻失效同步片头缓存配置，绝不误重启 `:8097` 或清空全量 302 缓存。
> 4. **三波次轻量开机编排器 + 4 大守护防 SQLite 锁退出 + 302 设置页前端开关与观测面（Stage 2-R1/R3 & Stage 3：`services/startup_sequencer.py` + `main.py` + `task_scheduler.py` + `monitor_organize_scheduler.py` + `telegram_bot_manager.py` + `telegram_user_monitor.py` + `life_115_daemon.py` + `playback_sync.py` + `routes/playback.py` + `Dl302ReverseProxyPanel.vue` + `Dl302RoutingPanel.vue` + `useDl302State.ts`）**：
>    - 落地轻量三波次开机编排器 `StartupSequencer`（`RLock` 防重入死锁 + `stop_event` / `queued` 0ms 取消）：Wave 0 仅迁移与脏锁清理立即 `yield` 让 Web 与播放 1 秒就绪，Wave 1（`T+3~8s`）依次拉起 TG Bot / TG 个人号 / 本地监控 / APScheduler（仅 `<20s` 短间隔推迟 20s 首发，长间隔保持默认且 `jitter` 直传 `trigger`），Wave 2（`T+20~45s`）错峰恢复 115 实时守护与 `lsdir`/`static` 续扫；
>    - 全面加固 4 大常驻守护（`telegram_bot_manager`、`telegram_user_monitor` 恢复指数退避防 FloodWait、`life_115_daemon`、`playback_state_watcher`）`_run` 首行初始化读库与停机立即 `break`，反代自愈限定仅无运行监听且为暂态读库错误时指数退避重试，绝不踢断健康端口在播流与 WS；
>    - 新增 `GET/PUT /api/playback/first-play-config`（严格校验转 400 + 审计日志）及双进程 `GET /api/playback/stream-cache-stats` 聚合 `:8001` 真实片头缓存命中率与 `:8097` 反代指标；现有 302 设置页补齐 `bypass_intranet` / `bypass_cidrs`、反代 `auto`/`off` 状态栏与 Docker bridge 端口说明、MediaInfo 自动预探测与侧车开关及真实片头缓存/`:8097` 指标观测。
> 5. **发布前热修：同步任务 / 追剧任务双向防孤儿关联与编辑窗一键解绑/清空（`services/task_drama_ops.py` + `routes/sync_tasks.py` + `services/telegram_bot/actions.py` + `services/{tasks,sync_tasks}.py` + `hooks/mutations/{sync,tasks}.ts` + `PluginsAndAdvancedSection.vue` + `useCreateTaskForm.ts` + `CreateSyncSheet.vue`）**：
>    - **读端 `INNER JOIN` 过滤 + 历史孤儿自清**：`task_drama_ops`（批量与单任务）、`routes/sync_tasks.py`（列表/新建/编辑）与 `telegram_bot/actions.py` 查询 `SyncTaskDramaLink` 统一 `INNER JOIN SyncTask` / `INNER JOIN Task` 杜绝已删任务的孤儿 UID 吐给前端；`services/tasks.py::_replace_sync_links_for_drama` 与 `services/sync_tasks.py::_replace_drama_links` 校验前自动放行并剔除库内原已挂在当前任务上的历史孤儿 UID，对新传入的不存在伪造 UID 仍严格返回 `400 TASK_SYNC_TASK_NOT_FOUND` / `400 SYNC_DRAMA_TASK_NOT_FOUND`；
>    - **前端双向缓存联动 + 弹窗解绑/清空防死局**：增删改同步任务与追剧任务成功后双向失效 `['tasks']` 与 `['sync-tasks']` 根治 5 分钟 `staleTime` 残留；追剧编辑弹窗将「暂无同步任务」与「已选执行顺序」解耦，即使列表为空也展示残留关联项并标「已删除」徽标，补齐单行「移除（解绑）×」与标题栏「清空全部」按钮；`useCreateTaskForm.ts` 与 `CreateSyncSheet.vue` 在列表已加载时自动过滤失效 UID 并在同步编辑窗同步提供「清空全部」与失效项移除，彻底杜绝卡死保存。
> 6. **CAS 播放链路云端副本被删按需重新秒传自愈 + TG 守护全量测试收口（`services/native_cas.py` + `services/dl2_redirect.py` + `services/playback_sync.py` + `services/telegram_user_monitor.py` + `extensions/runtime/telegram_bot_manager.py`）**：
>    - **按需重新秒传自愈与 single-flight 防风暴**：`native_cas.rematerialize_cas_manifest_sources()` 复用 `_get_legacy_cas_lock`（同线程可重入防回退死锁）对并发 HEAD + Range 仅执行 1 次秒传，锁内二次读取本地清单直接复用新 `fid`；内置 60s / 上限 2048 条有界失败冷却（哨兵 `None`）防全盘未命中时打爆网盘 API；利用清单内 `hashes`/`size` 按 `allowed_drive_keys` 与 `exclude_account_ids` 优先级调 `attempt_rapid_upload(..., dedupe=False)`（`try...finally` 精准 `AdapterFactory.clear_cache`），缺失有效 `hashes` 时回退 `resolve_or_convert_legacy_cas_from_cloud(..., force_refresh=True)`；成功后剔除确认 404 的失效 source（保留未尝试/白名单外其他 source）并原地原子覆写 `read_local_cas_manifest` 命中的精确本地清单路径；
>    - **`_resolve_cas_manifest_link()` 严格按 404 触发透明恢复**：仅当所有可尝试 source 均失败且存在 `Dl2PathNotFoundError`（绝不在 401/403/429/超时等非缺失错误时误触发）时调用自愈并用新 `fid` 立即返回 `302` 直链，全盘未命中则保留 `404` 语义与明确诊断；
>    - **全量测试收口**：修复 `telegram_user_monitor._run()` 读取配置异常未走 `_stop.wait(backoff)` 致全量 CI 挂起，以及 `telegram_bot_manager._load_runtime()` 只读查询调用 `db.commit()` 的回归问题。

---

## [v2.59.0] - 2026-12-09（追剧 / 电影高画质延迟等待窗口 + 四道安全护栏自动洗版升级 + 10 盘先落地校验再安全回收 + 全栈 UI / 通知 / TG Bot「⚡ 立刻转存」闭环，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；全局策略与任务运行态分别落于既有 `SystemConfig("drama_quality_policy")` 与 `Task.extra_json["quality_policy" | "quality_state"]`，默认关闭 `enabled=False`，100% 向后兼容存量任务；OpenAPI 升级至 **`v2.59.0`** / **`509`** 条路径〔新增 `GET/PUT /api/settings/drama-quality-policy`、`POST /api/tasks/{task_id}/quality/flush-pending`，向后兼容扩展 `POST /api/tasks/{task_id}/plan-transfer` 与 `GET /api/tasks/progress-summary`〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=385, catalog=423, missing=0`、`files=502, imports=5653, calls=7390, issues=0`〕；15 套目标隔离库同进程回归 **`129 passed, 0 failed`**；前端 `gen-types`〔`509` paths〕+ `vue-tsc --noEmit` + `pnpm build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.59.0`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.59.0`）。
>
> 1. **追剧 / 电影画质策略核心引擎、三层作用域继承与黄金兜底等待窗口（Stage 1 & 1-R：`services/drama_quality_policy.py` + `services/system_settings.py` + `routes/system_settings.py` + `services/backup_restore.py` + `services/task_transfer_plan.py` + `runtime/{task_executor,drama_executor}.py` + `routes/tasks.py` + `services/task_drama_ops.py`）**：
>    - **单一画质解析真相源**：统一解析分辨率（4K/1080p/720p/SD/unknown）、HDR/DV 形态（区分双层 HDR10+DV 与纯 DoVi）及两层枪版拦截（无歧义词恒拦截，短歧义词自动避开正规数字/蓝光片源、繁体字幕 `[TC]`/`CHS&TC` 与片名开头词），电影 `ep_key` 强制归口 `"MOVIE"` 防 `007` 等数字片名误判；
>    - **三层继承 + 黄金观影截止时刻**：全局开关与 `scope`（`all` / `tv_only` / `movie_only` / `custom`）→ 内容分档（`tv` / `movie` / `anime` / `variety`）→ 单任务 `extra.quality_policy`（`inherit` / `custom` / `disabled`）；等待截止时刻取 `min(first_seen + wait_max_hours, 当天本地 wait_cutoff_time)`，首见已晚于当日截止时刻则直接放行不跨天傻等；同批次同集多分辨率先按 `(rank, prefer_hdr_bonus, file_size)` 择优去重，避免同时转存或误挂起；`quality_state` 自动按 TTL 裁剪防 `extra_json` 膨胀；
>    - **接口与备份闭环**：新增 `GET/PUT /api/settings/drama-quality-policy`（`TASK_READ`/`TASK_WRITE` + 严格类型/越界校验 + 审计日志）、`POST /api/tasks/{task_id}/quality/flush-pending`（`TASK_RUN` 零长 DB 会话绕过等待窗口立刻转存并按需联动同步）并将 `drama_quality_policy` 纳入 `backup_restore` 声明式导入导出白名单。
> 2. **自动洗版升级（Cutoff）+ 四道防假 4K / 防互洗护栏 + 10 盘先落地校验再安全回收（Stage 2 & 2-R：`services/library_episode_dedup.py` + `services/drama_quality_policy.py` + `services/drive_trash.py` + `services/drama_share_autoupdate.py` + `services/task_transfer_plan.py` + `runtime/drama_executor.py` + `services/ai_agent/tool_groups/tasks_workflows.py`）**：
>    - **零外网 API 详版库内索引**：新增 `collect_library_existing_episodes_detailed()` 主键游标聚合本地 `DriveAccountLsdirCache` 与 `MonitorFileRecord`（过滤回收/冗余/蓝光内部碎片、跨账号整理清源 `fid`、路径型网盘按目标路径归一、隔离本地与云盘索引）；
>    - **四道洗版安全护栏**：① 封顶（Cutoff，`cutoff_rank >= 4` 时方允许 4K SDR → 4K HDR）；② 单集冷却期；③ 近期入库时间窗（`ingested_at=None` 保守跳过防误洗老剧）；④ 防假 4K 与无分辨率旧片保护（严格高一档升级、拒收未知体积、校验体积倍率与分档最小 MiB 下限、禁止 720p 或 1080p 反洗未知分辨率/大体积旧片）；
>    - **先落地校验再安全回收旧版**：洗版后置流程通过 6 道安全门控（有效新 `fid`、防自删与同名延迟改名 `save → recycle old → rename new`、暂存目录分流、`old_file_action=keep` 跳过、跨账号保护、`get_drive_safe_trash_capability()` 前置阻断迅雷/光鸭物理强删）；调用 `drive_trash.trash_drive_files(..., permanent=False, require_safe_trash=True, path_hints=...)` 安全移入回收站/软删隔离区后同步 `cache_freshness_coordinator(wake_monitor=False)` 与 `apply_instant_cloud_delete_strm_sync()`；
>    - **搜源复查与观测面**：`drama_share_autoupdate` 对含等待集数或 48h 内未达封顶的任务保持 2–2.5h 自动复查（连空切 12h 慢速冷却并保留 Top 3 同集更高画质候选），`build_drama_progress_summary()` 与 AI 工具 `list_drama_tasks` 统一透出等待/洗版计数。
> 3. **全栈前端配置与任务交互 + 通知 / Telegram Bot「⚡ 立刻转存」闭环（Stage 3：`DramaQualityPolicyPanel.vue` + `TransferAndRenameSection.vue` + `useCreateTaskForm.ts` + `PluginsAndAdvancedSection.vue` + `TaskCard.vue` + `TaskListRow.vue` + `TasksPage.vue` + `notifications/{task_notify,sender,legacy_notify}.py` + `task_stream_runner.py` + `telegram_bot/{callbacks,formatters,actions,handlers_task}.py`）**：
>    - **全局与单任务配置 UI**：在「系统设置 → 识别与命名中心」左侧 `SettingsSubRail` 新增第 4 项 `4. 画质等待与洗版`（零二级横向 Tab、严格只读权禁用、保留未触碰子字段与严格整型/浮点清洗、四道护栏高级参数默认折叠）；新建/编辑追剧任务居中毛玻璃弹窗新增默认折叠「画质策略覆盖」区块（`inherit`/`custom`/`disabled`），编辑提交严格深拷贝保留后端存量 `quality_state`/`manual_full_upgrade`/`auto_search` 运行态键；
>    - **任务胶囊、立刻转存与预演徽标**：`TaskCard` / `TaskListRow` / 追剧进度总览展示「等待高画质 N 集」「已洗版 N 集」「暂无更高画质源」胶囊与受 `TASK_RUN` 保护的防连点「立刻转存」按钮（严格按 `res.ok` 反馈 Toast 绝不伪绿并刷新列表与进度）；转存预演弹窗新增 `upgrade_count` / `waiting_count` / `wait_deadline` 统计卡片、逐项洗版（旧 → 新画质）及等待/枪版/超体积/纯 DV 拦截徽标；
>    - **通知与 TG Bot 回调闭环**：`build_task_section()` 展示本次等待高画质数量、兜底时刻与洗版明细（如 `S01E05 1080p → 4K`）；TG Bot 任务详情卡与等待高画质通知在 `pending_wait_count > 0` 时附带「⚡ 立刻转存」内联按钮（`tsk:qflush:<task_id>`），严格校验管理员权限后复用 `task_drama_ops.flush_pending_quality_wait` 返回真实成功/失败结果。

---

## [v2.58.3] - 2026-12-08（网站与 TG 机器人接入交流群 `@cloudautostrm` + 重启启动通知 + NFO 补全后自动通知 Emby 局部刷新 + AI 别名核验与增量审计 P0/P1/P2 全量加固，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.58.3`** / **`507`** 条路径〔向后兼容扩展 `/api/health` 返回 `telegram_group_url` / `telegram_group_handle`、`POST /api/strm-scrape/items/{item_id}/scrape` 的 `notify_emby`、`StrmScrapeRunIn.notify_emby`、`StrmScrapeAiApplyIn.notify_emby`、`StrmScrapeAiPreviewOut.skipped_locked` 与 `StrmScrapeAiApplyOut.{skipped_locked,deferred_rescrape}`〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=385, catalog=423, missing=0`、`files=501, imports=5574, calls=7285, issues=0`〕，`structure_metrics` 确认 `schemas -> services = 0`；15 套目标隔离库回归 **`150 passed, 0 failed`**；前端 `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.58.3`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.58.3-r2`）。
>
> 1. **网站与 Telegram 机器人接入官方交流群 `https://t.me/cloudautostrm`（`core/version.py` + `routes/health.py` + `telegram_bot/{formatters.py,telegram_bot_manager.py}` + `Header.vue` + `LoginPage.vue` + `api/health.ts`）**：
>    - `version.py` 新增单一来源配置 `APP_TELEGRAM_GROUP_URL = "https://t.me/cloudautostrm"` / `APP_TELEGRAM_GROUP_HANDLE = "@cloudautostrm"`（支持 `APP_TELEGRAM_GROUP_URL` 环境变量覆盖或设为 `none`/空串关闭，严格 `urlparse` 白名单校验 HTTPS `t.me`/`telegram.me` 链接且零查询串/片段/控制符注入），并随 `GET /api/health` 下发；
>    - Web 端顶栏快捷图标区、用户下拉菜单与登录页底部统一读取 `/api/health` 并经 `safeExternalHttpUrl` 安全渲染（初始置空防关闭群聊时首屏短闪）；
>    - Telegram 机器人在进程启动/重启初始化并注册完指令菜单后，自动向管理员推送一次启动就绪通知（状态锁隔离指令注册与重启通知标识，支持失败有限退避重试且切代理不重复轰炸），并在启动通知及 `/start` `/menu` 首页消息尾部统一附带 HTML 转义后的 **`💬 TG 交流群: @cloudautostrm`**。
> 2. **NFO 补全后自动通知 Emby 局部刷新 + 刮削按钮去重与 AI/SQLite 4 项加固（`tmdb_cache.py` + `identify_cache.py` + `identify.py` + `strm_scrape/{scraper,ai_assist}.py` + `organize_records.py` + `StrmScrapeSection.vue` + `StrmScrapeAiPreviewModal.vue`）**：
>    - **NFO 补全联动 Emby 局部刷新**：`scrape_items()`、`submit_scrape_job()`、`scrape_one()`、`rematch_item()` 与 `apply_ai_fallback_approvals()` 支持 `notify_emby=True`（前端工具栏及单条重刮透传控制），补全成功后按 100 目录分批入队 `PostIngestPipeline`（`want_media_refresh=True`，`min_depth_offset=2` 绝不上卷至 `/strm/<account>` 且 `want_strm=False` 跳过全表死链巡检）局部刷新 Emby/Jellyfin/Plex，绝不触发全库重扫；
>    - **SQLite 缓存短会话隔离与 AI Top-3 别名核验**：`db/session.py` 抽取共享 `isolated_short_session()` 与 `sqlite_session_holds_write_lock()`，全面解耦 `tmdb_cache`、`tmdb_search_cache` 与 `identify_cache` 对调用方 `Session` 的事务与 SQLite 同线程写锁自死锁；`identify._apply_ai_stage()` 将异语别名表核验扩至前 3 名，解决总集篇占首位时正片被漏检（如 `电锯人 (2022)/S01.1080P`）；
>    - **UI 交互去重与追剧 AI 打标对齐**：`StrmScrapeSection.vue` 顶部主按钮始终针对当前筛选范围、底部勾选批量条专做已勾选条目操作；`organize_records.derive_identify_source()` 同步识别追剧任务的 `AI 兜底识别` 日志为 `AI 救回`，并联合 `reason` 与 `error` 推断避免失败错误遮蔽原识别来源。
> 3. **v2.58.0–v2.58.3 增量审计 P0 / P0-R / P1 / P2 全量闭环（`F-B01~F-B04`、`P0-R1~P0-R2`、`F-M01~F-M09`、`F-m01~F-m09`）**：
>    - **P0 阻断止血与二阶收口**：`classify_tmdb_detail_result()` 显式区分真 HTTP 404 与 429/5xx/熔断/刷新锁冲突，杜绝限流熔断期间误清空 `tmdb_id` 或写入伪 404；`ai-preview` / `ai-apply` 与 `_apply_outcomes_to_db` 全链守住 `locked=True` 与隐藏/备份目录保护并配 LLM 阶段零 DB 连接 + 全局并发上限；修复 `/api/tmdb/cache/refresh` detached `db.refresh` 500 与 SQLite 同线程写锁自死锁；
>    - **P1 后端契约与 AI 防幻觉**：对齐 `StrmScrapeAiApprovalIn`（`reason<=500` / `item_ids<=2000` / `year>=1870`）与 `StrmScrapeAiPreviewIn.item_ids<=2000`，排除 `bool` 混入并跨 approval 去重；`ai-apply` 审计与索引落库同事务提交并在 `reused=True` 时显式返回 `deferred_rescrape=True` 反伪绿；`ai_provider` 熔断器加锁且过滤 `NaN`/`Inf`/`bool`，`identify.py` 新增轻量单次详情核验 `fetch_tmdb_detail_lightweight()` 与候选白名单防幻觉；
>    - **P2 前端所见即所操作、竞态与卫生收口**：`StrmScrapeSection.vue` 顶部「AI 兜底预览」同步遵循 `locked_only`/`identify_source` 禁用守卫、`selectKpiFilter` 清零 `identify_source`、单刮透传 `notify_emby`；`StrmScrapeAiPreviewModal.vue` 接入 `canWrite` 权限门禁、`deferred_rescrape` 改弹 `toast.info`、提交前截断 `reason<=500`、`applying` 期间禁用全部复选框与锁定开关；`OrganizeRecordsPage.vue` 补齐 `reqSeq` + `AbortController` + `SILENT`（`X-Silent-Toast`）消除双 Toast、`route.query.status` 白名单与切页复位、翻页 `:disabled="loading"`、清空搜索取消防抖与卡片头 `flex-wrap`；后端消除 `schemas/strm_scrape.py -> services` 反向依赖并补齐 `__all__`，清理 `apply_identify_source_filter` 死 `LIKE` 条件。

---

## [v2.58.2] - 2026-12-08（STRM 刮削两步式「AI 兜底预览 → 勾选同意并补全」+「整理记录 / STRM 刮削」全量识别来源标签与「仅看 AI 兜底」筛选，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.58.2`** / **`507`** 条路径〔新增 `POST /api/strm-scrape/ai-preview` 与 `POST /api/strm-scrape/ai-apply`，向后兼容扩展 `GET /api/strm-scrape/items` 与 `GET /api/organize-hub/records` 的 `identify_source` 筛选参数〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=385, catalog=423, missing=0`、`files=501, imports=5545, calls=7232, issues=0`〕；目标隔离库回归 **`86 passed, 0 failed`**；前端 `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.58.2`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.58.2`）。
>
> 1. **STRM 刮削两步式「AI 兜底预览 → 勾选同意并补全」（`services/strm_scrape/ai_assist.py` + `routes/strm_scrape.py` + `schemas/strm_scrape.py` + `ai_provider.py` + `identify.py` + `StrmScrapeAiPreviewModal.vue` + `StrmScrapeSection.vue`）**：
>    - **纯只读 AI 预览接口（零长 DB 会话 + 按作品合并）**：新增 `POST /api/strm-scrape/ai-preview`（`require_permissions_scoped(TASK_RUN)` 零 `get_db`，短会话读取候选条目后即释放 DB 连接；默认仅处理未锁定「存疑 / 失败」作品或用户显式勾选条目，同剧多集自动按作品目录合并仅调用 1 次 AI，单批上限 5/10/20 部作品防烧 Token，纯只读不写 NFO 与 DB）；同步增强 `ai_provider.SYSTEM_PROMPT` 与 `identify._apply_ai_stage` 支持 AI 输出中/英双语 `search_queries` 并结合 TMDB 别名表二次交叉核验，提高中文谐音与异语片名命中率；
>    - **肉眼确认后「同意并写入 NFO」**：新增 `POST /api/strm-scrape/ai-apply`（`TASK_WRITE + TASK_RUN`，审计标签 `strm_scrape.ai.apply`），严格仅回填用户在居中毛玻璃预览弹窗 `StrmScrapeAiPreviewModal.vue` 中明确勾选同意的作品条目（可选写入后自动锁定匹配防覆盖），并自动排队异步写盘 NFO 与海报；弹窗顶部实时汇总本批评测作品数、AI 救回数、TMDB 命中数、未命中数、耗时与当前模型名，未配置 AI 时给出快捷跳转入口。
> 2. **「整理记录」与「STRM 刮削」全量识别来源标签 +「仅看 AI 兜底」筛选（`services/organize_records.py` + `routes/organize_hub.py` + `services/strm_scrape/{ai_assist,scraper}.py` + `OrganizeRecordsPage.vue` + `StrmScrapeSection.vue`）**：
>    - 统一输出识别来源 `identify_source`（`rule` 规则 / `tmdb` TMDB / `ai_hit` AI 救回 / `ai_miss` AI 未命中 / `manual` 手动重匹配；STRM 刮削写入既有 `metadata_json` 并在后续覆写 NFO 时保留粘性 `ai_hit`/`manual` 标记，零数据库迁移）；
>    - `GET /api/organize-hub/records` 与 `GET /api/strm-scrape/items` 均新增 `identify_source` 筛选（`ai` 等价 `ai_hit + ai_miss`，SQLite/MySQL 双库 `LIKE` 严格转义），「整理记录」新增「仅看 AI 兜底」快捷筛选胶囊（含计数徽章）与作品卡片 AI 计数标签，「STRM 刮削」新增来源筛选下拉框与每行紧凑来源徽章（来源筛选视图未勾选时自动禁用主刮削按钮防退化全库）。

---

## [v2.58.1] - 2026-12-08（STRM 刮削失效 404 TMDB ID 自动回退按片名重搜 + 刮削列表一键批量锁定/解锁，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.58.1`** / **`505`** 条路径〔新增 `POST /api/strm-scrape/items/batch-lock`〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=384, catalog=422, missing=0`、`files=500, imports=5522, calls=7210, issues=0`〕；目标隔离库回归 **`84 passed, 0 failed`**；前端 `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.58.1`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.58.1`）。
>
> 1. **失效 / 已删除 404 TMDB ID 自动回退按片名重搜与报错精准拆分（`identify.py` + `strm_scrape/batch_engine.py` + `strm_scrape/scraper.py`）**：
>    - **识别阶段防死锁**：`identify._apply_locked_tmdb_id()` 升级为通过 `_fetch_details_with_status()` 明确区分「TMDB 未配置」「上游临时异常」与「TMDB 已配置但 `movie`/`tv` 均返回 404（已删除/无效旧 ID）」；对确认 404 的目录显式 `[tmdb=...]` / 旧 `.nfo` `<tmdbid>`（如 `W-无间道正序版-2006-[tmdb=1365159]`）自动放弃硬锁并回退到常规片名+年份搜索，避免永远卡死在失效 ID 上（未配置 TMDB 或临时网络波动时保持原行为不丢 ID）；
>    - **批量与单条刮削自愈**：`batch_engine.process_work_group()` 与 `scraper._scrape_single()` 在拉取详情遇到确认 404 时：
>      - **未锁定条目**：作品组内仅按片名+年份重搜 **1 次**（禁用 `local_nfo_dir` 防止读回旧 `.nfo` 死 ID、并把 404 写入本批内存缓存避免同剧多集重复请求），命中新有效 ID 后自动覆盖更新磁盘旧 `tvshow.nfo`/`movie.nfo`/`<stem>.nfo` 并置为 `scraped`；若重搜仍未命中则清空死 ID（`clear_tmdb_id=True`）、转入 `doubt` 并提示 `原 TMDB ID #xxx 在 TMDB 无效或已删除，按片名重搜仍未命中，请手动重匹配`；
>      - **已锁定条目**：严禁覆盖用户手工锁定的 ID，明确报错 `已锁定的 TMDB ID #xxx 在 TMDB 无效或已被删除，请手动重匹配`；
>      - **未配置 TMDB**：单独拆出清晰文案 `TMDB 未配置，请前往「系统设置 → TMDB 设置」填写 API Key`，不再与 404 混为一谈。
> 2. **STRM 刮削列表一键「批量锁定 / 批量解锁」（`schemas/strm_scrape.py` + `routes/strm_scrape.py` + `services/audit.py` + `core/error_catalog.py` + `api/strmScrape.ts` + `StrmScrapeSection.vue`）**：
>    - 新增 `POST /api/strm-scrape/items/batch-lock`（`TASK_WRITE` 权限、`item_ids` 必填 `1–500` 条正整数，空数组/非法 ID 拒绝返回 `422`/`400 STRM_SCRAPE_INVALID_IDS` 绝不退化全表更新；单条 SQL `UPDATE ... WHERE id IN (...)` 落库并记录审计日志 `strm_scrape.items.batch_lock`）；
>    - 前端 `StrmScrapeSection.vue` 在「已勾选 N 个 STRM 条目」批量条内新增「批量锁定」「批量解锁」按钮（均配毛玻璃 `<Tooltip>` 悬停说明，执行中自动互斥防连点），同步为行级锁图标补齐悬停提示并刷新汇总卡片计数。

---

## [v2.58.0] - 2026-12-08（多网盘 API 变动防护 Wave 1〔`PROTOCOL_DRIFT` + 非空大目录归零断崖保护 + 白名单骨架脱敏协议诊断快照 + OpenList 驱动变动哨兵〕+ 两大巨石函数薄拆 + STRM 三方对账极简合一与路径口径对齐 + 元数据刮削「所见即所刮」定向补刮与同剧整目录重匹配，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.58.0`** / **`504`** 条路径〔新增 `POST /api/drive-accounts/{account_id}/protocol-diagnostic`，向后兼容扩展 `DriveAccountLsdirCacheRefreshIn.force_empty_overwrite`、`GET /api/strm-scrape/items` 多状态/锁定筛选与查询长度约束、`POST /api/strm-scrape/run` SQL 定向筛选参数与 `POST /api/strm-scrape/items/{item_id}/rematch` `apply_to_dir` 同剧整目录应用〕；静默吞错基线 **`0/0`**；5 道后端静态门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=383, catalog=421, missing=0`、`files=500, imports=5519, calls=7199, issues=0`〕；Git 索引纯 LF 零 `i/crlf`；上线前深度审计 Batch P0 / P1 / P2 全量闭环；隔离库核心回归全绿〔Batch P0–P2 覆盖 `test_v2580_protocol_drift_and_diagnostic.py` 等 8 套 **`82 passed, 0 failed`**〕；前端 `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.58.0`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.58.0`）。
>
> 1. **多网盘协议漂移感知 + 非空大目录归零断崖保护（`API-1`：`drive_op.py` + `lsdir_engine/{cliff_guard,pipeline,scan_checkpoint_state,wave_runner}.py` + `dl302_strm_parts/sync_stages.py` + `services/drive_accounts.py` + `services/diagnostics.py` + 10 家网盘适配器）**：
>    - **扩展 `DriveErrorKind.PROTOCOL_DRIFT` 与按 `(drive_type, channel)` 去重告警**：在零业务反向依赖的 `drive_op.py` 新增 `DriveErrorKind.PROTOCOL_DRIFT`、`ProtocolDriftError` 与按真实凭据通道判定的 `infer_adapter_channel()`（正确识别 115/123/阿里/夸克/UC 双通道，修复 502/400/115 `**` 风控误判），并在 `AccountHealthGatekeeper` 补齐 `record_protocol_drift()`（6h 窗口按 `(drive_type, channel)` 合并告警防轰炸、不误伤同盘 OpenAPI 通道）与 `snapshot_protocol_drift()`（同步输出至 `/api/diagnostics/status -> drive_runtime.protocol_drift`，并在前端 `api/diagnostics.ts` 补齐 `drive_runtime` TS 类型）；账号探测失败识别 `PROTOCOL_DRIFT` 时被动触发同套告警；
>    - **缺核心键 Fail-Closed + 非空大目录归零断崖冻结全链闭环**：10 家网盘适配器缺核心列表键/`data: null` 严禁伪造 `code=0, list=[]`；`extract_listing_items_strict()` 严格校验归一化有效条目键（显式 `fid`+`name`）区分合法空列表与结构改版（后者直接抛 `ProtocolDriftError` 中止并告警）；`should_freeze_cliff_drop()` 在原缓存 `>=10` 条的目录突变为 `0` 条且未人工确认时（受限 `LIMIT` 探测，锁重试不重复计入），自动冻结缓存清空、在 `run_strm_sync` 强制降级 `prune_orphans=False`（`prune_downgraded_reason="cliff_drop_frozen"`），在完整性报告与 `Dl302StrmOpsPanel.vue` 一等拆分「归零断崖冻结目录」与「回炉失败目录」消除伪绿/死循环，并保留 `force_empty_overwrite=True` 人工放行口（排队定向扫描完整保留该标记）。
> 2. **白名单 Schema 骨架式「一键脱敏协议诊断快照」（`API-2`：`drive_protocol_diagnostic.py` + `routes/drive_accounts.py` + `schemas/drive_account.py` + `services/audit.py` + `error_catalog.py` + `DriveProtocolDiagnosticModal.vue` + `DriveAccountsSection.vue` + `api/extensions.ts`）**：
>    - 新增 `POST /api/drive-accounts/{account_id}/protocol-diagnostic`（`DRIVE_ACCOUNT_WRITE` 经 `*_scoped` 鉴权零长 DB 会话、先校验账号与驱动合法性再扣 60s 冷却 `429 DRIVE_PROTOCOL_DIAG_COOLDOWN` 并自动清理过期条目、`PRIORITY_BACKGROUND` 独立临时实例且合法保留生产账号旋转 `refresh_token` 持久化落库与精准 `clear_cache`，`sample_path` 无法解析时显式失败不回退根伪绿，并登记 `audit.py` 中文审计标签）；
>    - 弃用纯黑名单正则，改为「**递归 JSON 结构骨架 + 白名单状态键（含 `Next`）**」采样（请求侧仅留 `method`/脱敏 `host`（防内网代理/回环 IP 泄漏）/`path`/query 键名与长度；响应侧对流式响应跳过读体防 OOM，仅留状态码、结构骨架与白名单状态字段；下载探针按真实签名调 `get_download_url_by_fid`/`get_download_info_by_fid`，仅留扩展名、脱敏目标域名与响应头键名，文件名/昵称/Cookie/Token/多盘鉴权键/直链 query 零输出）；前端「网盘账号」弹窗引入递增 `reqSeq` + `AbortController` 防跨号竞态、错误态清隐藏旧快照、`z-[80]` + `role="dialog"` 及局域网 HTTP `execCommand('copy')` 复制回退。
> 3. **GitHub Actions OpenList 驱动变动哨兵（`API-3`：`.github/workflows/openlist-driver-sentinel.yml`）**：
>    - 新增每周一自动巡检 + 手动可调回溯天数的只读 workflow（收紧 `permissions: {}`、`timeout-minutes: 10`、`concurrency` 防重叠，统计 `failed_drivers` 全失败非零退出反伪绿，兜底非整数 `SINCE_DAYS` 与空 commit message，外部标题 Markdown 转义 + `html_url` 白名单前缀校验，Webhook 强校验 `https://` 且日志零泄露 URL），巡检 `OpenListTeam/OpenList` 下 13 个主流网盘驱动目录提交动态。
> 4. **两大核心巨石函数顺手薄拆（`P3-1`：`drive_account_lsdir_scan.py` + `lsdir_engine/{scan_checkpoint_state,wave_runner}.py` + `dl302_strm.py` + `dl302_strm_parts/sync_stages.py`）**：
>    - 将 `drive_account_lsdir_scan._refresh_account_paths` 由 **1,110 行**薄拆至 **101 行**编排门面（下沉 `scan_checkpoint_state.py` 与 `wave_runner.py`）；
>    - 将 `dl302_strm.run_strm_sync` 由 **1,117 行**薄拆至 **201 行**门面（按 5 天然阶段下沉 `dl302_strm_parts/sync_stages.py`），100% 保持外部调用签名与单测 monkeypatch 兼容。
> 5. **STRM「三方对账与死链巡检」交互精简合一 + 路径口径对齐、性能解耦与轮询加固（`services/three_way_reconcile.py` + `routes/dl302_settings.py` + `Dl302StrmOpsPanel.vue` + `ThreeWayReconcileCard.vue` + `useDl302State.ts` + `DocsPage.vue` + `api/opsCenter.ts`）**：
>    - **消除口径打架、保护外部 `.strm` 与性能解耦**：`build_three_way_reconcile()` 统一复用 `_safe_strm_path_parts()` 与 `collect_strm_safe_keys()` 对齐路径口径并消除 3w+ 条目冗余 HMAC/URL 签名开销，对外部未纳管 `.strm` 校验增加 `(rel_path, mtime_ns, size)` 进程内缓存消除重复读盘；对账与导出路由改为 `require_permissions_scoped` 零长 DB 会话；
>    - **精简界面与防竞态/僵尸轮询**：移除 `Dl302StrmOpsPanel.vue` 冗余 5 按钮与套娃折叠及 `useDl302State.ts` 5 个无调用死导出，同步更新 `DocsPage.vue` 导航文案；`ThreeWayReconcileCard.vue` 默认未开「含网盘实扫」仅显 2 卡，勾选实扫但未完成前显示 `—` 不提前亮绿 `0`，`pollJob` 补齐 `disposed` + `AbortController` + `partial` 终态防僵尸轮询与双 toast，宽表格补 `min-w-[640px]`；同步修复 `strm_health.py` 遍历 `/strm` 时误扫 `.trash/`、`_artifacts-backup/`、隐藏目录及非本系统 `/dl2/` 外部 `.strm` 导致回收区旧文件反复误报且无法修复的问题，并新增通用毛玻璃 `<Tooltip>` 悬停气泡、按钮大白话化（「核对缺漏 / 联盘核对缺漏」「检查坏链」「重建修复」「导出 CSV」），PWA `sw.js` 升级至 `v2.58.0-r1`。
> 6. **STRM 元数据刮削「所见即所刮」定向补刮 + 多选 + 同剧整目录重匹配 + 竞态与防扩伤加固（`schemas/strm_scrape.py` + `routes/strm_scrape.py` + `services/strm_scrape/scraper.py` + `StrmScrapeSection.vue` + `api/strmScrape.ts` + `types/strmScrape.ts`）**：
>    - **定向筛选、SQL 下推、防扩伤与 TMDB 识别 3 项增强**：`GET /api/strm-scrape/items` 支持逗号多状态（`doubt,failed`）、`locked` 筛选与查询参数长度上限；`POST /api/strm-scrape/run` 支持 `statuses`/`only_missing_nfo`/`q` 下推 SQL（显式空/非法状态或空 `item_ids` 保守返回 0 条严禁退化全库，排队取消同步经 `cancel_event` + `on_cancel` 复位防永久锁死）；`rematch_item(..., apply_to_dir=True)` 严格阻断扁平电影目录、账号根、非季混合目录与已锁定异作品兄弟项，修复 `_scrape_single` 统一 `is_season_dir_name` 将 `tvshow.nfo` 落于剧集根且同步重刮同剧封面仅下 1 次并在退出前关流；同步增强 `identify.py` + `tmdb_client.py`：① 冒号副标题降级拆词检索（如 `侏罗纪世界3：统治霸权` → `侏罗纪世界3`）；② TMDB 详情默认附带 `alternative_titles,translations` 并在低分异语候选上核验别名表（修复 `暗夜博士：莫比亚斯` 搜出英文 `Morbius` 被误杀）；③ `parse_dir_title` 补齐发布组尾缀清洗（`H.265-HiveWeb`）且季包压制子目录自动继承父目录中文片名并保留双语备选名（如 `斗破苍穹` + `Fights Break Sphere`）；
>    - **前端交互闭环与竞态防护**：7 张 KPI 卡片可点击筛选；首次加载前展示加载态与 `…` 占位（禁用「刷新索引」防冷启误触全盘重扫并配悬停说明）；「已锁定」视图未勾选时禁用主按钮并提示「已锁定条目不会自动重刮」杜绝误触全库；`loadAll()` 引入 `loadSeq` + `AbortController` 防并发乱序覆写；搜索关键词按已提交 `appliedQ` 计算按钮与载荷并补充「搜索」/清空按钮；刷新/单刮/重匹配后裁剪失效勾选、行级单刮与锁按钮加 per-row busy 防连点，无权限隐藏复选框与禁用重匹配提交（PWA `sw.js` `v2.58.0-r2`）。

---

## [v2.57.5] - 2026-12-08（多网盘新增首扫伪绿根治 + 审计 R1 `F-M01`–`F-M04` 全量闭环：夸克 `data: null` 防崩、多盘循环游标即时熔断、115 OpenAPI 限页对称与无时区 CST 时间戳对齐，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.57.5`** / **`503`** 条路径；静默吞错基线 **`0/0`**；6 道静态与卫生门禁全 `0`；4-Job Linux + 真实 MySQL 8.0 CI 门禁全绿，`Dockerfile` `BUILD_TAG=v2.57.5`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.5`）。
>
> 1. **多网盘新增首扫“伪绿”根治（`dl302_strm.py` + `Dl302StrmOpsPanel.vue` + `api/opsCenter.ts`）**：
>    - **后端摘要与锁忙告警补齐**：`run_strm_sync` 显式捕获 `DriveAccountLsdirScanBusyError`（并同步统一 `is_account_scan_running` 文案），明确标出受影响账号正在后台扫盘中、本次仅读取已落库部分缓存并引导待首扫完成后重新全量同步；同时在构造 `warn_notes` / `message` 时显式纳入非回炉失败类的 `refresh_errors`（部分账号刷新失败或锁忙超时）以及本地写盘 `skipped_os_errors > 0`，避免存量账号正常扫出目录时掩盖新增账号半截缓存的异常；
>    - **前端完整性核验横幅去伪绿**：`Dl302StrmOpsPanel.vue` 严格改以 **`syncIntegrityIncomplete`** 派生告警/通过态（综合判定 `integrity.complete === false || failed_dirs > 0 || refresh_errors.length > 0 || empty_cache_accounts.length > 0 || missing_count > 0 || skipped_os_errors > 0`），彻底根治仅看 `failed_dirs === 0` 即亮绿灯「完整性核验通过：0 遗漏」的伪绿缺陷；告警横幅分项展示真实原因、支持展开查看 `refresh_errors` 明细并保留「重新全量同步 / 一键补扫遗漏」操作入口；同步在 `opsCenter.ts` 补齐 `skipped_os_errors`、`prune_downgraded_reason` 与 `empty_cache_accounts` TS 类型。
> 2. **审计 R1 `F-M01`–`F-M04` 全面收口与多盘翻页/时间戳防线补齐（`quark_adapter.py` + `aliyun_adapter.py` + `xunlei_adapter.py` + `cloud139_adapter.py` + `cloud115_adapter.py` + `drive_account_lsdir_cache.py`）**：
>    - **`F-M01`**：`QuarkAdapter.ls_dir()` 改为显式校验 `isinstance(response.get("data"), dict)`，根治上游返回 `data: null` 时 `setdefault("data", {})` 抛 `TypeError`；
>    - **`F-M02`**：`AliyunAdapter`（OpenAPI 与 v3 双通道）、`XunleiAdapter`、`Cloud139Adapter` 引入 `seen_markers` / `seen_tokens` / `seen_cursors` 并修正 `(not items and added_in_page == 0)` 死逻辑为 `not items or added_in_page == 0`，遇循环游标或零新增重复页立即熔断不空转 500–1,000 次；
>    - **`F-M03`**：`Cloud115Adapter._ls_dir_openapi()` 同步 Web 通道防单页限流截断与去重护栏（`added_in_page == 0` 熔断、按实返 `len(raw_items)` 推进 `offset` 并在 `offset < count` 时继续翻完）；
>    - **`F-M04`**：`drive_account_lsdir_cache._parse_remote_datetime()` 拒收 `0`/`"0"`/`-1`/`"-1"`/`bool` 防止误落库 `1970-01-01`；`Cloud115Adapter` 统一通过 `_parse_115_time_ms()` 按 `UTC+8` 解析无时区 `t` 串消除与 `te` 时间戳的 `+8h` 排序偏移；补齐 `F-M01`–`F-M04`、`file_manager` 真实时间戳保留与多网盘锁忙回归单测。

---

## [v2.57.4] - 2026-12-08（123 云盘 >500 项大目录翻页截断根治与全网盘翻页横向加固 + 外部 `/strm` 防误删纵深守卫 STAGING-B1/B2 + 新建网盘保存前实时可视化选目录 + STRM 首屏去总开关与纯播放号免扫 + 123 原生移动与蓝光封装电影多版本分离 + 双进程 `secrets.json` 跨进程锁 + 用户 3 真实场景 7 项深度打磨 + 平板/手机端设置栏与卡片排版修复，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261208_mysql_dedup_unique_indexes`**，`Base.metadata` 双库零差异；OpenAPI 升级至 **`v2.57.4`** / **`503`** 条路径〔新增 `POST /api/drive-accounts/preview-browse` 保存前实时选目录路由，向后兼容扩展 `ManualOrganizeIn.item_overrides`〕；静默吞错基线 **`0/0`**；6 道静态与卫生门禁全 `0`〔`F823/F821=0`、`swallow=0/0/0`、`architecture_bounds=0/0/0/0/0`、`used=382, catalog=420, missing=0`、`files=495, imports=5428, calls=7138, issues=0`、`LINE_ENDINGS_OK violations=0`〕；4-Job Linux + 真实 MySQL 8.0 CI 门禁全绿，`Dockerfile` `BUILD_TAG=v2.57.4`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.4`）。
>
> 1. **外部 `/strm` 防误删纵深守卫（`STAGING-B1` + `STAGING-B2`）+ STRM 首屏总开关极简化与纯播放号免扫根目录（`dl302_settings.py` + `routes/dl302_settings.py` + `routes/drive_accounts.py` + `dl302_strm.py` + `dl302_strm_parts/{jobs,preview,streaming_writer}.py` + `StrmControlCard.vue` + `Dl302StrmOpsPanel.vue` + `DriveAccountSheet.vue` + `DriveAccountsSection.vue` + `MonitorTasksSettingsSection.vue`）**：
>    - **`STAGING-B1`（0 已配扫描路径三层 Fail-Closed）**：`PATCH /api/dl302/config` 仅当全站至少存在 1 个已配 STRM 扫描路径的启用账号时才触发存量清理/重建（0 账号或仅纯播放号仅保存配置不入队）；`submit_strm_rebuild_job` 无已配路径账号直接返回 `None`、`rebuild_dl302_strm` 无已配路径账号（且非纯 TV 缺 Cookie 诊断场景）直接 Fail-Closed 返回 `reason="no_scan_path"` 且 `_resolve_rebuild_prune_safety` 恒降级禁删；移除 `run_strm_sync` 对未填默认目录账号兜底扫描根目录 `"/"` 的危险回退，全链路跳过纯播放号/仅转存号；
>    - **`STAGING-B2`（首次无 manifest 禁删 + 未纳管磁盘 `.strm` 校验 `/dl2/` 归属）**：新增 `_load_manifest_with_state()`、单一真相源 `is_cloudautostrm_owned_strm_url()` 与 `_is_owned_unmanaged_strm_file()`（含逐级父/叶软链检查、16 KiB 体积与 NUL 拦截）。① 首次无有效 manifest（含损坏 JSON），无论本轮生成 `0` 条还是 `>=1` 条新 `.strm`，`write_strm_files_streaming` / `rebuild_dl302_strm` / `run_strm_sync` 均强制降级 `prune_downgraded_reason="first_sync_no_manifest"` 仅写入新文件并建立首份清单；`reconcile_orphan_strm_files(dry_run=False)`（含 04:17 定时巡检）同样 Fail-Closed 返回 `reason="no_manifest"`；② 已有有效 manifest 后二次清理或孤儿对账，未纳入历史清单的磁盘 `.strm` 必须首行 `urlsplit.path` 精确命中本系统 `/dl2/<drive>/`（及历史 `/dl/<drive>/`）路由才允许清理，外部 HTTP / OpenList `/d/` / CD2 / CMS / P115StrmHelper / 本地路径 / 查询串伪造 / 路径穿越 / 二进制 / 超大文件 / 软链一律保护跳过并计入 `skipped_unmanaged_external`；
>    - **STRM 首屏总开关极简化**：后端 `strm_enabled` 默认常开（`resolve_effective_strm_enabled()`，仅留 `STRM_ENABLED=0` 应急关闭），全链收口 `strm_prefix_url` 自动落盘门控并支持异步预演 `dry_run=True` 内存派生透传，加固 `reconcile_orphan_strm_files` 空前缀（`no_prefix_url`）与无扫描路径（`no_scan_path`）双锁，前端改三态自动胶囊并清理跨页过时提醒。
> 2. **双进程冷启 `secrets.json` 跨进程锁与原子写盘 + 流式反代刷链去竞态（`core/settings.py` + `services/credentials_health.py` + `dl2_stream_proxy.py` + `.gitignore`）**：
>    - 新增 `secrets_file_lock()`（Linux `fcntl.flock` / Windows `msvcrt.locking` + 进程内线程锁）与 `write_secrets_atomic()`（独立随机临时名 `.secrets.tmp.<pid>.<tid>.<hex>` + `O_CREAT|O_EXCL|O_NOFOLLOW` + `0o600` + `os.replace`），热启动 0 写盘与锁内双检根治 `:8000`/`:8001` 双进程冷启抢写 `secrets.json.tmp` 隐患，同步接入 `credentials_health.py` 密钥轮换；修复 `dl2_stream_proxy.py` 并行窗刷链失败后后补窗口对同一失效 URL 重复触发 `refresh_upstream` 的惊群竞态。
> 3. **123 网盘原生云端移动全通道对齐 + 4K 蓝光原盘封装电影（`.mkv`/`.mp4`）多版本分离加固（`pan123_adapter.py` + `bluray_migrate.py` + `dl302_strm_parts/incremental_ops.py` + `library_governance.py` + `BlurayMigrateSection.vue`）**：
>    - `Pan123Adapter` 补齐 `move_files()`（OpenAPI `/api/v1/file/move` + Web `/b/api/file/mod_pid` & `/a` 回退双通道，100 条分批且部分失败必清 `savepath_fid`，`supports_move = True`），同步为纯 OpenAPI 账号补齐 `_mkdir_under`/`rename`/`delete`（`/api/v1/file/trash`）/`resolve_download_by_path()`/`get_fids()` 末段直认文件，修复双凭据回退 Web 通道跳过 `_login()` 报 401 的缺陷；
>    - **123 云盘 `ls_dir` >500 项大目录翻页截断根治与全网盘翻页横向加固及复审 `F-M01`–`F-M04` 收口（`pan123_adapter.py` + `lsdir_engine/profiles.py` + `uc/quark/guangya/cloud115/aliyun/cloud139/xunlei_adapter.py` + `drive_account_lsdir_cache.py`）**：修复 `Pan123Adapter.ls_dir()` Web 通道原发送 `limit=1000`（被 123 服务端截成单页 500 条）且把后续页返回的 `Next="0"` 或重复标志误判为结束导致单目录 >500 项（如 7,365 电影目录）在第 1 页静默截断的严重缺陷，全面对齐 OpenList `drivers/123/util.go` 协议（`limit="100"` + `Page=1,2,3...` + `event/operateType/inDirectSpace`、`Next=="-1"` 终止、兼容游标模式、`added_in_page==0` 防死循环护栏、上限提升至 `1000` 页 / `100,000` 项并同步加固 `_ls_dir_openapi_v2` 与 `_share_list`）；同步横向加固其余 7 家网盘适配器分页并收口审计 `F-M01`–`F-M04`（`QuarkAdapter` 兼容 `data: null` 不抛 `TypeError`；`UCAdapter`/`QuarkAdapter` 缺 `metadata._total` 不误截断；`Cloud115Adapter` Web 与 `_ls_dir_openapi` 双通道按实返条数推进 `offset` 防服务端限页截断并补去重护栏；`GuangyaAdapter` 满页 Fail-Closed 与去重；`Aliyun` v3/OpenAPI、`Cloud139`、`Xunlei` 补齐 `seen_markers`/`seen_cursors`/`seen_tokens` 循环游标与零新增即时熔断；`_parse_remote_datetime` 拒收 `0`/`"0"`/`-1` 防落库 `1970-01-01`，`Cloud115Adapter` 统一按 `UTC+8` 解析无时区 `t` 串消除排序 `+8h` 偏移）；
>    - 蓝光原盘归集新增 `.mkv`/`.mp4`/`.ts`/`.m2ts` 封装版 4K 蓝光电影识别（仅限电影、拦截 `/BDMV/` & `/CERTIFICATE/` 内部 `.m2ts` 防拆盘、执行端复核体积底线与 `WEB-DL`/`WEBRip`、支持自定义关键词与体积阈值）；多版本混放电影目录保留原作品名分离移出，可选联动仅搬迁专属同前缀外挂字幕与精确同名 `.nfo`（防偷兄弟字幕、不搬共享 `<片名>-poster.jpg`），经 `verify_move_landed()` 逐条核验落盘后再迁 `lsdir_cache` 并联动本地 `/strm` 伴随镜像。
> 4. **用户 3 真实场景 7 项深度打磨及 R1 审计复审收口**：
>    - **综艺 `tmdb_season` 全端贯通与匹配修复（`tmdb_season_matcher.py` + `planner.py` + `guessit_fallback.py` + `episode_seq.py` + `task_share_preview.py` + `ai_agent/tool_groups/organize_library.py` + 前端三处表单）**：补齐 `_extract_part()` 全/半角冒号与左括号边界、S00 防平局惩罚、`round(top - second, 4) < 0.05` 消浮点误差、`fallback=""` 防 `.未命名.未命名.mp4`；监控整理 `planner.scan_and_plan` 按 `tmdb_id` 懒加载并缓存 `seasons_full` 且模糊项强制 `needs_confirm=True, action="none"` 绝不盲移；追剧 `guessit_fallback` 显式放行含常规 `S01E..`（`season >= 1`）的普通带日期电视剧；
>    - **双进程 `:8001` 反代与探针纠偏（`dl302_grpc_client.py` + `playback_sync.py` + `routes/dl2.py` + `routes/health.py`）**：双进程下控制面不再抢绑 `:8097`，`GET/POST /api/dl2/reverse-proxy/{status,reload}` 透传 `:8001`（读超时放宽至 `6.0s` 且失败显式透出），回环禁走代理，`/api/health/probes` 精准区分 `:8001` 不可达与反代异常；
>    - **`GET /api/tasks` 追剧列表秒开优化（`drama_update_progress.py` + `task_drama_ops.py`）**：有效快照 0 扫 `lsdir_cache`；需媒体库兜底或 `/drama-progress-summary` 改走转义 SQL `LIKE` 下推（含标点单字片名如 `9-1-1` 保序子序列模式，每批 40 条 `OR`）并消除 TMDB N+1；
>    - **手动整理「待确认」采纳/微调季集闭环（`routes/organize_hub.py` + `organize_records.py` + `manual_organize_ops.py` + `ManualOrganizeDrawer.vue`）**：新增 `ManualOrganizeIn.item_overrides`（`season: 0–99`、`episode: 1–9999` 前后端双校验，切 TMDB/模式清旧覆写），支持顶部「一键采纳全部候选」与行内采纳/改季集/撤销，改季集反查 TMDB 真实播出日期与单集名，本地预览 `os.path.exists` 接入 `validate_local_organize_path`；
>    - **Guessit 仅过滤模式醒目提示 + 同步单文件实时进度日志（`TmdbAndNamingSection.vue` + `drama_executor.py` + `sync_executor_dl302.py` + `sync_executor.py` + `syncFile.ts`）**：`pattern` 非空且 `replace` 为空醒目提醒仅过滤不改名；跨盘与本地/OpenList 同步实时推送单文件百分比、MB/s 速率、阶段及 25% 里程碑日志（先写事件再持久化态），修复跨盘 `running`/`copied` 误标红 `FAIL`。
> 5. **新建网盘账号保存前即刻可视化「选目录」（`POST /api/drive-accounts/preview-browse`）+ 平板/手机端 3 处界面裁切挤压修复**：
>    - **保存前实时「选目录」与 R1/R2 审计全量收口（`routes/drive_accounts.py` + `services/drive_accounts.py` + `schemas/drive_account.py` + `adapter_credential_store.py` + `adapter_factory.py` + `DriveAccountSheet.vue` + `api/extensions.ts`）**：`DRIVE_ACCOUNT_WRITE` 权限、零长 DB 会话、`validate_account_proxy_url` SSRF 校验、`contextvars` 只读守卫 `ephemeral_preview_credential_guard()` 与强制哨兵双锁阻断任何适配器写库与刷新锁回读、`iter_adapter_sessions()` 同步修复光鸭 `_client._session` 代理绑定与关流、严格校验非零 `code` 与异常 `status` 防夸克/UC 伪空、`humanize_adapter_error()` / `scrub_sensitive_text()` 防代理密码回显、编辑态剥离 DB 存量重叠路径且全程 `PRIORITY_INTERACTIVE` 校验控制字符与盘符；前端新建/编辑态统一开放「选目录」及扫码/短信成功条快捷入口、行内一键「选用」、自动识别手改凭据/家庭云、递增序号防乱序竞态、致命报错禁用「使用当前目录」并对 NAS 本地路径与整盘 `/` 弹防呆警告；
>    - **平板/手机端 3 处显示修复 + 文件管理按名称/时间排序（`SettingsPage.vue` + `SettingsSubRail.vue` + `SettingCard.vue` + `StrmDirectoryPreviewCard.vue` + `FileManagerPage.vue` + `services/file_manager.py`）**：`SettingsPage.vue` 顶部 8 分区栏与 `SettingsSubRail.vue` 子功能栏改为全断点自适应换行（彻底消除平板窄屏末项「网络与外观」截断及「播放与 302」末项「外部边缘网关」被「刷新配置」遮挡）；`SettingCard.vue` 头部升级为 `flex-wrap` + `min-w-[min(12.5rem,100%)]`（根治手机端「各网盘目录缓存状态」等卡片标题与说明被多按钮挤成竖排单字）；`StrmDirectoryPreviewCard.vue` 表格补齐 `min-w-[640px]` 横向滚动与前缀防溢出；「文件管理」新增网盘与本地文件夹通用的**按名称 / 按更新时间**升降序切换（工具栏快捷胶囊 + 桌面端可点击表头 + `localStorage` 记忆、始终文件夹优先与中文自然序），并同步修复 `file_manager.py` 实时刷目录/搜索时保留云端与本地真实 `updated_at` 时间戳。
>
> ---
>
> ## [v2.57.3] - 2026-12-08（跨平台迁移单趟高速异步预演与刷新续传 + 剧集父目录/附属子目录/子目录 TMDB 补全修复 + STRM 生成方式首屏 3 选 1 与极速秒开内建默认开启 + 跨盘同步后置全链路联动 + TG 丢链接去前缀 + Priority 1 64 位 Linux & 真实 MySQL 8.0 自动化 CI 门禁与实机排雷，新增 1 个 MySQL 索引清理迁移）
>
> > **数据库迁移**：新增 1 个 MySQL 专享幂等可逆迁移 **`20261208_mysql_dedup_unique_indexes`**（清理 MySQL 8.0 历史表 `sync_plugin_definitions.plugin_key` / `system_configs.config_key` 冗余隐式唯一索引，保留规范 `ix_*` 唯一索引，`Base.metadata` 双库零差异；SQLite 零变更空操作；OpenAPI 升级至 **`v2.57.3`** / **`502`** 条路径〔新增 4 条 `/api/dl302/strm/migrate/preview/jobs*` 异步预演路由〕；静默吞错基线 **`0/0`**；6 道静态与卫生门禁全 `0`；4-Job Linux + 真实 MySQL 8.0 CI 门禁全绿，`Dockerfile` `BUILD_TAG=v2.57.3`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.3-r1`）。
>
> 1. **Git 仓库卫生排雷与纯标准库 LF 门禁（`.gitignore` + `backend/scripts/check_line_endings.py` + `scripts/run_tests.sh`）**：
>    - 清理 `fork-full/.gitignore` 中误忽略测试、门禁脚本与协议文档的历史规则（`tests/*`/`./scripts`/`backend/tests`/`docs`），并将根级构建忽略项锚定为 `/dl302` / `/dl302-bin` / `/old_project` / `/old` / `/lcss`（消除未锚定 `dl302` 误忽略 `frontend/src/components/business/settings/dl302/*` 14 份前端源码的隐患），同时锁死本地运行态数据库与缓存目录（`backend/data/*.db*`/`backups/`/`cas_store/`/`agent_uploads/`/`stream_head_cache/`/`backend/Users/`/`frontend/node_modules/`/`frontend/dist/`/`*.tar*`）防误推送；
>    - 新增纯标准库换行与编码卫生脚本 `backend/scripts/check_line_endings.py`（检查全仓源码/配置/脚本零 CRLF、`.sh` 零 UTF-8 BOM），顺手修复上游遗留 CRLF 迁移文件 `20260723_sync_task_drama_links_sort_order.py`，并同步对齐 `scripts/run_tests.sh`（补齐 LF 校验、`sh -n`、Alembic 单头断言与 `secrets.json` 防脏提醒）。
> 2. **GitHub Actions 4-Job 主 CI、GHCR 多架构发布工作流与实机暴露缺陷根治（`.github/workflows/ci.yml` + `docker-publish.yml` + 6 处后端运行态修复）**：
>    - 新增 `.github/workflows/ci.yml`（4 Job）：① `backend-linux-sqlite`（LF + `sh -n` + 5 道静态门禁 + SQLite Alembic 单头/`Base.metadata` 零差异 + 全量 `pytest` + `REQUIRE_LINUX_FS_TESTS=1`）；② `backend-mysql8-real`（真实 `mysql:8.0` 默认 `utf8mb4_0900_ai_ci` 全量迁移 + `Base.metadata` 对齐 + `downgrade -5 / upgrade head` + `utf8mb4_unicode_ci` 双排序规则冒烟 + `REQUIRE_MYSQL_INTEGRATION=1` 专项集成）；③ `frontend-openapi-drift`（实时 OpenAPI 与 `frontend/openapi.json` 零漂移 + `pnpm build` + `api.gen.ts` 零漂移）；④ `docker-build-smoke`（海外官方源覆写构建 `linux/amd64` 镜像 + 零烘焙密钥/DB 断言 + 实机启动 `/api/health` 与 3 常驻进程检查）；
>    - 改造 `.github/workflows/docker-publish.yml`：改为仅 `v*` Tag 或手动触发（取消日常分支推送耗尽多架构时长），默认原生 `GITHUB_TOKEN` 推送 GHCR，通过步骤级输出（`has_dockerhub` / `has_aliyun`）替代非法 `if: secrets.*` 表达式实现 Docker Hub 与阿里云 ACR 按需可选推送，并通过 `build-args` 覆写海外官方源同时**保持 `Dockerfile` 默认仍为 `mirrors.tuna.tsinghua.edu.cn`**；
>    - **修复 64 位 Linux + 真实 MySQL 8.0 实机 CI 首跑挖出的真实缺陷**：① `dl2_redirect_parts/prewarm.py` 修复 Linux 新开机 `time.monotonic() < 120s` 时首次预热被误判冷却跳过的边界缺陷；② `quark_adapter.py` / `baidu_adapter.py` / `uc_adapter.py` 修复 `__init__` 丢弃 `account_name` 导致多账号 TV Token 刷新锁与凭据落库丢失账号标识的问题；③ `dl2_playback_probe.py` 与 `media_post/drivers/emby.py` 为底层 `requests.request` 显式透传 `timeout=` 关键字参数；④ 新增 `20261208_mysql_dedup_unique_indexes.py` 清除 MySQL 8.0 `sync_plugin_definitions` / `system_configs` 冗余隐式唯一索引；⑤ `notifications/sender.py`、`edge_gateway.py` 与 `background_jobs.py`（新增 `wait_idle()`）加固单连接 `StaticPool` 内存 SQLite 与后台线程 `sqlite3_close()` 竞态防护，彻底根治测试态 `SIGSEGV` 并补齐跨文件测试隔离夹具。
> 3. **真实 64 位 Linux 与 MySQL 8.0 专项集成测试（反伪绿门控）+ 离线隔离兜底脚本**：
>    - 新增 `backend/tests/test_mysql8_real_integration.py`（覆盖 `utf8mb4_0900_ai_ci` 大小写/重音/变长改名、SQL `LIKE` 通配符转义、`ON DUPLICATE KEY UPDATE` 与宽列/MEDIUMTEXT、4 线程 `READ COMMITTED` 并发与重试、`datetime` 往返与 `mtime_prune`、`migrate_sqlite_to_mysql.py` 端到端迁移、以及零 Mock `get_db` 的 FastAPI `/api/health`/`/api/health/probes`/selfcheck/备份干跑闭环；`REQUIRE_MYSQL_INTEGRATION=1` 缺库必失败）；
>    - 新增 `backend/tests/test_linux_filesystem_hardening.py`（覆盖真实 `NAME_MAX=255` 原子写盘、真实 `os.symlink` 父/叶节点阻断、并发写错零 EBADF 与 `.sh` 语法；`REQUIRE_LINUX_FS_TESTS=1` 非 POSIX 必失败）；
>    - 新增 `deploy/scripts/verify-mysql8-isolated.sh`（纯内存 `--tmpfs /var/lib/mysql` 临时 `mysql:8.0` + `docker build --target test` 离线隔离验证，`trap` 自动回收，绝不挂载线上 `data/`）。
> 4. **跨盘同步后置全链路联动 & Telegram 丢链接去前缀修复（`sync_executor_dl302.py` + `sync_executor.py` + `telegram_capture.py` + `TaskListRow.vue`）**：
>    - **跨盘同步补齐「刷缓存 → STRM → 伴随/NFO → Emby 刷库 → CAS → 预热」闭环**：修复 `sync_executor_dl302.py` 同步前后调用 `refresh_drive_account_lsdir_paths` 漏传 `allow_static_path_rescan=True` 导致目标位于静态媒体库目录时缓存刷新被静默跳过的故障，改为 `allow_static_path_rescan=True, trigger_strm=False`、同步失效目标适配器缓存并在有新增文件时统一汇入 `PostIngestPipeline`（即使即时刷缓存遇忙失败也自动标脏并入队自愈）；同步为 `sync_executor.py`（本地 / OpenList 同步）补齐后置 `PostIngestPipeline` 媒体库刷新联动；
>    - **清理 TG 丢链接 `[TG] ` 任务名前缀与任务列表 `夸克 夸克` 重复显示**：移除 `telegram_capture.py` 创建分享转存任务时硬拼的 `[TG] ` 前缀并自动剥离转发消息常见的 `名称：`/`片名：`/`标题：` 噪声标签；补齐 `TaskListRow.vue` 当账号名与网盘类型同名时隐藏重复展示（与 `TaskCard.vue` 一致）；
>    - **STRM 生成方式首屏常驻与 3 选 1 极简合并 + 极速秒开锚点内建默认开启（`StrmControlCard.vue` + `useDl302State.ts` + `dl302_settings.py` + `preview.py` + `DocsPage.vue`）**：将原隐藏在「展开配置 → 高级选项」的「生成模式（自动/独立）」与「目录结构（含账号/扁平）」两组易冲突按钮合二为一，直接常驻于 STRM 总控卡首屏第 2 行（`按账号分目录（推荐）` / `扁平合并` / `跨盘自动` + 实时路径示例，100% 兼容后端 `strm_mode` + `strm_layout` 字段）；收起态切换时同行浮现防误触内联确认条（`应用并重写 .strm / 取消`），展开态同步精简路径配置为 2 列并将高级选项收口为纯 CAS 灾备与源优先级；**「播放直链极速秒开（内嵌防伪文件 ID）」改为独立模式后台默认内建开启**（新老用户一视同仁，忽略旧库历史落盘的 `StrmEmbedFidAnchor=false`，仅留 `STRM_EMBED_FID_ANCHOR=0` 应急关闭），彻底移除前端极速秒开大开关卡与顶部状态胶囊，并顺手修复 `preview.py` 单文件预览缺失锚点签名导致 `sync_state` 误报 `pending_update` 的历史问题。
> 5. **跨平台只读元数据导入与异步预演全面升级（`platform_migrate.py` + `dl302_settings.py` + `background_jobs.py` + `error_catalog.py` + `dl302.ts` + `StrmPlatformMigrateCard.vue`；OpenAPI 升级至 `502` 条路径）**：
>    - **5x–10x 单趟高速扫描 + 后台异步预演进度条 + 刷新页自动续传**：全面替换预演阶段多趟遍历与单文件冗余 `Path.resolve()`/`stat()`/`exists()` 为单趟 `os.scandir` `DirEntry` 快照（`_TargetStrmSnapshot` + `_iter_importable_metadata_files_fast`，仅目录级符号链接越界校验，纯内存核算缺失 NFO 与 O(1) 判重，并同步修复迁移原子写盘临时名为 20B 短隐藏随机名防 Linux 255B `ENAMETOOLONG`）；接入 `BackgroundJobManager("strm_platform_preview")` 新增 4 条异步预演接口（`POST /api/dl302/strm/migrate/preview/jobs`、`GET /api/dl302/strm/migrate/preview/jobs/active`、`GET /api/dl302/strm/migrate/preview/jobs/{job_id}`、`POST /api/dl302/strm/migrate/preview/jobs/{job_id}/cancel`，同步保留旧 `POST /preview` 100% 兼容），前端展示 3 阶段实时进度条、已扫目录/文件计数、耗时与「取消预演」，并在页面中途刷新时自动接续运行中预演或恢复最近一次预演结果与表单路径（同步修正 `export_openapi.py` 强制 LF 换行）；
>    - **修复电视剧父目录/附属子目录误跳 + 0/1/2 级分层对齐 + 跳过归因面板**：精准放行季目录直接父目录（`tvshow.nfo`/`poster.jpg`/`season01-poster.jpg`）与 9 类标准附属子目录（`extrafanart`/`extrathumbs`/`metadata`/`.actors`/`actors`/`backdrops`/`trailers`/`theme-music`/`trickplay`，含 `.actors` 扫描放行与 Linux 大小写目录归一），同时严防向大类目录或废片扩散；升级目录对齐为一级目录分层抽样（1,200 唯一目录）+ 0/1/2 级 `strip/prepend` + Unicode NFC 匹配；预演与导入完成任务均拆分 `skipped_existing` vs `skipped_unmatched_dir` 并输出 Top 8 `unmatched_top_prefixes`（前端支持点击一键填入剥离前缀重测）与前 20 条 `unmatched_dir_samples`；
>    - **修复 `/strm/115` 等子目录目标误拒 TMDB 自动补全与根 Manifest 更新**：引入 `_resolve_rel_to_strm_root()` 放行 `eff_strm_root` 内任意子目录，自动向 `strm_scraper.submit_scrape_job(..., dir_prefix=...)` 传入精确子目录范围，并在预演阶段提前透出 `tmdb_backfill_eligible` / `tmdb_backfill_dir_prefix`；同步修复原地改写、孤儿清理与回滚针对子目录目标更新根 Manifest/Hashes、`StrmScrapeItem` 与 Emby 局部刷新的相对路径拼接。

---

## [v2.57.2] - 2026-12-07（v2.57.0 全站上线前深度审计 P0 + P1 + P2 全量整改闭环：安全边界/SSRF/代理隔离、MySQL 双库免疫、30–50 并发 302 与双进程收敛、Edge Protocol v1.1 防 DoS、PB 级 STRM 原子写盘与全量前缀审计、跨平台迁移/去重/蓝光/NFO 加固及前端全站 RBAC/防丢/轮询/无障碍收口，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**，`Base.metadata` 零差异；OpenAPI 升级至 **`v2.57.2`** / **`498`** 条路径；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`F823/F821=0`；`swallow=0/0/0`；`architecture_bounds=0/0/0/0/0`；`used=381, catalog=419, missing=0`；`files=495, imports=5394, calls=7046, issues=0`〕；27 组隔离库同进程 `pytest` 回归 **`218 passed, 0 failed`**〔含 `test_audit_v2570_p0.py`、`test_audit_v2570_p1.py`、`test_external_edge_protocol_v1.py`、`test_audit_p1_db_concurrency_adapters.py`、`test_v250_platform_features.py` 及 `v2.50`–`v2.57.1` 全套回归〕；前端 `gen-types` + `vue-tsc -b` + `vite build` **`0`** 错误，`Dockerfile` `BUILD_TAG=v2.57.2`，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.2`）。
>
> 1. **Batch P0 安全边界、认证鉴权、SSRF 与单号代理纵深加固（`B-01`–`B-13`、`M-01`/`M-02`/`M-08`/`M-27`、`P0-R1`–`P0-R6`）**：
>    - **边缘网关与反代纵深防护**：`/api/dl2/edge/resolve`、`dl2_reverse_proxy`（`:8097`）与 `dl2_stream_proxy` 全面收紧鉴权、HMAC 签名、跨源剥离 `Cookie`/`Authorization`/`Referer` 与手动逐跳 SSRF 校验；`edge_gateway` 与 `backup_restore` 杜绝 `proxy_url` / 凭据明文泄漏及跨源继承旧密钥；
>    - **单账号 `proxy_url` 全链路校验与脱敏**：新增 `validate_account_proxy_url()` 统一拦截回环/云元数据/非法协议，覆盖账号 CRUD、批量操作与 `AdapterFactory`，并在 `net_safety.mask_url_credentials`、`dl2_playback_probe` 与 `backup_restore` 补齐 `socks*` 与空用户名 `://:pass@` 脱敏；
>    - **本地路径边界与备份回滚 Fail-Closed**：`validate_local_organize_path()` 在 `MONITOR_LOCAL_ALLOWED_ROOTS=""` 时 Fail-Closed；修复 `backup_restore` 声明式配置导入与审计日志回归（`B-13`）。
> 2. **Batch P1 MySQL 双库、30–50 并发 302、Edge v1.1、PB STRM 与媒体治理全面加固（`B-10`/`m-13`、`M-03`–`M-06`/`M-09`–`M-25`、`P1-R1`–`P1-R11` + `P2-0.1`–`P2-0.6`）**：
>    - **MySQL `utf8mb4_0900_ai_ci` 免疫与高并发 302 收敛**：`drive_account_lsdir_cache.py` 升级 `_ci_path_key`（`NFKD` 去 `Mn` + `.casefold()`）覆盖 Phase 2 回收、改名补记与后代清理；`QuarkAdapter`/`UCAdapter` 补持久 `self._session` 接入单号代理；`adapter_registry._NON_CREDENTIAL_CONFIG_KEYS` 与 `_NON_WEB_COOKIE_KEYS` 同步补齐 `proxy_url`/`dl2_max_qps`/`dl2_daily_redirect_limit`/`account_group`/`cas_root_dir`/`familyId`/`scan_concurrency`/`scan_rps` 彻底隔离 Cookie 污染；新增 `get_cached_dl2_routing_policy_fast()` 实现热命中 0-DB，拆离 CAS/自愈/`dl2_probe`/`prewarm` 的 DB 会话与网络 I/O；SingleFlight 等待超时统一返回 `504 DL2_UPSTREAM_TIMEOUT`（防惊群与 500 泄漏），跨进程刷新/失效补齐 `dl2_negative_cache`、`batch-import`、删号/换密/批量推送与 `:8001` 冷却/日配额快照同步；`Pan123Adapter`/`Cloud115Adapter` 补跨进程登录锁、按请求传头与 405/429 快速退出；
>    - **Edge Protocol v1.1 DoS 与 DB 解耦**：`/register` 先限流与只读验码再做 DNS 与短会话入库；`/resolve`/`/heartbeat` 先鉴权头与体积上限再读体；Webhook 切换 `stream=True` + 16 KiB 响应体封顶并拒 `userinfo`；`/test-webhook` 与 `/invalidate-all` 切 `*_scoped` 释放 DB 连接；`_NONCE_CACHE` 按 `node_id` 隔离防跨节点驱逐重放；`edge_gateway_nodes` 纳入 `credentials_health`；
>    - **PB 级 STRM 原子写盘、锁闭环与全量前缀审计**：`streaming_writer` & `incremental_ops` 采用短随机临时名 `.strmtmp.<hex12>`（杜绝 Linux 255B `ENAMETOOLONG`）+ `O_NOFOLLOW/O_EXCL` + `os.replace` 原子写盘且消除写错二次关 FD；`_acquire_strm_root_lock` / `_queue_pending_rebuild_after_sync` / `_release_strm_root_lock` 实现增量排空超时 Fail-Closed、防 TOCTOU 丢唤醒与 `deferred_after_sync` 文案保留；全量异步前缀审计结果回填多槽 `_audit_cache["entries"]`；`flat_115` 补中断清理与 mid-flush 暂停短路；
>    - **跨平台迁移、蓝光/去重、NFO 刮削与伴随镜像收口**：修复 `media_discovery` 误调调用方 `db.rollback()`、`platform_migrate` `background_job_manager.cancel` 与 `main.py` 优雅停机参数；`library_episode_dedup` 4 处补齐 `Season 00` 保留不撞 `S01`；蓝光归集拒绝混片目录整目录移动；扁平多片目录 NFO/海报支持 `<stem>.nfo` / `<stem>-poster.jpg` / `<stem>-fanart.jpg` 并对齐 `_check_nfo_and_poster` 与批次去重键；`sidecar_mirror` 403/非 200 分支立即响应取消信号；`telegram_user_monitor` 异常落盘与 `dl2_stream_proxy` 错误日志补全凭据脱敏。
> 3. **Batch P2 前端全站 RBAC 对齐、表单防丢、轮询卫生、无障碍与测试文档同步（`M-07`/`M-16`/`M-26`/`M-28`/`M-29`、`m-01`/`m-20`–`m-26`）**：
>    - **全站 RBAC 与 403 拦截对齐**：`lib/permission.ts` 空权限 Fail-Closed 返 `false`；`api/http.ts` 对 `X-Silent-Toast`/`X-Optional-Read` 不强制跳 `/403`；修正 `stores/auth.ts` 单数 `meta.permission`、`Sidebar`/`MobileNav` 响应式 `computed` 权限与 `CommandPalette` 权限常量；联动对齐后端 `POST /api/dl302/strm/delete-sync/quick-enable` 与前端 `StrmControlCard.vue` 的 `DRIVE_ACCOUNT_WRITE` 权限，并补齐 `/subscriptions`、`/drives`、`/settings`、`/drives/strm`、`/logs`、`TelegramPage`、去重/蓝光及 15+ 写/执行按钮与次要只读调用权限守卫；
>    - **表单防丢与 30–50 账号边界**：`DriveAccountSheet.vue` 仅在打开/`editAccount.id` 变化时重置（切窗 refetch 不丢草稿）并清理短信倒计时定时器；`useDl302State.ts` + 5 个 302/STRM 面板增加 `configLoaded` 守卫、`TmdbSection.vue` 移除两模板字段提交并加载完才启用保存、`OrganizeTasksSection.vue` 完整保留 `video_exts`/`redundant_config`/`dedupe_by`/`wash_rules` 与共享监控源状态；`DriveBulkImportModal.vue` 保留 `dl2_weight=0`、`EdgeNodeDialog.vue` 对齐支持网盘集合（去 `baidu`/`xunlei`/`local` 补 `guangya`）、`DriveAccountsSection.vue` 删号同步剔除 `selectedIds`、修复 `CreateSubscriptionModal` 拉取失败仍关窗与 `MagnetSourcesModal` Token 残留；
>    - **轮询卫生、弹窗无障碍、全量审计 UI 与文档测试收口**：`DriveAccountsSection` 签到轮询、`OperationLogsPage`、`FileManagerPage`、`LibraryDedupSection`、`BlurayMigrateSection`、`LibraryRepairSection`、`VarietyRenumberPanel`、`OrganizeRunDrawer` 全部补齐 `disposed` + `AbortController` + `inFlight` 互斥与上限；`useConfirmDialog.ts` + `GlobalConfirmDialog.vue` 升级 FIFO 队列 + 递增 `openSeq` 聚焦 + 捕获阶段 `Escape` 关闭，并为 `EdgeNodeDialog`/`NotifyAndChannelsSection`/`LibraryDedupSection`/`BlurayMigrateSection` 补齐 `Escape`；`Dl302StrmOpsPanel.vue` 展示抽样截断提示并接入「全量后台审计」进度与取消；补 `/media-targets` 重定向、`OperationLogsPage` Tab 同步 URL、`CommandPalette` `sub=network`、清理残留「工作流」/`dry-run`/过时 TMDB 模板文案、暗色 `<select option>` 不透明背景、`Header.vue` 外链校验与 `sw.js` 同源通知跳转校验；修复 `test_external_edge_protocol_v1.py`、`test_v2520_streaming_strm_writer.py` 与 `EXTERNAL_EDGE_PROTOCOL_V1.md` §4 双密钥宽限文档。

---

## [v2.57.1] - 2026-12-07（STRM 同步主卡合并伴随字幕/NFO/海报补全〔唯一开关持久化 + 全量全库补漏/增量仅补变动目录〕+ 115 外部实时删源说明补充 + 全局调度总闸全覆盖并清理空转配额框，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 升级至 **`v2.57.1`** / **`498`** 条路径〔向后兼容扩展 `DL302Config` 伴随偏好字段 `strm_sidecar_categories` / `strm_sidecar_max_files` / `strm_sidecar_overwrite_existing`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=380, catalog=417, missing=0`；`files=495, imports=5274, calls=6866, issues=0`〕；`tests/test_v2571_sidecar_scheduler.py` 及 `v2.52.1`–`v2.57.0` 隔离库回归 **`29 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.1`）。
>
> 1. **STRM 同步主卡彻底合并「伴随外挂字幕 / NFO / 海报补全」与唯一真相来源（`dl302_settings.py` + `dl302_strm.py` + `post_ingest_pipeline.py` + `backup_restore.py` + `Dl302StrmOpsPanel.vue` + `StrmSidecarMirrorPanel.vue` + `StrmConfigModal.vue` + `useDl302State.ts`）**：
>    - **单卡收口 + 3 格均衡工具箱**：撤掉下方运维工具箱的独立「伴随字幕 / NFO」磁贴（工具箱精简为 3 格：`各网盘目录缓存状态` / `巡检、孤儿与对账` / `跨平台迁移 / 换前缀`，兼容 `?sub=sidecars` 深链自动展开主卡伴随区）；主卡常驻一行简洁开关与规则摘要胶囊（如 `字幕 · NFO · 海报 · 单批 200`），展开可调类型多选、单批上限（10–2000）、覆盖保护及轻量「仅预览计划 / 仅补伴随（不重扫 .strm）」按钮（账号范围统一复用主卡「同步参数」，消除重复下拉框），`.strm` 落盘后阶段 2 限速进度条、安全停止与「继续补齐下一批」直接内联在主卡内；
>    - **唯一持久化偏好**：移除 `StrmConfigModal.vue` 中重复的伴随总开关；后端在 `DL302Setting.config_kv` 持久化 `strm_mirror_sidecars` / `strm_sidecar_categories` / `strm_sidecar_max_files` / `strm_sidecar_overwrite_existing` 并同步纳入 `backup_restore` 声明式配置导入导出白名单，手动同步、后台自动入库（`PostIngestPipeline`）、115 实时增量与定时同步全部遵循这唯一一套规则；
>    - **全量 vs 增量作用范围区分**：`全量同步` 开启伴随补全时，在 `.strm` 写完后自动向所选账号发起**全库伴随补漏**（本地非空默认跳过，按单批上限异步限速跑，不因 `.strm` 未变动而空跑）；`增量同步` 与后台自动入库仅补全**本次新增/变动目录**，零冗余扫盘。
> 2. **「删源即时联动」栏补充「115 外部实时删源」清晰说明（`Dl302StrmOpsPanel.vue`）**：
>    - 在 STRM 首页删源联动状态条下方增加精炼小字，直接阐明 115 外部实时删源的轮询机制（15–120 秒拉取 115 生活事件感知外部客户端删片并清本地 `.strm`/单版本空目录）与选配建议（常在外部 115 客户端删片的主力账号建议 30–60 秒按需开启；平时仅站内删片只开「媒体库局部刷新」即可，0 额外轮询）。
> 3. **全局后台调度总闸全覆盖 + 移除空转配额框（`extensions/runtime/task_scheduler.py` + `OperationLogsPage.vue` + `CommandPalette.vue`）**：
>    - 在 `task_scheduler.py` 新增统一暂停守卫 `_skip_if_scheduler_paused()`，为追剧定时转存、自动订阅同步、115 离线/磁力轮询、每日 STRM 孤儿对账、网盘探活、站点签到、TMDB 缓存刷新、媒体库周报、每日追剧日报、CAS 自动补漏与定时插件全部补接 `is_scheduler_paused()`（与监控整理、115 生活事件增量/实时守护及静态库探针汇合实现真正全覆盖），且不影响 Emby/Jellyfin 302 播放与手动点击执行；
>    - 遵循实事求是原则，移除「运维与日志 → 调度管理」中底层未被业务消费的 3 个空转配额数字框（及恒显示 `0 / 4` 的虚假活跃槽位文案），改为在全局暂停总闸横幅下清晰列出受控定时任务清单，并同步更新 `CommandPalette.vue` 指令说明。

---

## [v2.57.0] - 2026-12-07（全站深度体检与 3 批次打磨收口：3 项线上实测后端缺陷根治 + 播放日志白屏/4 处断链修复 + 去重与 7 份废弃组件清理 + 去套娃导航/追剧 115 离线置顶/原生 select 居中修复/30–50 账号布局防护 + 清零全站 20 处原生 confirm/prompt 与大白话文案脱敏，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 保持 **`498`** 条路径；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=380, catalog=417, missing=0`；`files=495, imports=5274, calls=6862, issues=0`〕；`tests/test_v2570_bugfixes.py` 及 `v2.55–v2.56.1` 隔离库回归 **`20 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，全仓 `window.confirm`/`window.prompt`/`toast.warning`/`192.168.9.*` 全部清零，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.57.0-r2`）。
>
> 1. **后端 3 项线上实测缺陷根治 + 慢速 NFS/SMB 前缀审计 8 秒封顶防护**：
>    - **修复 TG 个人号探活 `UnboundLocalError`（`services/telegram_user_monitor.py`）**：`probe_user_monitor_connectivity()` 补齐缺失的 `global _TG_SEARCH_FLOOD_UNTIL` 声明，消除运维诊断页外联探针报 `cannot access local variable '_TG_SEARCH_FLOOD_UNTIL'`；
>    - **修复分享预览跨会话 ORM 泄漏与坏链污染（`services/share_preview_batch.py`）**：`_candidate_account_names_for_drive()` 改为列投影纯字典返回（零 ORM 对象跨线程/会话泄漏，彻底杜绝 `DetachedInstanceError`）；强化 `_should_persist_invalid_share_link()` 与读缓存过滤，严禁把 Python/SQLAlchemy 运行时异常或预算超时落库污染「永久失效链接黑名单」；
>    - **修复调度日历 50 处内置同分钟冲突（`extensions/runtime/task_scheduler.py` + `services/scheduler_calendar.py`）**：将 `subscriptions_auto_sync` 错峰至 `6-59/15`、`edge_nodes_health_check` 错峰至偶数分 `2-59/2`（跳过 `:00`），彻底消除与 `flush_quiet_notifications`（`4-59/5`）及 `04:17`/`08:17`/`08:07` 奇数分任务的三重撞车，使 24 小时内置调度冲突降至 `0`，并补齐 `edge_nodes_health_check` / `poll_magnet_subscriptions` / `site_daily_checkins` 中文名称；
>    - **过滤 `.trash` / 隐藏目录误扫入 NFO 台账 & 前缀审计 8 秒封顶（`services/strm_scrape/scraper.py` + `services/dl302_strm_parts/audit.py`）**：`refresh_index()` 与 `list_dirs()` 统一跳过 `.trash`、点前缀目录与 `_artifacts-backup*`；`audit_strm_prefixes_cached()` 在流式 `os.scandir` DFS 之上追加 `max_seconds=8.0` 墙钟上限，彻底防慢速 SMB/NFS 挂载拖超时。
> 2. **批次 1：修白屏/断链、去重合并、补高危删除确认与删 7 份废弃组件**：
>    - **修复「播放记录 → 播放日志」100% 白屏与 422 校验错（`PlaybackSessionsTab.vue` + `Dl302Section.vue` + `Dl302StrmOpsPanel.vue`）**：抽离独立的 `PlaybackSessionsTab.vue` 挂载至播放记录分析页并自动加载近 7 天播放会话日志（修正分页参数 `page_size=50` 满足后端 `<=100` 约束）；
>    - **全站 4 处断链/错链清零**：修正 `StrmConfigModal.vue` 的 `/media-targets` 404、`SubscriptionsHubPage.vue` 的 `hdhive`/`playback` 跳转、`AgentSettingsPanel.vue` 的 `/settings?section=engines&sub=ai`、`ResourceSearchSection.vue` + `TelegramPage.vue` 的 `#tg-user-monitor` 重复 ID 与缺失 `&tab=monitor`、`HomePage.vue` / `HeaderShortcutsPopover.vue` / `ManualOrganizeDrawer.vue` / `DramaDashboard.vue` / `OrganizeTasksSection.vue` / `CommandPalette.vue` / `DocsPage.vue` 历史遗留路由；
>    - **去除重复编辑器与冗余按钮 + 清理 7 份死文件**：移除 `TmdbSection.vue` 与「命名风格」重复的 150 行模板编辑器（改展示当前模板摘要 + 一键跳转并保留原值不覆盖）；合并 `DiagnosticsSection.vue` 5 处重复刷新按钮为顶部「刷新全部诊断」；统一 `Dl302RoutingPanel.vue` 保存文案、去重 `Dl302EdgeGatewayPanel.vue` 空态添加按钮、精简 `FileManagerPage.vue` 说明条；清理 `Dl302Page.vue` 等 7 个确认零引用的废弃 Vue 文件；修正 `DramaDashboard.vue` 将 `skipped` 误标红失败及 `TaskCard.vue` / `DramaDashboard.vue` 账号名与盘型同名重复显示（`夸克 夸克`）与 `CredentialsHealthCard.vue` 停用账号显示 raw `active`。
> 3. **批次 2：去套娃导航、追剧 115 离线置顶、全局原生 `<select>` 居中修复与 30–50 账号布局防护**：
>    - **消除多层嵌套导航与顶部裁切**：`SettingsPage.vue` 顶部 8 栏在 1155px 自动换行不裁切；`OperationLogsPage.vue` 将 4 组「左侧栏 + 二级胶囊 Tab」彻底展平为 8 项单层左侧栏（并发配额与 Prometheus 改为可折叠卡片，100% 兼容历史 `?tab=`/`?sub=` 深链）；`SystemMaintenanceSection.vue`、`PluginsSection.vue`、`ResourceSearchSection.vue`、`CacheSection.vue`、`AuditLogSection.vue`、`TelegramPage.vue` 全部去除双项左侧栏或 L3/L4 嵌套 Tab；
>    - **追剧任务「115 离线下载」与自动订阅「求片与审批」置顶 + 全局 `<select>` 对齐与表格防裁切**：将 `TasksPage.vue` 的可折叠「115 离线下载」条与 `SubscriptionsHubPage.vue` 的可折叠「求片与审批」条均移至各自页面顶部（收起仅占单行，任务/订阅规则再多也不会被顶到底部）；在 `globals.css` 全局规范单行原生 `<select>`（`appearance: none` + 自适配浅/深色箭头 + 垂直居中），彻底修复 Windows Chrome 下 `rounded-full` 下拉框文字靠顶偏移；紧缩 `OperationLogsPage.vue`、`MediaTargetsSection.vue`（补 `fnv → 飞牛影视`）、`StrmScrapeSection.vue` 表格列宽避免 1155px 操作列裁切，并增加 `AppLayout.vue` 桌面底部安全留白避让看板娘；
>    - **30–50 账号规模布局防护**：为 `DramaDashboard.vue`（Top 6 聚合 + 限高滚动）、`Dl302RoutingPanel.vue`、`CredentialsHealthCard.vue`、`StrmDirectoryPreviewCard.vue`（`>=6` 账号带搜索过滤）、`Dl302CasPanel.vue`（`>=8` 账号自动切换可搜索紧凑表）、`TasksPage.vue`（`>8` 账号切下拉）、`OrganizeTasksSection.vue`（`>6` 存储源切下拉）与 `StrmDeleteSyncModal.vue` 全部补齐限高滚动或下拉自适应。
> 4. **批次 3：全站 20 处原生 `window.confirm/prompt` 清零与全站大白话文案/脱敏打磨**：
>    - 全站剩余 20 处原生浏览器 `window.confirm`/`window.prompt`/`confirm()` 全部统一迁移为 `.modal-surface` 毛玻璃确认/输入弹窗（`useConfirmDialog()`），同时为 `OperationLogsPage` 清日志/删备份/恢复配置、`RedundantSection` 清空冗余、`HdhiveAccountSection` 删账号、`StrmScrapeSection` 清孤立元数据补齐高危二次确认，对齐 `UsersPage.vue` / `Dl302WebDavPanel.vue` 弹窗圆角；
>    - 清零全站 8 处泄露的内部需求编号（`F-042/043/048/050/055/059`、`T5/T8/T9`）、8 处真实私网示例 IP（`192.168.9.* → 192.168.1.100`）、`Sidebar.vue` 硬编码 `v2.7.0` 及 `Dl302CasPanel.vue` 过时 `Go dl302` 文案；将 `赌狗签到`、`干跑`、`Dry-Run`、`Fernet`、`O(1)`、`0-API`、`genre_ids`/`original_language`/`origin_country`、`完整侧车`、`活跃订阅`、英文运行日志模块名等全部润色为清晰直观的中文表达，并同步 `DocsPage.vue` 手册至 `v2.57.0`。

---

## [v2.56.1] - 2026-12-07（全站 4 大高频工作台极简瘦身与冗余收口：STRM 目录缓存状态毫秒化 / 追剧任务单页化 / 自动订阅 6 源合表 / 监控目录去重，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 保持 **`498`** 条路径〔向后兼容新增 `GET /api/dl302/strm/preview?accounts_only=true` 毫秒极速参数〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=380, catalog=417, missing=0`；`files=495, imports=5274, calls=6862, issues=0`〕；`tests/test_v2561_preview_accounts_only.py` 及 `v2.55–v2.56` 回归 **`16 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.56.1-r1`）。
>
> 1. **STRM 同步 → 「各网盘目录缓存状态」毫秒化瘦身（`dl302_strm_parts/preview.py` + `api/routes/dl302_settings.py` + `StrmDirectoryPreviewCard.vue` + `Dl302StrmOpsPanel.vue` + `StrmConfigModal.vue`）**：
>    - **后端毫秒极速通道（向后兼容）**：`GET /api/dl302/strm/preview` 新增可选参数 `accounts_only: bool = False`；传 `accounts_only=true` 时直接跳过本地 `/strm` 磁盘遍历并禁止拉起后台整库差异统计（`spawn_bg=False`），毫秒返回配置快照与各网盘目录缓存状态（默认 `false` 保持完整向后兼容）；
>    - **移除冗余文件浏览器与「验收成品」入口**：删除 `StrmDirectoryPreviewCard.vue` 中与「文件管理 → 本地 · STRM 媒体库」重合的「STRM 目录结构与文件内容参考」目录树、单文件预览抽屉及大库慢速 6 格 `0/0/0/0/0/0` 统计卡，仅保留紧凑配置快照、各网盘目录缓存状态表（单盘刷新 + 2.5s 自动轮询）与直达 `/organize/files` 的「去文件管理看 /strm」按钮；同步移除 `StrmConfigModal.vue` 底栏「验收成品」并将 0-API 重写完成条改为「查看 /strm」直达文件管理。
> 2. **「追剧任务（`/tasks`）」去 2 项左侧栏 + 去 Tab 套 Tab 单页全宽重构（`TasksPage.vue` + `DramaSchedulerModal.vue` + `OfflineAdFilterModal.vue` + `OfflineTasksSection.vue`）**：
>    - **全宽单页 + 首屏极简**：移除仅含 2 项的左侧 `SettingsSubRail` 与「115 磁力与离线」内部二级 Tab 嵌套；合并顶部 3 张大统计卡与整块「全局调度与转存策略」为单行紧凑状态条（可点击筛选进行中/已完结/已禁用，点击「调度与策略」打开居中 `.modal-surface` 弹窗 `DramaSchedulerModal.vue` 修改 Crontab/时区/跳过已转存历史）；删除工具栏重复的「新建任务」按钮，单网盘/单账号时自动隐藏网盘/账号筛选行；
>    - **底部可折叠「115 离线下载」+ 弹窗版广告过滤**：将「115 离线下载」收为页面底部可折叠玻璃卡片（有进行中任务或 `?tab=offline` 自动展开并定位），广告过滤规则与目录试跑拆为居中 `.modal-surface` 弹窗 `OfflineAdFilterModal.vue`（消除遗留 `window.confirm`）；旧书签 `/tasks?tab=magnet` 与 `/tasks?tab=offline&sub=subs` 自动平滑跳转至 `/subscriptions?source=magnet`。
> 3. **「自动订阅（`/subscriptions`）」去 6 项左侧栏单页合并为统一规则表（`SubscriptionsHubPage.vue` + `CreateSubscriptionModal.vue` + `MagnetSourcesModal.vue`）**：
>    - **6 类自动订阅源统一合表 + 弹窗新建**：移除 6 项空散左侧栏与冗余 `MagnetSubscriptionsTab.vue`，将 **豆瓣 / 关键词 / RSS 片单 / TMDB / 115 磁力 / MoviePilot** 统一汇入一张响应式订阅表（支持带计数角标的来源胶囊筛选与关键字瞬时搜索，桌面表格 + 手机卡片流，全量替换为 `AlertDialog` 确认零 `window.confirm`）；右上角「+ 新建订阅」弹出居中 `.modal-surface` 弹窗 `CreateSubscriptionModal.vue` 统一创建/拉取（修正 RSS 副标题误导文案，明示仅提片名非 BT/PT 直下），「磁力搜索源」拆为居中弹窗 `MagnetSourcesModal.vue` 管理 Torznab / 磁力 RSS；
>    - **底部可折叠「求片与审批」**：有待审批请求或 `?tab=subreq` 深链时自动展开并高亮待办数角标，兼容所有历史 `?tab=` / `?source=` 书签。
> 4. **「监控与整理目录（`/organize/directories`）」去重瘦身（`MonitorTasksSettingsSection.vue` + `OrganizeDirectoriesPage.vue` + `CommandPalette.vue`）**：
>    - 移除顶部与「网盘账号」「文件管理」及「+ 新建监控目录」内置目录选择器三重重合的「存储与网盘」卡片墙与原地目录浏览弹窗，避免 30–50 账号场景撑爆首屏；保留「STRM 生成总开关未开启」跨页引导与右上角「管理网盘账号 / 前往分类规则」快捷按钮，同步更新 `CommandPalette.vue` 全局命令检索文案。

---

## [v2.56.0] - 2026-12-07（网盘媒体库精准去重〔精确哈希+同体积 / 同作品同体积 + 回收站软删 + 0 秒同步清 STRM〕+ 蓝光原盘 BDMV/.iso 自动识别与一键归集 + flat 多号副本删保护修复，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 升级至 **`498`** 条路径〔新增 `/api/library-governance/dedup/{scan,execute,jobs/{job_id},jobs/{job_id}/pause}` 与 `/api/library-governance/bluray/{scan,execute,jobs/{job_id},jobs/{job_id}/pause}` 共 8 条路由〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=380, catalog=417, missing=0`；`files=495, imports=5274, calls=6862, issues=0`〕；`tests/test_v2560_dedup_and_bluray_migrate.py` 及迁移/删源/多账号 302/扫盘回归 **`32 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.56.0-r1`）。
>
> 1. **网盘媒体库精准去重引擎（`services/library_dedup.py` + `api/routes/library_governance.py` + `LibraryDedupSection.vue`）**：
>    - **零云盘 API 精准筛查（主键游标分页适配百万大库）**：默认采用 `exact_hash`（精确哈希 + 精确同体积，自动排除全 0 占位哈希、`/_回收`、`/冗余`、暂存目录与 `BDMV/VIDEO_TS` 原盘内部碎片），100% 字节级相同零误杀；同时提供 `both` / `same_work_same_size`（适配夸克/UC/天翼等无哈希网盘，按同作品+同季集+精确同体积严格分组）；
>    - **智能推荐保留 & 每组强制至少保留 1 份硬守卫**：自动按「正式媒体库目录 > 无副本后缀 > 已有本地 NFO > 规范年份作品目录 > 最早入库」推荐保留版本并支持前端逐组自由改选；后端 `_validate_dedup_delete_plan()` 强制校验 `keep_id` 存在且不在待删列表，绝不可能删光某部作品全部副本；
>    - **安全回收站软删 + 0 秒 STRM/Emby 联动**：经 `BackgroundJobManager("library_dedup")` 后台限速分批执行（支持随时安全暂停），强制走 `drive_trash.trash_drive_files(permanent=False)`（原生回收站或 `/_回收/` 30 天隔离区），删除后立即驱逐本地缓存并 0 秒调用 `apply_instant_cloud_delete_strm_sync()` 清理对应 `.strm`、伴随元数据、单版本空作品文件夹，O(Δ) 裁剪 `StrmScrapeItem` 并局部刷新 Emby/Jellyfin。
> 2. **蓝光原盘（`BDMV` / `.iso`）自动识别与一键归集引擎（`services/bluray_migrate.py` + `drive_account_lsdir_cache.relocate_lsdir_cache_entry` + `BlurayMigrateSection.vue`）**：
>    - **精准双形态识别 + 防误搬大类目录守卫**：基于本地缓存零云盘 API 扫描混放在普通电影目录的 `BDMV` 蓝光文件夹原盘（汇总整盘体积/文件数与 `CERTIFICATE`/`m2ts` 特征）与 `>= min_iso_size_mb`（默认 `1024 MiB`）的 `.iso` 蓝光镜像，自动跳过已位于目标蓝光目录的项与受保护根目录；`BDMV` 与独占独立作品目录的 `.iso` 整目录原子迁移（连同同目录 NFO/海报/字幕，绝不拆散内部 `m2ts`），混放在 `/电影` 等大类/多片目录中的散落 `.iso` 自动降级为在目标蓝光目录下新建独立作品目录后单文件移入，绝不误搬整个电影大类目录；
>    - **云端原子移动 + 落盘核验 + 缓存与 STRM 联动**：原生支持 `115` / `quark` / `uc` / `aliyun` / `cloud189`（其余不支持云端移动的网盘扫描可预览并前置明确拦截，绝不伪造成功）；目标重名默认 `skip` 零覆盖；移动后经 `applier.verify_move_landed()` 校验真实落盘，立刻通过 `relocate_lsdir_cache_entry()` 迁移目录及后代缓存并调用 `apply_incremental_strm_ops(op="move")` 同步迁移 `.strm` 与局部刷新 Emby。
> 3. **媒体库治理工作台与 `flat` 副本保护修复（`MediaLibrarySettingsSection.vue` + `CommandPalette.vue` + `incremental_ops.py`）**：
>    - 在「设置 → 媒体库与刮削补全」左侧分栏平级新增 **「网盘重复去重」** 与 **「蓝光原盘归集」**（零二级 Tab 嵌套，搭配居中 `.modal-surface` 二次确认弹窗与 `Ctrl+K` 快捷直达）；
>    - 修复 `dl302_strm_parts/incremental_ops.py:_flat_other_replica_exists()` 误引不存在列 `DriveAccountLsdirCache.parent_path` 且未结合其他账号 `strm_scan_path` 拼接路径的问题，使 `flat` 融合多号副本池删除保护真正生效。

---

## [v2.55.0] - 2026-12-07（MySQL / PB 级大库 5 项诊断故障根因清零 + 跨平台 STRM/NFO 迁移全闭环〔缺 NFO 自动排队 TMDB 补全 + 安全备份清理失联孤儿与空目录〕+ 全网盘删源即时联动与一键配置，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 升级至 **`490`** 条路径〔新增 `GET /api/dl302/strm/delete-sync/status`、`POST /api/dl302/strm/delete-sync/quick-enable`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=372, catalog=409, missing=0`；`files=492, imports=5214, calls=6768, issues=0`〕；`tests/test_v2550_diag_fixes_migrate_and_delete_sync.py` 及迁移/多账号 302/扫盘/伴随回归 **`32 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.55.0-r1`）。
>
> 1. **MySQL / PB 级大库 5 项线上诊断故障根因清零 + 伴随缓存 403 强刷重试**：
>    - **MySQL 大小写/尾空格不敏感唯一键冲突根治（`drive_account_lsdir_cache.py` + `drive_account_lsdir_scan.py`）**：针对 MySQL/MariaDB `utf8mb4_0900_ai_ci` 唯一索引对大小写及尾部空格不敏感导致的 `1062 Duplicate entry` 死循环，新增 `_ci_path_key()` / `_is_ci_unique_dialect()`，在 `upsert_drive_account_lsdir_items`、改名后代迁移及陈旧子项回收中执行大小写归一去重与存量行平滑复用；`_persist_with_local_db_backoff` 对确定性 `IntegrityError` 立即快速失败，消除无意义的 4 次 32 秒退避空等；
>    - **前缀审计真正流式遍历（`dl302_strm_parts/audit.py`）**：将 `iter_safe_strm_files()` 从 `sorted(resolved_root.rglob("*.strm"))`（PB 级大库整盘排序耗时 58–82 分钟并阻塞取消）重构为 O(深度) 内存的流式 `os.scandir` DFS 栈，使路由抽样审计毫秒早停、后台全量审计即时响应 `ctx.cancelled`；
>    - **扫盘期预览计数缓存防穿透（`dl302_strm_parts/preview.py`）**：将 `_count_account_cached_media_fast()` 缓存键收敛为稳定的 `(account_id, sources_sig)`，扫盘进行中（`queued`/`running`）直接复用最近 300s 快照（冷态无快照走轻量 SQL 索引计数 `_fast_sql_file_count_for_sources`）并加单账号 Single-Flight 锁，彻底消除扫盘期间 `cache_total`/`last_scanned` 持续跳动引起的 100% 穿透与十余分钟 DB 长占；
>    - **STRM NFO 刮削台账 SQL 侧聚合（`strm_scrape/scraper.py`）**：`list_items()` 与 `list_dirs()` 改用 SQL `func.count` / `case` / `group_by(dir_rel)` 单次聚合，彻底消除十万级分集全表拉入 Python 内存引发的 MySQL `2013 Lost connection` HTTP 500；
>    - **追剧查重兼容与伴随 403 强刷（`library_episode_dedup.py` + `dl302_strm_parts/sidecar_mirror.py`）**：修复 `library_episode_dedup` 访问不存在的 `parsed.period` 触发 `AttributeError`（改为 `getattr` + `identify.parse_variety_tags` 兜底）；`sidecar_mirror._default_download_sidecar()` 在命中缓存直链遭 CDN `HTTP 403` 时自动 `nocache=True` 强刷重取直链重试 1 次。
> 2. **跨平台 STRM + 本地元数据迁移全闭环（`dl302_strm_parts/platform_migrate.py` + `schemas/dl302_settings.py` + `api/routes/dl302_settings.py` + `StrmPlatformMigrateCard.vue`）**：
>    - **迁移后缺 NFO 自动排队 TMDB 补全（默认开启 `auto_queue_missing_nfo=True`）**：模式 1（原地改写 `.strm` 保留本地 NFO/海报/字幕）与模式 2（从只读旧目录导入 NFO/海报/字幕，同名自动跳过）预演阶段均精确统计迁移后仍缺 `.nfo` 的 `.strm` 作品目录数（`missing_nfo_dirs` / `missing_nfo_samples`）；执行完成后自动检测剩余缺 NFO 作品并提交 `strm_scrape.submit_scrape_job(mode="missing_only", auto_refresh_index=True, download_images=True)` 后台补全队列（前端完成态提供一键直达「STRM NFO 补全」进度入口）；
>    - **可选安全清理目标失联孤儿 `.strm` 与单版本空目录（默认关闭 `prune_orphan_strm=False`）**：强制三重安全护栏——① 旧平台源目录绝对只读零删除；② Fail-Closed 完整缓存守卫（任一相关账号缓存为空、存在未完成扫盘断点、正在刷新或状态检查异常时一律拦截保护不删盘）；③ 删除前自动打包 ZIP 备份（可一键回滚），清理孤儿 `.strm`、同名伴随及单版本空作品目录（多版本目录保留其余版本与共享海报），同步刷新 Manifest / Hashes / `StrmScrapeItem` 并向 Emby/Jellyfin 推送 `Deleted` 局部刷新。
> 3. **全网盘删源即时联动与一键配置（`dl302_strm_parts/delete_sync.py` + `incremental_ops.py` + `file_manager.py` + `drive_trash.py` + `Dl302StrmOpsPanel.vue` + `StrmDeleteSyncModal.vue`）**：
>    - **站内删源全网盘 0 秒 O(1) 联动**：在系统「文件管理 / 云盘回收站」删除 115 / 123 / 夸克 / 天翼 / 百度等任意网盘文件或文件夹后，立即调用 `apply_instant_cloud_delete_strm_sync()` O(1) 删除对应本地 `.strm`、同主干伴随元数据及单版本空作品文件夹（多版本目录与 `flat` 副本池自动保护），同步 O(Δ) 裁剪 `StrmScrapeItem` 台账并推送 Emby/Jellyfin 变动目录 `Deleted` 局部刷新（免重跑全库重建）；
>    - **统一状态汇总与居中毛玻璃一键开启弹窗**：新增 `GET /api/dl302/strm/delete-sync/status`（聚合站内 0 秒直推、各 115 账号生活事件实时删源就绪态与 Emby/Jellyfin 媒体库状态）与 `POST /api/dl302/strm/delete-sync/quick-enable`（批量为已配 Cookie 的 115 账号开启生活事件实时守护与删源同步清理并打开 `strm_auto_refresh_media`，不覆盖任何存量凭据）；「STRM 同步功能」首屏新增一行紧凑「删源即时联动」状态条与居中 `.modal-surface` 一键配置弹窗。

---

## [v2.54.0] - 2026-12-07（数十账号 115/123 × 30–50 人峰值 Emby 302 高并发引擎 + IP 粘性副本均衡 / 限额熔断 / 单账号独立出口代理 + 8097 反代并发加固 + 多账号批量运维工作台，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 升级至 **`488`** 条路径〔新增 `POST /api/drive-accounts/refresh-profiles/async`、`GET /api/drive-accounts/refresh-profiles/status`、`POST /api/drive-accounts/batch-action`、`POST /api/drive-accounts/batch-import`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=372, catalog=409, missing=0`；`files=491, imports=5186, calls=6734, issues=0`〕；`tests/test_v2540_multi_account_302_scale.py` 及 302/扫盘/伴随/路由回归 **`41 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.54.0-r1`）。
>
> 1. **30–50 人峰值 302 播放引擎高并发重构（`services/dl2_redirect_parts/pool_cache.py` + `primitives.py` + `router.py` + `dl2_redirect.py` + `playback_sync.py` + `api/routes/dl2.py` + `Dockerfile` + `default`）**：
>    - **独立有界播放线程池 + 零 DB 长占 + 异步探针门控**：新增 `pool_cache.py` 提供专用 `DL2_PLAYBACK_THREADS`（默认 `64`）有界线程池，`resolve_for_redirect_in_fresh_session()` 彻底解耦短会话读快照与 SingleFlight/ProbeShield/HTTP 取链/切源过程（取链期间持 DB 连接数为 `0`）；`async_probe_gate()` 在进入线程池与 DB 前前置限流 Emby `ffprobe`/`Lavf` 并发（`Semaphore(2)`），避免扫库风暴挤垮正常播放线程；容器 `uvicorn-playback (:8001)` 扩容 `DB_POOL_SIZE=10, DB_MAX_OVERFLOW=20, DL2_PLAYBACK_THREADS=64`，Nginx `playback_backend` 扩容至 `keepalive 64; keepalive_requests 2000;` 并为 `/dl2/` 与 `/dl/` 访问日志开启 `buffer=32k flush=5s`；
>    - **50 账号级全热缓存 + 零 N+1 批量查表 + 单账号外科式失效**：`dl2_adapter_cache` 从 `8` 扩至 **`256`**（900s TTL），`dl2_link_cache` 扩至 **`8192`**、`dl2_negative_cache` 扩至 **`2048`**，按 115 `t=` / 123 `auth_key=` 解析真实直链过期时间（预留 60s 安全裕度）；新增 `dl2_account_snapshot`（预解密 30s TTL）与 `dl2_path_meta_cache`（8192 LRU + 单条 `IN (...)` 批量查询替代 50 次 N+1）；`PlaybackStateWatcher` 升级为逐账号凭据摘要映射（排除无害探测 `updated_at` 抖动），单账号 2 小时 Token 续期仅外科式清除该账号适配器/直链缓存，彻底消灭 50 号集体清缓存雪崩；
>    - **混合场景智能副本池（IP 粘性均衡 / 配额防风控 / 有界切源）**：新增 `sticky_ip` 策略（加权 Rendezvous 一致性哈希：同观众 IP 固定命中同一健康副本号保 Range/拖动零漂移，不同观众按权重均摊多号）；修复 `priority` 无视冷却与 `weighted_rr`/`smart` 查缓存先于选路钉死首号的缺陷；支持账号级滑动窗口 QPS 上限（`dl2_max_qps`）、UTC+8 日取链上限（`dl2_daily_redirect_limit`）、115 风控特征码（`405/40501/err=99/验证码`）与 123 日流量耗尽特征自动冷却切源；多副本池与冷却状态下智能处理 `?aid=` 锚点，404/429 切源严格限定在已知命中缓存集合或最多 3 次有界回退（杜绝 49 号级联 `ls_dir` 风暴）；`flat` 融合布局增量删 `.strm` 同步保护多号同路径副本（`incremental_ops._flat_other_replica_exists`）。
> 2. **115 / 123 协议高并发防风控 + 单账号独立出口代理 + `:8097` 反代并发加固（`adapter_factory.py` + `pan123_adapter.py` + `cloud115_adapter.py` + `drive_op.py` + `life_115_daemon.py` + `delta_115.py` + `dl2_reverse_proxy.py`）**：
>    - **单账号独立出口代理与会话零泄漏（零迁移）**：支持在账号加密 `config_json` 中按账号配置独立 `proxy_url`（`http://`/`https://`/`socks5://` 自动升 `socks5h://`，自动密文落库、列表脱敏且备份自动剥离），`AdapterFactory` 统一绑定 5 处 Session（`trust_env=False`）并在 Token 轮换时淘汰旧缓存键杜绝 Session 泄漏；`AccountManager.init_adapters_for_tasks` 按 `account_name` 精准初始化并跳过 `is_active=True` 实例；`adapter_credential_store` 改按 `(drive_type, name)` 精准查单行；
>    - **115/123 协议止血**：`Pan123Adapter` 补齐 `_web_login_lock` 双检防并发登录风暴、移除重复 `_throttle_request`、401 续期透传 `failed_token=token`、替换裸 `requests.get` 为连接池 `self._session.get`、429/日流量耗尽快速失败不回退 Web；`Cloud115Adapter` OpenAPI 遇 405/风控直接快速失败不再盲撞两次 Web m115；`PriorityDrivePacer` 播放车道遵守活跃 429 冷却（封顶 2s）；对齐 115 生活事件守护器冷却键并修复 `sqlite3` 驱动识别；
>    - **`:8097` Emby 透明反代高并发加固**：`httpx.Limits` 扩容至 `max_connections=256, max_keepalive_connections=64`，新增 30s 4096 项 `/Items` LRU 缓存，提取 `.strm` 目标时完整保留 `?fid=&pc=&aid=&sz=&sig=` 签名锚点，并将拦截取链切换至专用播放线程池 + 短会话解耦与客户端 IP 透传。
> 3. **数十账号批量运维 API 与「网盘账号」紧凑工作台（`drive_account_lsdir_cache.py` + `services/drive_accounts.py` + `api/routes/drive_accounts.py` + `DriveAccountsSection.vue` + `DriveAccountSheet.vue` + `DriveBulkImportModal.vue` + `DriveBatchRoutingModal.vue`）**：
>    - **后端批量接口与单 SQL 统计**：`GET /api/drive-accounts` 改用单次 `GROUP BY` 聚合查询缓存统计（替代 40–80 条 N+1 SQL），并直接返回账号分组、302 权重/QPS/日配额、独立代理脱敏态与实时冷却/日取链计数；新增 `POST/GET /api/drive-accounts/refresh-profiles/{async,status}` 后台异步批量探活（杜绝 50 号同步探测 504 超时）、`POST /api/drive-accounts/batch-action`（批量启停/调权/分组/限额/独立代理/异步探测）与 `POST /api/drive-accounts/batch-import`（115 Cookie 与 123 OpenAPI/账密多行批量导入）；变更 302 限额/分组/代理参数不再误触发 `lsdir_cache` 重扫；
>    - **前端紧凑表格与批量运维弹窗**：`DriveAccountsSection.vue` 新增健康态筛选（全部/健康/冷却中/异常/已停用）、分组筛选胶囊、`卡片 / 紧凑表格` 视图切换（`>= 12` 账号自动切换紧凑表格）、多选与批量操作工具栏（批量启用/禁用/异步探测/刷目录缓存/居中毛玻璃批量调权与独立代理弹窗）及居中毛玻璃「批量导入」弹窗；「播放与 302 → 选路策略」同步上线 **`IP 粘性副本均衡（30–50人多号推荐）`**。

---

## [v2.53.0] - 2026-12-07（PB 级 STRM 扫盘零遗漏 & 偶发 502 根因清零 + 115 流式扁平建库页级断点续扫 + STRM 同步面板极简瘦身，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 保持 **`484`** 条路径；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=372, catalog=409, missing=0`；`files=490, imports=5132, calls=6676, issues=0`〕；`tests/test_v2530_pb_strm_reliability.py` 及 `v2.49–v2.52.1` 扫盘/流式/伴随回归 **`40 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.53.0-r1`）。
>
> 1. **根治间歇性 `502 Bad Gateway`（Nginx ↔ Uvicorn Keepalive 竞态 + 115 瞬时 502/断连自愈）**：
>    - **容器网关 Keepalive 精确对齐（`Dockerfile` + `default`）**：`uvicorn-control (:8000)` 与 `uvicorn-playback (:8001)` 双进程显式设置 `--timeout-keep-alive 75 --backlog 2048`（替代默认 `5s` 短保活），同时将 Nginx 上游连接池 `keepalive_timeout` 收敛至 `55s`（严格小于后端 `75s`），彻底消除 Nginx 复用 Uvicorn 刚关闭连接瞬间撞出的偶发 `502`；`/api/` 与 `/api/dl2/` 补充 `proxy_connect_timeout 10s`、`proxy_next_upstream error timeout invalid_header http_502`、`proxy_next_upstream_tries 2` 透明重试保护；
>    - **115 扁平拉取与目录反查瞬时重试（`cloud115_adapter.py`）**：`list_subtree_files_flat()` 每页与 `get_dir_path_by_cid()` 内置 HTTP `502/503/504/429`、断连与瞬时 `state=False` 指数退避带抖动重试（最多 3 次，可立即响应手动暂停），单页抖动不再浪费前序几十页拉取进度。
> 2. **PB 级 115 流式扁平建库与首次全量扫盘「零静默遗漏」闭环（`lsdir_engine/cloud115_fast.py` + `profiles.py` + `drive_account_lsdir_scan.py` + `dl302_strm.py`）**：
>    - **115 流式低内存分页 + 页级断点续扫**：115 默认扫盘速率均衡调优至 `1.0 req/s`（配合抖动 `0.8–1.2 req/s`）；扁平建库页上限从 `150` 提至 **`2,000` 页**（Web 覆盖 `230 万+` 文件 / OpenAPI `40 万+`），目录反查预算从 `3,000` 提至 **`50,000`**；改为每满 `5,000` 文件即流式解析面包屑并分批落库释放内存、实时落盘页级断点（`flat_115_{account_id}_{hash}.json`，手动暂停先持久化已拉取批再安全退出，续扫直接从 `next_offset` 接续）；流式阶段采用 `prune_missing=False` 防跨页互删，仅在 `start_offset == 0` 且 100% 无截断/无 `**` 风控完整收官后按主键游标批量清理远端已删旧缓存（严守 `excluded_subtrees` 静态归档保护）；
>    - **末尾死信回炉 + 顽固遗漏精准断点 + 完整性核验报告**：BFS 扫盘遇非连续目录报错时不再静默跳过，统一送入扫描末尾死信回炉队列（冷却 `10s / 20s`，最多 2 轮自动恢复）；经 2 轮仍顽固失败的目录记录至 `ScanStats.failed_dir_paths`，并从 `visited_paths` 剔除后单独固化为**仅含遗漏目录的精准断点**（点击「一键补扫遗漏」免重扫全盘）；`run_strm_sync()` 返回 `integrity` 核验报告（`complete` / `expected_candidates` / `generated_strm_files` / `missing_count` / `failed_dirs` / `failed_dir_paths` / `recovered_failed_dirs`），任何目录失败均强制锁死孤儿 `.strm` 删除。
> 3. **「STRM 同步功能」面板极简重构（`Dl302StrmOpsPanel.vue` + `StrmConfigModal.vue` + `StrmSidecarMirrorPanel.vue` + `opsCenter.ts`）**：
>    - **顶部单行状态条 + 居中毛玻璃「STRM 开关与配置」弹窗**：取消顶部 4 块大 KPI 卡片与主页面内展开的配置表单，收敛为单行状态条（本地 `.strm` 数、覆盖网盘、当前模式与 `⚙ STRM 配置` 居中 `.modal-surface` 弹窗按钮，保存成功后自动收起并在主页直出 0-API 重写进度）；
>    - **主同步卡瘦身 + 零遗漏核验条**：主同步卡仅保留核心两按钮（`全量同步` / `增量同步`）、实时进度/ETA 与 1 枚默认折叠的「同步参数」抽屉；同步完成后醒目展示绿/黄「完整性核验」状态条、自动回炉恢复数、顽固遗漏目录清单与 **「一键补扫遗漏」** 按钮；
>    - **2×2 紧凑运维工具箱（单开互斥）**：将「目录预览与缓存」「伴随字幕 / NFO（独立移出主同步卡）」「巡检、孤儿与对账」「跨平台迁移 / 换前缀」收口为 4 枚 2×2 卡片，点击仅展开当前 1 项工作区，完整兼容所有 `?sub=` 深链定位（新增 `sub=sidecars`）。

---

## [v2.52.1] - 2026-12-07（伴随外挂字幕 / NFO / 海报补全故障根治 + 防风控限速熔断加固 + 文件筛选 / 本地保护 / 实时进度与安全停止，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head **`20261207_drive_probe_signin_opt`**；OpenAPI 升级至 **`484`** 条路径〔新增 `POST /api/dl302/strm/mirror-sidecars/stop`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=372, catalog=409, missing=0`；`files=490, imports=5128, calls=6665, issues=0`〕；`tests/test_v2521_sidecar_mirror_hardening.py` 及伴随/出站代理回归 **`12 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `cloudautostrm-shell-v2.52.1-r1`）。
>
> 1. **根治 115 等国内网盘伴随下载 `SOCKSHTTPSConnectionPool / SSLEOFError` 全军覆没与 0ms 连撞风控故障（`core/outbound.py` + `services/dl302_strm_parts/sidecar_mirror.py`）**：
>    - **伴随 CDN 默认直连 + 默认代理规则兜底**：`sidecar_mirror._stream_download_once` 默认采用直连并批内复用 `requests.Session`（`trust_env=False`），确保 CDN 下载出口 IP 与全部 10 家网盘适配器取直链出口完全一致（存量旧配置无需手动修改立即生效）；同时将 `DEFAULT_OUTBOUND_PROXY_CONFIG["scope"]` 调整为 `["tmdb", "subreq"]`（默认不再勾选 `drive_api`），并在 `DEFAULT_NO_PROXY` 中自动兜底放行国内主流网盘与 CDN 域名（`.115.com` / `.115cdn.net` / `.115cdn.com` / `.quark.cn` / `.uc.cn` / `.189.cn` / `.21cn.com` / `.wo189.cn` / `.139.com` / `.baidu.com` / `.baidupcs.com` / `.123pan.com` / `.123pan.cn` / `.123684.com` / `.alipan.com` / `.aliyundrive.com` / `.xunlei.com`）；
>    - **全量限速、瞬时重试与单账号连续失败熔断**：修复 `mirrored_files == 0` 时跳过限速等待导致 0ms 连撞网盘 API 触发风控的缺陷，改为成败均严格遵守限速（**115 默认 1.2s/个，其余网盘 0.6s/个**）；同直链遇瞬时 `SSLError` / `ConnectionResetError` / `Timeout` / HTTP 5xx 自动清理残留临时文件并退避重试 2 次（不额外消耗取链配额）；单账号连续失败达 **5 次**立即批内熔断早停（跳过该账号本批剩余项且不误污染全局风控冷却）；
>    - **错误脱敏与中文人话诊断**：新增 `_sanitize_error_urls` / `_format_sidecar_error`，自动剥离错误日志与前端红框中的直链签名参数（`?t=...&k=...` 等）与账号凭据，并将底层 `SSLEOFError` / `ConnectionResetError` / `HTTP 403/404/429` 翻译为清晰中文排障提示。
> 2. **伴随元数据补全功能优化与运行态交互升级（`api/routes/dl302_settings.py` + `Dl302StrmOpsPanel.vue` + `useDl302State.ts` + `OutboundProxySection.vue`）**：
>    - **本地已有非空文件默认保护**：去重策略默认升级为「本地已有同名非空文件即跳过」（保护已从 CloudMediaSync 等平台迁移或 Emby/TMM 已刮削的本地 `.nfo` / 海报不被网盘旧副本覆盖，0 字节损坏空文件仍自动补齐），同时提供可选「覆盖本地字节大小不一致的已有文件」开关（`overwrite_existing`）；
>    - **三类文件独立筛选**：支持按 `外挂字幕（.ass/.srt/.vtt/.sup）`、`NFO 元数据`、`海报封面` 三类独立勾选（默认全选，例如可单独仅补全网盘外挂字幕）；
>    - **实时进度条、安全停止与一键续批**：修复前端运行态误读不存在字段 `pending_dirs` 始终显示 `0` 的错位，新增 `POST /api/dl302/strm/mirror-sidecars/stop` 协作式安全停止接口及 `get_sidecar_mirror_status()` 实时 `percent` / `eta_seconds` / `current_file` / 熔断跳过统计；前端折叠条内渲染实时进度条、4 项计数卡、当前文件路径、预计剩余时间与 **「安全停止」** 按钮，达到单批上限时提供一键 **「继续补齐下一批」** 快捷按钮。

---

## [v2.52.0] - 2026-12-07（PB 级流式分批 `.strm` 落盘引擎 + 全量同步 ETA 估算 + 维护对账瘦身 + External Edge Protocol v1.1 全量落地 + 网盘自动签到默认关闭与能力前置拦截，新增 2 迁移）

> **数据库迁移**：新增 2 个双库幂等迁移 **`20261207_edge_gateway_v11`**（扩展 `edge_gateway_nodes` 表 14 列与 `ix_edge_gateway_nodes_group_name` 索引）与 **`20261207_drive_probe_signin_opt`**（单 head，为 `drive_account_probe_scheduler_settings` 新增 `sign_in_enabled` 列，默认 `0` / 不勾选；`Base.metadata` 零差异；OpenAPI 升级至 **`483`** 条路径〔新增外部边缘协议 v1.1 路由及 6 条跨平台 STRM/本地元数据迁移向导路由 `/api/dl302/strm/migrate/*`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`〔`used=372, catalog=409, missing=0`；`files=490, imports=5127, calls=6664, issues=0`〕；`tests/test_external_edge_protocol_v1.py` **`13 passed`** + STRM/NFO/写锁回归 **`23 passed`** + 网盘签到与后台队列回归 **`16 passed`** + 跨平台 STRM 迁移与元数据导入回归 **`3 passed`**；前端 `vue-tsc -b && vite build` **`0`** 错误，PWA `sw.js` 升级至 `v2.52.0-r7`）。
>
> 1. **External Edge Protocol v1.1（Phase 1 + Phase 2 完整落地）— 心跳在线态、30 秒自动配对与百人车队防风控治理**：
>    - **数据库与安全脱敏联动**：`20261207_edge_gateway_v11` 一次扩展 `edge_gateway_nodes` 表（`group_name`、`admin_url`、`allowed_drives`、`max_resolve_qps`、`prev_secret_encrypted`/`prev_secret_expires_at`、`last_heartbeat_at`/`last_heartbeat_meta_json`、`last_webhook_*`/`consecutive_webhook_failures`、`offline_alerted_at`），同步接入 `backup_restore._scrub_sqlite_snapshot_secrets` 清空 `prev_secret_encrypted`/`prev_secret_expires_at`，新增 5 项错误目录（`EDGE_INVALID_ADMIN_URL` / `EDGE_WEBHOOK_NOT_CONFIGURED` / `EDGE_INVALID_ALLOWED_DRIVES` / `EDGE_DRIVE_FORBIDDEN` / `EDGE_RATE_LIMITED`）与 3 项审计动作（`dl2.edge.test_webhook` / `dl2.edge.invalidate_all` / `dl2.edge.batch_toggle`）；
>    - **向后兼容 `edge-v1.1` 心跳、Webhook 探活与一键清缓存**：新增 `POST /api/dl2/edge/heartbeat`（复用 `X-Edge-*` HMAC-SHA256 与 120s 防重放，短会话落库在线态与白名单遥测快照，超过 180s 静默标为 `offline`，完整保留 `drive="__ping__"` 兼容 v1.0 节点，并将 `heartbeats_total`/`rate_limited_total` 纳入 `:8000`/`:8001` 双进程聚合）；新增 `POST /api/dl2/edge/nodes/{node_id}/test-webhook`（签名 `event="ping"` 零副作用探测连通性与 RTT ms）与 `POST /api/dl2/edge/invalidate-all`（支持按 `group_name`/`node_ids` 或全量清缓存，瞬断 5xx/超时 250ms 重试 1 次并落库单节点回执）；
>    - **百人车队安全护栏、双密钥宽限轮换与异步站内告警**：`/resolve` 按节点强制校验 `allowed_drives` 网盘白名单（`403 EDGE_DRIVE_FORBIDDEN`）与 `max_resolve_qps` 令牌桶限流（`429 EDGE_RATE_LIMITED`，放行 `__ping__` 与心跳）；`rotate-secret` 支持 `grace_seconds`（`0–3600s`）双密钥并行平滑过渡且过期后自动清密文（绝不在明文心跳中下发新密钥）；新增 `POST /api/dl2/edge/nodes/batch-toggle` 批量启停；统一调度器新增每 2 分钟 `edge_nodes_health_check` 巡检任务，超过 180s 离线、恢复在线及 Webhook 连续失败 3 次/恢复均经 `send_runtime_async()` 异步发站内通知（去重不阻塞主流程）；
>    - **渐进式单页控制台与诊断页升级**：`Dl302EdgeGatewayPanel.vue` 严守单页无二级 Tab，顶部 5 项实况卡 + 「一键全节点清缓存」，`<=3` 节点极简双列卡片（在线绿灯、版本/会话/带宽/L1-L2 命中率遥测条、Webhook 回执、一键「测 Webhook」与 `admin_url` 外链），`>=4` 节点或 `>=2` 分组自动浮现车队搜索、分组筛选胶囊、在线/异常过滤、`卡片/紧凑表格` 切换与批量启停/清缓存；`EdgeNodeDialog.vue` 配对弹窗内置「30 秒首启自动配对命令（`docker run`/Compose/二进制）」，编辑弹窗默认折叠高级防风控护栏，轮换弹窗支持 5min/15min 平滑过渡与应急 0s 立即吊销；`DiagnosticsSection.vue` 新增「外部边缘网关运行时遥测」卡片；
>    - **配套 `strmedge v1.1.0` 全链路双端实测（Phase 1 7/7 + Phase 2 6/6 全通过）**：同步实现 45s 定时心跳（404 回退 `__ping__`）、首启 `STRMEDGE_PAIR_TOKEN` 幂等自动配对（零落盘）、Webhook `event="ping"` 探活、Emby/Jellyfin `/Items/{id}/Download` 与 `/Videos/{id}/original.{ext}` 拦截、天翼 189 `HEAD-403` 本地 `200 OK` 防护、可选强制鉴权直出边缘 `/dl2/{drive}/{path}`（默认关闭）及 Admin UI `key_rotation_grace_active` 醒目告警与原地滚动换密。
> 2. **新增流式分批 + 有界并发 `.strm` 引擎（`services/dl302_strm_parts/streaming_writer.py`）**：
>    - **零全树常驻内存**：`iter_strm_entries()` 直接消费 `DriveAccountLsdirCache` 5000 行主键游标分批迭代器，按 `chunk_size=2000` 边读库边并发写盘，彻底消除超大库下 `tree` / `acc_cached_paths` / `all_urls` / `changed_urls` 四重内存放大；同步对预热采样 URL 设 `2048` 上限并保留精确文件计数；
>    - **微批有界并发落盘**：支持环境变量 `STRM_WRITE_WORKERS`（`1–32`，默认按 CPU 核数自适应 `2–8` 线程），`< 32` 项小批次原地零开销直写，大批次按微批提交复用线程池并同批按 `safe_rel` 去重防并发竞写；按账号子集同步改用 `collect_strm_safe_keys()` 跳过无关账号的 URL 编码与 HMAC 签名；
>    - **目录级安全缓存 + 单次 `lstat` 快路径**：`_SafeDirCache` 对每个唯一父目录仅执行一次 `Path.resolve()` + `is_path_within(..., strict_child=True)` 校验且严守「先验逃逸、后 `mkdir`」，拦截 `..` 路径穿越与父目录/文件符号链接逃逸；单文件 1 次 `os.lstat()` 完成存在性/符号链接检查与哈希差量跳过；
>    - **写盘阶段可安全暂停 & 原子清单**：`rebuild_dl302_strm()` 与 `run_strm_sync()` 均接入流式管线，支持写盘中途触发 `cancel_event` 安全暂停（自动禁删孤儿并合并保留已写清单，续跑直接命中哈希快路径）；空缓存/失活账号跨账孤儿保护改在流式结束、删孤儿前精确判定；Manifest 与 Hashes 全面改用紧凑 JSON + 临时文件 `os.replace` 原子替换；
>    - **进度与可观测增强**：`run_strm_sync` 实时进度条上报并发线程数与写盘速率（`files/s`），返回体与 `OperationLog` 新增 `write_workers` / `write_duration_ms` / `write_rate_per_sec` / `streaming_mode`，`dl302_strm.py` 顺手净减 `179` 行重复编排代码。
> 3. **首次/全量 STRM 同步预计时间（ETA）+ 维护区三合一瘦身**：
>    - **启动前耗时估算 + 运行中动态倒计时**：`dl302_strm_parts/jobs.py` 新增 `estimate_full_sync_eta()`（零云盘 API，按各网盘 Profile 限流/扁平快扫模型、已有缓存与断点待扫目录给出透明区间，首次 0 缓存冷库明确给出协议档位参考绝不虚构秒数）；运行中扫盘与写盘两阶段持续上报 `eta_seconds` / `eta_basis`，前端同步卡未运行时显示预计耗时条、运行中顶部实时显示「预计剩余」动态倒计时；
>    - **巡检 / 孤儿回收 / 三方对账三合一精简单卡**：将原底部 3 块大卡片（死链巡检 + 孤儿安全回收 + 双层嵌套三方差集对账）合并为 1 张紧凑统一工具卡（`Dl302StrmOpsPanel.vue`），`ThreeWayReconcileCard.vue` 新增 `embedded` 紧凑模式去掉双层 `<SettingCard>` 套娃与 0 差异空白大框，压缩 5 项差集胶囊与外部媒体库单行水位条，默认态高度压缩约 75% 且全部操作与深链定位无损保留；
>    - **STRM 单页精简工作台、变更当页实时进度、NFO 异步补全提速防风控 + 手机端看板娘防遮挡 + 写锁/诊断修复**：
>      - **STRM 运维彻底合并精简为单页工作台（`Dl302StrmOpsPanel.vue`）**：移除左侧仅 2 项的双分栏，按使用频率 5 层平铺（顶部常驻「全量/增量同步」→ 默认折叠「目录预览与各网盘缓存状态」→ 精简单行「巡检/孤儿/三方对账」→ 智能折叠带配置摘要的「STRM 开关与配置」→ 智能折叠「播放地址迁移」，兼容全部 `?sub=` 深链）；将「直链内嵌签名文件 ID 锚点」更名为更易懂的 **「播放直链极速秒开（内嵌防伪文件 ID）」** 并醒目标注 **「默认关闭 · 独立模式强烈建议开启」**（115 省半数起播 API、万级库 0 查表秒开）；`dl302_strm_parts/jobs.py` 新增 `submit_strm_rebuild_job()`，`PATCH /api/dl302/config` 仅在 STRM 核心配置项真实值变化时提交后台 0-API 重写并返回 `strm_rebuild_job_id`，当页直接弹出实时进度条、写完自动弹窗通知并附「去目录预览验收成品 →」一键跳转（自动刷新预览数据）；同步重写「目录预览与各网盘缓存状态」说明，讲清网盘本地缓存（原材料）与 STRM 设置成品验收的关系；
>      - **全库 STRM NFO 补全后台异步进度、安全暂停续刮与作品聚合提速防风控（`services/strm_scrape/batch_engine.py` + `scraper.py` + `nfo.py` + `StrmScrapeSection.vue`）**：`POST /api/strm-scrape/run` 与 `/api/dl302/strm/backfill-nfo` 支持 `async_mode=True` 归口 `BackgroundJobManager("nfo_backfill")` 彻底消除大库 HTTP 300s 超时；新增按「作品目录（Work Group）」聚合刮削（同剧多集共享 1 次 TMDB 识别/详情/封面下载并优先复用本地现成 `.nfo` 的 `<tmdbid>`，同时严防扁平电影目录误合并）、`image.tmdb.org` 线程级长连接 Keep-Alive 池、平滑令牌桶与 HTTP 429 自适应降速退避冷却（`AdaptiveTmdbPacer`）、单写者按作品批量提交（杜绝 SQLite 并发写锁）及 `missing_only` 已完成项毫秒直跳；设置页「NFO 与海报刮削」新增顶部实时进度卡（作品目录进度、成功/跳过/失败、TMDB 缓存命中/实时请求、速率与预计剩余时间）、**「安全暂停」**与**「从断点继续补全」**按钮、3 档并发限速预设（稳健 2×3/s / 均衡 3×5/s / 高速 5×8/s）、刷新页面自动接续后台任务与提速防风控贴士；
>      - **手机端看板娘防遮挡修复（`FloatingAgentMascot.vue` + `AgentFloatingDrawer.vue`）**：手机端隐藏遮挡小立绘头部的角标换肤按钮，改为**长按看板娘（550ms）**或点开 AI 悬浮窗顶栏显式展示的**「🎨 形象」**按钮调节形象与尺寸；
>      - **网盘自动签到独立开关默认不勾选 + 全栈网盘签到能力前置区分（`20261207_drive_probe_signin_opt`）**：将网盘定时探测中的每日签到解耦为独立开关 `sign_in_enabled`（数据库、接口、前端与 Telegram Bot 配置均默认 `False` / 不勾选）；以 `BaseCloudDriveAdapter.supports_sign_in_capability()` 作为唯一真实来源透出 `supports_sign_in` 与 `sign_in_note`（支持：**天翼 189、移动 139、百度、夸克**〔需手机 App `kps/sign/vcode` 参数〕；不支持：**115、UC、阿里、123、光鸭、迅雷、本地**）；定时调度、异步签到提交前、前端账号卡片「更多」菜单及 Telegram 账号详情键盘均按能力前置过滤或隐藏，同步修复 `skipped` 签到日志误标「失败」与调度器 `trigger="scheduler"` 标记；
>      - **跨平台 STRM 一键改写与本地 NFO/元数据保留迁移向导（零新迁移，`dl302_strm_parts/platform_migrate.py` + `StrmPlatformMigrateCard.vue`）**：面向从 CloudMediaSync (CMS) / P115StrmHelper / OpenList·AList / CloudDrive2 (CD2) 等外部 302 平台迁移的用户，升级 STRM 运维第五层为「跨平台迁移与地址切换」，提供双模式零 API 异步向导与居中毛玻璃本地目录选择器：① **原地改写 `.strm`（保 NFO/海报/观看记录）**——4 级零 API 匹配（`pick_code`/`fid` 直连 → 自动路径前缀对齐 → URL 解码路径 → 唯一父目录+文件名兜底，歧义项自动跳过绝不乱配）、绝对零删除任何 `.nfo`/图片/字幕/未匹配文件、改写前自动 ZIP 备份支持一键原子回滚（防 ZIP Slip）；② **从旧目录只读导入本地 NFO/海报/字幕**——适配 `/media` 只读挂载双平台并行过渡、自动对齐源→目标作品目录、默认仅导入目标已有 `.strm` 的目录且跳过已存在文件、同卷零空间硬链接/跨卷差量原子复制，归口 `BackgroundJobManager("strm_platform_migrate")` 支持实时进度条与安全暂停；并无损保留原「仅替换本机 IP/域名」流程；
>      - `telegram_bot_manager.py` 新增 `_run_db_op_with_retry()` 覆盖 `flush()`/`commit()` 全链路 5 次退避重试，`mark_polled` 遇大扫盘瞬时写锁降级跳过不中断已拉取消息，并在 `telegram_bot/config.py` 识别本地 SQLite 锁竞争错误，不再误挂「出口：出站代理」前缀；修复「探针与诊断 → 诊断模式与写锁」（`DiagnosticsSection.vue`）手动点击各卡片「刷新」无反馈问题（新增防缓存 `_t` 参数、最小 `320ms` 旋转动画与「刷新中...」状态、顶部「更新于 HH:mm:ss」时间戳与成功提示 Toast，并为播放与边缘网关卡片补齐刷新按钮）。
> 4. **新增回归测试与实测基线（`tests/test_v2520_streaming_strm_writer.py` & `tests/test_external_edge_protocol_v1.py`）**：
>    - 覆盖 2500 文件并发冷/热写与 URL 上限、路径穿越/符号链接逃逸阻断、写盘中途暂停与断点续写、多账号空缓存跨账保护与子集同步、10,000 文件端到端 DB 游标流式同步、首次全量同步冷库/缓存/断点 ETA 估算与实时 `eta_seconds` 进度上报、Telegram 机器人 DB 写锁重试与错因识别、`submit_strm_rebuild_job` 实时进度/单飞合并重跑与 `PATCH /api/dl302/config` 真值差集触发，以及 NFO 作品目录聚合（10 集同剧仅 1 次 TMDB/封面、扁平电影防误合并）、429 降速冷却可中断与后台异步暂停续刮；
>    - 本地 Windows NTFS 20,000 文件（400 目录）实测：8 线程冷写 `3.76s`（`5,315 files/s`，相对单线程 `1.64×`，Python 堆峰值 `8.36 MiB`），8 线程热差量重跑 `0.48s`（`41,996 files/s`，`2.26×`）；注：百万级真机极限压测仍待实际大库环境进一步验证。

---

## [v2.51.0] - 2026-12-06（开源体验深度打磨 5 批次 + 外部边缘播放网关协议 External Edge Protocol v1，新增 1 迁移）

> **数据库迁移**：新增 1 个双库幂等迁移 **`20261206_edge_gateway_nodes`**（单 head；`Base.metadata` 零差异；OpenAPI **`473`** 条路径〔新增外部边缘协议 v1 路由、`/api/dl2/probe`、`/api/dl2/diagnostics-hints`、`GET /api/dl302/cas/assets`、`POST /api/dl302/cas/assets/cleanup`〕；静默吞错基线 **`0/0`**；5 道静态门禁全 `0`；前端 `vue-tsc -b && vite build` `0` 错误，PWA `sw.js` 升级至 `v2.51.0-r1`）。
>
> 1. **Batch 1 — 前端线上真实 Bug 清零与桌面/移动端体验精修**：
>    - 新增 `NotFoundPage.vue` 404 兜底页、`/settings/drive-accounts` → `/drives` 历史路由兼容重定向，并修复首页与追剧大盘两处死链；
>    - 修复 `http.ts` 403 拦截器在 `/setup`（`SETUP_TOKEN_INVALID`）及非 `GET/HEAD` 写操作场景误跳 `/403` 清屏丢表单问题；
>    - 新增全站居中毛玻璃确认/输入弹窗 `useConfirmDialog.ts` + `GlobalConfirmDialog.vue`（替代 `FileManagerPage.vue` 全部原生 `window.confirm`/`window.prompt`），`SettingsPage.vue` 收敛单层滚动、`ForbiddenPage`/`SetupPage`/`LoginPage` 切 `100dvh`、`Header.vue` 移除过期版本号硬编码并修复手机端顶部搜索与捷径浮层裁切；
>    - 为豆瓣热门影视补充报错/空态重试引导，修复 0 网盘假绿徽标与空日历 7 空白框，补齐发现页/整理记录/订阅中心骨架屏与移动端触控热区，使触控屏可直接点按悬浮 AI 助手调参按钮。
> 2. **Batch 2 — 多网盘并发扫盘入池收敛 & 通知彻底异步解耦**：
>    - `drive_account_lsdir_scan.py` 全部 4 处裸 `threading.Thread` 迁入统一 `BackgroundJobManager`（`lsdir_scan` 命名空间，默认并发上限从 `6` 下调至 `2`〔SQLite ≤2 / MySQL ≤4〕，彻底消灭 30 分钟空闲等待线程），同步登记至 AST 零裸线程门禁；
>    - `legacy_notify.py` 读取已配置/已启用渠道改为完全无锁，彻底解除后台通知重试期间对 `GET /api/system/overview` 首页的锁阻塞；新增 `notifications/sender.py::send_runtime_async()`（`notify_dispatch` 独立单飞有界队列 + 短会话）并接入追剧/同步/监控整理/修链/三方对账等 9 处后台通知出口，严禁在数据库写事务内阻塞发通知。
> 3. **Batch 3 — 一键端到端 302 播放链路探针、短期负缓存与双进程可观测补盲**：
>    - 新增 `services/dl2_playback_probe.py`、`api/routes/dl2_probe.py`（`POST /api/dl2/probe`、`GET /api/dl2/diagnostics-hints`、`GET /api/dl2/internal/stats`）与前端 `Dl2PlaybackProbeCard.vue`（支持 `.strm` 相对路径 / `/dl2/` URL / 显式网盘路径 4 阶段探测，内置严格路径防越界、后台低优先级、手动逐跳 SSRF 校验、天翼/夸克/UC HEAD-403 自动 Range 回退、零 Cookie/账号名泄露与 5 大规则自诊断，并在 STRM 目录预览行支持一键探测）；
>    - 新增 `_NegativeTTLCache`（20s 短期负缓存，仅缓存确定性 404/无账号，自动联动 `nocache=1` 与 `dl2_link_cache` 失效驱逐）抑制 Emby/ffprobe 重复打穿；
>    - 补全流式反代与 `:8097` 反代运行计数器，新增 `playback_sync.fetch_playback_stats_snapshot()` 供控制面 `:8000` `/api/diagnostics/status` 与诊断包实时回环聚合 `:8001` 播放进程真实指标（不可达时显式报告 `unreachable` 拒绝伪绿），前端 `DiagnosticsSection.vue` 新增「播放与 302 运行时指标」卡片。
> 4. **Batch 4 — 纯 Python CAS 秒传与多源透明灾备深度打磨**：
>    - 跨盘秒传优先复用 `DriveAccountLsdirCache.content_hash`（115/阿里 `sha1`、123/夸克/天翼 `md5`、139 `sha256`）并支持 128 KiB 微拉取补齐 `pre_sha1`/`pre_md5`，满足目标盘需求时跳过整片 GB 级下载直接跨盘秒传；
>    - 秒传生成新副本后以非裁剪模式（`prune_missing=False`）即时回写目标账号 `lsdir_cache`，文件管理与 `/dl2/` 立即可见且不误删兄弟文件；动态读取 `cas_workers`（1–8）并在 `dl2_redirect.py` 实现普通 `/dl2/{drive}/{path}` 主盘失败时静默读取本地 `.cas` 清单**透明跨盘切至备用源**（严格尊重 `strict_account_id` 锁号）；
>    - 新增 CAS 多源灾备资产覆盖率清单与孤儿 `.cas` 清理（`GET /api/dl302/cas/assets`、`POST /api/dl302/cas/assets/cleanup`、`Dl302CasAssetsCard.vue`），移除 `dl302_cas.py` 中已废弃的 Go gRPC 死分支与前端无效的 `copy_download_mode` 控件。
> 5. **Batch 5 — 开源 0→1 新手引导、一键修复直达与 README / Compose 交付整理**：
>    - `/api/system/overview` 新增纯 DB `onboarding` 聚合状态，首页升级为服务端直算「新手 5 步开播引导」（解耦豆瓣与无效字段，新增「一键验证 302 起播」，未绑网盘前静默通知横幅），禁用首次登录强弹全屏导览并同步更新手动重播文案；
>    - `/api/health/probes` 与一键全量自检推荐项补齐结构化 `fix_route` / `fix_label`，前端探针卡与自检建议列表支持一键点击「去修复 →」直达对应配置页；
>    - 重写 `fork-full/README.md`（移除上游旧徽标/失效 Wiki/赞助收款码与超长更新墙，补齐架构图、10 盘真实矩阵、无语法错误 3 分钟快速启动、完整环境变量表与 FAQ），新增开箱即用 `fork-full/docker-compose.yml` 与 `fork-full/.env.example`，修复 `deploy/cloudautostrm*.compose.yaml` 透传 `SETUP_TOKEN`/`ALLOW_OPEN_SETUP`/`CREDENTIAL_ENCRYPTION_KEY`/`DRIVE_CREDENTIALS_ENCRYPT_ALL`/`REVERSE_PROXY_302_ENABLED`/`DUAL_PROCESS_PLAYBACK` 并清理私有占位符。
> 6. **External Edge Protocol v1 — 外部边缘播放网关开放协议**：
>    - 新增 `edge_gateway_nodes` 表、配对/注册/鉴权握手探针（`drive="__ping__"` 刷新 `last_seen_at`/`last_ip` 且不污染失败计数）/CRUD/凭证轮换接口、HMAC-SHA256 防重放与 Nonce 并发竞争防护、锚点 IDOR 防护、多账号 Failover 票据解析、双进程 `:8000`/`:8001` 边缘遥测聚合及 SSRF 校验的缓存失效 Webhook，详见 `fork-full/docs/EXTERNAL_EDGE_PROTOCOL_V1.md`。
> 7. **115/百度极速扫盘进度与 STRM 运维体验专项修复（6 项 Bug + 2 项布局优化）**：
>    - **115/百度极速扫盘进度实时上报与取消响应**：修复 `cloud115_fast.py` / `baidu_fast.py` 3 参进度回调传参不兼容（改为 `SimpleNamespace` + `_build_refresh_progress_hook` 双签名兼容），为 `Cloud115Adapter.list_subtree_files_flat` 增加逐页进度回调 `on_page_progress` 与 `cancel_event` 协作取消，前端 `lsdirCache.ts` 实时展示「扁平快扫第 N 页（已拉取 X/Y 项）」，彻底消灭卡在「已扫 0 目录/0 项」假象；
>    - **双路径展示与 STRM 扫描根对齐**：`DriveAccountOut` 新增 `lsdir_cache_static_base_path` 与 `strm_scan_base_path`，网盘卡片与「刷新缓存」弹窗清晰区分展示动态目录与静态媒体库目录；`dl302_strm.run_strm_sync` 严格优先扫描 `strm_scan_base_paths`（如 `/Emby`），静态归档库首次缓存为空时自动开扫，`_persist_checkpoint_if_full` 在剩余队列全为静态任务时正确标记静态库路径为断点标签；同步增加 `is_account_scan_running` 前置判断，账号正在后台刷缓存时立即明确提示而非卡满 60s 误报「目录缓存为 0」；
>    - **115 生活事件三态互斥单选 & 默认目录冲突一键同步**：修正 115 配置字段文案（分钟级定时增量 vs 15–120 秒级实时监听），`DriveAccountSheet.vue` 将两项互斥开关改为「关闭 / 标准定时增量（推荐）/ 高频实时监听」三态单选并提交归一化；顶部「默认业务目录」卡片实时检测下方折叠的高级自定义覆盖（含旧 `302_path`），冲突时高亮告警并提供「一键同步到下方（恢复自动跟随）」按钮；
>    - **STRM 同步页动线重排与伴随字幕收纳**：`Dl302StrmOpsPanel.vue` 将原独立「伴随外挂字幕 / NFO / 海报镜像」卡合并为顶部主同步卡内的折叠条（运行或出结果自动展开）；将「目录预览与各网盘缓存状态」提至主同步卡正下方零阻挡直达，「STRM 死链巡检」「孤儿回收」与「三方差集对账」统一沉底维护区；新增 `tests/test_v2510_scan_progress_and_strm_roots.py` 回归覆盖。
> 8. **可视化自定义洗版规则、跨时间智能洗版（`upgrade`）与监控策略引导补全（零新迁移）**：
>    - 新增纯函数评分引擎 `services/monitor_organize/wash_rules.py`（零迁移持久化在 `redundant_config._wash_rules`，同步接入 `backup_restore` 导出/导入），支持自定义清晰度优先级顺序、片源质量顺序（Remux/BluRay/WEB-DL/WEBRip/HDTV）、加分特性（DV/HDR/HEVC/60fps/Atmos/中字）、自定义压制组加分关键词、同画质体积偏好与最小/最大体积区间、以及枪版黑名单（TC/TS/CAM 等）直接淘汰；
>    - 监控整理冲突策略新增 **`upgrade`（智能洗版：高优替换，旧版安全移入冗余区）**：自动回查 `MonitorFileRecord` 原文件名并比对综合得分，新版更优则先将库内旧版安全移入 `/冗余/` 并记台账（支持一键还原；若新版落盘失败自动把旧版移回原位防双失），旧版更优/同级则将新版移入 `/冗余/`；
>    - `OrganizeTasksSection.vue` 新增「可视化自定义洗版规则」面板（含 4K 极致影音 / 均衡推荐 / 省空间 1080p 三套一键预设与左右微调排序胶囊），并在「监控来源目录」卡中补充「轮询间隔 vs 分网盘监控策略（含站内 8 秒直推与 115 生活事件关系）」的简明新手说明。

---

## [v2.50.1] - 2026-12-06（移动端丝滑度全面升级 + 扩展市场新增 8 套官方精选插件配方至 13 套，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20261206_monitor_source_mode`；OpenAPI 保持 **`463`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **移动端底层手感、PWA 秒开与悬浮控件自适应升级**：
>    - `AppLayout.vue` 外层壳体由 `h-screen` 升级为 `h-screen h-[100dvh]`，`<main>` 接入 `overscroll-y-contain` 与路由切换自动回顶，PWA 新版本轻提示条精准避让底部全面屏安全区（`env(safe-area-inset-bottom)`）；
>    - **全站单层流畅滚动与吸顶栏零缝隙修复**：修复 `TasksPage` / `SubscriptionsHubPage` / `MediaTargetsPage` / `MonitorOrganizePage` / `TelegramPage` / `StrmSyncPage` / `Dl302Page` 等 16 个功能页因双层滚动容器携带 `py-6` 导致的手机/平板端 `SettingsSubRail` 吸顶栏下偏 `24px` 悬空漏内容与桌面端 `PageHeader` 底线横切卡片问题，统一收敛至 `AppLayout <main>` 单层滚动；优化 `SettingsSubRail` 吸顶层与 `TasksPage` 离线子栏（`top-[42px] lg:top-0`）防重叠、`PageHeader` 增 `shrink-0`、`NotifyAndChannelsSection` 切 `overflow-x-clip` 保吸顶生效；
>    - `globals.css` 补充全站 `overscroll-behavior: none` 及交互控件 `-webkit-tap-highlight-color: transparent` + `touch-action: manipulation`（消除点击灰蓝闪烁与 300ms 延迟）；
>    - `public/sw.js` 升级缓存至 `cloudautostrm-shell-v2.50.1-r5` 并拆分缓存策略：带内容指纹的 Vite 静态产物（`/assets/*`）走 **Cache-First** 毫秒级秒开，HTML 导航走 **Network-First**（4s 超时离线兜底），严格绕过 `/api/`、`/dl/`、`/dl2/`、`/dav/`、`/ws/`，发版自动清理历史旧缓存；
>    - **115 离线目录监控与联动即时扫描修复（因 115 离线不生成生活事件）**：`monitor_organize/scanner.py` 将 `trigger="offline_complete"` 纳入短路绕过（绕开 `life_event`/`mtime_prune` 确保离线完成首次联动必检出新文件）；`monitor_organize/strategies.py` 在 `monitor_mode="auto"` 下对 115 的 `source_type="offline"` 及 `/云下载`、`/离线下载`、`/离线磁力`、`/lixian` 目录自动避开 `life_event` 改走轻量目录轮询（`recent_poll`），避免 115 App 手动离线等待 6 小时全量对账；同步更新前端策略预览、错选警告、`OfflineTasksSection.vue` 离线整理前置提示文案及 `test_v2480_monitor_and_polish.py` 回归断言；
>    - **精简监控与整理任务弹窗 & 修正站内过时引导文案**：`OrganizeTasksSection.vue` 移除早期的「直接配置监控目录 | 复用已有监控源」双模式切换器，新建任务直接一体化配置监控目录与策略并绑定监控源，编辑任务原地更新已绑定监控源（完整保留 `video_exts`、原监控源名与多任务共享提醒）；同步修正 `StrmScrapeSection.vue`、`DriveFileTrashDialog.vue`、`useCreateTaskForm.ts`、`CommandPalette.vue` 中遗留的「监控整理 → 整理任务 / 库内重整 / 综艺命名策略」旧入口文案至当前真实路径，将设置顶栏「搜索与 AI 引擎」更名为更贴合的「TMDB、搜源与 AI」，并澄清 `Dl302ReverseProxyPanel.vue` 8097 反代「STRM 容器路径映射」的自动识别与按需填写边界；
>    - **AI 看板娘跨端云同步与手机端独立尺寸调节修复**：`ai_agent_settings` 新增 `mascot_skin` / `mascot_size` / `mascot_mobile_size` 持久化字段（零新迁移、零新路由），`FloatingAgentMascot.vue` 自动跨端同步形象（电脑/手机一致）并拆分为手机端独立尺寸（`44–120px`，默认 `64px`）与桌面端尺寸（`72–156px`，默认 `112px`），彻底修复 `< md` 手机端因硬上限 `60px` 导致滑块/预设调节无反应的缺陷，底部边界仍默认避让 `MobileNav` 悬浮 Dock。
> 2. **全站 38+ 弹窗小屏 `dvh` 视口升级 + 3 处窄屏横溢修复 + 四大管理页移动端卡片流**：
>    - 全仓 38 处弹窗/抽屉统一由静态 `vh` 升级为动态 `dvh`（防止手机软键盘弹出顶出底部按钮）；修复 `SharePreviewDialog.vue`（原硬编码 `w-[720px]`）与 `CreateTaskPickers.vue`（原 `w-[560px]`/`w-[600px]`）在窄屏下的横向溢出，并为 `ResourceSearchDialog.vue`、`SharePreviewDialog.vue`、`CreateTaskPickers.vue` 补齐手机端贴底圆角、安全区底栏与列表堆叠视图；
>    - 为 **文件管理（`FileManagerPage.vue`）**、**自动订阅（`SubscriptionsHubPage.vue` 全部 5 张订阅分表）**、**跨盘同步执行记录（`SyncPage.vue`）** 与 **运维日志（`OperationLogsPage.vue` 运行中与历史双表）** 新增 `< md` 手机端大触控卡片流，告别小屏横拉表格，桌面端表格 100% 保持不变。
> 3. **扩展市场新增 8 套开箱即用官方精选插件配方（总计 13 套，全覆盖 6 大业务分类）**：
>    - `services/plugin_hub.py::_CURATED_RECIPES` 新增 8 套离线即点即装、零外部依赖且全量通过严格 5 层 AST 白名单审计的官方精选配方：
>      1. **Emby / Jellyfin 每日入库日报**（`emby_daily_digest` · `schedule` · 媒体库与挂载）；
>      2. **ChineseSubFinder / Bazarr 字幕触发器**（`subtitle_trigger_bridge` · `organize` · 整理与清洗）；
>      3. **Kodi JSON-RPC 局部扫库**（`kodi_library_refresh` · `organize` · 媒体库与挂载）；
>      4. **钉钉 / 飞书群机器人卡片**（`dingtalk_feishu_bot` · `organize` · 通知与播报，原生 HMAC-SHA256 加签）；
>      5. **Gotify / Ntfy 自托管推送**（`gotify_ntfy_push` · `cas` · 通知与播报）；
>      6. **Home Assistant 语音 / 电视播报**（`homeassistant_announce` · `organize` · 通知与播报）；
>      7. **Notion 影视数据库直写**（`notion_media_database` · `organize` · 账本与记录，官方 REST API 免网关）；
>      8. **青龙面板任务触发 / 多站批量签到**（`qinglong_batch_runner` · `schedule` · 联动与工具）；
>    - 新增永久回归测试 `tests/test_curated_plugins_v2501.py` 校验全部 13 套配方的严格 AST 白名单、6 分类完整覆盖、空配置未激活及模拟运行。

---

## [v2.50.0] - 2026-12-06（v2.47–v2.49 全局深度审计 14 项安全/正确性 Blocker 清零 + 统一云盘变更与缓存调度中枢 + 22 项可靠性修复 + 12 项人性化体验升级）

> **数据库迁移**：**零新迁移**（`ExternalMediaTarget.extra_config_json` 已存量支持 `strm_path_map`，保持单一 Alembic head `20261206_monitor_source_mode`；OpenAPI **`463`** 条路径〔新增 `GET /api/dl302/strm/mirror-sidecars/status`、`POST /api/resource-search/sources/tg_user/test`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过；隔离库回归测试 **`211 passed`**、前端 `corepack pnpm build` **`0`** 错误）。
>
> 1. **14 项安全与正确性 Blocker 全量根治（B-01 ~ B-14）**：
>    - **播放锚点 HMAC 防 IDOR 与缓存隔离（B-01/B-02）**：`dl2_redirect_parts/primitives.py` 新增 20-hex 截断 HMAC-SHA256 锚点签名 `sign_dl2_anchor` / `verify_dl2_anchor`（绑定 `drive, path, aid, fid, pc, sz, dl2_url_token`），`/dl2/` 未签名或篡改 `?fid=` 自动丢弃并回退 DB 路径查表，彻底封堵任意文件 IDOR 越权；`_make_cache_key` 纳入 `fid` 与 `strict_account_id`，消除多版本同路径缓存投毒；`dl2_redirect` 自愈回写严格保留 `pick_code`、`playback_sync` 改用 SHA1 内容指纹并同步清 `dl2` 缓存；
>    - **115/123/阿里/百度 OpenAPI 与高速扫盘可靠性闭环（B-03/B-04/B-05）**：`cloud115_adapter` 彻底隔离 `open_*` 凭据禁止混入 `Cookie:` 头、修复纯 OpenAPI 账号 `probe` 崩溃与 `config_json` 污染、补齐 `_openapi_request()` 与 `/open/user/info` 探活、500 页 Fail-Closed、`get_dir_path_by_cid` 校验响应面包屑拦截已删目录根路径劫持与 `**` 风控、引入跨进程令牌刷新锁；`pan123_adapter` 接入跨进程令牌锁并脱敏日志，纯 OpenAPI 跳过 Web `/user/info`；`aliyun_adapter` 新增纯净 `_open_session`、401 30 分钟冷却、500 页 Fail-Closed 并修复 `search_recent_files` 改用 `self._token.default_drive_id`；`baidu_fast` / `cloud115_fast` 保护 `excluded_subtrees` 静态归档子树不被误删并补齐 SQLite 锁退避与 1/3 参 `progress_hook` 兼容；
>    - **STRM / 伴随镜像 SSRF 防护与 Emby 精准映射（B-06/B-07/B-08）**：`media_post/refresh.py` 新增 `parse_strm_path_map` / `apply_strm_path_mapping`（精确替换 `strm_root_dir` 彻底杜绝 `/vol1/strm/strm/...` 双前缀，并在测试连接时比对 `VirtualFolders` 给出路径映射告警）；`media_refresh.py` 严禁将超限目录或 `"."` 折叠至 `/strm` 根并阻断 `Deleted` 作用根/单账号顶层目录、超 30 目录分批推送、启用独立执行器与优雅停机；`sidecar_mirror.py` 改为手动 5 跳重定向校验（每跳 `validate_outbound_url` + 跨源剥离 `Cookie`/`Authorization`/`Referer` + 透传出站 `proxies`）、三段短会话零 DB 占锁、独立异步执行器与进度查询接口（默认异步不阻塞 HTTP 线程），`dl2_redirect` 严格尊重外层 `PRIORITY_BACKGROUND` 不发生优先级倒挂；`plex.py` URL 编码路径参数、`emby.py` 规范化 Jellyfin 404 回退；
>    - **监控整理 `mtime_prune` 叶子剪枝与 115 去重（B-09/B-10）**：`lsdir_engine/mtime_prune.py` 与 `monitor_organize/strategy_scanners.py` 统一收紧为**仅叶子目录剪枝**，根治 2 层嵌套子目录（`ShowA/Season 01/E02.mkv`）因父目录 `mtime` 不变而漏扫；`try_scan_115_life_event` + `scan_source` 对父子重叠 `hit_targets` 做祖先去重与 `fid` 去重（零 `IntegrityError`）、定向扫盘显式关闭 `mtime_prune`；
>    - **Telegram 个人号隐私护栏与单连锁（B-11）**：`telegram_user_monitor.py` 引入统一 `_session_conn_lock` 与 `execute_with_session` 防并发双连踢号；`scope="monitored"` 且未勾选频道时直接拒绝检索（严禁静默降级全局私聊），`scope="all"` 显式过滤 1:1 `User` 私聊与收藏夹，受控 `Semaphore(3)` 并发替代 12 频道串行，并升级 `probe_user_monitor_connectivity` 为 60s 缓存真实 `get_me()` 探活 + 新增 `POST /api/resource-search/sources/tg_user/test` 端到端测试接口；
>    - **SQL LIKE 通配符转义与 115 生活事件数据安全（B-12/B-13/B-14）**：`drive_account_lsdir_cache.py` 全部 4 处子树操作与 `dl302_strm.py` 均加 `escape="\\"` 转义 `_` / `%` 杜绝误删兄弟目录；`cloud115_adapter` / `delta_115.py` 采用 UTC+8 + 180s 复制延迟窗口保留 `ev_id > from_id`、拒收未来/毫秒 `since_ts`（400）、`end_time=0`、空轮询保守推进 `now_ts - 60`、`truncated=True` Fail-Closed 不推进游标、三态 `_resolve_dir_path_tristate` 保护未知/瞬时故障移动事件不误删缓存、同批改名即时迁移 `dir_fid_cache` 后代前缀、移除 `parent_fid == "0"` 越界拉取兜底、拆离三段短会话释放 DB 写锁并加 6h `setoption` 退避。
> 2. **统一云盘变更与缓存调度中枢（Unified Change & Freshness Hub）**：
>    - 以 `cache_freshness_coordinator.py` 为全站单一变更调度中枢，新增标准化 `ChangeEvent` 与 `emit_change_event` / `notify_mutation(..., wake_monitor=True)`，统一收口 **6 大变更采集源**（站内转存/同步/离线完成/整理写入、115 生活事件增量与实时守护、本地 `watchdog`、外部撞错自愈）并精准分派至 **缓存新鲜度维护、监控整理唤醒（自动屏蔽 `monitor_organize*`/`offline_download:submit*` 自激源）、增量 STRM/伴随镜像/Emby 局部刷新**；
>    - 补齐 `task_executor`、`sync_executor_dl302`、`offline_downloads` 写后统一上报，`main.py` lifespan 接入全部新增执行器优雅停机，`/api/diagnostics/status` 统一暴露 `change_events_emitted`、`monitor_wakeups`、`internal_hook`、`local_watcher` 与 `sidecar_mirror` 实时遥测。
> 3. **22 项可靠性与边界修复（M-01 ~ M-22）**：
>    - 封堵本地增量扫描 `../tv2` 路径越界（`Path.resolve()` + `is_path_within()` + 跳过软链）与 `BDMV` 蓝光原盘绕过（M-01/M-16）；UTF-8 >240B 截断统一预留后缀槽位并按共享 stem 哈希，保证 `.strm` / `.nfo` / `.chs.ass` 截断后完全同主干（M-02）；全量字幕/`.tbn` 联动清理与 Phase 3 后置钩子串行调度（M-06/M-07）；监控源修改立即热重载 `task_scheduler_manager`（M-15）；驱动账号更新同步清 `dl2` 缓存、删号自动清理 115 游标与运行时状态（M-18/m-04）；`backup_restore.py` 纳入 `dl302_settings`（自动脱敏/保留 `dl2_url_token`）、`media_targets.extra_config_json`、`monitor_mode` 枚举校验、省略 `account_name` 保留现值与导入后热重载（M-19）；修复前端编辑监控整理任务时覆盖清空 `video_exts` 的隐蔽数据丢失 Bug（M-22）与 `DriveAccountsSection` 4 个 `open_*` 凭据变更检测。
> 4. **12 项人性化交互升级与细节收口（UX-01 ~ UX-12 & m-01 ~ m-10）**：
>    - **STRM 与媒体库（UX-01/02/12）**：在方案 A 单页同步工作台补齐「伴随字幕/NFO/海报镜像」完整操作卡（可选账号/数量上限/后台异步进度轮询/可折叠错误明细），`auto` 模式下禁用无效锚点开关、开启局部刷库但 0 个 Emby 目标时醒目预警；媒体目标弹窗更名「Emby / Jellyfin」并新增多行 `strm_path_map` 路径映射与实时映射预览、测试连接透出 `mapping_warning`；刷新日志弹窗结构化展示触发来源/命中端点/HTTP 状态/增删目录数；
>    - **网盘与 115 生活事件（UX-03/04/05）**：网盘卡片新增能力胶囊与折叠「更多」工具条、移除硬编码 `ProAPI` 误导徽标；编辑弹窗新增 115 OpenAPI 申请文档跳转与 `****` 留空不覆盖提示；`Cloud115LifeDialog` 升级骨架屏与重试、`z-[70]` 层级、停用/无 Cookie 明确告警、新增「开启最近操作并体检」「按回溯窗口补同步」「重置游标」按钮及 `skipped_unresolved_dst` 中文标签；
>    - **监控源、TG 搜索与站内文档（UX-06 ~ UX-11）**：监控源卡片新增策略遥测徽标与 `offline` 类型徽标，编辑弹窗网盘账号改为下拉选择 + 实时策略预览与错配提醒；TG 个人号未登录禁用开关、新增隐私护栏横幅与「立即测试检索」内联实测、修复磁力订阅页源状态灯与 `#tg-user-monitor` 直达锚点；站内用户手册 `DocsPage.vue` 全面同步至 `v2.50.0`（含 30 项 AI 工具、新增 `#drive-openapi` 开放平台指引、消除遗留「抽屉」旧称）。
> 5. **媒体入库后处理统一编排器（Item 22 · P0：`PostIngestPipeline`）**：
>    - 新增 `services/post_ingest_pipeline.py`（`PostIngestRequest` / `post_ingest_pipeline`），按 `(storage_kind, account_id)` 聚合防抖窗口，严格按 **6 阶段确定性 DAG** 串行推进：**`STRM → Sidecar → NFO → Emby/Media 单次合并刷新 → CAS → Prewarm`**（每阶段独立异常隔离与短会话提交，彻底根治重复刷 Emby 与 `.nfo`/海报竞写）；
>    - 全仓收敛 `media_sync_hooks.py`、`dl302_strm.py`（`skip_post_hooks`）、`dl302_strm_parts/{incremental_ops,sidecar_mirror,media_refresh}.py`、`media_post/{nfo,pipeline}.py`、`cas_automation.py`、`dl2_redirect_parts/prewarm.py`、`monitor_organize/runner.py` 与 `lsdir_engine/delta_115.py` 并保留旧函数兼容 shim；接入 `main.py` lifespan 优雅停机，并在 `/api/diagnostics/status -> post_ingest` 暴露批次数、当前阶段、合并事件、耗时与最近运行流水。
> 6. **后台异步作业与线程池统一收口（Item 22 · P1：`BackgroundJobManager`）**：
>    - 增强 `services/background_jobs.py`：新增有界 4 线程轻量池 `submit_ephemeral`、同池嵌套等待死锁守卫（`assert_no_nested_wait` / `is_in_worker_pool`）、排队取消 `on_cancel` 回调释放外层锁与状态、命名空间元信息与统计，以及非 `ThreadPoolExecutor` 兼容代理 `BackgroundJobExecutorProxy`；
>    - 完成第 1/2 梯队与零散线程迁移（`cache_freshness_coordinator`、`drive_account_signin_jobs`、`sync_task_triggers`、`library_repair/jobs_store`、`telegram_capture`、`library_migrate`、`dl302_strm_parts/{preview,jobs}`、`native_cas`、`dl2_redirect_parts/{prewarm,router}`、`notifications/{task_notify,legacy_notify}`、`wecom_agent`、`telegram_bot/{handlers,handlers_ai}`、`monitor_organize/internal_hook`），全仓模块级 `ThreadPoolExecutor` 压降至 **`5`** 个（`<= 5`）且业务层裸 `threading.Thread` 清零（严格保留 `_strm_root_lock_key` / `_active_strm_sync_keys` / `pause_event` 与隔离池），大幅精简 `main.py` 停机收口；
>    - `/api/diagnostics/status` 与 `/api/system/overview`（修复缓存命中分支同步刷新 `background_jobs`）暴露队列与命名空间统计，前端 `DiagnosticsSection.vue` 与 `HomePage.vue` 上线队列统计与活跃任务指示卡片。
> 7. **外部搜源与元数据探测统一调度及源级熔断层（Item 22 · P2：`OutboundProbeCoordinator`）**：
>    - 新增 `services/outbound_probe_coordinator.py`（全局有界 8 线程探测池 + 域信号量 `tmdb:4` / `search_provider:4` / `magnet_rss:2` / `share_preview:4`）、跨模块 Single-Flight 同请求合并，以及源级熔断与冷却状态机（`TMDBClient` 新增 `TmdbUpstreamError` 透传 HTTP 429 `Retry-After`、TG `FloodWait` 冷却、搜源连续 3 次超时/5xx 自动熔断及 `< 5ms` 快速跳过）；
>    - 全量接入 `resource_search`、`drama_share_autoupdate`、`tmdb_cache`、`media_discovery`、`magnet_subscriptions` 与 `share_preview_batch`；新增 `/api/diagnostics/status -> outbound_probes` 与 `/api/resource-search/health?force=true` 半开试探，前端 `ResourceSearchDialog.vue`、`ResourceSearchSection.vue` 与 `DiagnosticsSection.vue` 上线「熔断冷却中 · 剩余 XXs」状态徽标。
> 8. **防和谐混淆命名、综艺 `MMDD期` 与追剧单壳脱壳重命名（Item 23）**：
>    - `identify_normalizers.py` 与 `identify.py` 扩展汉字间防和谐插符清洗（`!@#$%^&*`）、仅命中防和谐信号时触发的安全拆字还原（如 `其月→期`）与括号混淆片名抢救（如 `H【后!@会!#友!&其月】` → `后会友期`）；
>    - `identify.py` 与 `guessit_fallback.py` 新增 4 位无分隔 `MMDD期` 综艺期号解析（月 `01–12`、日 `01–31` 合法日历校验，排除 `19xx`/`20xx` 年份误伤）；
>    - `drama_executor.py`（`_sync_share_dir`）复用绑定 `tmdb_series_title` 对子目录内视频就地执行 TMDB/guessit 重命名，并落地单壳子目录自动脱壳直存至 `savepath`（严格保留 `Season 01` 标准季目录与多子目录结构不被误脱壳），同步更新 `task_share_preview.py` 预览提示为「将自动递归转存（脱壳）」。
> 9. **线上实测热修（Live Hotfixes）**：
>    - 修复确认弹窗落出视口底部无法点击的问题（`globals.css` 将 `position: relative` 限定于 `.modal-surface:not(.fixed):not(.absolute):not(.sticky)`，`AlertDialogContent.vue` 补齐 `max-h-[90dvh] overflow-y-auto`）；
>    - 修复移动云盘 139 追剧同步转存误将 `richlifeApp` 外链 `outer_task_id` 传入 `/hcy/task/get` 报错 `系统服务调用错误(00010014)` 的问题（`cloud139_adapter.py` 将 `outer_task_id` 与空 `task_id` 分离，`drama_executor.py` 识别 `_sync=True` 跳过 `_query_task`，同时保持 `query_task()` Fail-Closed 不吞真实错误），并顺手为 `quark_adapter.py` / `uc_adapter.py` 的 `query_task()` 补齐 `quark_sync_*` / `uc_sync_*` 合成任务号前置短路双保险。

---

## [v2.49.1] - 2026-12-06（深度复审全量收口：2 项 Blocker + 5 项 Major 清零 + STRM「同步与巡检」方案 A 单页三层工作台 + 7 项人性化体验升级）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20261206_monitor_source_mode`；OpenAPI **`461`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **STRM「同步与巡检」方案 A 单页工作台（彻底取消二级子分栏）**：
>    - 移除 `Dl302StrmOpsPanel.vue` 内「全量/增量同步 · 目录预览与缓存 · 死链巡检与自愈 · 三方差集对账」4 枚二级胶囊切换栏，改为同页三层呈现：
>      - **第一层（常驻主区）**：`STRM 全量 / 增量同步` 主操作卡，并将「账号范围 / 单账号间隔 / 跨账号并发」收敛为默认折叠的「高级扫盘参数」摘要条，主按钮一屏直达；
>      - **第二层（双列并排）**：`STRM 死链巡检与一键自愈` 与 `孤儿 STRM 对账与安全回收` 左右并排常驻，日常排查零跳转；
>      - **第三层（默认折叠按需懒加载）**：`目录预览与缓存对照` 与 `三方差集对账` 收敛为两张带说明头的可折叠大卡，首次展开才挂载并请求后端（0 首屏性能负担，完整保留 `?sub=preview|reconcile|health` 深链自动展开并平滑滚动）。
> 2. **复审 Blocker 与 Major 缺陷全量清零（B-1/B-2 + M-1~M-5 + U-7）**：
>    - **B-1（`flat` 跨网盘删盘防护）**：`dl302_strm_parts/incremental_ops.py` 在 `strm_layout="flat"` 下遇目录级 `delete`/`move` 强制 Fail-Closed 返回 `needs_full_rebuild=True`，单文件删除严格比对磁盘 `.strm` 内容 URL 归属当前账号，杜绝误删夸克/天翼等其他网盘同目录 `.strm`；
>    - **B-2（115 扁平二次扫祖先回填）**：`lsdir_engine/cloud115_fast.py` 预加载缓存叶子目录时批量回查完整祖先链（`fid_to_path` + `fid_to_parent`），任一中间祖先缺失自动回退 `get_dir_path_by_cid`，根治第 2 轮扁平扫盘抹除纯中间目录行；
>    - **M-1（默认值三方统一）**：`Cloud115Adapter.default_config` 补齐 `life_realtime_enabled` / `life_realtime_interval_seconds` / `life_delete_sync_strm` / `fast_flat_scan_enabled`，全栈（后端 `delta_115.py`、`life_115_daemon.py`、表单与文档）统一 `life_delete_sync_strm` 默认 `False`；
>    - **M-2（写锁避让与并发互斥）**：`life_115_daemon.py` 与 `delta_115.py` 统一改用 `normalize_account_key(acc_name)` 匹配活跃写锁，APScheduler 定时轮询自动跳过已开启实时守护的账号，并为 `sync_115_life_behavior_delta` 加单账号非阻塞互斥锁；
>    - **M-3（STRM 锁协调与排除目录）**：`incremental_ops.py` 接入 `dl302_strm._strm_sync_guard_lock` / `_active_strm_sync_keys` 避免与全量重建竞写 Manifest/Hashes，补齐原子写入（PID+TID 临时文件）及自定义排除路径/`/_回收` 过滤；
>    - **M-4（空目录缓存哨兵秒返）**：`file_manager.py` 刷新单层后回写父目录行 `children_count` 与 `scanned_at`，命中 `children_count == 0` 的合法空目录直接毫秒秒返本地缓存（不再每次阻塞打云端 2–3s）；
>    - **M-5（浏览接口短会话解耦）**：`/api/organize-hub/files/browse` 与 `/api/drive-accounts/{account_id}/files` 改为短会话包装（`browse_storage_dir_short_session` / `list_drive_account_files_short_session`），发网盘 I/O 前彻底释放 DB 连接；
>    - **U-7（115 Web 扁平排序自适配）**：`cloud115_adapter.list_subtree_files_flat` 遇 `errNo=20130827` 自动按响应 `order` 字段重试一次。
> 3. **人性化交互体验升级（U-1 ~ U-6）**：
>    - `Cloud115LifeDialog.vue` 统一 `.modal-backdrop` / `.modal-header`、`Esc` 关闭并新增「编辑监听开关」一键直达编辑弹窗；
>    - `DriveAccountSheet.vue` 将 115 的 6 项生活事件与极速建库开关从「开放平台凭据」独立拆分为「115 生活事件与极速建库（无需开放平台，Cookie 即可用）」；
>    - `Cloud115DirPickerDialog.vue` 升级接入统一缓存浏览（`intent=dir_picker` 缓存秒开 + 手动刷新）、新增 `reqSeq`/`AbortController` 防串目录、`Esc` 关闭、子文件夹实时秒滤、原地「新建子文件夹」与动态账号错误文案；
>    - `OfflineTasksSection.vue` 与 `MagnetSubscriptionsTab.vue` 未启用 115 账号时新增「前往启用 115 →」直达按钮；`FileManagerPage.vue` 增加超上限常驻温和提示与切目录半透明过渡；`SettingsSubRail.vue` 补齐手机/平板端横向子导航吸顶。

---

## [v2.49.0] - 2026-12-06（115 扁平全量极速建库 + 增量 O(1) 直写 `.strm` + 可选实时监听守护器 + 10 大网盘分盘目录浏览架构与风控阈值全面重构 + 磁力离线目录选择器与监控策略白话引导）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20261206_monitor_source_mode`；OpenAPI **`461`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **115 扁平全量极速建库（`show_dir=0 & cur=0`）+ 增量事件 O(1) 直写 `.strm` + 高频实时守护器**：
>    - 新增 `cloud115_adapter.list_subtree_files_flat()` 与 `lsdir_engine/cloud115_fast.py::scan_115_flat_subtree()`（通过账号可选开关 `fast_flat_scan_enabled` 开启，默认关闭）：深层嵌套媒体库一次按偏移分页扁平扫出全部文件，自动由祖先 `path` 面包屑折叠拼装完整目录树并接入 `drive_account_lsdir_scan` 预填；内置 115 `**` 风控拦截与超页/异常 Fail-Closed 自动回退 BFS；
>    - 新增 `dl302_strm_parts/incremental_ops.py::apply_incremental_strm_ops()` 并接入 `lsdir_engine/delta_115.py`：115 生活事件新增/移动/改名/（可选）删除直接以 **O(Δ)** 原地写入、移动或清理 `.strm` 文件（严格复用 `dl302_strm` 路径/URL/防盗链 Token/`?fid=&pc=` 锚点与 `is_path_within` 路径防越界护栏），原子刷新 Manifest/Hashes v2 并触发 Emby/Jellyfin 变动目录精准局部刷新；新增账号开关 `life_delete_sync_strm`（默认关闭，保护存量不误删）；
>    - 新增轻量级独立守护器 `lsdir_engine/life_115_daemon.py`（接入 `main.py` 控制面 lifespan、`/api/diagnostics/status` 与网盘保存热唤醒）：账号级可选开关 `life_realtime_enabled` + `life_realtime_interval_seconds`（硬限 `15–120s`，默认关闭 0 空闲开销），遵循全局风控冷却与活跃写锁避让。
> 2. **10 大网盘分盘目录浏览结构、速度与风控阈值全面重构（终结大媒体库打开目录慢/转圈卡顿）**：
>    - **消除三大全表/全树慢查询根因（`file_manager.py` / `drive_trash.py` / `drive_browse.py`）**：
>      - `_resolve_source()` 对 `account:<id>` 改为 O(1) 主键直查，彻底消除每次点进文件夹触发 `drive_account_lsdir_cache` 全表 `GROUP BY COUNT/MAX` 扫描；
>      - `_cache_rows_for_dir()` 与 `_refresh_single_cloud_dir()` 全面改走 `(account_id, parent_fid)` 复合索引 + 轻量列投影（兜底亦在 SQL 侧 `NOT LIKE prefix%/%` 排除深层子孙），**零深层后代加载入 Python 内存**，十万级媒体库翻目录耗时由秒级降至毫秒级；
>      - `_refresh_single_cloud_dir()` 与 `browse_drive_directory()` 优先由唯一索引 `(account_id, full_path)` 命中缓存 `fid`（百度按路径直寻），**免除逐级从 `/` 寻址的 N 次云端往返**，缓存 `fid` 失效时自动单次回退寻址自愈；`search_storage_files()` 缓存搜索下推 SQL `LIKE` + `LIMIT 300`；
>    - **10 大网盘差异化目录结构与风控阈值（`lsdir_engine/profiles.py` + `cache_freshness_coordinator.py` + `FileManagerPage.vue`）**：
>      - 为 `115`、`quark`、`uc`、`aliyun`、`baidu`、`123pan`、`cloud189`、`cloud139`、`xunlei`、`guangya` 逐盘定义 `dir_id_mode`（`id` vs 百度 `path`）、`root_fid`（`0` / `root` / `/`）、风控等级（`strict` / `moderate` / `relaxed`）、分区软 TTL（如夸克/UC 冷区 `60m`、115 `45m`、阿里 `40m`、百度/迅雷/光鸭 `30m`、天翼 `20m`）、单层刷新冷却（`10–25s`）、云端搜索冷却（`4–10s`）与交互单次上限（`500–1150` 项，超上限自动锁死幽灵删除防误伤）；
>      - 全部交互式列目录挂载 `drive_op_priority(PRIORITY_INTERACTIVE)` 优先抢占后台扫盘，接入 `account_health_gatekeeper` 冷却熔断保护（限流冷静期内自动秒返缓存不叠加打上游）；修复 `FileManagerPage.vue` 后端已排入 `bg_refresh_queued` 时前端重复发起 `refresh=true` 的双倍请求缺陷，并在顶栏新增当前网盘风控等级胶囊与详细策略提示。
> 3. **交互体验优化（监控策略白话引导 + 115 目录选择弹窗 + 磁力页顶栏/侧栏吸顶）**：
>    - `OrganizeTasksSection.vue` 与 `MonitorSourcesSection.vue` 监控策略下拉框新增大白话能力简介、适用网盘标签与跨盘错选实时温和提醒，同步补齐站内帮助文档；
>    - 新增复用居中毛玻璃弹窗 `Cloud115DirPickerDialog.vue`，在「离线下载保存目录」「磁力自动订阅保存目录」「广告过滤测试/清理目录」3 处新增「选择目录」快捷按钮（未启用 115 账号时弹窗提示先登录并提供「前往网盘」一键跳转）；
>    - 修复「追剧任务 → 115 磁力与离线 → 磁力订阅与广告过滤」页面向下滚动时顶部子页签与左侧子导航滚出视野的问题（`SettingsSubRail.vue` 与 `TasksPage.vue` 吸顶固定）；115 卡片允许在停用状态下查看「生活事件」诊断历史，并展示实时守护/扁平快扫/O(1) 同步状态。

---

## [v2.48.1] - 2026-12-06（115 生活事件协议与语义引擎全面升级〔对标 `p115client` / `P115StrmHelper`〕+ `tg_user` 探活与前端入口修复）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20261206_monitor_source_mode`；OpenAPI **`461`** 条路径〔新增 `GET /api/drive-accounts/{account_id}/115-life-status`、`POST /api/drive-accounts/{account_id}/115-life-check`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **115 生活事件底层协议按主流开源项目真实抓包重写（`cloud115_adapter.py`）**：
>    - 修正生活事件明细端点为真实接口：主通道 **ProAPI**（`GET https://proapi.115.com/ios/behavior/detail`，快、无 1 万条上限）+ 兜底通道 **WebAPI**（`GET https://webapi.115.com/behavior/detail`，风控更轻），替代旧版不可用路径；
>    - 新增 `ensure_life_calendar_enabled()`（`POST https://life.115.com/api/1.0/web/1.0/calendar/setoption`，`locus=1, open_life=1`）自动确保开启 115「最近操作」记录；
>    - 新增 `get_dir_path_by_cid(cid)`（单次 `GET https://webapi.115.com/files?cid=<cid>&limit=1` 读取响应 `path` 面包屑）O(1) 反查任意未知父目录的完整绝对路径与祖先链；
>    - 落地 **`from_id + begin_time` 双游标逆序分页**、当天 `date=YYYY-MM-DD` 加速参数、页间冷却、忽略浏览/标星事件（`3,4,7,8,9,10,19`）与 **HTTP 405 双向故障转移**（ProAPI 连续 3 次 405 自动切入 24 小时 WebAPI 兜底窗口，ProAPI 恢复即清零）。
> 2. **115 增量语义落库引擎、三端联动与一键体检诊断（`delta_115.py` + `strategy_scanners.py` + `Cloud115LifeDialog.vue`）**：
>    - `sync_115_life_behavior_delta()` 按发生时间正序（`reversed(events)`）分类语义化落库：
>      - **新增/接收分享/复制（`1,2,14,23`）**：自带完整 `pick_code` 与 `size/sha1` 时 O(1) 直接写入 `DriveAccountLsdirCache`（0 次多余 `ls_dir`），残缺元数据自动退回父目录 `ls_dir` 补全；未知父目录自动调 `get_dir_path_by_cid` 反查并补建祖先链；新建/复制目录（`17,18`）有界深度定向同步新子树；
>      - **移动（`5,6`）与改名（`20,24`）**：原地更新路径并复用 `_migrate_renamed_directory_descendants` 批量迁移目录后代前缀（不删整树重扫）；移出已缓存同步范围时自动安全移除防死链；
>      - **删除（`22`）**：命中本地缓存精准移除（目录连带清理后代），未知 `fid` 时 Fail-Closed 跳过绝不误删；
>      - 变更落库后同步触发异步增量 STRM 重建，并联动 `monitor_organize.internal_hook` 唤醒命中的 115 监控整理源；
>    - `monitor_organize/strategy_scanners.py` 同步升级双游标 `life_cursor_id` + `life_cursor_ts`、405 通道容灾与 `get_dir_path_by_cid` 未知目录反查（确认在监控源外直接 0 次 `ls_dir` 跳过，避免多余全扫回退）；
>    - 新增 `GET /api/drive-accounts/{account_id}/115-life-status`、`POST /api/drive-accounts/{account_id}/115-life-check`（均无 `Depends(get_db)` 跨网盘 I/O）与居中毛玻璃弹窗 `Cloud115LifeDialog.vue`，115 账号卡片直接展示最近生活游标时间/通道徽标与「生活事件」诊断入口（支持一键开启最近操作、按小时回溯拉取预览与最近 50 条事件流水）。
> 3. **修复 `v2.48.0` `tg_user` 资源搜索源 4 处细节遗漏**：
>    - 修复 `resource_search.py::probe_resource_search_health()` 漏掉 `tg_user` 分支导致开启后将 `server="monitored"` 当 URL 请求误报「异常」的 Bug；
>    - 修复 `ResourceSearchSection.vue`「前往 TG 绑定 →」跳错 `/settings?section=telegram` → 修正为 `/settings?section=notifications&channel=telegram`，并在卡片内实时展示已勾选监控频道数与 MTProto 在线复用状态；
>    - 补齐 `ResourceSearchDialog.vue` 无源提示、`SubscriptionsHubPage.vue` 关键词订阅文案、`MagnetSubscriptionsTab.vue` 磁力订阅 `tg_user` 源选项与 `DocsPage.vue` 帮助文档说明；刷新前端离线 OpenAPI 与 `src/types/api.gen.ts` 至 `461` 条路径。

---

## [v2.48.0] - 2026-12-06（分网盘自适应监控整理引擎 `MonitorStrategy` + Telegram 个人号资源搜索源 `tg_user` + Phase 1–3 全量收官打磨）

> **数据库迁移**：**新增 1 项轻量迁移**（`20261206_monitor_source_mode`：`monitor_sources` 新增 `monitor_mode VARCHAR(32) NOT NULL DEFAULT 'auto'`，单一 Alembic head，SQLite / MySQL 8.0 幂等升降级且 `compare_metadata` 零差异；OpenAPI **`459`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过；新增依赖 `watchdog==6.0.0`）。
>
> 1. **分网盘自适应监控整理引擎（`MonitorStrategy`，终结全局一刀切全树 BFS 轮询）**：
>    - 新增 `services/monitor_organize/{strategies,strategy_scanners,local_watcher,internal_hook}.py` 与 `MonitorSource.monitor_mode`（默认 `auto` 按网盘自动择优，支持手动切回 `full_poll` 标准全树轮询，并同步至 `backup_restore` 声明式备份导入导出）：
>      - **115 网盘（`life_event`）**：默认走 115 生活事件增量驱动（补齐 `14` 分享转存、`18/23` 复制、`20` 目录改名完整写事件码 + Web/App 双端点兜底），无变更时 `0` 次 `ls_dir`；内置首次建基线、每 6 小时安全全量对账、`settle_scans` 未停稳记录定点复查与异常 Fail-Closed 回退；
>      - **本地目录（`local_watch`）**：引入 `watchdog==6.0.0`（Linux `inotify`）实时事件监听 + 5 秒防抖与未完成临时后缀过滤（`.part/.td/.aria2`），保留低频目录 `st_mtime` 剪枝轮询兜底（兼容 SMB/NFS/FUSE，缺失 `watchdog` 优雅降级）；
>      - **天翼 189 / 移动 139 / 阿里云盘（`mtime_prune`）**：按目录变更时间剪枝跳过未变动子树（保活已有 `MonitorFileRecord` 绝不误驱逐）；已配 OpenAPI Token 的阿里云盘新增 `search_recent_files()`（`POST /adrive/v1.0/openFile/search`，`updated_at DESC`）无变更快速短路；
>      - **百度网盘（`fast_listall`）**：非根目录监控源走 `xpan/multimedia?method=listall&order=time&desc=1` 批量拉取子树（触顶/异常自动 Fail-Closed 回退标准 BFS）；
>      - **夸克 / UC / 123 / 迅雷 / 光鸭（`recent_poll`）**：诚实标注「倒序轮询 + 站内直推」；
>      - **全网盘通杀「站内写后事件直推（`internal_hook`）」**：挂接 `cache_freshness_coordinator.notify_mutation`，追剧转存/分享转存/离线下载完成后 8 秒防抖直推唤醒命中目录的监控整理源（严格排除 `monitor_organize` 自身写入防自触发死循环）。
>    - 前端 `OrganizeTasksSection.vue` 与 `MonitorSourcesSection.vue` 卡片新增生效策略徽标、提示说明与策略模式选择器。
> 2. **已绑定 Telegram 个人账号接入全站资源搜索源（`tg_user`）**：
>    - `telegram_user_monitor.py` 新增 `run_on_active_client()` 与 `search_user_messages()`：若后台实时监听在线则直接通过 `asyncio.run_coroutine_threadsafe` **复用同一条长驻 MTProto 连接**（彻底杜绝双开 Session 触发 `AuthKeyDuplicatedError` 踢号）；未开启监听时单飞短连即断；内置 `FloodWaitError` 熔断退避与最小间隔节流；
>    - `resource_search_providers.py` 注册 `TelegramUserSearchProvider`（`key="tg_user"`，默认关闭，支持「仅已选监控频道 `monitored` / 全部已加入对话 `all`」检索范围），复用 `telegram_capture.extract_resource_links` 自动提取全网盘分享链接与磁力，一处接入即在新建追剧任务「从资源源搜索」、自动搜源追更与全局搜源生效；前端「设置 → 资源搜索」新增 `tg_user` 配置卡与绑定快捷跳转，新建追剧副标题同步更新为 `CloudSaver / PanSou / TG 频道`。
> 3. **Phase 1–3 收官打磨（D-1 ~ D-6 全闭环）**：
>    - **115 生活事件定时轮询与入口**：`cloud115_adapter` 新增可选开关 `life_delta_enabled`（默认关闭）与间隔 `life_delta_interval_minutes`，`task_scheduler` 注册 `life_delta_115_poll` 守护 Job（遵循熔断冷却与写锁避让），`POST /api/drive-accounts/{account_id}/115-life-delta` 改为无 `Depends(get_db)` 独立短会话，前端 115 账号卡片新增「秒级增量」快捷按钮；顺带修复 `delta_115.py` `settings.resolved_app_data_dir` 路径解析；
>    - **主扫盘循环目录级 `mtime` 剪枝**：新增 `lsdir_engine/mtime_prune.py`，在 `upsert` 覆盖前借 `(account_id, parent_fid)` 索引批量抓取旧时间戳与后代完整度，为天翼/115/移动/阿里增量扫盘自动剪枝未变动子树（请求数降 ≥70%，强制全扫自动关闭）；
>    - **`:8001` 播放进程 5 秒兜底轮询加固**：`PlaybackStateWatcher` 新增显式 `_initialized` 状态修复空表 `0→1` 首写漏判，账号变更同步传 `clear_dl2_cache=True`，并在 `/api/dl2/internal/health` 透出 `watcher` 只读状态；
>    - **网盘编辑弹窗精简 & 伴随镜像增强 & 类型同步**：`DriveAccountSheet.vue` 将 OpenAPI 凭据与实验开关归拢进「进阶：开放平台凭据与实验加速」折叠区；`sidecar_mirror.py` 支持同目录 `.strm` 同主干名封面精准镜像（拦截无关相册图）并在前端新增「预演镜像」按钮与结果摘要条；离线 `openapi.json` 与 `src/types/api.gen.ts` 同步刷新至 `459` 条最新路径。

---

## [v2.47.1] - 2026-12-06（Phase 3 · STRM 伴随元数据限速去重镜像 + Emby / Jellyfin 变动目录精准局部刷库，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260915_lsdir_cache_pick_code_hash`；OpenAPI **`459`** 条路径〔新增 `POST /api/dl302/strm/mirror-sidecars`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **STRM 同步顺带镜像网盘外挂字幕与 `.nfo` / 海报（限速去重 + 体积与路径硬护栏）**：
>    - 新增 `services/dl302_strm_parts/sidecar_mirror.py` 与 `POST /api/dl302/strm/mirror-sidecars`（支持 `dry_run` 预演与按账号/单批上限执行）：零额外列目录 API，直接复用 `DriveAccountLsdirCache` 游标筛选已存在本地 `.strm` 目录旁的伴随外挂字幕（`.ass/.ssa/.srt/.vtt/.sub/.idx/.sup/.lrc`）、`.nfo` 与标准影视海报/背景图（`poster/fanart/backdrop/folder/banner/clearlogo/season*` 等，绝不误拉无关相册照片）；
>    - 内置多重工业护栏：`20 MiB` 单文件体积硬上限防误下视频、本地同名同大小去重跳过、`Path.resolve()` + `is_path_within()` 路径防穿越与 UTF-8 `<=240B` 防 Errno 36、出网 SSRF 校验、`.part` 临时文件原子落盘、默认 `0.6s` 请求间隔限速与单批 `200` 项上限；通过后台单飞队列异步执行（零阻塞 STRM 重建），受新开关 `strm_mirror_sidecars`（`StrmMirrorSidecars`，默认关闭）控制。
> 2. **Emby / Jellyfin 变动目录精准局部刷新（绝不退化为 PB 级全库扫描）**：
>    - `dl302_strm._write_strm_files` 实时追踪本次增/改/删涉及的去重相对目录集合 `changed_dirs` / `removed_dirs`；
>    - 新增 `services/dl302_strm_parts/media_refresh.py`（`collapse_dirty_dirs` + 单飞合并调度器 `schedule_async_dirty_dir_media_refresh`）与 `media_post/refresh.py::refresh_dirty_dirs_enabled`：对变动目录去重剪枝、超上限（默认 30 个）自动向父目录逐级折叠且不高于 `strm_root_dir`，区分 `UpdateType: Created / Deleted` 精准调用 Emby `/emby/Library/Media/Updated`（遇 Jellyfin 404 自动回退 `/Library/Media/Updated`），即使目标配置了媒体库 ID 也绝不退化为全库 `Recursive=true` 扫描，并完整写入 `MediaRefreshLog`；受新开关 `strm_auto_refresh_media`（`StrmAutoRefreshMedia`，默认关闭）控制。
> 3. **前端「STRM 开关与配置」完整接入**：
>    - `Dl302StrmOpsPanel.vue` 新增「顺带镜像网盘外挂字幕与 NFO / 海报」与「STRM 变动后自动精准局部刷新 Emby / Jellyfin」两个独立开关，并在操作栏新增「立即镜像字幕/NFO」一键按钮。

---

## [v2.47.0] - 2026-12-06（Phase 2 · PB 级协议跃迁：115 官方 OpenAPI + 生活事件秒级增量、123 OpenAPI V2、阿里 OpenAPI 列目录、百度二级分治 `listall` 与 `.strm` 可选 `?fid=`/`?pc=` O(1) 秒播锚点，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260915_lsdir_cache_pick_code_hash`；OpenAPI **`458`** 条路径〔新增 `POST /api/drive-accounts/{account_id}/115-life-delta`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **115 官方 OpenAPI（列目录 / 直链 / 自动续期）+ `life_behavior` 生活事件秒级增量扫盘**：
>    - `cloud115_adapter.py` 新增可选开放平台凭据 `open_access_token` / `open_refresh_token`：已配置时 `ls_dir` 优先走官方 `GET proapi.115.com/open/ufile/files`（`limit=200`，支持 401 一次性通过 `POST passportapi.115.com/open/refreshToken` 自动续期并加密落库），`get_download_url_by_fid` 优先走 `POST proapi.115.com/open/ufile/downurl`；未配置或遇接口异常且保留 Cookie 时平滑回退既有 Web `/files` 与 Chrome/Android `m115` 链路；
>    - 新增 `Cloud115Adapter.list_life_behavior_events()`（`GET life.115.com/api/1.0/web/1.0/history/list`）与 `services/lsdir_engine/delta_115.py`（`sync_115_life_behavior_delta`），并开放 `POST /api/drive-accounts/{account_id}/115-life-delta` 接口：仅拉取变更事件（上传/移动/新建目录/删除/重命名），经 `(account_id, fid)` 索引反查已缓存受影响目录并定向单层刷新，全部成功才原子推进游标（Fail-Closed），可选自动触发异步增量 STRM 重建。
> 2. **123 云盘官方 OpenAPI V2 协议接入（5 分钟预过期 Token 复用）**：
>    - `pan123_adapter.py` 新增可选 `open_client_id` / `open_client_secret`：通过 `POST open-api.123pan.com/api/v1/access_token`（请求头 `Platform: open_platform`）换取 `accessToken` 并在内存+落库长效复用（到期前 5 分钟自动续期，绝不在扫盘分页循环内重复请求）；
>    - `ls_dir` 优先走 `GET /api/v2/file/list`（`lastFileId=-1` 游标终止、自动过滤 `trashed==1` 回收站条目、500 页 Fail-Closed 防截断），`get_download_url_by_fid` 优先走 `GET /api/v1/file/download_info?fileId=...`（解锁 123 OpenAPI 账号 `/dl2/123/` 按 `fid` 直取秒播），失败且保留网页凭据时自动回退 Web 接口。
> 3. **阿里云盘 OpenAPI `ls_dir` + 百度网盘二级目录分治 `listall`（Fail-Closed 安全护栏）**：
>    - `aliyun_adapter.py` 将可选 `open_access_token` 正式暴露至账号配置表单，并在 `ls_dir` 中优先调用 `POST open.alipan.com/adrive/v1.0/openFile/list`（单页 `limit=200` 提速翻倍），失败自动回退客户端 `v3/file/list`；
>    - `baidu_adapter.py` 新增可选实验开关 `fast_listall_enabled` 与 `list_subtree_listall()`（`GET pan.baidu.com/rest/2.0/xpan/multimedia?method=listall&recursion=1&limit=1000`，强制拦截根目录 `/` 裸扫）；新增 `services/lsdir_engine/baidu_fast.py` 按 depth 0 → 1 → 2 二级分治拆分批量拉取并按规范化父目录分组落库（100% 保持路径型 `fid` 语义与空目录保留），任意超页上限或报错子树 Fail-Closed 交回标准 BFS 兜底。
> 4. **`.strm` 可选直链锚点（`?fid=` / `?pc=`）O(1) 零查表秒播**：
>    - `dl302_settings` 新增 `StrmEmbedFidAnchor`（`strm_embed_fid_anchor: bool = False`，零新迁移，默认关闭不扰动存量 `.strm`），并在前端「STRM 运维 → STRM 开关与配置」新增独立开关；
>    - `dl302_strm.py` 新增 `iter_cached_media_entries_batched()` 游标四列投影，开启后独立模式为 ID 型网盘 `.strm` 自动附加 `?fid=`（115 同步附带 `&pc=`，与防盗链 `&token=` 无缝共存，自动跳过百度等路径型网盘与 `.cas`）；
>    - `routes/dl2.py` 与 `dl2_redirect.py` 在严格通过 `token` 鉴权后接受 `?fid=` / `?pc=` 锚点，起播时直接跳过百万行 `lsdir_cache` 查表 O(1) 直取上游直链；若网盘文件移动/重建导致锚点失效，自动回查 DB 缓存最新 `fid` 并降级路径遍历自愈。

---

## [v2.46.3] - 2026-12-06（全站弹窗 1:1 统一「手动整理」清透雪白质感 + SOCKS5 自动升级 `socks5h://` 远端 DNS 防 TG 报错 + 离线磁力目录排除不支持离线网盘，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260915_lsdir_cache_pick_code_hash`；OpenAPI 保持 **`457`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **全站 38+ 业务弹窗 1:1 统一「手动整理」清透雪白悬浮视觉体系**：
>    - 将原仅局限于 `ManualOrganizeDrawer.vue` 内的清透视觉体系完整下沉提升至 `globals.css` 全局基座：新增零模糊清透遮罩 `.modal-backdrop`（浅色 `rgba(15,23,42,0.14)` / 暗色 `rgba(0,0,0,0.36)`）、`.modal-surface::before` 顶部 1px 镜面高光线、`.modal-header` / `.modal-footer` / `.modal-inset` / `.modal-btn`，并对全站所有 `.modal-surface` 内部的 `input` / `select` / `textarea` 自动统一为纯净雪白 `#ffffff` + `#cbd5e1` 冷灰描边 `rounded-xl`（暗色深曜石材质），彻底消除旧暖灰输入条与浑浊暗灰模糊遮罩的割裂感；
>    - 重点精修「编辑追剧任务（`CreateTaskSheet.vue` + `ShareAndAccountSection.vue`）」「编辑监控与整理任务（`MonitorModal.vue` + `OrganizeTasksSection.vue`）」「编辑同步任务（`CreateSyncSheet.vue`）」顶部圆角图标徽章、内嵌分组卡与底部按钮栏，并全仓统一 35 处弹窗遮罩为 `.modal-backdrop`。
> 2. **根治 SOCKS5 代理下 Telegram 机器人因本地 DNS 污染报错（透明升级 `socks5h://`）**：
>    - `core/outbound.py` 新增 `_upgrade_socks_remote_dns()`，在 `build_proxies()` 与 `test_outbound_proxy()` 中自动将 `socks5://` / `socks4://` 透明升级为 `socks5h://` / `socks4a://` 走代理远端 DNS 解析，覆盖 Telegram Bot / 通知 / TMDB / AI / 网盘 API / 资源搜索全链路；
>    - `telegram_bot/client.py` 同步增加兜底 `socks5→socks5h` 保护，`telegram_bot/config.py` 与 `OutboundProxySection.vue` 补充 `socks5h://` 远端 DNS 诊断与配置说明。
> 3. **监控与整理「离线磁力目录」自动过滤不支持离线下载的网盘（如夸克）**：
>    - `OrganizeTasksSection.vue` 在选择「离线磁力目录」或套用「离线下载自动归档」预设时，网盘账号下拉列表自动限定为支持离线下载的网盘（`115 / 123pan / baidu / xunlei / cloud189`），自动排除不支持离线的夸克 / UC / 阿里 / 光鸭 / 移动 139 并在切换时自动修正默认选中账号。

---

## [v2.46.2] - 2026-12-06（PB 级大盘扫盘页面假死 / 误报断点 / 卡进程根因清零版，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260915_lsdir_cache_pick_code_hash`；OpenAPI **`457`** 条路径〔新增 `POST /api/dl302/strm/sync/accounts/{account_id}/pause`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **根治 PB 级大盘扫盘期间 DB 锁卡死（`O(N²)` → `O(D log N)` B-tree 跳扫差集回收）**：
>    - `drive_account_lsdir_cache.upsert_drive_account_lsdir_items` 全面重构差集回收：Phase 1 走 `(account_id, parent_fid)` 复合索引 `O(K)` 对比直系子项（SQLite / MySQL 均 `<0.2ms`）；Phase 2 在 SQLite BINARY 排序下对 `(account_id, full_path)` 唯一 B-tree 索引执行跳扫（`LIMIT 1` 步进，遇有效子树通过 `>= first_child + "0"` 一次跳过其下十万级后代，同时 100% 精准清理缺目录行深层孤儿、不误删带连字符兄弟目录），彻底消灭原先 `LIKE ... ESCAPE '\' ORDER BY id` 在每目录写事务内扫整表的 O(N²) 写锁灾难；
>    - `lsdir_engine/profiles.py` 将单次攒批提交收紧为 `8–12 目录 / 400–600 条`，将单事务持锁压缩至毫秒级，保障大盘扫盘期间 Web UI 接口丝滑响应。
> 2. **根治「扫描经常断点」误报与点击「从断点继续」卡死 60 秒**：
>    - `drive_account_lsdir_scan.py` 新增线程安全活跃状态查询 `is_account_scan_running` / `get_running_scan_account_ids`；`dl302_strm_parts/jobs.py` 将正在后台活跃扫盘的账号从 `checkpoints`（已暂停/中断断点）中分离至 `running_scans`（实时进度通道），不再把每 100 目录自动落盘的活跃扫盘误报为“未完成断点”，并新增 `POST /api/dl302/strm/sync/accounts/{account_id}/pause` 支持一键安全暂停；
>    - `submit_strm_sync_job` 在所选账号已处于后台扫盘中时立即友好提示并拒绝重复入队，不再触发 `wait_if_busy=True` 干等 60 秒卡线程；`get_lsdir_checkpoint_summary` 透出 `last_error` 便于直观定位真实中断原因。
> 3. **根治 `run_strm_sync` 长事务泄漏、`GET /api/dl302/config` 重复解析大 Manifest 与 123pan 限流放大**：
>    - `dl302_strm.run_strm_sync` 在进入多线程 `refresh_first` 扫盘前预提取纯值账号快照并立即 `db.commit()` 释放事务，杜绝多线程跨线程访问 ORM 或长持 SQLite WAL / MySQL InnoDB 读快照数小时；
>    - `dl302_strm.get_dl302_strm_summary` 增加线程安全的 `(mtime_ns, size)` Manifest 统计缓存，避免每次打开设置页重复解析数 MB `.dl302_strm_manifest_*.json`；
>    - `pan123_adapter.ls_dir` 遇 `401/403/429` 或限流/超时不再二次打备用 `/api/file/list/new` 放大风控风暴，与 `cloud115_adapter.ls_dir` 统一采用 `(10, 25)` 连接/读取分离超时。
> 4. **根治「系统设置 → 播放与 302」空白假死并升级 STRM 运维实时态**：
>    - `SettingsPage.vue` 全部 8 个异步懒加载分片统一接入骨架屏 `loadingComponent`、错误重试 `errorComponent` 与容器发版后旧 Chunk 404 自动热刷兜底，切换 Tab 永不出现空白白条；
>    - `useDl302State.ts` 与 `Dl302Section.vue` 实现严格按页面 `mode` 精准加载：`mode='policy'` 仅加载配置与驱动（`Promise.allSettled` 防单接口连坐），不再误发重型 `runPrefixAudit` / `loadStrmSyncState` / `loadActiveStrmSyncJob` / `loadDl2Stats` 且不挂载 `Dl302StrmOpsPanel`；
>    - `Dl302StrmOpsPanel.vue` 新增蓝色「后台正在扫盘中（实时进度 + 一键安全暂停 + 3s 自动轮询）」面板，与琥珀色「已暂停/中断可续扫断点（含中断原因）」横幅清晰分离。

---

## [v2.46.1] - 2026-12-06（PB 级大盘内核换血：DriveOp 统一运行时中间件 + 8 盘独立扫盘引擎 + 差量 STRM 防 Errno 36 + 302 双进程物理隔离）

> **数据库迁移**：新增 1 个幂等迁移 `20260915_lsdir_cache_pick_code_hash`（基于 `20260914_strm_scrape_source_fid`，为 `drive_account_lsdir_cache` 补齐 `pick_code`、`content_hash` 列及 `(account_id, fid)` 复合索引，SQLite / MySQL 8.0 零差异）；OpenAPI **`456`** 条路径（新增 `GET /api/drive-accounts/scan-profiles`）；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过。
>
> 1. **线上 `v2.45.8` 大库诊断包实锤 Bug 彻底清零**：
>    - **`[Errno 36] Filename too long` 防崩与防阻塞**：`dl302_strm._write_strm_files` 新增 UTF-8 字节长度（`<=240B`）确定性安全截断与 `_sha1_8` 保唯一（`.strm` 文件内部仍保留 100% 完整原始直链 URL，播放零影响），单文件 `OSError` 独立捕获不炸毁整轮重建；`PATCH /api/dl302/config` 生产环境改为后台单飞异步触发重建（毫秒返回，不再卡死 46 秒）；
>    - **修复 `media_post/nfo.py:901` 传参 Bug**：补齐 `get_or_create_tmdb_setting(wdb)` 后再调 `get_tmdb_runtime_config()`，消除 STRM 自动补齐 NFO/封面报 `'Session' object has no attribute 'config_json'`；
>    - **修复 115 `_convert_dir_item` 数值时间戳边界**：兼容整型/浮点 `te`/`t` 并同步提取 `sha1`。
> 2. **对标 OpenList / rclone / QMediaSync：新建 `DriveOp` 网盘统一运行时中间件（`extensions/runtime/drive_op.py`）**：
>    - **消灭 115 三重叠睡与锁内 `sleep` 阻塞 302**：移除 `cloud115_adapter._request` 重复节流并将 `BaseCloudDriveAdapter._throttle_request` 升级为**锁外 sleep 的非阻塞优先级 AIMD Pacer**（302 播放高优抢占后台扫盘、严格遵循 HTTP `Retry-After`、遇 429 自动折半降速并联动账号熔断）；
>    - **结构化错误分类 + 账号级全局风控熔断器 + `SingleFlight` + 连接池加固**：`AdapterFactory` 统一为全部 10 盘挂载 `HTTPAdapter(pool_maxsize=32)`；新增 `account_health_gatekeeper` 与 `drive_single_flight` 并透出至 `/api/diagnostics/status`；
>    - **Emby `ffprobe` 扫库风暴护盾 & 115 `**` 风控目录硬保护**：`/dl2/` 自动识别 `ffprobe`/`Lavf`/`EmbyServer` 探测 UA 走温和限流车道（Infuse/VidHub 等真人播放器零阻拦）；扫盘遇到 115 `**` 风控目录自动跳过子树并硬锁禁删孤儿 `.strm`。
> 3. **8 盘独立扫盘引擎（`services/lsdir_engine/`）与索引层提速**：
>    - 新增 `profiles.py`（10 盘专属 `default_rps` / `concurrency` / 退避冷却策略，支持单账号级 `scan_rps`/`scan_concurrency` 覆写并已在前端「编辑网盘账号 → 进阶选项」开放配置）与 `pipeline.py`（多并发网盘波次拉取 + 单写者攒批单事务落库，默认跨盘并发 `2 → 6`）；
>    - 逐盘协议提速：**115** 去 `record_open_time=1`、`limit=1150` 且持久化 `pick_code` 后 `/dl2/115/` 直取省掉 50% 上游 `get_info` API；**天翼 189** `pageSize` 自适应 `500→200→60` 并修正按 `len(merged) >= count` 终止防截断；**百度** `page_size` `200→1000`；
>    - **根治 `lsdir_cache` 隐性性能炸弹**：根目录直系查询不再全表 `SELECT *`、`IN (...)` 按 300 切片防 SQLite 变量上限、目录改名改为 SQL 前缀迁移保留整棵后代子树。
> 4. **STRM 差量 Diff 极速落盘**：新增轻量 `.dl302_strm_hashes_<mode>.json` 哈希快照 + `target.is_file()` 校验跳过全库 `read_text()`（大库重建耗时从 46s 级压至秒级），全量孤儿对账改用高速 `os.scandir`。
> 5. **302 播放面与后台控制面双进程物理隔离（默认开启，支持 `DUAL_PROCESS_PLAYBACK=0` 退回单进程）**：
>    - 容器内 `supervisord` 拆分为 `uvicorn-control (:8000, APP_ROLE=control)` 与轻量 `uvicorn-playback (:8001, APP_ROLE=playback)`，Nginx 自动将 `/dl2/`、`/dl/`、`/dav/`、`/api/dl2/` 分流至 `:8001` 并封堵 `/api/dl2/internal/` 外网访问；
>    - `:8097` 透明反代归属播放面运行；控制面配置/账号变更即时回环推送 `:8001` 失效缓存，辅以播放面 5 秒轻量 DB 时间戳兜底收敛；`/api/health/probes` 实测探测 `:8001` 存活（拒绝伪绿）。

---

## [v2.46.0] - 2026-12-06（插件扩展中心二期：6 大业务场景分类 + organize 整理入库 / schedule 独立定时触发引擎 + 首页开播引导永久关闭，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI **`455`** 条路径〔新增 `POST /api/plugins/{plugin_key}/run`〕；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **表现层「6 大业务场景分类」与底层「4 种触发机制」彻底解耦**：
>    - 新增 `services/plugin_triggers.py`：统一 6 大业务分类（`整理与清洗` / `通知与播报` / `媒体库与挂载` / `账本与记录` / `定时与签到` / `联动与工具`）与 4 种触发器（`cas` 追剧转存 / `sync` 跨盘同步 / `organize` 整理入库 / `schedule` 独立定时），`PluginOut` 非破坏性补充 `category` / `trigger_type` / `cron`；
>    - `PluginRegistry.load_active_plugins(trigger_type="cas")` 按触发类型严格隔离，确保追剧转存绝不误跑 `organize` / `schedule` 插件。
> 2. **新增 `organize` 整理入库后置触发 + `schedule` 独立定时触发闭环**：
>    - **整理入库后置（`organize`）**：接入 `media_post/pipeline.py`（监控整理）与 `organize_records.py`（手动整理）入库完成回调，向已启用 `organize` 插件安全推送作品名/季集/TMDB ID/路径明细（异常严格隔离、30s 硬超时与连续 5 次熔断）；
>    - **独立定时任务（`schedule`）**：支持在插件配置中编辑 5 段 `cron` 表达式（`PLUGIN_CRON_INVALID` 强校验），保存/安装/删除自动热重载 APScheduler 任务（`plugin_schedule:<key>`，接入全局暂停开关与 `task_heartbeat`），同步展示于「定时调度日历」并新增 **`POST /api/plugins/{plugin_key}/run`** 一键立即运行接口。
> 3. **扩展市场精选模板 + AI 一句话生成全面升级**：
>    - 扩展市场支持 `kind=all` 统一浏览与 6 分类筛选，新增官方精选模板 **`organize_ledger_webhook`**（整理入库账本 Webhook）与 **`daily_http_checkin`**（每日定时 HTTP 签到与巡检）；
>    - 「AI 一句话生成插件」新增 `kind=auto` 智能识别触发时机，支持 4 类模板下载与 `cas/sync/organize/schedule` 全类型代码生成和静态 AST 预检；前端 `PluginsSection.vue` / `PluginHubMarketAndAI.vue` 全面升级为 6 分类胶囊 + 触发角标 + 定时插件「立即运行」按钮 + `.modal-surface` 弹窗统一。
> 4. **首页交互细节修复**：
>    - `HomePage.vue`「4 步开播引导」横条新增 **`×` 永久关闭** 按钮（记住本地偏好，已 4/4 完成的老用户不再占位），并在右下角「自定义首页」面板提供「重新显示」找回入口。

---

## [v2.45.9] - 2026-12-06（内置插件极简精简 + 废弃 gRPC/Protobuf 依赖清理与镜像瘦身，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`454`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过）。
>
> 1. **内置插件极简收敛（仅保留 `auto_unarchive` 与 `openlist` 2 个实用插件）**：
>    - 将原被「媒体库与刮削补全（`services/media_post/refresh.py`）」复用的 `emby.py` / `plex.py` / `fnv.py` / `fnv_refresh_v2.py` 四个外部媒体服务器客户端类下沉迁入 `app/services/media_post/drivers/`，完整保持「媒体库目标」Emby / Plex / 飞牛测试与刷库 100% 无损，同时不再向「插件扩展」重复暴露为 4 个过时刷库插件（并顺手修复 `fnv.py` `token=None` 误判 `is_active=True` 的遗留逻辑缺陷）；
>    - 移除上游废弃/不适配多网盘的 `alist.py` 与 `aria2.py` 内置插件并更新 `extensions/plugins/_priority.json`；升级启动后由 `sync_plugin_definitions()`（D-5 机制）自动清理数据库存量旧内置插件幽灵行；
>    - 在 `tests/test_v2320_native_cas_and_audit.py` 补齐内置插件白名单回归断言（`{"auto_unarchive", "openlist"}`）。
> 2. **废弃依赖清理与容器镜像瘦身**：
>    - 从 `backend/requirements.txt` 移除原旧版 Go `dl302` 遗留的 `grpcio==1.81.0`、`protobuf==6.33.5` 与重复声明的 `pymysql==1.1.1`（保留 `PyMySQL==1.1.1` 及 `dl302_grpc_client.py` 惰性兼容桩），显著精简运行时镜像体积与依赖安装耗时。

---

## [v2.45.8-audit] - 2026-12-06（全局代码与安全深度审计 Batch P0 + P1 + P2 全量闭环加固 + P2-R1~R3 微收口 + Batch UX 新手易用性 6 项打磨，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 实测 **`454`** 条路径；静默吞错基线保持 **`0/0`**；5 道静态门禁全 `0` 通过；全仓隔离库 `pytest tests -q` 全面恢复 **0 collection errors / 0 failures**）。
>
> 1. **Batch P0 · 紧急安全防提权、防误删、SSRF 与跨源保密闭环（含 P0-R1 ~ P0-R9 补洞）**：
>    - 封堵 `dl2_url_token` 鉴权空窗、AI Agent 高危操作强制 Web 端审批（IM 仅限拒绝）、`backup_restore` 声明式配置白名单 + 嵌套字典敏感键跨源防继承（覆盖默认域名与 `webdav_server_config.allowed_roots` 相对目录豁免并严拦 `..`）；
>    - 全链路路径边界收敛至 `Path.resolve()` + `is_path_within()`（移除 `/strm/` 字符串前缀捷径、`library_delete` 防单段通用目录名误杀与 `.dl302_strm_manifest_*` 保护）、百度路径型 `fid` `rename` 返回新路径防 replace 误删、DNS 出网 SSRF 强拦云元数据与回环并解包 `::ffff:` IPv4-mapped IPv6；
>    - AI 插件沙箱与 CAS/媒体嗅探边界加固，配套新增 `tests/test_audit_p0_security_and_safety.py`。
> 2. **Batch P1 · MySQL 8.0 生产就绪 + 并发/缓存闭环 + 十大网盘适配器可靠性（含 P1-R1 ~ P1-R7 补洞）**：
>    - MySQL 8.0 启用 `READ COMMITTED` 与读写超时、跨进程 `drive_account_token_locks` 原子 CAS、6 处跨会话视图刷新与 `migrate_sqlite_to_mysql` 反射原样迁移；
>    - 拆除 `/dl2/` 与 `/dav/` 嵌套连接池签出（WebDAV 阻塞 I/O 下沉 `asyncio.to_thread`）；
>    - 补齐 `cache_freshness_coordinator` 定时器防丢失与 Single-Flight、`monitor_organize` 真实 `account_id`、PB 级 `visited_shards` 保序去重与分片 sha256 校验防跳片丢目录、5 处云盘写锁闭环与优雅停机；
>    - 加固天翼/百度/123/115/夸克/移动 139/光鸭适配器（含夸克并发 401 快照双检、移动 `fileType=0` 目录识别、光鸭 `bool`/`dict` 判定与消除重复节流、百度非法 `fid` 防静默返根），配套新增 `tests/test_audit_p1_db_concurrency_adapters.py`。
> 3. **Batch P2 · 核心业务边界 + 前端并发/轮询 + Nginx/Compose 对齐 + 测试门禁恢复 + 复审微收口（P2-R1 ~ P2-R3）**：
>    - **播放 / WebDAV / STRM / CAS 边界（M-18 ~ M-23 + P2-R1）**：防 `/dl2/`、`/dav/`、流式续签 `_refresh_upstream` 与 `native_cas` `resolve_direct_link(..., already_decoded=True)` 双重/三重 `unquote()`、自愈父目录优先匹配 `cache_base_path`；加固 `dl2_stream_proxy` 异常关流与串行 `Content-Range` 钳制、`dl2_reverse_proxy` 显式 `MediaSourceId` 透传与 >10 MiB 截断保块；WebDAV `.cas` 备源仅选健康活跃账号并依次降级、`_batch_lookup_cached_sizes` 剥离 `.cas` 并按 `drive_type` 隔离；STRM 前缀审计缓存键纳入 `(strm_prefix_url, strm_root_dir, max_files)`（含全量扫描命中）且 `invalidate_strm_prefix_audit_cache()` 加锁同步、`/strm/file-preview` 移除 `Depends(get_db)` 改 O(1) 单文件反推、`_count_account_cached_media_fast` 去除全量路径集合降内存；`123pan` / `aliyun` 明确区分 `supports_cas_source` 与 `supports_cas_target`（双端均为 `True`）；`native_cas` 原子落盘、传 `account_id` 直链解析、重启后暂停任务拒绝假恢复（`DL302_CAS_TASK_NOT_RESUMABLE`）、MySQL 下仍直删 SQLite `data/dl302.db`，`cas_automation` 增补活动任务去重、定时器 token 守卫与有界重试；
>    - **追剧 / 整理 / 观测 / OOM 与低优边界（M-24 ~ M-25 / M-09 + P2-R2/R3）**：`drama_executor` 统一 `Asia/Shanghai` 时区且 `delete_then_resave` 先验分享非空再删；`library_repair/rollback` 校验 `rename` 返回码、`renumber` 联动缓存失效、`drive_trash` 逐文件提交并在中途异常时对已提交行局部清缓存及记入 `partial_record_ids`、`sync_executor_dl302` 入口快照防 `DetachedInstanceError`、`ai_agent` 追剧工具透出真实摘要；消除 `/api/health/probes` 与 `three_way_reconcile` 伪绿汇总、`diagnostics` 原始 SQL 识别坏密文输出 `***UNDECRYPTABLE***`、`library_health`/`three_way_reconcile`/`strm_health` 全表 `.all()` 改为 5,000 行主键游标 + 列投影并补全 `library_health` `_escape_sql_like` 转义；`selfcheck` 跳过 `GET /api/diagnostics/bundle` 消除孤儿外键写入；清理残留 `backend/Users/` 与 `test_v210_security_and_contract.py` 冗余请求、`Dockerfile` OCI 描述移除已下线的「工作流编排、」、全改动文件归一化为 LF；
>    - **前端 / Nginx / Compose / 测试门禁与文档（M-08 / M-31 ~ M-34）**：修复 `opsCenter.ts` `/run` 路由、`useLongJob.ts` 错误体拆包、`http.ts` 401 复放 token 比对、`useDl302State.ts`/`FileManagerPage.vue` 卸载取消与串行轮询、3 处 `dir_picker` 兜底与 `LoginPage.vue` 回车防重提交及安全跳转；Nginx `default` 封堵 `/api/{dl302,notifications}/internal/`（404）并恢复 `python_backend` `keepalive 32` 长连接池；Compose 与 `.env.example` 反代端口统一对齐 `8097`、默认 `DRIVE_CREDENTIALS_ENCRYPT_ALL=1`；清理 14 个遗留工作流测试并对齐全部历史漂移断言，新增 `tests/test_audit_p2_business_and_ops.py`，同步刷新 `CHANGELOG.md` / `deploy/DEPLOYMENT.md` / `fork-full/README.md`。
> 4. **Batch UX · 前端丝滑度与新手易用性 6 项纯前端打磨（零后端接口变更、零新增依赖）**：
>    - `SettingsPage.vue`：8 个设置子区块全部改用 `defineAsyncComponent(() => import(...))` 按需懒加载，显著降低设置首屏 chunk 体积；
>    - `HomePage.vue`：新增可折叠「4 步开播引导卡」（扫码绑网盘 → 填 TMDB API Key → 生成 STRM → 一键复制 `/dav/` 或 `/strm` 给播放器），4 步全绿后自动收起；
>    - `DriveAccountSheet.vue` / `Dl302Section` / `SetupPage.vue`：网盘弹窗将优先级、302 权重、容量阈值与启用状态收纳进默认折叠「进阶选项」（带「已自定义」徽标）；为 `8097 透明反代`、`CAS 秒传`、`LRU 片头缓存` 补白话效果副标；`SetupPage.vue` `X-Setup-Token` 旁新增一键复制查日志命令按钮；
>    - `OrganizeTasksSection.vue`：新建整理任务顶部提供 3 张一键场景预设卡（「追剧自动入库」「离线下载自动归档」「原地重命名不挪目录」）；模板区下方新增纯前端「实时样例目录树预览条」与「恢复推荐默认」按钮；
>    - `DriveAccountSheet.vue` / `OrganizeTasksSection.vue` / `ManualOrganizeDrawer.vue`：统一增加表单脏态（`isDirty`）居中 `.modal-surface` 防误关确认，并在常见配置缺失/网盘过期报错处提供一键跳转修复按钮；
>    - `DocsPage.vue` / `FloatingAgentMascot.vue` / `HeaderShortcutsPopover.vue`：用户手册清除过时版本与已下线「工作流」说明，补齐「3 分钟开播指南」与「5 大常见排障速查」；悬浮 AI 助手状态点绑定真实 AI 可用态；顶栏快捷面板与「片名试认沙盒」弹窗全面对齐 `.modal-surface` 毛玻璃视觉体系。

---

## [v2.45.8] - 2026-12-05（后端三大核心巨石引擎纯拆薄模块化重构：dl302_strm / dl2_redirect / library_repair，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`454`** 路由；静默吞错基线保持 **`0/0`**；5 项架构边界门禁全 `0` 通过）。
>
> 1. **拆薄全仓第 1 大服务 `services/dl302_strm.py`（4,266 行 → 2,391 行核心 + 3 子模块，减重 44%）**：
>    - 新建 [dl302_strm_parts/](./backend/app/services/dl302_strm_parts/__init__.py) 子包：`audit.py`（418 行，前缀审计、原地前缀重写与后台异步全量审计作业）、`preview.py`（1,265 行，磁盘/计划双视图目录预览、后台单飞差异统计、账号媒体游标计数缓存与单文件预览）、`jobs.py`（343 行，后台异步 STRM 同步作业管理器与断点查询）；
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) 保留完整 façade 与全部公开/内部符号 re-export，子模块通过动态 `_facade()` 回调确保 100% 兼容既有调用方与测试 monkeypatch。
> 2. **拆薄核心播放引擎 `services/dl2_redirect.py`（2,826 行 → 1,194 行核心 + 3 子模块，减重 58%）**：
>    - 新建 [dl2_redirect_parts/](./backend/app/services/dl2_redirect_parts/__init__.py) 子包：`primitives.py`（876 行，驱动规格、异常体系、TTL 缓存、Single-Flight、统计收集与夸克画质/代理纯工具）、`router.py`（629 行，多账号权重路由、播放策略缓存、内外网判断与连续 401/403 鉴权告警状态机）、`prewarm.py`（300 行，异步限速预热与播放下一集预取）；
>    - [dl2_redirect.py](./backend/app/services/dl2_redirect.py) 保留 8 盘核心链接解析与全部历史符号 re-export（含 `_HOP_SESSION` / `_PREWARM_INFLIGHT` 动态读取兼容）。
> 3. **拆薄库内重整引擎 `services/library_repair/service.py`（2,690 行 → 1,440 行核心 + 3 子模块，减重 46%）**：
>    - 在 `services/library_repair/` 下拆出 [jobs_store.py](./backend/app/services/library_repair/jobs_store.py)（620 行，异步作业状态持久化、线程池生命周期、写退避与预览/执行提交）、[helpers.py](./backend/app/services/library_repair/helpers.py)（581 行，路径校验、网盘扫描、刮削/刷库后处理与综艺编集规划）、[rollback.py](./backend/app/services/library_repair/rollback.py)（188 行，批次历史与安全回滚）；
>    - [service.py](./backend/app/services/library_repair/service.py) 聚焦核心预览与执行编排并完整 re-export 全部符号；新增 [test_v2457_v2458_probe_audit_and_split.py](./backend/tests/test_v2457_v2458_probe_audit_and_split.py) 覆盖 façade 与 monkeypatch 兼容回归。
> 4. **新增账号级可选「STRM 输出子目录（`strm_output_subdir`）」（全站 10 盘支持、零 DB 迁移）**：
>    - [dl302_settings.py](./backend/app/services/dl302_settings.py) + [drive_accounts.py](./backend/app/services/drive_accounts.py) + [base_adapter.py](./backend/app/extensions/adapters/base_adapter.py) + 全站 10 盘适配器：新增可选 `strm_output_subdir`（严格拦截 `..` / `.` / 盘符 / 非法字符，不进入 HTTP Cookie 头、改写不触发目录缓存重扫）；
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) + [media_post/nfo.py](./backend/app/services/media_post/nfo.py)：`auto`、`independent + flat` 与 `independent + account` 三种布局下，配置了 `strm_output_subdir`（如 `video` 或 `123/video`）的账号在本地 `StrmRootDir` 下自动套一层相对子目录（例如仅扫描网盘 `/video` 却能落盘到 `/strm/video/4K/...`，不与其他盘混在一起），直链 URL 仍指向原网盘路径不受影响，整理后 NFO/海报落盘目录同步对齐；
>    - [DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) + [DocsPage.vue](./frontend/src/pages/DocsPage.vue)：在「高级：自定义扫盘与 STRM 路径」折叠面板内补齐「STRM 输出子目录（可选）」与「一键复用扫描目录名」快捷按钮，上方实时生效预览条与路径说明文档同步展示。

---

## [v2.45.7] - 2026-12-05（静态大库父目录 mtime 低频轻探针 + PB 级后台异步全量 STRM 前缀审计 + 全仓静默吞错彻底清零 `0/0`，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 新增 5 路至 **`454`** 路由；静默吞错基线清零并永久锁死 **`0/0`**；5 项架构边界门禁全 `0` 通过）。
>
> 1. **静态大库「父目录 `mtime` 低频轻探针」定时巡检（默认关闭，0 递归探测）**：
>    - 新增 [static_library_probe.py](./backend/app/services/static_library_probe.py)（`TypedConfigStore("static_library_probe_config")`，默认关闭、`interval_minutes=360`、每账号限探顶层 30 目录）：短会话读配置后立即释放 DB 连接，仅对各启用账号静态根目录发 **1 次单层 `ls_dir`**，用 `cache_freshness_coordinator.probe_parent_mtime_changed()` 检测一级目录指纹变化（首次仅建基线），仅对变更目录派发防抖增量补刷与可选增量 STRM，并与 `account_write_coordinator` 写锁互斥避让；
>    - 接入 [task_scheduler.py](./backend/app/extensions/runtime/task_scheduler.py)（`apply_static_library_probe_job` 热重载）、[scheduler_calendar.py](./backend/app/services/scheduler_calendar.py)（同步补齐 `cas_auto_reconcile` 与 `static_library_mtime_probe` 中文日程名）、[diagnostics.py](./backend/app/services/diagnostics.py)（输出 `static_library_probe` 运行指标）与 [dl302_settings.py](./backend/app/api/routes/dl302_settings.py)（`GET/PUT /api/dl302/static-probe`、`POST /api/dl302/static-probe/run`）。
> 2. **PB 级后台异步全量不抽样 STRM 前缀审计作业**：
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) / [dl302_settings.py](./backend/app/api/routes/dl302_settings.py)：保留现有 5,000 抽样快速审计同时，基于 `background_job_manager` 新增 `POST /api/dl302/strm/prefix-audit/jobs`、`GET /api/dl302/strm/prefix-audit/jobs/{job_id}` 与 `POST /api/dl302/strm/prefix-audit/jobs/{job_id}/cancel`——0 DB 长连接、流式首行读取 `O(1)` 内存、单飞防重入、可随时取消，完成后自动回填 `_audit_cache`；[error_catalog.py](./backend/app/core/error_catalog.py) 登记 `STATIC_PROBE_CONFIG_INVALID` 与 `STRM_PREFIX_AUDIT_JOB_NOT_FOUND`。
> 3. **全仓剩余 `49` 处历史静默 `except` 全部清零并永久锁死 `0/0`**：
>    - 清理全仓 37 个后端文件中最后 49 处静默 `except`（通知发送/三方对账提交/刮削日志/OpenList 异常升级 `logger.warning`，其余解析与边界回退补充 `logger.debug`），将 [swallow_baseline.json](./backend/scripts/swallow_baseline.json) 永久下锁至 **`count=0`**，后端 5 道静态门禁全面达成零技术债。

---

## [v2.45.6] - 2026-12-05（PB 级大库 MySQL 连接池雪崩全链路止血 + 智能缓存新鲜度协调器全量接线 + 200 万分片断点/游标分批防 OOM + 容器 Python 3.13 自检清零 + AI 悬浮胶囊重塑，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 升级至 **`449`** 路由；静默吞错基线压降至 **`49/54`**；5 项架构边界门禁全 `0` 通过）。
>
> 1. **PB 级大库 MySQL 连接池雪崩全链路止血（针对实机 630 次 `QueuePool TimeoutError` / 315 次 `500` 诊断包根因）**：
>    - [dl302_settings.py](./backend/app/api/routes/dl302_settings.py) + [dl302_strm.py](./backend/app/services/dl302_strm.py) + [error_catalog.py](./backend/app/core/error_catalog.py)：`/strm/preview` 与 `/strm/prefix-audit` 移除长会话 `Depends(get_db)` 改为短会话读配置即释放；默认磁盘预览改为 O(当前层) 逐层浏览 + 后台单飞算差异统计，重型预览/搜索以信号量限流 1 并发（其余返回 `429 STRM_PREVIEW_BUSY`）；前缀审计支持 `fh.readline()` 首行读取 + 默认 5,000 抽样上限 + 120s TTL + Single-Flight；账号可生成媒体计数改为 `_count_account_cached_media_fast()`（60s 签名缓存 + 游标投影分页，精准过滤后缀与暂存目录）；
>    - [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py)：新增 `_LocalDbPersistError` 与异常链 `_is_local_db_error()`，严格拆分上游网盘异常与本地 DB 连接池/锁异常——遇到 `QueuePool TimeoutError` 绝不降速网盘 `current_rps`、绝不计入风控熔断，并支持目录队尾重排队最多 2 次；
>    - [http.ts](./frontend/src/api/http.ts) + [StrmDirectoryPreviewCard.vue](./frontend/src/components/business/settings/StrmDirectoryPreviewCard.vue) + [useDl302State.ts](./frontend/src/components/business/settings/dl302/useDl302State.ts)：拆除拦截器超时指数递归重试炸弹（`_retryCount` 硬封顶、超时与主动取消绝不重试）；预览轮询加 `AbortController` + `previewInFlight` 互斥，302 设置页 `prefix-audit` 加 `prefixAuditInFlight` 互斥且进页默认走缓存。
> 2. **PB 级刷新缓存异步化、200 万分片断点与流式分批防 OOM**：
>    - [drive_accounts.py](./backend/app/api/routes/drive_accounts.py) + [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py)：`POST /api/drive-accounts/lsdir-cache/refresh` 默认转后台异步作业立即返回 `job_id`（线程调度下沉服务层，路由层 0 裸线程），新增 `GET /api/drive-accounts/lsdir-cache/refresh/jobs/{job_id}` 查询进度，并兼容 `async=false` 同步模式；心跳超时放宽至 24h / 12h，中途遇 Auth 过期自动尝试 `adapter.init()` 续签一次，检查点间隔调优至 100 目录；
>    - [drive_account_lsdir_static_state.py](./backend/app/services/drive_account_lsdir_static_state.py)：`pending_queue` 与 `visited_keys` 双双支持 200 片分片落盘（最高 **200 万目录零截断**），顺手消除 1 处旧静默 `except`（吞错降至 `49/54`）；
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) + [mysql.py](./backend/app/db/drivers/mysql.py)：新增主键游标分页 `iter_cached_media_items_batched`（每批 5,000 行、仅投影 2 列）与流式孤儿 `.strm` 对账；MySQL 连接池开启 `pool_use_lifo=True` 并将默认池调优至 `20 + 30`。
> 3. **后端统一智能缓存新鲜度协调器全量接通（10 个业务模块 + 4 个前端选目录弹窗）**：
>    - 新增 [cache_freshness_coordinator.py](./backend/app/services/cache_freshness_coordinator.py)（`ensure_fresh` / `notify_mutation` / `track_mutation` / `report_cache_miss_and_heal` / `probe_parent_mtime_changed` / `snapshot_coordinator_stats`），实现 Single-Flight 去重、15s 冷却 / 3s 自愈护栏、父子脏目录防抖合并与按 `(drive_type, account_name)` 精准失效适配器缓存；
>    - 全面接入 `file_manager`、`organize_hub`（透传 `intent`）与前端 4 个目录树弹窗（`intent: 'dir_picker'` 超 45s 自动单层快刷）、`organize_records`、`manual_organize_ops`、`monitor_organize/runner`、`library_migrate`、`sync_executor_dl302`、`drive_trash`、`dl2_redirect`（外部改盘 `not_found` 单层急诊自愈并无感重试）、`dl302_strm`（消费前自动等写锁消化脏目录，无脏 0 请求）与 `diagnostics`（`/api/diagnostics/status` 与诊断包输出 `cache_freshness` 指标）。
> 4. **自检 `static.f823` 漏导清零 + 悬浮 AI 助手胶囊重塑**：
>    - 修复 [drive_accounts.py](./backend/app/api/routes/drive_accounts.py#L1-L3) 漏导 `from typing import Any`，并升级 [check_static_f823.py](./backend/scripts/check_static_f823.py) 本地同步检查 `AnnAssign` 局部注解对齐容器 Python 3.13；新增 [test_v2456_pb_scale_and_pool_fixes.py](./backend/tests/test_v2456_pb_scale_and_pool_fixes.py)（12 项新回归测试）；
>    - [FloatingAgentMascot.vue](./frontend/src/components/business/agent/FloatingAgentMascot.vue)：将黑底金边卡通机器人重塑为契合全站暖石白液态玻璃 / 黑曜石香槟金主题的极简液态玻璃胶囊（线框轻眨眼小机器人 + `AI` 字标 + 柔和翡翠点）。

---

## [v2.45.5] - 2026-12-05（网盘账号目录 5→2 自动动静分离推导 + 10 盘路径入口全齐 + 监控整理弹窗可视化选目录，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`448`** 路由；静默吞错基线降至 **`50/54`**；5 项架构边界门禁全部通过）。
>
> 1. **网盘账号目录配置大减法（5 个框收敛为 2 个框 + 自动动静分离推导 + 折叠高级路径）**：
>    - [dl302_settings.py](./backend/app/services/dl302_settings.py)：下方高级字段留空时自动由上方「默认业务目录」推导——`动态缓存` 自动沿用 `default_transfer_dir`，`静态缓存` 自动沿用 `default_library_root`（不劫持显式动态目录），`STRM 扫描路径` 按 `strm_scan_path → default_library_root → static_lsdir_cache_path → 动态缓存路径` 依次回退；存量自定义与多根目录配置 100% 优先不受影响；
>    - [DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) + [DocsPage.vue](./frontend/src/pages/DocsPage.vue)：上方 2 个目录框新增**实时生效路径预览条**，原下方 3 个路径字段收纳进默认折叠的「高级：自定义扫盘与 STRM 路径」（含 `自动推导中 / 已自定义` 徽标、重写后的 4 条清晰路径说明卡与「一键按上方默认目录套用动静分离 / 清空恢复自动推导」按钮，明确标注全部为云盘内路径而非本地 NAS `/strm`）。
> 2. **全站 10 大网盘适配器路径入口补齐 + 302 驱动概览覆盖 123 网盘与阿里云盘**：
>    - 为 [pan123_adapter.py](./backend/app/extensions/adapters/pan123_adapter.py)（顺手消除 2 处既有静默 `except`，吞错降至 `50/54`）、[aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py)、[baidu_adapter.py](./backend/app/extensions/adapters/baidu_adapter.py)、[xunlei_adapter.py](./backend/app/extensions/adapters/xunlei_adapter.py) 全部补齐 `lsdir_cache_path` / `static_lsdir_cache_path` / `strm_scan_path`；
>    - `list_supported_dl302_drivers()` 纳入 `123pan` 与 `aliyun`（如实区分 `supports_302=True, supports_cas=False`），新增 [test_v2455_drive_paths_auto_derivation.py](./backend/tests/test_v2455_drive_paths_auto_derivation.py)。
> 3. **新建/编辑监控与整理任务弹窗增加选目录图标**：
>    - [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue)：为「监控源目录」与「目标根目录」输入框右侧增加文件夹选择小图标，单击弹出居中毛玻璃目录树弹窗（支持云盘账号零风控浏览 + 实时刷新与容器内本地目录双端浏览）。

---

## [v2.45.4] - 2026-12-05（全站弹窗与抽屉统一升级为「手动整理」同款居中毛玻璃大圆角设计，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`448`** 路由；静默吞错基线保持 **`52/54`**；5 项架构边界门禁全部通过）。
>
> 1. **底层弹窗基座与确认框统一升级（覆盖全站 30+ 弹窗）**：
>    - [globals.css](./frontend/src/styles/globals.css)：升级全局 `.modal-surface` 为 `rounded-[24px] sm:rounded-[28px]` 毛玻璃高光大圆角卡片（明暗双色适配），补充全局 `.fade-*` 缩放淡入过渡动效；
>    - [AlertDialogContent.vue](./frontend/src/components/ui/alert-dialog/AlertDialogContent.vue) 与 [MonitorModal.vue](./frontend/src/components/business/monitor/MonitorModal.vue)：全站二次确认框与监控公共弹窗统一切换为 `bg-black/45 backdrop-blur-[4px]` 遮罩与 `.modal-surface` 大圆角样式。
> 2. **全站 9 处业务右侧抽屉统一改为居中宽弹窗（业务侧滑抽屉清零）**：
>    - [FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue)（「整理冗余区」`max-w-5xl` 与「整理历史 / 回滚」`max-w-[740px]`，补齐图标徽章顶栏、圆形边框关闭钮、底部操作栏与 `Esc` 快捷键）、[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue)、[CreateSyncSheet.vue](./frontend/src/components/business/sync/CreateSyncSheet.vue)、[DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue)（账号诊断）、[PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue)（插件配置）、[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue)（日志详情）、[MediaRefreshLogsDrawer.vue](./frontend/src/components/business/mediaTargets/MediaRefreshLogsDrawer.vue)、[OrganizeRunDrawer.vue](./frontend/src/components/business/monitor/OrganizeRunDrawer.vue)、[IdentifyOverrideDrawer.vue](./frontend/src/components/business/monitor/IdentifyOverrideDrawer.vue)（移除最后 1 处业务 `<Sheet>`）、[TmdbCachePanel.vue](./frontend/src/components/business/settings/cache/TmdbCachePanel.vue)。
> 3. **修复 5 处漏包 `<Teleport to="body">` 的弹窗并统一 17 处高频独立弹窗**：
>    - 修复 `OrganizeBoardSection`、`AuditLogSection`、`NotificationsSection`、`MagicRegexSection`、`NotifyAndChannelsSection` 弹窗被顶栏/吸顶栏截断问题；
>    - 统一 `ManualScrapeDialog`、`ThoroughDeleteDialog`、`Dl302CasTaskDialog`、`DriveAccountAuthDialog`、`DriveAccountSheet`、`TaskExecutionLogDialog`、`SyncLogDialog`、`ItemTemplatesSection`、`PluginHubMarketAndAI`、`IdentifyWordsSection`、`MonitorTasksSettingsSection`、`LibraryRepairSection`、`SyncPage`、`DramaCalendar`、`HomeQuickToolbox`、`MediaDiscover`、`TaskCard` 等 17 处独立弹窗的 `.modal-surface`、圆角、遮罩模糊与 `z-index` 层级（保留右下角 AI 悬浮助手、移动端左侧导航、命令面板与图片灯箱原交互）。

---

## [v2.45.3] - 2026-12-05（后端结构加固 + 首号巨石 `telegram_bot/handlers.py` 拆薄 + 文件管理单面板与 WebDAV 弹窗体验修复，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`448`** 路由；静默吞错基线降至 **`52/54`**；架构边界门禁升级至 **5 项硬/棘轮规则，新增 `NO_CORE_IMPORT_SERVICE=0` 硬红线**）。
>
> 1. **补齐剩余 6 处云盘写入口接入 `account_write_coordinator`（并发防撞与 ABA 闭环）**：
>    - [drive_trash.py](./backend/app/services/drive_trash.py)（删除/软删/还原/清空/过期清理，`wait_seconds=15.0`）、[library_delete.py](./backend/app/services/library_delete.py)（真实删除阶段，`wait_seconds=15.0`）、[renumber.py](./backend/app/services/monitor_organize/renumber.py)（仅 `dry_run=False`，`wait_seconds=60.0`）全部接入账号/目录级写协调锁，冲突直抛 `AccountWriteBusyError` 映射 HTTP `409 ACCOUNT_WRITE_BUSY`；
>    - [library_migrate.py](./backend/app/services/library_migrate.py)、[sync_executor.py](./backend/app/extensions/runtime/sync_executor.py)、[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py)（使用 `resolve_write_adapter` 返回的 `resolved_dst_name` 作为写锁 key）、[native_cas.py](./backend/app/services/native_cas.py) 均采用**分阶段短锁**——流式传输与算哈希阶段绝不持写锁、绝不同时持双账号锁、落盘推进 `mark_account_write_epoch`，CAS 单备源超时记告警跳过不中断其他备源。
> 2. **补齐 `main.py` 优雅停机钩子与 5 个常驻线程池懒重建**：
>    - [dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py) 暴露幂等 `stop_reverse_proxy()`；[native_cas.py](./backend/app/services/native_cas.py)（唤醒暂停态防挂死）、[tmdb_cache.py](./backend/app/services/tmdb_cache.py)、[media_discovery.py](./backend/app/services/media_discovery.py)、[custom_plugins.py](./backend/app/services/custom_plugins.py)、[telegram_capture.py](./backend/app/services/telegram_capture.py) 统一实现「锁内置 `None` → 锁外幂等 `shutdown` → 提交入口懒重建池」并全部挂入 [main.py](./backend/app/main.py) lifespan shutdown。
> 3. **彻底清零 `core -> services` 6 处反向依赖并锁死门禁**：
>    - `AccountWriteBusyError` 下沉至 [errors.py](./backend/app/core/errors.py)（原路径保留 re-export）；`exception_handlers.py` 与 `http.py` 改为 `register_*` 钩子注册由服务模块加载期自动绑定；`ConfigCorruptedError` / `read_config_raw` / `write_config_raw` 下沉至 [config_store.py](./backend/app/db/config_store.py)；
>    - [check_architecture_bounds.py](./backend/scripts/check_architecture_bounds.py) 新增硬红线 **`NO_CORE_IMPORT_SERVICE`**（上限 `0`）。
> 4. **收紧 3 处进程内内存字典容量上限**：
>    - [dl2_redirect.py](./backend/app/services/dl2_redirect.py) `_ADAPTER_INIT_LOCKS` 上限 `512` 且随 `_AdapterTTLCache` 驱逐回收未锁定条目；
>    - [webdav_accounts.py](./backend/app/services/webdav_accounts.py) `_AUTH_VERIFIED_CACHE`（上限 `1024`）与 `_AUTH_FAILURES`（独立 IP 上限 `4096` + 空队列自动回收）防公网扫爆内存。
> 5. **纯拆薄全仓第 1 大文件 `services/telegram_bot/handlers.py`（4,036 行 → 447 行核心 + 6 Mixin + Helpers）**：
>    - 拆分为 [handlers.py](./backend/app/services/telegram_bot/handlers.py)（447 行）、[handlers_helpers.py](./backend/app/services/telegram_bot/handlers_helpers.py)（41 个公开辅助函数，顺手消除原 L667 静默 `except` 使吞错基线降至 `52/54`）与 6 个领域 Mixin（`Task`/`Browser`/`Editor`/`Search`/`SyncAccount`/`Ai`），87 个原方法 0 遗漏 0 重名覆盖，统一经 `_open_session()` 保持单测 `SessionLocal` monkeypatch 兼容；新增 [test_v2452_backend_hardening.py](./backend/tests/test_v2452_backend_hardening.py)。
> 6. **文件管理全宽单面板收敛与 WebDAV 弹窗/目录体验修复**：
>    - [FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue)：移除左侧双栏 `SettingsSubRail` 释放全宽浏览空间，将「整理冗余区」收敛为工具栏按钮（带待清理角标）+ 侧滑抽屉，增加进入 `/冗余` 目录快捷提示条并兼容 `/organize/files?tab=redundant` 旧书签；
>    - [Dl302WebDavPanel.vue](./frontend/src/components/business/settings/dl302/Dl302WebDavPanel.vue) + [webdav_service.py](./backend/app/services/webdav_service.py)：子账号弹窗包裹 `<Teleport to="body">` 升至 `z-[90]` 彻底解决顶栏遮挡；WebDAV 目录枚举与解析屏蔽根目录 `.` / `_` 前缀内部备份目录（如 `/_artifacts-backup-*`、`/_回收`）。

---

## [v2.45.2] - 2026-12-05（MySQL 8.0 迁移与一键迁库脚本热修复：`migrate-to-mysql.sh` 去除旧 Go `/app/dl302` 报错 + `20260904`/`20260905` 全量方言标识符引用与自引用 `DISTINCT` 物化，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`448`** 路由；静默吞错基线保持 **`53/54`**）。
>
> 1. **修复 SQLite → MySQL 一键迁移脚本（[migrate-to-mysql.sh](./migrate-to-mysql.sh)）**：
>    - 移除 `v2.33.0` 删掉旧 Go `/app/dl302` 后遗留的 `[3/4] dl302 init-store` 强校验（此前执行 `/app/migrate-to-mysql.sh -y` 会必报 `[FATAL] 未找到 dl302 二进制`）；
>    - 收敛为 `[1/2] alembic upgrade head` + `[2/2] migrate_sqlite_to_mysql.py`（主业务库 `app.db -> MySQL`），并明确提示纯 Python 自研 CAS 缓存 `data/dl302.db` 保持独立本地 WAL 无需迁入 MySQL，规范 Linux LF 换行。
> 2. **加固 MySQL 8.0 历史外键清理迁移（[20260904_fk_orphan_cleanup.py](./backend/alembic/versions/20260904_fk_orphan_cleanup.py)、[20260905_audit_actor_orphan.py](./backend/alembic/versions/20260905_audit_actor_orphan.py)）**：
>    - 全部 3 个阶段统一通过 `bind.dialect.identifier_preparer.quote(...)` 按数据库方言引用表名/列名（杜绝非 `ANSI_QUOTES` MySQL 1064 语法错）；
>    - 自引用外键（`tbl == rtbl`）派生表升级为 `SELECT DISTINCT` 强制物化，规避 MySQL 8.0 默认 `derived_merge=on` 合并派生表仍触发 Error `1093`；新增 [test_v2452_mysql_migration_hardening.py](./backend/tests/test_v2452_mysql_migration_hardening.py)。

---

## [v2.45.1] - 2026-12-05（内置 `:8097` Emby/Jellyfin 302 反代 `PlaybackInfo` 外网改写 + `strm_path_map` + Lucky 真实 IP 识别 + 站内「外网播放三大方案」保姆级用户手册，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`448`** 路由；静默吞错基线保持 **`53/54`**）。
>
> 1. **内置 `:8097` Emby / Jellyfin 302 反代完整闭环（[dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py)、[dl302_settings.py](./backend/app/services/dl302_settings.py)、[Dl302ReverseProxyPanel.vue](./frontend/src/components/business/settings/dl302/Dl302ReverseProxyPanel.vue)）**：
>    - **保持 `.strm` 内网 IP 一字不改即可外网 Emby 302 秒播**：新增外网 `GET/POST (/emby|/jellyfin)?/Items/{id}/PlaybackInfo` JSON 改写（目标级 `rewrite_playback_info`，默认开启），自动识别指向本服务 `/dl2/` 的 `.strm` 媒体源（兼容 Emby 已展开 URL 与 `.strm` 本地路径两种形态），强制设置 `SupportsDirectPlay=false`、`SupportsDirectStream=true`、`Protocol="File"`、`IsRemote=false`，脱敏响应中的内网 IP 与播放 Token 并确保 `DirectStreamUrl` 经由 `/Videos/{id}/stream` 触发 307 劫持直连网盘 CDN（本地非 `.strm` 媒体源不受影响）；
>    - **容器路径前缀映射（`strm_path_map`）**：支持每行配置 `Emby路径 => 本容器路径`（最长前缀优先），未填时亦按 `StrmRootDir` 根文件夹名自动尝试回退匹配，并在 `/Videos/{id}/stream` 劫持阶段支持多版本 `MediaSourceId` 精准匹配；
>    - **Lucky / Nginx / FRP 真实外网 IP 识别**：直连对端位于内网/回环时，从右向左解析 `X-Forwarded-For`（或 `X-Real-IP`）中首个真实外网 IP，准确区分「手机 5G 经 Lucky 访问（触发改写 + 307）」与「局域网设备访问（内网旁路）」；公网直连则拒绝采信伪造 XFF；
>    - **反代面板升级**：顶部实时展示 `REVERSE_PROXY_302_ENABLED` 运行状态、监听端口与热重载按钮，表单新增 `外网改写 PlaybackInfo` 开关、`STRM 容器路径映射` 文本框与 Lucky 对接速查卡；新增专项回归测试 [test_v2451_reverse_proxy_playbackinfo.py](./backend/tests/test_v2451_reverse_proxy_playbackinfo.py)。
> 2. **站内用户手册详细更新（[DocsPage.vue](./frontend/src/pages/DocsPage.vue)）**：
>    - 新增 **「🌍 外网播放三大方案保姆级教程（`#external-playback`）」**：完整涵盖原理说明、三大方案对比表（① 内置只读 WebDAV `/dav/` 8 客户端连接与 Lucky/FRP 防流量倒灌模板；② 内置 `:8097` Emby 反代保持内网 `.strm` + `docker-compose.yaml` + Lucky 转发 4 步实操；③ 纯 `.strm` 公网前缀 + `Dl2UrlToken` + NAT 回流/本地 DNS）与常见问题排查表；
>    - 同步补全 **「CAS 自动化增量任务（模式 A/B + 4 道防风控护栏）」** 与 **「Emby/Jellyfin 8097 反代参数说明」** 详细章节。

---

## [v2.45.0] - 2026-12-05（CAS 自动化增量任务 + 内置只读 WebDAV `/dav/` 外网免 Emby 反代直连 + 全站左侧轻竖栏 SubRail 收官，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 新增 6 路至 **`448`** 路由；静默吞错基线进一步降至 **`53/54`**）。
>
> 1. **A 方案 · CAS 自动化增量任务（[cas_automation.py](./backend/app/services/cas_automation.py)、[native_cas.py](./backend/app/services/native_cas.py)、[Dl302CasAutoCard.vue](./frontend/src/components/business/settings/dl302/Dl302CasAutoCard.vue)）**：
>    - **双模式默认关闭**：支持「模式 A · 入库事件 60s 防抖增量」（追剧转存 / 监控整理 / 跨盘同步后自动聚合触发）与「模式 B · 夜间低峰定时补漏」（接入调度日历 `/scheduler`，默认 03:30 Asia/Shanghai），并支持限定自动秒传备源盘（如 189 / 139）；
>    - **4 道防风控护栏**：① `fast_compute_only` 纯零流量模式（未命中本地哈希缓存直接跳过，不发起下载流）；② 单轮文件数与体积（GB）预算上限，超额自动顺延；③ 支持跨零点的低峰时间窗；④ 与 `account_write_coordinator` 写协调锁互斥避让；
>    - 新增 `/api/dl302/cas/automation`（GET/PUT）与 `/api/dl302/cas/automation/run`（POST）接口。
> 2. **B 方案 · 内置只读 WebDAV（`/dav/`）外网免 Emby 反代直连（[webdav_service.py](./backend/app/services/webdav_service.py)、[webdav_accounts.py](./backend/app/services/webdav_accounts.py)、[webdav.py](./backend/app/api/routes/webdav.py)、[Dl302WebDavPanel.vue](./frontend/src/components/business/settings/dl302/Dl302WebDavPanel.vue)、Nginx [default](./default)）**：
>    - **仅媒体库融合视图**：直接映射 `StrmRootDir`，隐藏 `.strm` 后缀投影为真实视频文件名与 `lsdir_cache` 真实字节数，同目录本地 `.nfo` / 海报 / 背景图 / `.srt` / `.ass` 侧车直接本地磁盘秒出，扫库 `PROPFIND (Depth 0/1)` 与 `HEAD` **0 次网盘 API 请求**；
>    - **严格只读 + 8 大客户端专项兼容**：全量兼容 `Infuse / VidHub / SenPlayer / Fileball / AfuseKt / Kodi / PotPlayer / RaiDrive`（`DAV: 1`、`MS-Author-Via: DAV`、UTF-8 单次编码 `<D:href>`、RFC 1123/ISO 8601 时间、带引号 ETag、精准 MIME、`HEAD 200` 绕过天翼 S3 坑、`GET 302 Found` 透传原始 UA 适配 115 UA 分桶），全部写方法统一 `405` 并拒绝 `Depth: infinity` 防 OOM；
>    - **多套只读子账号 + FRP 带宽保护 + CAS 302 提权**：独立 bcrypt 哈希密码与管理员隔离、按媒体库子目录白名单授权、IP 级防爆破 `429`、账号级 `allow_proxy_fallback` 开关（关闭时拒绝非 302 盘流式回退保护云服务器 FRP 带宽，但若命中 `.cas` 真 302 备源自动提权为 `302 Found`）；内置 Lucky 反代与云服务器 FRP+Nginx 最小权限配置一键复制及一键客户端自检（新增 `/api/webdav/*` 管理接口）。
> 3. **全站 `SettingsSubRail` 左侧轻竖栏收官**：合并前端会话对 `FileManagerPage`、`OperationLogsPage`、`SubscriptionsHubPage`、`TasksPage`、`MonitorOrganizePage`、`MediaTargetsPage`、`TelegramPage` 与 `Dl302StrmOpsPanel` 的全局左侧轻竖栏升级；新增专项单测 [test_v2450_cas_auto_and_webdav.py](./backend/tests/test_v2450_cas_auto_and_webdav.py)。

---

## [v2.44.3] - 2026-12-05（补齐 SettingsSubRail 选中边框卡片、顶部分隔线与全高右侧分隔线，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **补齐 [SettingsSubRail.vue](./frontend/src/components/business/settings/SettingsSubRail.vue) 边框与分割线细节（对齐预设稿）**：
>    - 选中项补齐 `1px` 边框与浅冷灰/深曜石柔底卡片（`.settings-sub-rail__item--active`）+ 贴边 `3px` 香槟金指示条；
>    - 补齐顶部横向分隔线（`lg:border-t`）并将两栏改为 `lg:items-stretch`，使右侧竖向分隔线完整贯通整个工作舱高度；
>    - 桌面左栏由 `196px` 拓宽至 `216px`，消除「Emby / Plex / 飞牛目标」文字省略截断；
> 2. **清理「识别与命名中心」左侧栏历史遗留跳转**：移除 [TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue) 底部多余的「TMDB 密钥」「二级分类规则」旧快捷链接（两者均已在顶部 8 Tab 一级直达）。

---

## [v2.44.2] - 2026-12-05（系统设置 7 分区统一升级「左侧轻竖栏 SettingsSubRail」三级导航，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **新增通用三级子导航组件 [SettingsSubRail.vue](./frontend/src/components/business/settings/SettingsSubRail.vue)（方案 2 · 主工作舱内左侧轻竖栏）**：
>    - **桌面宽屏（`lg:` 及以上）**：在 `PageFrame` 内部左侧提供 `196px` 无底色轻竖栏（`1px` 右分隔线 + 暖金/香槟金 `2.5px` 选中竖条 + 标题 + 一句短说明 + 状态点 + 可选底部插槽），与上方 8 个实心胶囊二级 Tab 彻底拉开视觉层级；
>    - **平板与手机端（`< lg`）**：自动退化为单行横向可滑动底线 Tab（隐藏副标题，省出竖屏空间），完整适配浅色与暗色主题（非 `scoped` `html.dark` 规则）。
> 2. **7 大设置分区全面接入**：[MediaLibrarySettingsSection.vue](./frontend/src/components/business/settings/system/MediaLibrarySettingsSection.vue)、[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue)（`policy` 模式）、[TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue)、[NotifyAndChannelsSection.vue](./frontend/src/components/business/settings/system/NotifyAndChannelsSection.vue)、[SearchAndAiEnginesSection.vue](./frontend/src/components/business/settings/system/SearchAndAiEnginesSection.vue)、[PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue)、[SystemMaintenanceSection.vue](./frontend/src/components/business/settings/system/SystemMaintenanceSection.vue)。

---

## [v2.44.1] - 2026-12-05（登录页 PageFrame 样式漏载与海报磨砂卡片热修复，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **修复 `/login` 登录卡丢圆角与边框（Vite 异步分包 CSS 漏载热修）**：
>    - 将 [PageFrame.vue](./frontend/src/components/ui/page-frame/PageFrame.vue) 的 `.page-workspace-frame*` 与 `.page-pane-*` 样式提升至全局 [globals.css](./frontend/src/styles/globals.css)，确保 `/login`、`/setup` 等任意未登录懒加载入口页首屏即命中 `24px` 圆角、1px 描边、顶部镜面高光线与暗色主题规则；
>    - [LoginPage.vue](./frontend/src/pages/LoginPage.vue) 改用 `<PageFrame padding="none">` 替换裸 `class="page-workspace-frame"`，同步为海报背景状态新增专用磨砂玻璃样式 `.login-card--backdrop`（非 `scoped` `html.dark` 覆盖，深曜石 `rgba(19,21,27,0.80)` / 清透雪白 `rgba(255,255,255,0.86)` + `blur(28px)`），并移除底部品牌尾注多余 `border-t` 横线以对齐视觉规范；
> 2. **恢复「系统设置」页眉副标题**：[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 恢复页眉副标题说明，保持顶栏视觉均衡。

---

## [v2.44.0] - 2026-12-05（文件管理缓存并发一致性专项 + 302 默认全开与新装防盗链 Token + 一键后台更新存量 STRM + 全站 PageFrame 补齐与登录页美化，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **A 组 · 消除后台监控 / 追剧与文件缓存并发撞车**：
>    - **写代际防 ABA 脏覆写 + 定向刷新等写锁**：[account_write_coordinator.py](./backend/app/services/account_write_coordinator.py) 新增单调写代际 `get_write_epoch / mark_account_write_epoch`、`wait_until_writes_clear` 与 `find_overlapping_active_writes`；[drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py) 定向扫描开始前等待重叠写锁释放（15s），扫描每层落库前检测写代际变化或活跃写锁，命中 ABA 时跳过 `T0` 旧快照脏覆写并自动入队 `_pending_targeted_scans` 补刷；
>    - **文件管理写锁互斥 + Write-Through 写穿缓存**：[file_manager.py](./backend/app/services/file_manager.py) 的 `mkdir` / `rename` / `delete` 全部包入 `acquire_account_write(..., wait_seconds=5.0)`（冲突返 `409 ACCOUNT_WRITE_BUSY`），`mkdir` 与 `rename` 成功后原地 Write-Through 写入/迁移节点及全部子孙缓存路径；
>    - **前台防撞横幅与自动释放刷新**：`browse_storage_dir` 返回重叠 `active_writes`；[FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue) 顶栏展示温和占锁横幅、临时防呆禁用写按钮并每 4 秒探活，写锁释放后自动刷新列表；
>    - **手动整理云盘文件夹有界实时展开**：[manual_organize_ops.py](./backend/app/services/manual_organize_ops.py) 新增 `_expand_cloud_dir_live_with_cache`（最多 12 次 `ls_dir` 请求的有界实时展开并顺手回写 `lsdir_cache`），超阈值或网络异常时平滑回退缓存。
> 2. **B 组 · 文件管理新鲜度与分区差异化软 TTL**：
>    - [file_manager.py](./backend/app/services/file_manager.py) 新增 `classify_cache_zone()`：将 `default_transfer_dir` / 监控源 / `/离线下载` / `/转存` 归为高频变动区（`hot`，软 TTL 120s），`default_library_root` / `static_lsdir_cache_path` / `/媒体库` / `/影视` 归为冷存储区（`cold`，软 TTL 1800s），常规区 600s；
>    - [FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue) 新增新鲜度与分区徽标、顶部「实时浏览：开/关」切换钮（默认关零风控）、超软 TTL 自动后台静默单层刷新（同目录 60s 冷却）及空输入搜索自动聚焦轻提示引导。
> 3. **D 组 · 播放与 302 新手体验优化**：
>    - [dl302_settings.py](./backend/app/services/dl302_settings.py)：`parse_dl2_strm_drives(None / "")` 默认启用全部 8 大网盘（保留老用户已有自定义配置与 `"none"` 语义）；仅全新初始化首次创建 `DL302Setting` 时自动生成 24 位 URL 安全随机 `Dl2UrlToken`（老用户升级绝不强开，随时可清空关闭）；
>    - [useDl302State.ts](./frontend/src/components/business/settings/dl302/useDl302State.ts) & [Dl302RoutingPanel.vue](./frontend/src/components/business/settings/dl302/Dl302RoutingPanel.vue)：保存 302 路由网盘或播放 Token 变更后自动弹出提示卡，一键触发后台零风控更新存量 `.strm`（复用 `POST /api/dl302/strm/sync/jobs`，`mode="full", refresh_first=false, prune_orphans=false`，内置实时进度条、安全暂停、刷新续接与完成摘要）。
> 4. **前端界面统一收官**：
>    - 补齐剩余 6+1 个管理/运维页统一接入 `PageFrame`（`Dl302Page`、`StrmScrapePage`、`MediaTargetsPage`、`MonitorOrganizePage`、`SchedulerPage`、`TelegramPage` 及 `UsersPage` 样式语义化清理），同步升级 [LoginPage.vue](./frontend/src/pages/LoginPage.vue) 与 [SetupPage.vue](./frontend/src/pages/SetupPage.vue) 视觉质感；
>    - 新增专项回归单测 [test_v2440_section10_cache_and_dl2.py](./backend/tests/test_v2440_section10_cache_and_dl2.py) 覆盖 ABA 防脏覆写、Write-Through 写穿、分区软 TTL、实时展开回退与 302 默认全开/新装随机 Token。

---

## [v2.43.4] - 2026-12-05（全站统一页面主工作舱边框与柔光特效 + 暗黑模式全仓根治 + 手动整理与设置细节打磨，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **全站统一「纯净纸面主工作舱」边框系统 + 3 项克制细节特效（[PageFrame.vue](./frontend/src/components/ui/page-frame/PageFrame.vue)）**：
>    - 新增通用容器组件 `PageFrame.vue`（`24px` 大圆角纯净纸面/深曜石主工作舱 + 细腻发丝边与轻漫反射阴影，内嵌 `glass-tile` 自动降噪为浅冷灰内框并在 hover 时轻浮 `1px` 提亮）；
>    - 内置 3 项低开销视觉特效：**顶部 `1px` 镜面折射高光丝线**、**指针漫游 `1.5px` 外边框暖金/香槟金柔光跟随**（`rAF` + CSS `mask-composite: exclude` 仅作用于边沿，零重排）及 **分区切换微浮入场过渡**（`page-pane` `180ms`，尊重 `prefers-reduced-motion`）；
>    - 统一覆盖全站 12 个核心功能页（`SettingsPage`、`OperationLogsPage`、`TasksPage`、`DiscoverPage`、`OrganizeRecordsPage`、`OrganizeDirectoriesPage`、`FileManagerPage`、`DrivesPage`、`StrmSyncPage`、`SyncPage`、`SubscriptionsHubPage`、`UsersPage`），并顺手将 [MediaLibrarySettingsSection.vue](./frontend/src/components/business/settings/system/MediaLibrarySettingsSection.vue) 的二级胶囊收紧为紧贴内容宽并与标题同行对齐。
> 2. **暗黑模式 `:global(.dark)` 编译失效全仓根治**：
>    - 定位并修复 Vue `<style scoped>` 搭配 Tailwind v4 将 `:global(.dark) .xxx` 裁成裸 `.dark` 导致暗色下出现白底白字的根因；
>    - 全仓同步将 [AgentFloatingDrawer.vue](./frontend/src/components/business/agent/AgentFloatingDrawer.vue)、[ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 与 [HomePage.vue](./frontend/src/pages/HomePage.vue) 三处暗色覆盖迁入独立非 scoped `<style>` 块（`html.dark .xxx`），并实测编译后 CSS 产物完整生效。
> 3. **交互细节打磨**：
>    - 移除 [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 「系统设置」标题下方冗余副标题；
>    - [ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 为 `form.category` 补齐明确标题 **`指定分类子目录（可选，留空按上方规则）`**、快捷清空按钮 `×` 与去套娃悬浮说明，消除重整回填原分类后仅见孤立文字的困惑。

---

## [v2.43.3] - 2026-12-05（交互体验与信息架构打磨：手动整理清透雪白悬浮 + AI 跨页悬浮气泡岛 + 运维/设置职责理顺，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线保持 **`54/54`**）。
>
> 1. **手动整理弹窗视觉与选项文案升级（[ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue)）**：
>    - 落地 **方案 A · 清透雪白悬浮** 配色：移除高强度背景模糊，改为极轻零模糊透明遮罩（浅色 `rgba(15,23,42,0.14)` / 深色 `rgba(0,0,0,0.36)`）确保背后整理记录与文件列表字字清晰可见；卡片切为高明度纯净雪白（浅色 `rgba(255,255,255,0.96)`）+ 浅冷灰内框（`#f8fafc`）+ 纯白输入框（深色同步高对比深曜石卡），彻底消除旧版灰黄泥感；
>    - 优化 3 项核心勾选说明与悬浮提示：「按类型分类（自动加「电影 / 电视剧」目录，选总根目录时勾）」、「按类别分类（按分类规则归入国产剧/综艺/日番等，不重复建同名目录）」、「后台异步执行（建议大文件/整目录勾选，顶栏进度条 + 可安全停止）」。
> 2. **AI 智能体快捷窗升级为「右下角独立悬浮气泡岛」（[AgentFloatingDrawer.vue](./frontend/src/components/business/agent/AgentFloatingDrawer.vue)）**：
>    - 告别传统右侧贴边直角抽屉，升级为四边悬空大圆角（`rounded-[24px]`、`440px × min(76vh, 640px)`）独立悬浮气泡岛，对齐清透雪白 / 深曜石悬浮质感并点缀 1.5px 蓝紫 AI 微光丝线；
>    - **零遮罩 + 跨页常驻不关闭**：外层 `pointer-events-none` 不阻挡背后页面任何点击与滚动，采用懒挂载 + `v-show` 并移除切路由自动关闭逻辑，切换文件管理/整理记录/追剧/设置时当前对话、流式输出与输入草稿全程保留（仅进 `/agent` 全屏页时自动隐藏防重影）；
>    - 支持按住标题栏自由拖拽到任意位置（`localStorage` 持久化 + 视口防出界 + 双击复位右下角）、一键切换 `440px 标准 ⇄ 720px 宽屏`、`Esc` 与最小化收起。
> 3. **彻底理顺「系统设置」与「运维与日志」职责边界（配参数 vs 看运维）**：
>    - **系统设置**第 8 分区由「系统与维护」更名为 **「网络与外观」**（[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue)、[SystemMaintenanceSection.vue](./frontend/src/components/business/settings/system/SystemMaintenanceSection.vue)），仅保留纯配置项「网络代理与连接」与「登录页外观」；
>    - **运维与日志**（[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue)）升级为统一排障与运维中心：Tab 4 升级为 **「探针与诊断」**（二级切换 `系统自检与探针 | 诊断模式与写锁`，支持 `/logs?tab=diagnostics` 直达），Tab 5 升级为 **「维护与备份」**（二级切换 `备份与安全 | 缓存与数据库维护`，支持 `/logs?tab=cache` 直达）；
>    - 全链路链接与旧书签平滑兼容：`/settings?section=system&sub=diagnostics`、`/settings?section=diagnostics` 自动重定向至 `/logs?tab=diagnostics`；`/settings?section=system&sub=cache`、`/settings?section=cache` 自动重定向至 `/logs?tab=cache`；同步更新设置页直达搜索、命令面板（`Cmd/Ctrl+K`）、首页活跃写锁胶囊、高频工具箱、顶栏捷径（顺手修复原「系统探针」误指 `/logs?tab=ops`）、新手引导与后端 `error_catalog.py` `ACCOUNT_WRITE_BUSY` 提示路径。

---

## [v2.43.2] - 2026-12-05（后端收口清零 + 审计 Minor 闭环 + 实时写协调锁前端可视化，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线由 `90` 永久下锁至 **`54`**）。
>
> 1. **Batch A · 后端轻量收口与 2 项审计 Minor 闭环**：
>    - **全仓剩余 8 个跨模块私有符号公开化（11 处调用方切换，100% 保留旧 `_xxx` 兼容别名）**：`dl302_cas.resolve_account`、`settings.secrets_file_path`、`crypto.UndecryptableSentinel`、`dl2_reverse_proxy.RESERVED_PORTS`、`dl302_settings.normalize_account_posix_paths`（同步切换 `drive_accounts.py` 与 `drive_account_lsdir_scan.py`）、`library_health.parse_mediainfo_file`、`file_manager.collect_authorized_local_roots`、`resource_search_providers.resolve_juying_proxies`；
>    - **剩余 12 个单键 `SystemConfig` 模块统一收敛至 `system_config_store`**：`api/routes/notifications.py`、`core/outbound.py`（函数内延迟导入避免循环依赖）、`services/ai_agent/tool_groups/organize_library.py`、`services/backup_scheduler.py`、`services/im_agent_bridge.py`、`services/library_repair/service.py`、`services/magnet_subscriptions.py`、`services/monitor_organize/ai_provider.py`、`services/notifications/sender.py`、`services/offline_ad_filter.py`、`services/telegram_user_monitor.py`、`services/webpush.py` 全部改用 `read_config_raw / write_config_raw`（`backup_restore.py` 与 `system_settings.py` 基础设施原样保留），100% 保持原 `config_key`、JSON 结构与事务边界；
>    - **闭环 `v2.43.1` 复核留下的 2 项 Minor 加固**：
>      * [auto_unarchive.py](./backend/app/extensions/plugins/auto_unarchive.py)：将 `placeholder_renames_by_dir` 的 `account.rename(...)` 后置至 `account.delete(...)` 确认成功（或无需删除）之后执行，避免 `auto_unzip_clean=True, auto_unzip_clean_dir=False` 下占位目录与尚未删除的同名原压缩包冲突；
>      * [diagnostics.py](./backend/app/services/diagnostics.py)：`_DIAG_EXTRA_MASK_PATTERNS` 增补独立 `Bearer`/`Basic` 令牌脱敏正则；`build_diagnostic_bundle_file()` 增补进程内 `_BUNDLE_LOCK`（30s 超时返回受控 `409 DIAGNOSTIC_BUNDLE_BUSY` 并登记至 [error_catalog.py](./backend/app/core/error_catalog.py)）防连点并发打包大 ZIP；`get_diagnostic_status()` 增补返回 `active_writes: snapshot_active_writes()`；
>    - **核心尾部静默吞错削减并下锁基线至 `54`**：清理 `core/net_safety.py`(6)、`services/media_discovery.py`(5)、`services/media_post/nfo.py`(4)、`api/routes/setup.py`(3)、`extensions/adapters/baidu_adapter.py`(3)、`extensions/adapters/xunlei_adapter.py`(3)、`extensions/runtime/retry_utils.py`(3)、`extensions/runtime/task_executor.py`(3)、`services/subscriptions.py`(3)、`thirdparty/tmdb_client.py`(3) 共计 **36 处**静默 `except`，全部改为精准异常类型 + `logger.debug(...)` 且不改既有降级返回值，[swallow_baseline.json](./backend/scripts/swallow_baseline.json) 永久下锁至 **`54/54`**。
> 2. **Batch B · 实时写协调锁（`active_writes`）前端可视化与排障体验**：
>    - [dashboard.ts](./frontend/src/types/dashboard.ts) 新增强类型 `ActiveWriteLease`；[HomePage.vue](./frontend/src/pages/HomePage.vue) 顶栏仅在 `queue.active_writes.length > 0` 时渲染实时写入胶囊（显示锁定目录数、首条 `owner`/`account_key` 与已持有秒数，点击直达 `/settings?section=system&sub=diagnostics`），空闲时零噪音；
>    - [DiagnosticsSection.vue](./frontend/src/components/business/settings/system/DiagnosticsSection.vue) 新增「实时写入协调锁」卡片（零新路由，复用 `GET /api/diagnostics/status`），有持锁时逐行展示 `owner`、`account_key`、`paths` 与 `held_seconds`，空闲时单行紧凑提示；[error_catalog.py](./backend/app/core/error_catalog.py) `ACCOUNT_WRITE_BUSY` 提示引导用户直达诊断页定位占锁明细。
>    - 补齐回归单测：[test_drama_auto_unarchive.py](./backend/tests/test_drama_auto_unarchive.py)（`move_files -> delete -> rename` 顺序）、[test_diagnostics.py](./backend/tests/test_diagnostics.py)（独立 Bearer/Basic 脱敏、`_BUNDLE_LOCK` 409 防重入、`get_diagnostic_status` 返回 `active_writes`）、[test_system_config_store.py](./backend/tests/test_system_config_store.py)（A-1 公开符号+别名与 A-2 读写闭环）。

---

## [v2.43.1] - 2026-12-05（结构优化与工程收紧：静默吞错下锁至 90 + 跨模块私有函数公开化 + 5 模块 SystemConfig 收敛 + 写锁观测接入 + 两大 3,400+ 行前端巨石组件拆薄，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI 保持 **`442`** 路由向后兼容；静默吞错基线由 `159` 永久下锁至 **`90`**）。
>
> 1. **Batch 1 · 后端工程快赢收紧与写锁可观测性**：
>    - **静默吞错大幅削减并下锁基线**：清理头部 6 个高频文件共计 **66 处**静默 `except`（`cloud189_adapter.py` 23 处、`cloud139_adapter.py` 11 处、`drive_account_lsdir_cache.py` 8 处、`proxy_image_cache.py` 8 处、`telegram_bot/actions.py` 8 处、`tmdb_cache.py` 8 处），全部改为精准异常类型 + `logger.debug(...)` 且保持既有降级返回值不变，[swallow_baseline.json](./backend/scripts/swallow_baseline.json) 永久下锁至 **`90`**；
>    - **跨模块私有 helper 公开化**：将 6 组共 **17 个**跨模块复用函数/常量提升为公开符号并保留旧 `_xxx` 兼容别名（`drama_executor.py` `is_dir`/`get_name`/`get_fid`/`get_updated_at`、`emby_drift.py` `text`/`suffix_index`/`local_strm_paths`/`emby_libraries`、`offline_downloads.py` `resolve_offline_account`/`build_offline_adapter`/`extract_info_hash`、`dl302_strm.py` `DRIVE_TYPE_ROUTE_MAP`/`iter_safe_strm_files`、`sync_executor_dl302.py` `apply_fake_ext`/`match_only_paths`、`monitor_organize/identify.py` `tokenize`/`clean_tokens`），全仓 9 个调用方文件完成切换并通过 `check_cross_module_calls.py`（0 问题）；
>    - **`SystemConfig` 碎片收敛（第一批 5 模块）**：[diagnostics.py](./backend/app/services/diagnostics.py)、[plugin_hub.py](./backend/app/services/plugin_hub.py)、[wecom_agent.py](./backend/app/services/wecom_agent.py)、[telegram_capture.py](./backend/app/services/telegram_capture.py) 与 [ai_agent/config.py](./backend/app/services/ai_agent/config.py) 统一迁入 `system_config_store.read_config_raw / write_config_raw`（100% 兼容原 `config_key` 与数据结构，并顺带修复 `plugin_hub.py` 误用不存在列 `config_value`/`description` 的隐患）；
>    - **写协调锁实时观测**：将 `account_write_coordinator.snapshot_active_writes()` 接入 [overview.py](./backend/app/api/routes/overview.py)（`/api/system/overview` `queue.active_writes`，缓存命中亦返回实时快照）与 [diagnostics.py](./backend/app/services/diagnostics.py)（诊断包 `system_info.json`），便于偶发 `409 ACCOUNT_WRITE_BUSY` 时秒级定位占锁任务与目录。
> 2. **审计复核 2 Blocker + 1 Major 全闭环加固**：
>    - **[Blocker-1] 修复 `mediainfo_sync.py` `read_text`/`write_text` 误替换回归**：恢复 `Path.read_text()` 与 `Path.write_text()` 并补齐真实读写闭环回归断言；
>    - **[Blocker-2] 加固 `auto_unarchive.py` 4 项安全与并发缺陷**：先校验 `ls_dir` 成功且解压产物非空并按目录绑定 `move_files` 成功后才允许清理原包/占位目录（杜绝空目录/失败列目录误删原包）；`concurrent` 并发繁忙引入有界退避重试上限（12 次，每次 3s 退避，彻底消除 100% CPU 死循环占锁）；统一用 `_is_adapter_ok()` 判定 `unarchive`/`ls_dir`/`move_files`/`delete` 返回码（不再把失败字典 `{"code": 1}` 误判为成功）；移除共享实例属性 `self.auto_clean`/`self.auto_clean_zipdir` 消除并发任务串态；
>    - **[Major-1] 加固 `diagnostics` 脱敏、鉴权、流式打包与防双写**：联动 `net_safety.is_secret_key` 与 `crypto.is_encrypted`，补全 `api_hash` / `session_string` / `qywx_am` / `bark_push` / `dd_bot_sign` 及任意 `enc:v1:` Fernet 密文全量脱敏；`GET /api/diagnostics/bundle` 权限升格为 `USER_WRITE` 并改为 64 KiB 分块流式写入临时文件 + `FileResponse` + `BackgroundTask` 自动清理（消除 128 MB 内存峰值）；仅对 root 或 `propagate=False` 的子 logger 挂载诊断 handler，彻底消除日志双写。
> 3. **Batch 2 · 前端 2 个 3,400+ 行巨石组件纯拆薄（零样式/交互变更）**：
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 由 **3,469 行收敛至 162 行**，拆出 `createTask/` 目录下的 `useCreateTaskForm.ts`、`ShareAndAccountSection.vue`、`TmdbAndNamingSection.vue`、`PluginsAndAdvancedSection.vue`、`CreateTaskPickers.vue`；
>    - [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 由 **3,443 行收敛至 216 行**，拆出 `dl302/` 目录下的 `useDl302State.ts`、`Dl302RoutingPanel.vue`、`Dl302QuarkPanel.vue`、`Dl302CasPanel.vue`、`Dl302ReverseProxyPanel.vue`、`Dl302StrmOpsPanel.vue`；
>    - 全部 props / emits / `localStorage` key / 路由查询参数 / 防抖定时器清理 / 提取码隔离与视觉样式 100% 保持不变。

---

## [v2.43.0] - 2026-12-05（TMDB 全季与特别篇绝对集号智能匹配 + 追剧压缩包识别与原生自动云解压 + 诊断模式与一键脱敏诊断包 + 手动整理毛玻璃悬浮重构与多项交互精简，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI **`442`** 路由，新增 4 个 `/api/diagnostics/*` 接口；静默吞错基线进一步降至 **`156/159`**）。
>
> 1. **TMDB 全季与特别篇绝对集号智能匹配（`tmdb_season`）并入手动整理与库内重整**：
>    - 新增 [tmdb_season_matcher.py](./backend/app/services/monitor_organize/tmdb_season_matcher.py)，自动索引 TMDB 全部季（含 `Season 0` 特别篇）剧集列表，综合日期、已有 `SxxExx`、期数、上下集与加更/先导/花絮关键词进行多信号打分（0–1.0，近分差 `< 0.05` 自动标 `needs_confirm` 防误配），统一格式化为 `{show}.S{ss}E{ee}.{date}.{tmdb_title}.{quality}{ext}`；
>    - 全链路接入 [organize_hub.py](./backend/app/api/routes/organize_hub.py)、[manual_organize_ops.py](./backend/app/services/manual_organize_ops.py)、[organize_records.py](./backend/app/services/organize_records.py) 与 [library_repair/service.py](./backend/app/services/library_repair/service.py)，前端 [ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 与 [LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue) 同步展示置信度、匹配依据与待确认徽标。
> 2. **追剧任务压缩包识别 + 原生自动云解压（`zip / rar / 7z`）**：
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 新增独立「自动解压」配置卡（开启自动解压压缩包、解压完成后删除原始压缩包、同时删除解压产生的同名占位目录）并从底部插件选项去重；
>    - [task_share_preview.py](./backend/app/services/task_share_preview.py)、[task_transfer_plan.py](./backend/app/services/task_transfer_plan.py) 与 [drama_executor.py](./backend/app/extensions/runtime/drama_executor.py) 放行根目录与子目录中的 `.zip/.rar/.7z`（修复绑定 TMDB 兜底误丢压缩包的问题）；
>    - [task_executor.py](./backend/app/extensions/runtime/task_executor.py) 与 [auto_unarchive.py](./backend/app/extensions/plugins/auto_unarchive.py) 改为原生阶段幂等执行网盘云解压（原生支持夸克 / UC 网盘 SVIP，其他网盘显式输出 `WARN` 保留原包），单视频产物自动按 TMDB 规则重命名并触发定向 `lsdir` 刷新与 `.strm` 生成。
> 3. **诊断模式 + 一键收集并下载脱敏诊断包（ZIP）+ 清理日志**：
>    - 新增 [diagnostics.py (service)](./backend/app/services/diagnostics.py) 与 [diagnostics.py (routes)](./backend/app/api/routes/diagnostics.py)（`GET /api/diagnostics/status`、`PUT /api/diagnostics/mode`、`GET /api/diagnostics/bundle`、`POST /api/diagnostics/clear-logs`）：开关持久化至 `SystemConfig` 且重启自动恢复，开启后以 16 MB × 4 轮转（64 MB 上界）镜像采集 `DEBUG` 日志并保持终端 `INFO` 防刷屏；一键打包系统信息、近期失败摘要、脱敏配置快照与脱敏日志文件（128 MB 上限，自动打码敏感键与 `Cookie`/`Authorization`/`__pus`/`token`）；
>    - 前端新增 [DiagnosticsSection.vue](./frontend/src/components/business/settings/system/DiagnosticsSection.vue)，接入「设置 → 系统与维护 → 诊断模式」、设置页快捷搜索与命令面板。
> 4. **手动整理悬浮毛玻璃重构 + `cloud:<id>` 选目录修复 + 多处前端精简**：
>    - [ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 重构为悬浮居中统一毛玻璃面板（半透明自然渗透、明暗双主题可读渐变、圆角高光、丝滑展开收起动效、Esc 关闭与手机端全适配），精简目的路径为全宽输入框 + `[选目录]`，并同步在 [file_manager.py](./backend/app/services/file_manager.py) 兼容 `cloud:<id>` → `account:<id>` 彻底修复选目录报错；
>    - [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 顶栏调整为「媒体库与刮削补全」第 1 位、「播放与 302」第 2 位；[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 收敛为 `同步与巡检` + `STRM 开关与配置` 双主组（直叠地址迁移）；[TmdbSection.vue](./frontend/src/components/business/settings/system/TmdbSection.vue) 补齐多套自定义模板管理并统一「追剧任务、监控整理与手动整理共享同步」说明；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 精简命名覆盖为单卡片下拉；[OrganizeRecordsPage.vue](./frontend/src/pages/OrganizeRecordsPage.vue) 移除冗余顶栏按钮；
>    - 补齐 3 项非阻塞审计打磨：`organize_records.py` 本地空目录清理保护嵌套受保护根、`routes/ai_agent.py` 图片下载补 `X-Content-Type-Options: nosniff`、`AgentWorkspace.vue` 为 404 过期图片加失败缓存防重复请求。
>    - 新增回归测试 [test_tmdb_season_matcher.py](./backend/tests/test_tmdb_season_matcher.py)、[test_drama_auto_unarchive.py](./backend/tests/test_drama_auto_unarchive.py) 与 [test_diagnostics.py](./backend/tests/test_diagnostics.py)。

---

## [v2.42.1] - 2026-12-04（线上审计紧急热更：清零 1 Blocker + 4 Major + 3 Minor，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260914_strm_scrape_source_fid`；OpenAPI **`438`** 路由，新增鉴权附件读取接口 `GET /api/ai-agent/sessions/{session_id}/uploads/{filename}`；静默吞错基线保持 **`159/159`**）。
>
> 1. **[Blocker-1] 根治阿里云盘 / 迅雷云盘 OAuth 前置刷新锁自死锁与轮转 Token 丢弃**：
>    - [adapter_credential_store.py](./backend/app/extensions/runtime/adapter_credential_store.py) 维护线程局部已持锁账号集合（`threading.local()`），当本线程已在 `token_refresh_lock_context()` 内持有该 `account_id` 锁时，`persist_adapter_runtime_config()` 直接复用锁且绝不提前释放，彻底消除 `refresh:` vs `cred:` 双重抢锁 2 秒自死锁；
>    - `token_refresh_lock_context()` 在锁竞争超时时标记 `__lock_timeout__` 并由 [aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py) / [xunlei_adapter.py](./backend/app/extensions/adapters/xunlei_adapter.py) 终止并发重复刷新；`xunlei_adapter._token_lock` 升级为 `threading.RLock()` 并保护 `_refresh_access_token()` 全程。
> 2. **[Major-1] 保留 `MonitorFileRecord` 已入库 `applied` 台账并支持回流重置**：
>    - [monitor_organize/scanner.py](./backend/app/services/monitor_organize/scanner.py) 完整扫描后仅驱逐非 `applied` 的消失源记录，避免移库后下轮扫描清空 `applied` 台账击穿按集去重；若历史 `applied` 文件再次回流源目录且 `dest_path != 当前源路径`，自动重置为 `pending` 重新识别整理。
> 3. **[Major-2] 修复手动整理空目录清理双面故障（云盘死代码 + 本地误删授权根）**：
>    - [organize_records.py](./backend/app/services/organize_records.py) 新增 `_collect_cleanup_protected_roots()` 与 `_cleanup_manual_organize_empty_dirs()`，统一将监控源根、账号默认转存/媒体库目录、本地授权根目录与 `target_root` 纳入不可删除边界，严禁删除受保护根自身并确保云盘内部空子目录正常清理。
> 4. **[Major-3] 阻断多账号 `account` 布局 NFO 跨账号串写 + 本地目录校验加固**：
>    - [media_post/nfo.py](./backend/app/services/media_post/nfo.py) `resolve_strm_rel_dir()` 第 3 步一级子目录兜底严格限定 `if not account_seg:`，防止多账号同名剧首次整理串写他号目录；`_safe_local_dir()` 补齐 `validate_local_organize_path()` 纵深校验。
> 5. **[Major-4] AI 助手多模态图片改为受控落盘 + 轻量引用（彻底根治 MySQL 64KB `TEXT` 爆列）**：
>    - [ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py) 将用户上传图片原图落盘至 `data/agent_uploads/<session_id>/<uuid>.<ext>`，`AgentMessage.meta_json` 仅存轻量 `image_refs`（< 1 KB，严格 < 48 KB）；新增会话归属鉴权读取路由 `GET /api/ai-agent/sessions/{session_id}/uploads/{filename}`，联动删除会话清理与 [retention_cleanup.py](./backend/app/services/retention_cleanup.py) 定时保留期回收；前端 [AgentWorkspace.vue](./frontend/src/components/business/agent/AgentWorkspace.vue) 兼容旧 `data:image/` 与新鉴权 Blob 懒加载预览。
> 6. **[Minor-1~3] 细节与回归基线收口**：
>    - [exception_handlers.py](./backend/app/core/exception_handlers.py) & [error_catalog.py](./backend/app/core/error_catalog.py) 全局捕获 `AccountWriteBusyError` 返回 `409 ACCOUNT_WRITE_BUSY`；`task_executor` 与 `library_repair` 在 `account_name` 为空时先解析默认账号真实名称对齐写协调锁键；`organize_records` 写锁源目录去重采样不再截断于前 20 条；`applier.move_companion_sidecars_local` 跳过符号链接；`strm_scrape` 改名迁移 `missing_by_fid` 增加账号前缀隔离；修复 `test_arch_foundation.py` / `test_v2290_ai_agent.py` 2 条过期断言，并新增 [test_v2421_hotfix.py](./backend/tests/test_v2421_hotfix.py) 全覆盖回归。

---

## [v2.42.0] - 2026-12-04（后端四大架构加固支柱 + Agent 快捷抽屉防重叠 + 输出命名风格多套自定义模板/重命名/一键还原默认）

> **数据库迁移**：新增单一 Alembic head `20260914_strm_scrape_source_fid`（为 `strm_scrape_items` 增加可空索引列 `source_fid VARCHAR(128)`，支持完整幂等升降级，SQLite / MySQL 8.0 双库零差异；OpenAPI **`437`** 路由；静默吞错基线进一步收紧至 **`159`**）。
>
> 1. **支柱一：统一账号/目录级写协调锁 + OAuth 刷新锁前置 + 定向缓存刷新遇忙排队不丢弃**：
>    - 新增 [account_write_coordinator.py](./backend/app/services/account_write_coordinator.py) 同账号重叠路径可重入写协调器（不重叠路径允许并发、重叠路径阻塞排队、同线程安全重入），全面接入 `task_executor`（追剧转存）、`monitor_organize/runner`（监控整理）、`organize_records`（手动整理）与 `library_repair`（库内重整）四条写入管线；
>    - [adapter_credential_store.py](./backend/app/extensions/runtime/adapter_credential_store.py) 新增 `token_refresh_lock_context()`，将 `drive_account_token_locks` 锁获取前移至阿里云盘（[aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py)）与迅雷云盘（[xunlei_adapter.py](./backend/app/extensions/adapters/xunlei_adapter.py)）发起上游刷新 HTTP 之前，支持跨进程双重检查复用新 Token；
>    - [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py) 新增 `_pending_targeted_scans` 排队机制与自动出队排空，彻底解决追剧转存后触发的定向目录刷新因全量扫描占用而被直接丢弃的问题。
> 2. **支柱二：NFO 路径全对齐 + Emby 刷库旧/新双路径通知 + 伴随字幕联动与空目录清理**：
>    - [media_post/nfo.py](./backend/app/services/media_post/nfo.py) 与 [media_post/pipeline.py](./backend/app/services/media_post/pipeline.py) 修正 `account` 布局 + 非根 `target_root` 的 STRM 相对路径对齐，本地监控源（`source_type=local`）直接将 NFO 与封面落盘到本地视频同级目录而非误写入 STRM 目录；
>    - 监控整理后处理 `REFRESH`、库内重整 `apply_library_repair` 与手动整理 `organize_records` 统一向 Emby/Plex/飞牛传递**旧源目录 + 新目标目录**双路径，同时清理旧位置残留并扫描新入库媒体；
>    - [monitor_organize/applier.py](./backend/app/services/monitor_organize/applier.py) 新增 `move_companion_sidecars_local()`，并在 `organize_records`（云盘/本地）与 `library_repair` 中联动搬移 `.srt/.ass/.ssa/.sub/.vtt/.sup/.idx` 伴随字幕及统一清理搬空源目录。
> 3. **支柱三：全链路心跳、数据库锁动态续期、优雅停机与库内重整作业持久化**：
>    - 监控整理 [runner.py](./backend/app/services/monitor_organize/runner.py) Stage 1–4 全程心跳 + `renew_task_lock()` 动态续期；`strm_scrape`、`drive_account_lsdir_scan`（全量/定向）、`run_drive_account_probe`、`run_daily_strm_reconcile`、`run_offline_download_poll`、`run_library_health_weekly` 全部接入 `task_heartbeat`；
>    - [library_repair/service.py](./backend/app/services/library_repair/service.py) 将后台异步作业快照持久化至 `SystemConfig`（`library_repair_jobs_state`），重启后自动恢复历史状态并将遗留 `running` 标记为 `interrupted`；
>    - [main.py](./backend/app/main.py) 停机阶段优雅收口 `library_repair`、`dl302_strm`、`sync_task_triggers`、`drive_account_signin_jobs` 全部后台线程池。
> 4. **支柱四：跨表数据一致性 + 消失文件记录驱逐 + `StrmScrapeItem.source_fid` 防改名丢锁**：
>    - [drive_accounts.py](./backend/app/services/drive_accounts.py) 扩展 `count_account_references` 与 `delete_drive_account` 覆盖 `MonitorOrganizeTask` 与 `SyncTask`（`force=True` 联动停用），并同步清理 `StrmSyncState` 与 `DriveAccountTokenLock` 孤儿记录；
>    - [services/tasks.py](./backend/app/services/tasks.py) `delete_task`（含完结自动删除）同步清理 `SubreqRequest`、`DoubanSubscriptionItem`、`MoviePilotSubscription` 中的悬空 `linked_task_id`；
>    - [monitor_organize/scanner.py](./backend/app/services/monitor_organize/scanner.py) 完整无错扫描后自动驱逐源目录已消失的 `MonitorFileRecord`，避免文件回流后被历史 `applied` 记录永久漏扫；
>    - [strm_scrape/scraper.py](./backend/app/services/strm_scrape/scraper.py) 索引 `.strm` 时自动解析并持久化云盘 `source_fid`，文件改名/移动重建 `.strm` 时原地迁移保留手工 `locked` 与 `tmdb_id` 绑定。
> 5. **前端体验修复（Agent 快捷抽屉防重叠 + 输出命名风格多套自定义模板与一键还原）**：
>    - [useAgentDrawer.ts](./frontend/src/composables/useAgentDrawer.ts)、[AgentFloatingDrawer.vue](./frontend/src/components/business/agent/AgentFloatingDrawer.vue) 与 [FloatingAgentMascot.vue](./frontend/src/components/business/agent/FloatingAgentMascot.vue) 新增全局弹窗/抽屉感知与层级互斥：当「编辑追剧任务」等业务抽屉或弹窗打开时悬浮机器人自动隐身避让（z-index 下调至 `z-[45]`），且弹出新业务抽屉或切换路由时自动收起 Agent 快捷抽屉，彻底消除双右侧抽屉重叠遮挡；
>    - 「识别与命名中心 → 2. 输出命名风格」（[TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue)、[system_settings.py](./backend/app/services/system_settings.py)）支持**添加多套自定义命名模板、随时点击切换、原地重命名与删除**（持久化至 `naming-center/advanced`，零新表），并在顶栏与内置卡片新增 **「一键还原默认模板」** / **「还原」** 按钮，误改后可一键恢复系统内置默认模板。

---

## [v2.41.7] - 2026-12-04（彻底移除工作流编排前后端全栈 + 幂等迁移清理 4 张表 + 吞错基线收紧至 160）

> **数据库迁移**：新增单一 Alembic head `20260913_drop_workflows_tables`（幂等清理 `workflow_task_locks`、`workflow_run_steps`、`workflow_runs`、`workflows` 4 张表，支持完整 `downgrade` 重建，SQLite / MySQL 8.0 双库零差异；OpenAPI 精简至 **`437`** 路由）。
>
> 1. **后端工作流引擎全栈移除（0 残余、0 死代码）**：
>    - 删除 `api/routes/workflows.py`、`schemas/workflows.py`、`models/workflow.py`、`models/workflow_lock.py`、`services/workflows/{__init__,engine,modules}.py`；
>    - 清理全仓 12 处旁路引用：`router.py`、`models/__init__.py`、`main.py`（启动恢复与清锁）、`task_scheduler.py`（cron / 追剧钩子 / 僵尸回收）、`overview.py`、`credentials_health.py`、`scheduler_calendar.py`、`operation_logs.py`、`backup_restore.py`、`item_templates.py`、`api/routes/templates.py`、`notifications/sender.py` 及 `ai_agent/tools.py`（移除 `list_workflows` / `run_workflow_now` 2 个冗余工具）；
>    - 静默吞错基线随删减同步收紧：`174` → **`160`**（减少 14 处）。
> 2. **前端残余引用彻底清零**：
>    - 更新 [OnboardingTour.vue](./frontend/src/components/onboarding/OnboardingTour.vue) 新手引导步骤指向「整理 → 监控与整理目录」与「网盘 → STRM 同步」；同步清理 `opsCenter.ts`、`ItemTemplatesSection.vue` 与 OpenAPI 类型 `api.gen.ts`（`437 paths`）。

---

## [v2.41.6] - 2026-12-04（下线「工作流编排」前端入口 +「监控与整理目录」移入顶栏「整理」+「分类规则」置入「系统设置」首位，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI **`448`** 路由；后端 `workflows` 历史数据表零破坏兼容）。
>
> 1. **顶栏「整理」与侧栏/移动端导航重构（仍保持 3/3/3/3 极简结构）**：
>    - 下线前端「工作流编排」页面与入口（删除 `WorkflowsPage.vue`、`api/workflows.ts`，移除导航、快捷命令与旧文档引导，`/workflows` 旧书签自动重定向至 `/organize/directories`）；
>    - 新建独立页面 [OrganizeDirectoriesPage.vue](./frontend/src/pages/OrganizeDirectoriesPage.vue)（`/organize/directories`），将原「系统设置 → 目录与监控」整体移入顶栏 **「整理 → 监控与整理目录」**（Header、Sidebar、MobileNav、`CommandPalette`、`HeaderShortcutsPopover`、`OrganizeRecordsPage` 全链路同步更新）。
> 2. **「系统设置」首位升级为「分类规则」**：
>    - [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 原「目录与监控」第 1 个 Tab 位置改为直接展示 **「分类规则」**（`section=category_rules`，直接渲染 `CategoryRulesSection.vue`，不再藏在弹窗里）；
>    - [MonitorTasksSettingsSection.vue](./frontend/src/components/business/settings/system/MonitorTasksSettingsSection.vue) 移除重复的内嵌「分类规则」弹窗，改为一键直达 `/settings?section=category_rules`；旧书签 `/settings?section=monitor_tasks` 自动分流平滑跳转（`sub=rules` → `/settings?section=category_rules`，其余 → `/organize/directories`）。

---

## [v2.41.5] - 2026-12-04（STRM 必选总开关引导与跨页联动提醒 + 追剧卡片左下角执行日志弹窗 + 综艺槽位进度条优化 + 追剧命名入口彻底合为单一选项，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI **`448`** 路由，新增 `GET /api/tasks/{task_id}/executions`）。
>
> 1. **STRM 必选总开关醒目引导与跨页联动提醒**：
>    - [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 将「设置与地址迁移」重命名为 **「STRM 开关与配置」**（未开启时带 `未开启` 徽标且自动默认落在该 Tab），顶部「生成状态」瓷砖可点击直达、「开启生成 STRM」加注 `必选项` 高亮，并新增 **「未开启 STRM」顶部醒目横幅 +「一键开启 STRM」按钮**（自动补齐前缀 URL 并保存）；
>    - [DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue) 与 [MonitorTasksSettingsSection.vue](./frontend/src/components/business/settings/system/MonitorTasksSettingsSection.vue) 新增跨页联动提醒：当全局 `strm_enabled === false` 时提示「仅配置目录不会自动生成 `.strm`，请前往开启 STRM 总开关」。
> 2. **追剧任务左下角「追剧执行日志」明细弹窗（卡片与列表双视图同步支持）**：
>    - 后端新增 `GET /api/tasks/{task_id}/executions`（[tasks.py](./backend/app/api/routes/tasks.py)、[services/tasks.py](./backend/app/services/tasks.py)），联动既有 `/api/infra/task-executions/{id}/files` 与 `/logs`；
>    - 前端新增 [TaskExecutionLogDialog.vue](./frontend/src/components/business/drama/TaskExecutionLogDialog.vue)，将 [TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue) 与 [TaskListRow.vue](./frontend/src/components/business/drama/TaskListRow.vue) 左下角执行状态改造为可点击 `日志` 按钮，点开即可查看最近 20 次执行时间线、直白跳过/失败原因、逐文件转存明细（筛选全部/已转存/跳过/失败）与分阶段步骤日志（仅看警告/错误 + 一键复制）。
> 3. **综艺日期/槽位进度条人性化展示**：
>    - [TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue) 与 [TaskListRow.vue](./frontend/src/components/business/drama/TaskListRow.vue) 的 `formatEpisode()` 自动识别 `MMDDXX` 综艺槽位编码（如 `120440` → `S01 · 12-04期`）与 `YYYYMMDD` 日期编码（如 `20261204` → `2026-12-04`），消除 `S01E120440 → S01E14` 的突兀视觉混排。
> 4. **追剧弹窗彻底合并为唯一「命名方式」单入口**：
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 彻底收敛两套并排的「命名与过滤预设」和「🎭 综艺命名策略」以及裸露的「忽略扩展名」勾选框，合并为唯一主下拉框「命名方式」（`跟随全站默认` / `🎭 单独自定义综艺命名策略` / 画质多版本 / 仅过滤广告 / `自定义正则改名（高级）`），按需展开且 100% 兼容已有任务回显。

---

## [v2.41.4] - 2026-12-04（P0 稳定性/防误删全闭环 + 移动云盘 60 秒假卡死根治 + 通知全链路与每日订阅日报 + 特别篇 Season 00 反查 TMDB + 追剧命名去冲突与预览对齐 + 19 处前端说明补齐，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI **`447`** 路由，新增 `POST /api/notifications/templates/reset`、`POST /api/notifications/daily-digest/send`）。
>
> 1. **P0 稳定性：`OperationLog.detail_json` 结构化防截断 + 移动云盘 60 秒假卡死根治 + 后台短事务加固**：
>    - [operation_logs.py](./backend/app/services/operation_logs.py) 废除 `[:65535]` 字符串暴力截取，改为按 `items/records/moves` 二分结构化裁剪（严格 `<= 60000` UTF-8 字节且 100% 合法 JSON）并提供 `safe_load_detail_json()`；[library_repair/service.py](./backend/app/services/library_repair/service.py) 预览仅持久化非 `same` 变更项并全面切换安全解析，根治库内重整/大批量回滚 `JSONDecodeError` 500（补登错误码 `LIBRARY_REPAIR_PLAN_CORRUPTED` / `LIBRARY_REPAIR_LOG_CORRUPTED`）；
>    - [cloud139_adapter.py](./backend/app/extensions/adapters/cloud139_adapter.py) 将 `snapshot_dest_dir_items` 移回 `_share_kd_post` 提交转存**之前**（与其余 8 个网盘对齐），彻底消除移动云盘秒传被当成旧文件空等 60 秒与丢失 `saved_fids`；[task_stream_runner.py](./backend/app/services/task_stream_runner.py) SSE 执行流新增 10 秒静默可见心跳进度行；
>    - [strm_scrape/scraper.py](./backend/app/services/strm_scrape/scraper.py) 切换逐条短事务 `db.commit()`，[tmdb_cache.py](./backend/app/services/tmdb_cache.py) 刷新锁读写接入 `with_db_retry`，消除后台刮削与自动搜源并发触发的 `database is locked`。
> 2. **P0 防误删与云盘写盘链路加固**：
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) 自动重建 STRM 补齐跨账号与空缓存孤儿保护（单账号探测异常或缓存重建空窗绝不误删他账 `.strm` 及已刮削 NFO/海报），并新增 `skip_async_nfo_backfill` 参数在 [media_post/pipeline.py](./backend/app/services/media_post/pipeline.py) 紧跟 `nfo` 步时隔离异步回填防双线程抢写；
>    - [monitor_organize/applier.py](./backend/app/services/monitor_organize/applier.py) 前置 `supports_move` 校验到 `replace` 删旧之前、校验 `_delete_fids`/`rename` 返回码、兼容 `fid/fs_id/file_id/id` 并在改名后移动失败时 best-effort 回滚原名；[organize_records.py](./backend/app/services/organize_records.py) 与 [manual_organize_ops.py](./backend/app/services/manual_organize_ops.py) 修复 `_expand_cloud_dir_live` 正确解包网盘字典响应、从 `_LOCAL_SOURCE_TYPES` 剔除云盘离线源 `"offline"`、补齐手动整理与回滚 `supports_move`/返回码校验；[media_sync_hooks.py](./backend/app/services/media_sync_hooks.py) 云端变动后先定向回刷 `lsdir_cache` 再重建 STRM；
>    - [monitor_organize_scheduler.py](./backend/app/extensions/runtime/monitor_organize_scheduler.py) 消除定时周期双倍全扫击穿 `settle_scans` 并接入全局暂停调度检查；[workflows/engine.py](./backend/app/services/workflows/engine.py) 僵尸回收结合 `task_heartbeat` 活跃态判定且回收前先发 `stop_ev.set()`（默认阈值升至 1800s 防 660s 长步骤被误杀摘锁）；
>    - 网盘适配器与扫描顺手补齐：夸克 `move_files` 分批 + 轮询 `query_task`、百度 `ls_dir` 分页突破 200 条硬截断、阿里 `delete` 校验 batch `responses` 状态、本地扫描补 `BDMV/VIDEO_TS` 原盘保护、`AdapterFactory.clear_cache` 按账号精准失效并接入账号删改与调度重载。
> 3. **通知全链路闭环 + 「每日订阅与入库汇总日报」**：
>    - 修复 [task_stream_runner.py](./backend/app/services/task_stream_runner.py) 手动点「运行一次」写死 `notify_in_stream=False` 导致漏发 `drama_saved` 富文本通知，并标明「落转存目录待监控入库 / 直达媒体库」状态；
>    - 正式接通 `sub_added`（[routes/tasks.py](./backend/app/api/routes/tasks.py) + [task_notify.py](./backend/app/services/notifications/task_notify.py)）与 `sub_completed`（[drama_update_progress.py](./backend/app/services/drama_update_progress.py)）；
>    - [notifications/sender.py](./backend/app/services/notifications/sender.py) 自动平滑升级存量旧版未改动默认精简模板（保留自定义模板与开关）、统一走 `get_runtime_notification_config(db)` 并在运行日志落盘成功/失败渠道明细；
>    - 新增 [notifications/daily_digest.py](./backend/app/services/notifications/daily_digest.py)、「每日订阅与入库汇总日报」定时任务（默认每晚 `21:30`，支持改时/开关/立即推送）及 [NotifyAndChannelsSection.vue](./frontend/src/components/business/settings/system/NotifyAndChannelsSection.vue) 一键恢复新版富文本模板与日报配置卡片。
> 4. **特别篇 `Season 00` 反查 TMDB + 追剧命名去冲突与预览对齐 + 19 处前端小字体说明补齐**：
>    - [identify.py](./backend/app/services/monitor_organize/identify.py) 新增 `match_tmdb_special_episode()` 三级反查缓存中的 TMDB Season 0 官方剧集表（播出日期精确 → 子标题高相似度 ≥ 0.72 → 未收录避冲突顺延）；
>    - [task_browse.py](./backend/app/schemas/task_browse.py) 与 [task_share_preview.py](./backend/app/services/task_share_preview.py) 支持接收单任务覆写的 `variety_episode_mode` / `variety_extra_policy`；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 收敛老版 `$VARIETY_SLOT` 入口并在上方选定自定义正则时明确提示折叠下方综艺策略，[SharePreviewDialog.vue](./frontend/src/components/business/drama/SharePreviewDialog.vue) 透传单任务综艺策略并补齐未绑 TMDB 预览原名提示；
>    - 全站统一补齐 19 处子标签页与功能卡片小字体用途说明（追剧日历、全局调度、115 离线与磁力订阅、TMDB 榜单与 MoviePilot 订阅、网盘自动探测、识别与命名中心、CAS/反代场景提示、媒体库体检与外部媒体库、Telegram Bot/MTProto 监控、系统告警事件、插件扩展与市场、分享/TMDB 缓存及中文化表头、播放统计/质量与依赖连通性探针）。

---

## [v2.41.3] - 2026-12-04（P0 监控整理 SQLite 写锁根治 + 网盘账号独立默认转存/媒体库目录 + 追剧提取码隔离与双胶囊路径推荐 + AI 助手多模态上传图片与全屏快速定位条修复 + 片名纠正防填反与前端减法，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `445` 路由；`AgentChatIn` 增量可选字段 `images`）。
>
> 1. **P0 稳定性：根治批量追更/监控整理触发全站 `503 DB_BUSY` 无法登录**：
>    - [monitor_organize/runner.py](./backend/app/services/monitor_organize/runner.py) 全面切换为短事务提交，绝不持 SQLite 写锁做网络 I/O 或 `sleep`：创建 `run` 与任务锁行后、扫描落盘后、生成 `plan_items` 后、Stage 3 每处理完单个文件后、以及结束释放锁发通知前均立即 `db.commit()`，将写锁持有时间从 2 分钟压缩至 `< 5ms`；
>    - [organize_records.py](./backend/app/services/organize_records.py) 在手动整理沉淀片名规则后与清理目录缓存后立即 `db.commit()`；
>    - [routes/auth.py](./backend/app/api/routes/auth.py) `/api/auth/login` 与 `/api/auth/refresh` 写库接入 `with_db_retry` 短退避保护并隔离临时 `Response` 避免重试重复下发 `Set-Cookie`。
> 2. **架构解耦：网盘账号独立配置「默认转存目录」与「默认媒体库根目录」（零 DB 迁移）**：
>    - [drive_accounts.py](./backend/app/services/drive_accounts.py)、[adapter_registry.py](./backend/app/extensions/runtime/adapter_registry.py) 与 [DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 新增账号级 `default_transfer_dir` 与 `default_library_root`（支持零风控目录树点选、修改不触发 `lsdir_cache` 重建、拦截 Windows 本地盘符）；
>    - 全站三处统一消费：[manual_organize_ops.py](./backend/app/services/manual_organize_ops.py) 手动整理目标库下拉优先读取账号自身默认目录（彻底解除未配监控任务时的空预设依赖）、追剧弹窗推荐路径优先读取、新建监控目录卡选账号自动预填源/目标目录。
> 3. **追剧任务弹窗：修复提取码全局串台、推荐目录套娃叠加与切任务残留状态**：
>    - [SharePreviewDialog.vue](./frontend/src/components/business/drama/SharePreviewDialog.vue) 打开/关闭/切换链接时强制清空提取码与脏标记，仅当前链接手填提取码且预览成功才回写 `?pwd=`；
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 废除抄历史任务众数避免旧剧套娃与路径摇摆，改为透明双胶囊推荐——默认首选 **`📥 落转存目录`**（账号默认转存目录 → 同账号监控源），备选 **`🎬 直达媒体库`**（账号默认媒体库 → 监控目标库 + 分类规则），支持一键切换并记住偏好；开关与切换任务彻底清理防抖定时器与临时状态。
> 4. **AI 助手多模态上传图片 + 修复全屏聊天页快速定位条与输入框越界**：
>    - [AgentWorkspace.vue](./frontend/src/components/business/agent/AgentWorkspace.vue)、[routes/ai_agent.py](./backend/app/api/routes/ai_agent.py)、[runtime.py](./backend/app/services/ai_agent/runtime.py) 与 [ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py) 全面支持上传按钮 / `Ctrl+V` 粘贴截图 / 拖拽图片（最多 3 张、客户端自动压缩、气泡缩略图灯箱放大），后端严格白名单 MIME（`png/jpg/webp/gif`）与 ≤ 4 MB 校验，打通 OpenAI `/chat/completions`、`/responses` 与 Anthropic `/messages` 三协议多模态转换，支持共享 `vision_model` 自动路由，历史轮次不重复传旧图 base64 防 Token 暴涨；
>    - 修复 [AgentPage.vue](./frontend/src/pages/AgentPage.vue) 与 `AgentWorkspace.vue` `mode="page"` 弹性高度冲突，聊天区内部独立滚动、底部输入框常驻视口底部、右侧快速定位滑条与一键回顶/到底按钮在全屏页恢复正常。
> 5. **片名纠正防填反体验与站内文档补齐 + 前端减法**：
>    - [IdentifyWordsSection.vue](./frontend/src/components/business/settings/system/IdentifyWordsSection.vue) 为 5 种规则补齐明确中文双栏标签、箭头流向、留空防填反提示、可折叠「5 种规则怎么选」速查表及 `直绑 TMDB` 内嵌「搜片」弹窗；[DocsPage.vue](./frontend/src/pages/DocsPage.vue) 补齐片名纠正与目录浏览一键整理/刮削/回滚图文操作说明；
>    - 移除前端低频冗余的「任务模板 / 另存为模板」与「底层监控源管理（高级维护）」入口（保留左侧「工作流编排」及后端 `/api/templates`、`monitor_sources` 表与接口 100% 向后兼容）。

---

## [v2.41.2] - 2026-12-04（手动整理目的路径严格同账号隔离 + 云盘防误填本地路径护栏热更，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `445` 路由零变更）。
>
> 1. **严格同账号目标库预设隔离**：[ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 移除当前云盘账号未配目标库时回退展示其他云盘目标库的兜底逻辑，杜绝跨账号路径串台与误建幽灵目录；修复目标路径留空时下拉显示「自定义路径」而非「自动（原地）」的小问题；目录树「选目录」打开无效路径时自动回落至当前存储源根目录；
> 2. **云盘防误填本地/宿主机路径护栏**：前端在云盘整理下检测到 `/vol*`、`/mnt`、`/media/strm`、`C:\` 等疑似本地路径时立即弹出醒目防呆提醒与「改选云盘目录」快捷按钮；后端 [organize_records.py](./backend/app/services/organize_records.py) 对云盘目的路径填写 Windows 盘符直接返回 `400 VALIDATION_ERROR`，并对疑似宿主机路径在预览结果中返回 `warnings`。

---

## [v2.41.1] - 2026-12-04（MP v2 风格文件夹一键整理与手动刮削 + 手动整理可视化选目录/模板与综艺覆写 + 文件管理精简 2 Tab 与云盘/本地双端回滚进度条 + 综艺重整/重编 4 项修复 + 通知模板手机端修复 + 4 项审计 Minor 闭环，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `445` 路由；`swallow_baseline.json` 保持 `174/174` 新增 `0`）。
>
> **一、MP v2 风格「目录浏览与整理」全面升级 + 文件管理精简 2 Tab（云盘 + 本地双端统一）**：
> 1. **手动整理 · 目标根目录可视化选择 + 本次命名模板/综艺覆写**：新增 [manual_organize_ops.py](./backend/app/services/manual_organize_ops.py) 与 `GET /api/organize-hub/manual-organize/options`，[ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue) 升级「目的路径」为 **自动（原地）+ 已配置目标库下拉速选 + 内嵌零风控可视化目录树选择器 + 手动微调**；支持按次覆写输出命名模板（`跟随全局` / `标准简洁` / `MP 自动多版本` / `$魔法正则` / `临时自定义`）、综艺编集模式（`date_seq` 按发布时间顺序 / `slot` Emby 槽位 / `keep_name` 仅移目录保留原名 + 加更/先导去向）、`最小文件大小 (MB)`、`按类型分类`、`按类别自动分类（自动去套娃）` 与 `整理后自动刮削`；
> 2. **文件夹一键「整理」+ 一键「手动刮削」**：[FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue) 放开文件夹行与底部多选栏的 `整理` / `刮削` 操作；文件夹整理自动递归收集目录内视频（云盘优先读 `lsdir_cache` 零风控 + 有界回退，本地安全 `os.walk`）；新增 [ManualScrapeDialog.vue](./frontend/src/components/business/organize/ManualScrapeDialog.vue) 与 `POST /api/organize-hub/manual-scrape`，支持选类型、搜 TMDB 强绑定与覆盖开关，一键刮削云盘 STRM / 本地 STRM / 本地实盘视频文件夹；
> 3. **文件管理顶栏减法（3 Tab → 2 Tab）+ 云盘/本地双端异步进度与回滚**：移除独立的 `批量重整 / 综艺重编` 顶部大 Tab（收敛为 `目录浏览与整理` | `整理冗余区`，旧路由 `/library-repair` 与 `?tab=repair` 平滑落回 `目录浏览与整理`，后端 `/api/library-repair/*` 与 AI 工具保持 100% 兼容）；新增 `/api/organize-hub/manual-organize/state|jobs/{id}|cancel|batches|{id}/rollback`，大目录整理自动切入顶部 `LongJobProgressBar` 支持实时进度与「安全停止」（云盘 + 本地双端支持），右上角新增轻量 `整理历史 / 回滚` 抽屉支持云盘、本地及旧版 `library_repair` 批次一键回滚与防重回滚。
>
> **二、综艺「库内重整」与「存量综艺重编号」4 项实机痛点修复**：
> - [library_repair/service.py](./backend/app/services/library_repair/service.py) 解除 `include_variety + do_rename` 禁改名限制，新增 `date_seq` / `slot` / `keep_name` 与先导片防 `S00E131` 异常归季；`_dedup_category_against_root` 消除 `/影视/综艺/电视剧/综艺/` 双重套娃；自定义 `target_dir` 在 `do_rename=True` 时自动补全 `Season XX`；
> - [renumber.py](./backend/app/services/monitor_organize/renumber.py)、[episode_seq.py](./backend/app/services/monitor_organize/episode_seq.py) 与 [identify.py](./backend/app/services/monitor_organize/identify.py) 原生兼容无 `SxxExx` 原始日期/期号散文件，新增 `date_seq` 策略并补齐 `还有加更` / `超前彩蛋` / `先导片上/下` 识别，同步接入 [organize_library.py](./backend/app/services/ai_agent/tool_groups/organize_library.py) 与前端控件。
>
> **三、手机端布局修复与 `v2.41.0` 审计 4 项 Minor 全部闭环**：
> - **手机端适配**：[NotifyAndChannelsSection.vue](./frontend/src/components/business/settings/system/NotifyAndChannelsSection.vue) 为模板/告警 CSS Grid 卡片补齐 `min-w-0 overflow-hidden` 与左列 `flex-1`，彻底消除长模板标题撑爆手机视口与横向滚动条，顶部 3 分段条改单行横向紧凑排布，夜间免打扰改 `2×2` 手机布局；
> - **4 项安全与边界 Minor**：[custom_plugins.py](./backend/app/services/custom_plugins.py) 将 `urllib` 白名单收窄为仅放行 `urllib.parse`（禁止 `urllib.request`）；[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 修正缓存 `size=0` + 开启洗码时的上传体积计算；[cloud139_upload.py](./backend/app/services/cloud139_upload.py) 与 [net_safety.py](./backend/app/core/net_safety.py) 加强 `Bearer/Basic` 与 `/hcy/file/create` 报错体脱敏并准确回传覆盖改名结果；[error_catalog.py](./backend/app/core/error_catalog.py) 为 `SYNC_BACKEND_UNAVAILABLE` 补齐 `移动云盘（cloud139）` 提示并登记 4 项新增手动整理/回滚错误码。
>
> **四、验证基线**：新增 [test_v2411_variety_repair_renumber.py](./backend/tests/test_v2411_variety_repair_renumber.py) 与 [test_v2411_manual_organize_and_minors.py](./backend/tests/test_v2411_manual_organize_and_minors.py)，4 套定向 pytest `25/25` 通过，5 道静态门禁全绿（`SWALLOW 174/174 new=0`、`CROSS_MODULE 0 issues`、`ARCH_BOUNDS 0/0/0/0`、`ERROR_CATALOG 0 missing`、`F823 OK`），`corepack pnpm build` 0 报错。

---

## [v2.41.0] - 2026-12-04（安全审计 4 Blocker + 6 Major 全面闭环 + 移动 139 原生流式上传器 + 跨盘同步互通矩阵/OpenList 收拢/防呆 + 顶栏图标精简，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `438` 路由零破坏；`swallow_baseline.json` 由 `218` 永久下锁至 `174`）。
>
> **一、安全与核心缺陷全面闭环（`v2.40.1` 审计 4 Blocker + 6 Major 清零）**：
> 1. **[Blocker-1] AI 生插件禁主进程执行 + AST 模块白名单**：[custom_plugins.py](./backend/app/services/custom_plugins.py) 将 `_scan_ast_security()` 改为严格允许导入白名单，明确禁止 `app.*`/`builtins`/`os`/`sys`/`asyncio`/`posix`/`nt`/`shutil`/`pathlib`，拦截全部双下划线属性、危险反射内建（`__builtins__`/`__import__`/`getattr`/`setattr`/`delattr`/`vars`/`globals`/`locals`/`open`/`type`）与无退出条件死循环；[plugin_hub.py](./backend/app/services/plugin_hub.py) `_sandbox_dry_run_code()` 改为纯静态 AST 结构与安全预检，严禁在主 FastAPI 进程自动执行未审 LLM 源码；
> 2. **[Blocker-2] 插件市场防 SSRF / OOM / 低权越权**：[routes/plugins.py](./backend/app/api/routes/plugins.py) 将 `POST /api/plugins/market/preview` 升级为 `PLUGIN_WRITE` + 超管校验 + 频控；[plugin_hub.py](./backend/app/services/plugin_hub.py) 封装 `_safe_fetch_text()`（`allow_redirects=False` 手动最多跟 3 跳并逐跳复验 `validate_outbound_url(..., allow_private_networks=False, allow_loopback=False, resolve_dns=True)`、`stream=True` 硬限体积、`UnicodeDecodeError` 转 400 `PLUGIN_INVALID_ENCODING`、读配置后释放只读会话不跨长外网 I/O）；
> 3. **[Blocker-3] 四层媒体异步同步修复 + 事务后置**：[media_sync_hooks.py](./backend/app/services/media_sync_hooks.py) 修正 `max_concurrency=1` 并从 dict 快照提取 `job_id`、改用 `session_scope(bind=bind, auto_commit=False)`、提交异常记 warning 并返回 `ok=False`（消除生产 100% 死代码伪绿）；[routes/organize_hub.py](./backend/app/api/routes/organize_hub.py) 将全部 `sync_after_storage_mutation()` 移至 `db.commit()` 之后触发；
> 4. **[Blocker-4] 三档删剧与 Emby 删除 Webhook 防跨作品/全库误删**：[organize_records.py](./backend/app/services/organize_records.py) `_find_matching_strm_files()` 改为多级相对路径后缀（`Season xx` 目录强制 ≥3 段 `作品/季/文件`）与 `.strm` 解码 URL 精确核对，严禁凭裸 `stem` 误删其他作品；[emby_webhook.py](./backend/app/services/emby_webhook.py) 优先按 `Item.Path` 映射与多级后缀定位 `.strm`，命中 >1 条 `.strm` 或跨账号命中 >1 条网盘目录一律触发歧义保护安全跳过，并彻底废除 `LIKE %stem%` 宽泛清表；
> 5. **[Major-1] 全 8 网盘视频头嗅探与 AI 看图识片修复 + CLI/ffmpeg 安全**：[routes/monitor_organize.py](./backend/app/api/routes/monitor_organize.py) 通过 `source.account_name` 查 `DriveAccount` 传入真实 `account_id`/`drive_type` 并复验本地白名单；[media_probe.py](./backend/app/services/monitor_organize/media_probe.py) 改读 `DirectLink.upstream_headers`、`mkvinfo`/`exiftool` 补 `--`、`ffmpeg` 强制 `-protocol_whitelist`（远端 `http,https,tcp,tls,crypto` / 本地 `file`）、Range 拉头逐跳 SSRF 校验与异常脱敏；
> 6. **[Major-2] 删盘真实计数 + 审计留痕 + 本地安全边界**：[file_manager.py](./backend/app/services/file_manager.py) 与 [organize_records.py](./backend/app/services/organize_records.py) 改读 `trashed_count`（彻底杜绝 `or len(paths)` 伪绿）、按 `source_id` 隔离删台账、单层刷新消失目录递归清子孙缓存、LIKE 通配符转义、`_LAST_CLOUD_SEARCH_AT` 加锁上限、本地 rename 拦截 `root` 与覆盖、本地 delete 软链仅 `unlink` 不穿透 `rmtree`；[routes/organize_hub.py](./backend/app/api/routes/organize_hub.py) 修正 `user.user.username` 并为全部写/删路由补齐 `audit.write_audit_log()`；
> 7. **[Major-3~6] 通知模板 / 8097 反代 / 跨账号台账 / 同步删源防自毁**：[notifications/sender.py](./backend/app/services/notifications/sender.py) 废除 `str.format()` 改为纯正则字面量替换彻底堵死属性遍历与超宽填充 DoS；[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 抽出 `resolve_effective_quark_quality` / `is_streaming_direct_link` 同步至 [dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py)；[library_episode_dedup.py](./backend/app/services/library_episode_dedup.py) 补 `ORDER BY id DESC` 且 [emby_drift.py](./backend/app/services/emby_drift.py) 保护跨账号已入库台账；[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 与 [sync_executor.py](./backend/app/extensions/runtime/sync_executor.py) 增加同账号同路径删源防自毁护栏、核验 `trashed_count > 0` 并对不支持的 `force_wash_md5` 明确日志提示。
>
> **二、跨盘/本地同步方案 B：移动 139 原生流式上传器 + 互通矩阵 + OpenList 收拢 + 防呆（第 19 项）**：
> 1. **移动 139 原生流式上传器**：新增 [cloud139_upload.py](./backend/app/services/cloud139_upload.py)（严格对齐 OpenList `139` `personal_new` 协议：`/hcy/file/create` 分片规划 `<=30 GiB` 100 MiB / `>30 GiB` 512 MiB 与秒传判定 → `SpooledTemporaryFile` 有界内存流式 `PUT` + 403 `RequestExpired` 自动 `/hcy/file/getUploadUrl` 续签 + 实时进度/取消 → `/hcy/file/complete` 合并），在 [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 与 [library_migrate.py](./backend/app/services/library_migrate.py) 全面开放 `115 / 夸克 / UC / 天翼 / 光鸭 → 移动 139` 免 OpenList 原生直传（支持删源 / `.iso` 假后缀 / 强制洗码）；[sync_tasks.py](./backend/app/services/sync_tasks.py) 与执行器对 `local ↔ netdisk` 返回清晰 `400 SYNC_BACKEND_UNAVAILABLE`；
> 2. **互通支持矩阵 + OpenList 配置收拢 + 抽屉防呆**：[SyncPage.vue](./frontend/src/pages/SyncPage.vue) 新增可折叠「谁和谁能同步 · 互通支持矩阵」白卡与右上角带状态圆点的 `OpenList 配置` 弹窗；[NetworkAndConnectionsSection.vue](./frontend/src/components/business/settings/system/NetworkAndConnectionsSection.vue) 与 [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 移除孤立 OpenList 面板并平滑重定向至 `/sync?openlist=1`；[CreateSyncSheet.vue](./frontend/src/components/business/sync/CreateSyncSheet.vue) 默认改为 `netdisk → netdisk` 并提供实时组合防呆提示与一键配置 OpenList 入口。
>
> **三、顶栏图标冲突精简 & 系统设置全宽 12 栅格分栏合理化**：
> - [Header.vue](./frontend/src/components/layout/Header.vue) 移除独立的 `⌘ ⌘K` 按钮（保留全站 `Ctrl+K` / `⌘K` 快捷键），在 [HeaderShortcutsPopover.vue](./frontend/src/components/layout/HeaderShortcutsPopover.vue) 底部内置「`⌘K 搜索全部功能与设置 →`」，顶栏右侧收敛为极简 4 项；
> - **系统设置全宽合理分栏**：彻底清理 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue)、[ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue)、[TmdbSection.vue](./frontend/src/components/business/settings/system/TmdbSection.vue)、[AiConfigSection.vue](./frontend/src/components/business/monitor/AiConfigSection.vue)、[OutboundProxySection.vue](./frontend/src/components/business/settings/system/OutboundProxySection.vue)、[LoginBackgroundSection.vue](./frontend/src/components/business/settings/system/LoginBackgroundSection.vue) 与 [MagicRegexSection.vue](./frontend/src/components/business/settings/system/MagicRegexSection.vue) 遗留的窄居中列（`max-w-3xl`/`4xl`/`5xl`），全面升级为 `1440px` 全宽 12 栅格 / 双列平衡分布；其中「播放与 302」重构为统一顶栏 + 4 分区（`302 路由与加速` 左 7 网盘开关与播放加速 + 右 5 多账号选路与 Token 健康表、`夸克转码策略` 左 7 播放模式 + 右 5 取链与传输、`CAS 秒传 [进阶]` 全宽 3 列、`播放器反代 [进阶]` 左 7 目标 + 右 5 全局 CIDR），大幅压缩垂直滚动并彻底消除底部进阶引擎不可见与宽屏大留白。
>
> **四、验证基线**：新增 [test_v2410_security_and_cloud139.py](./backend/tests/test_v2410_security_and_cloud139.py) 全覆盖 4 Blocker + 6 Major + 移动 139 分片/流式洗码/续签与端点防呆；10 套定向 pytest 全部 `68/68` 通过，5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK baseline=174 current=174 new=0`、`CROSS_MODULE_CALLS_OK issues=0`、`ARCHITECTURE_BOUNDS_OK totals=0`、`ERROR_CATALOG_OK missing=0`、`F823_F821_STATIC_CHECK_OK`），`corepack pnpm build` 0 报错。

---

## [v2.40.2] - 2026-12-04（修复设置页「进阶引擎（CAS 秒传 / 播放器反代）」展开位置错位导致不可见的 Bug，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `438` 路由零变更）。
>
> 1. **修复「播放与 302 策略 → 进阶引擎（CAS 秒传 / 播放器反代）」展开看不见内容**：[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 原将 `CAS 管理` 与 `反代设置` 两个面板排在 `302 设置与播放加速` 区块上方，导致滚动到底部点击折叠面板后内容在屏幕上方 1000px 处展开、底部看起来空白；现移至「进阶引擎」折叠栏正下方并限定仅在 `dl302` 子 Tab 激活时显示（切到「播放质量 / 播放遥测」时自动收起不串页）。

---

## [v2.40.1] - 2026-12-04（跨盘同步弹窗结构化运行摘要条 + 片名纠正左侧白卡边框 + 首页自定义按钮暖金激活态与层级修复 + 顶栏移除冗余日志图标，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI `438` 路由零变更）。
>
> 1. **跨盘同步弹窗结构化运行摘要条**：[SyncLogDialog.vue](./frontend/src/components/business/sync/SyncLogDialog.vue) 与 [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 补齐实时/历史运行摘要信息条，展示**本次耗时（运行中每秒更新）、已传体积 / 总量、平均吞吐（MB/s）、已删源文件数、失败原因 Top 3 归因胶囊（点击直筛失败文件）及一键复制失败清单**；
> 2. **片名纠正左侧分类栏白卡边框**：[IdentifyWordsSection.vue](./frontend/src/components/business/settings/system/IdentifyWordsSection.vue) 左侧分类栏补齐 `glass-panel` 圆角白卡容器与边框层次，与上下卡片保持视觉统一；
> 3. **首页自定义仪表盘悬浮按钮配色与层级修复**：[HomePage.vue](./frontend/src/pages/HomePage.vue) 将右下角展开态按钮由浅色主题纯黑 `--primary` 改为暖金渐变（`from-amber-500 to-orange-500`），悬浮提示胶囊同步改为通透白卡样式，且面板展开时 `z-[60]` 置于悬浮 AI 小机器人之上避免遮挡标题；
> 4. **精简顶栏冗余日志图标**：[Header.vue](./frontend/src/components/layout/Header.vue) 移除顶栏重复的独立日志图标（`快捷捷径` 2×4 浮层已内置「运行日志」入口）。

---

## [v2.40.0] - 2026-12-04（四层媒体双向同步与 Emby 漂移自愈 + 多账号优先队列/AI 兜底/139 提取码回写/TMDB 自动路径 + 卡片化扩展中心与 AI 一句话生成插件 + 跨盘同步删源/假后缀/强制洗码/历史报告与一键重试失败 + 顶栏捷径与可拖拽悬浮 AI 小机器人 + 设置页 A+B 存储与白卡视觉强化，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；OpenAPI 由 `432` 增至 **`438`** 路由，零破坏既有路由）。
>
> **一、四层媒体双向同步（网盘 / `lsdir_cache` / 本地 STRM / Emby）与漂移自愈（第 16 项）**：
> 1. 新增 [media_sync_hooks.py](./backend/app/services/media_sync_hooks.py)：统一 `resolve_strm_root_dir()`（彻底修复 `file_manager.py` / `organize_records.py` 误读 `output_dir` 导致本地 STRM 目录不显示与彻底删剧漏删 `.strm` 的隐患）、`prune_dead_strm_scrape_items()` 与 `sync_after_storage_mutation()`（通过 `background_job_manager` 异步补刷 STRM / 清理失活刮削索引 / 通知 Emby 刷新）；已接入文件管理重命名/删除、整理记录手动重整/三档删除与追剧直转入库；
> 2. 升级 [emby_webhook.py](./backend/app/services/emby_webhook.py) 与 [emby_drift.py](./backend/app/services/emby_drift.py)：Emby 删除回调支持 `clean_cache_only`（默认安全模式，仅清本地 `.strm`/刮削索引/`MonitorFileRecord` 绝不动网盘原文件）与 `trash_drive` 双模式，即使本地 `.strm` 已被提前删掉也自动清掉残留索引与 `MonitorFileRecord`（同步修复 `MonitorFileRecord` 列名匹配）；新增 `POST /api/library-admin/emby-drift/reconcile` 与前端 [EmbySyncAndDriftCard.vue](./frontend/src/components/business/mediaTargets/EmbySyncAndDriftCard.vue) 可视化配置 Webhook 与漂移对账自愈。
>
> **二、追剧增强：多账号优先队列 + 可选 AI 识别兜底 + 移动 139 提取码回写 + TMDB 自动保存路径（第 17 项）**：
> 3. **移动 139 带密码分享链接修复**：[cloud139_adapter.py](./backend/app/extensions/adapters/cloud139_adapter.py) 增强 `extract_url()` 对 `?link_id&pwd=`、hash 前 `?pwd=`、`passcode=`、`提取码 xxxx` 解析；[SharePreviewDialog.vue](./frontend/src/components/business/drama/SharePreviewDialog.vue) 预览输入提取码成功后通过 `@passcode-applied` 自动回写至 [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) `shareurl`，彻底解决预览成功但转存报 `get_stoken: 提取码非法`；
> 4. **TMDB 绑定后自动填充保存路径**：[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 绑定 TMDB 或切换网盘/链接时，优先复用同盘历史任务分类根目录，尚无历史任务时自动结合全站 `category_rules` 与对应网盘监控整理目标库推导并填充 `/目标库/分类/作品(年份)`，并附一键「推荐路径」按钮；
> 5. **多账号优先队列 + 任务级 AI 识别兜底**：[account_selector.py](./backend/app/services/account_selector.py)、[drama_share_autoupdate.py](./backend/app/services/drama_share_autoupdate.py)、[library_episode_dedup.py](./backend/app/services/library_episode_dedup.py) 与 [drive_accounts.py](./backend/app/services/drive_accounts.py) 全面支持 `extra.preferred_accounts` 有序队列（搜源加权、按顺位落盘、跨号联合判重、改名级联同步）；[guessit_fallback.py](./backend/app/extensions/runtime/guessit_fallback.py) 与 [drama_executor.py](./backend/app/extensions/runtime/drama_executor.py) 新增任务级 `extra.ai_fallback_enabled`（默认关闭，仅规则/Guessit 失败时触发，3 次失败自动熔断）。
>
> **三、卡片化「扩展中心」+ GitHub 插件源 + 🤖 AI 一句话生成插件（第 15 项）**：
> 6. 新增 [plugin_hub.py](./backend/app/services/plugin_hub.py) 与 6 个路由（`/api/plugins/market/sources|catalog|preview|install`、`/api/plugins/ai-generate`）：内置官方安全精选插件配方与自定义 GitHub 插件源（支持国内加速代理前缀与 SSRF 校验）、安装前 AST 权限与源码可视化审计弹窗、以及「AI 一句话生成自定义插件」（自动跑 5 层 AST 审计 + 临时沙箱实例化干跑 + 失败自动自修复 1 轮）；前端 [PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue) 与 [PluginHubMarketAndAI.vue](./frontend/src/components/business/settings/PluginHubMarketAndAI.vue) 升级为双栏卡片商店（`已安装` / `扩展市场` + `AI 生成插件`）。
>
> **四、跨盘/本地同步全面升级（删源 / 假后缀 / 强制洗码 / 卡片进度条 / 历史报告 / 重试失败 / 深色终端美化）**：
> 7. [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py)、[sync_executor.py](./backend/app/extensions/runtime/sync_executor.py) 与 [sync_tasks.py](./backend/app/api/routes/sync_tasks.py) 扩展 `SyncStrategy`（零迁移）：支持单向同步「完成后安全删除源文件」（仅单文件确认上传成功后移入回收站/删本地，失败/跳过/取消绝不删源）、视频防和谐假后缀（如 `.iso`，保留原后缀便于识别还原）、强制洗码（视频尾追加 32B 随机字节改写 MD5/SHA1 绕过秒传屏蔽）与 `retry_execution_id` 仅重试失败文件；列表接口返回 `latest_execution` 摘要；
> 8. [SyncTaskCard.vue](./frontend/src/components/business/sync/SyncTaskCard.vue)、[SyncLogDialog.vue](./frontend/src/components/business/sync/SyncLogDialog.vue)、[StreamLogDialog.vue](./frontend/src/components/business/common/StreamLogDialog.vue) 与 [SyncPage.vue](./frontend/src/pages/SyncPage.vue) 新增卡片实时进度条、历史 20 次运行报告下拉切换、「仅失败」筛选与复制失败清单、一键重试失败文件，并重构深色模式日志弹窗（彻底修复日志区反白刺眼问题，升级为 `#0d1117` macOS 控制台风格）。
>
> **五、MP v2 风格交互打磨与全站白卡视觉强化（第 18 项）**：
> 9. **顶栏「捷径」浮层 + 全局可拖拽悬浮 AI 小机器人 + 修右下角自定义按钮**：移除首页笨重 `toolbox` 大横条，新增 [HeaderShortcutsPopover.vue](./frontend/src/components/layout/HeaderShortcutsPopover.vue)（全站随时 2×4 捷径浮层含内嵌片名试认与一键刷库）；移除顶栏静态 AI 图标并在 [AppLayout.vue](./frontend/src/layouts/AppLayout.vue) 全局挂载可拖拽卡通小机器人 [FloatingAgentMascot.vue](./frontend/src/components/business/agent/FloatingAgentMascot.vue)（Pointer Events 全屏拖拽、位置持久化、单击/拖拽严格区分）；修复 [HomePage.vue](./frontend/src/pages/HomePage.vue) 右下角「自定义首页」按钮点中心失灵与黑底隐形 `×` Bug；
> 10. **设置页白卡胶囊 + 「存储与网盘」A+B 融合 + 文件管理边框与定位说明**：[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 顶部 8 Tab 升级为悬浮白卡胶囊；[MonitorTasksSettingsSection.vue](./frontend/src/components/business/settings/system/MonitorTasksSettingsSection.vue) 与 [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 落地 A+B 融合（仅显已启用存储卡、修复 `<DriveIcon :code>` 彩色图标、单击原地弹出零风控目录浏览器并支持一键「+ 设为监控目录」+ 下方按存储筛选胶囊，同时在 `routes.ts` 补 `/organize-hub` → `/organize/files` 兜底重定向）；[CacheSection.vue](./frontend/src/components/business/settings/CacheSection.vue)、[SettingCard.vue](./frontend/src/components/ui/setting-card/SettingCard.vue) 与 [FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue) 统一补齐清晰圆角白卡边框与「目录浏览与整理」顶部定位说明条。
>
> **验证基线**：新增 [test_v2400_features.py](./backend/tests/test_v2400_features.py)，定向回归 `40/40` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK baseline=218 current=174 new=0`，`CROSS_MODULE_CALLS_OK issues=0`，`ARCHITECTURE_BOUNDS_OK totals=0`）；前端 `corepack pnpm build` 0 报错。

---

## [v2.39.14] - 2026-12-04（追剧按集判重与发现页「已入库」状态实时核验修复，根治手动删剧后历史整理台账幽灵跳过，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 保持 `432` 路由）。
>
> 1. **根治「已在 Emby/网盘删剧，追剧预演仍提示目标媒体库已存在并跳过」**：[library_episode_dedup.py](./backend/app/services/library_episode_dedup.py) 在读取历史 `MonitorFileRecord`（`applied`/`organized`/`done`）台账时，新增与账号实时 `DriveAccountLsdirCache`（云盘）及本地文件存在性的交叉核验（仅对尚未扫描过缓存的新账号或 5 分钟内刚整理完成且晚于上次扫描的新文件给予短暂宽限，并按账号严格隔离），彻底消除历史台账残留导致的永久幽灵跳过；
> 2. **「影视发现」已入库绿勾同步实态 + 三档删除同步清台账**：[organize_records.py](./backend/app/services/organize_records.py) `build_library_status_index()` 交叉核对 `DriveAccountLsdirCache` / 本地文件剔除已删除作品，`execute_thorough_delete()` 删除整理记录时同步清理对应 `MonitorFileRecord`；
> 3. **验证基线**：新增 [test_v23914_library_sync.py](./backend/tests/test_v23914_library_sync.py)，定向回归 `29/29` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK current=188 new=0`）。

---

## [v2.39.13] - 2026-12-04（极简 3/3/3/3 导航 + MP v2 顶部 8 Tab 全宽设置与折叠目录卡 + 整理记录紧凑 2 行长条卡 + 追剧批量管理/进度条/一键换链 + 发现页已入库绿勾与弹窗直搜云盘 + 仪表盘工具箱与近期整理置顶 + 通知空变动静默与 MP 风格模板编辑 + `resolve_write_adapter` 修复 + 后台作业池 P4 & 10 盘契约 P7-A，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；新增 2 个增量 OpenAPI 路由 `GET /api/organize-hub/library-index` 与 `POST /api/tasks/batch`，总计 `432` 路由；零破坏现有路由与存量书签）。
>
> **一、极简「首页 + 3/3/3/3」导航 + MP v2 顶部 8 Tab 全宽系统设置（Preset A）**：
> 1. [navigation.ts](./frontend/src/constants/navigation.ts)、[routes.ts](./frontend/src/router/routes.ts)、[Header.vue](./frontend/src/components/layout/Header.vue) 与 [SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue)：
>    - 「追剧」分组收敛为 3 项（`追剧与离线` `/tasks`、`影视发现` `/discover`、`自动订阅` `/subscriptions`），`/telegram` 并入设置「通知与交互」并保持旧 URL 自动跳转；移除顶栏与用户下拉重复的 GitHub 图标；
>    - [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 升级为 **Preset A（MP v2 顶部横排 8 Tab + 右侧「搜设置项」直达搜索 + 100% 全宽工作区，彻底移除 12 项内嵌竖栏）**，全部旧 `?section=` 书签平滑映射；
>    - [MonitorTasksSettingsSection.vue](./frontend/src/components/business/settings/system/MonitorTasksSettingsSection.vue) 与 [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 升级为顶部网盘/本地存储状态方卡 + 多列可折叠目录卡片（删除目录卡自动清理未共享监控源，`分类规则` / `底层监控源` / `任务模板` 收口至头部抽屉弹窗）；
>    - [AgentSettingsPanel.vue](./frontend/src/components/business/agent/AgentSettingsPanel.vue) 移除重复企业微信配置表单，改为轻量状态条与设置直达跳转；[TelegramPage.vue](./frontend/src/pages/TelegramPage.vue) 支持内嵌无双标题并修复状态卡红字溢出串栏。
>
> **二、整理记录紧凑 2 行长条卡 + 追剧与离线 / 影视发现 / 仪表盘高频体验闭环**：
> 2. **整理记录 Preset A 紧凑长条卡**：[OrganizeRecordsPage.vue](./frontend/src/pages/OrganizeRecordsPage.vue) 单条记录收紧至 ~74px 双行呼吸感布局，隐藏常规 `TMDB 命中` 冗余说明至悬停提示，仅 `needs_confirm`/`failed` 展开紧凑提醒条；
> 3. **追剧与离线全面提效**：[tasks.py](./backend/app/api/routes/tasks.py) 新增 `POST /api/tasks/batch`（批量启用/暂停/删除 + 审计日志）；[TasksPage.vue](./frontend/src/pages/TasksPage.vue)、[TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue)、[TaskListRow.vue](./frontend/src/components/business/drama/TaskListRow.vue) 新增 `批量管理`（`Esc` 退出 / `Shift` 区间多选 / 快捷选已完结·失效）、卡片底部 3px 追更进度细条、默认「最近更新优先」排序持久化、失效链接「一键重搜换链」原地替换 `shareurl`；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 将晦涩的 `$TV_REGEX`/`$SHOW_MAGIC` 规则下拉重整为人话中文预设 + 实时说明与样例预览卡；
> 4. **影视发现 & 仪表盘联动升级**：[organize_records.py](./backend/app/services/organize_records.py) 与 [organize_hub.py](./backend/app/api/routes/organize_hub.py) 新增 `GET /api/organize-hub/library-index`；[MediaDiscover.vue](./frontend/src/components/business/drama/MediaDiscover.vue) 区分绿色 `✓ 已入库` 徽标与蓝色 `追更中`、新增 `☐ 隐藏已入库` 开关及详情弹窗内「搜云盘资源」选链一键建追剧任务；[HomePage.vue](./frontend/src/pages/HomePage.vue)、[HomeQuickToolbox.vue](./frontend/src/components/business/drama/HomeQuickToolbox.vue) 与 [DramaDashboard.vue](./frontend/src/components/business/drama/DramaDashboard.vue) 新增 6 格高频工具箱（含内嵌片名试认弹窗与一键刷媒体库）及「近期整理与入库」异常置顶直开手动整理抽屉。
>
> **三、通知系统升级（消除 0 变动定时刷屏）+ 实机 Bug 修复**：
> 5. **空变动自动静默 + MP v2 风格富模板与可视化编辑器**：[pipeline.py](./backend/app/services/media_post/pipeline.py)、[notify.py](./backend/app/services/media_post/notify.py)、[task_stream_runner.py](./backend/app/services/task_stream_runner.py) 与 [sender.py](./backend/app/services/notifications/sender.py) 全面落地 0 变动静默门控（彻底消除每 10 分钟 `成功 0 / 跳过 0 / 冗余 0` 刷屏），补全 `drama_saved`（追剧转存更新成功）、`organize_done`（媒体整理入库成功）、`sub_added`、`sub_completed` 富字段模板与安全沙盒 `{% if var %}...{% endif %}` 条件渲染；前端新增 [NotifyAndChannelsSection.vue](./frontend/src/components/business/settings/system/NotifyAndChannelsSection.vue) 提供 4 张核心模板卡片、弹窗富变量药丸插入与实时效果预览；
> 6. **实机 2 项关键修复**：
>    - 修复 [file_manager.py](./backend/app/services/file_manager.py)（4 处）与 [organize_records.py](./backend/app/services/organize_records.py)（1 处）向 `resolve_write_adapter()` 误传 ORM 对象且未解包元组的线上 Bug（导致 `/organize-hub/files/browse` 报 `DRIVE_ACCOUNT_UNAVAILABLE` 并双弹窗），并在 [account_resolver.py](./backend/app/services/account_resolver.py) 增补防御解包；
>    - 修复 [identify.py](./backend/app/services/monitor_organize/identify.py) 与 [naming.py](./backend/app/services/monitor_organize/naming.py) 对中文 `一` 等行首短集号分隔符（如 `/宝珠(2026)/Season1/25一老猎.iso` → `S01E25`，带中文数词量词保护）识别及剧集无集号强制进 `needs_confirm` 不渲染残缺 `S01E.`。
>
> **四、后端重构二期 P4 第 1 梯队 + P7-A 10 盘共享契约测试网**：
> 7. [library_health.py](./backend/app/services/library_health.py)、[three_way_reconcile.py](./backend/app/services/three_way_reconcile.py) 与 [drama_share_autoupdate.py](./backend/app/services/drama_share_autoupdate.py) 裸 `threading.Thread` 统一迁入 `background_job_manager` 有界作业池；新增 [test_adapter_contracts.py](./backend/tests/test_adapter_contracts.py) 覆盖 10 大网盘适配器基础契约。
>
> **验证基线**：新增 [test_v23913_features.py](./backend/tests/test_v23913_features.py) 与 [test_adapter_contracts.py](./backend/tests/test_adapter_contracts.py)，定向回归 `32/32` 全绿；5 道静态门禁 0 报错（`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK 344/360 missing=0`、`SWALLOW_BASELINE_OK current=189 new=0`、`ARCHITECTURE_BOUNDS_OK totals=0`）；OpenAPI `432` 路由；`corepack pnpm build` 0 报错。

---

## [v2.39.12] - 2026-12-04（整理记录总账 + 统一文件管理中心 + 三档防复活彻底清理 + 极简 5 导航与播放 302 三路归位 + 夸克 3 板块场景优缺点/一键预设 + 谐音目录与手机端体验修复 + AI 工具组拆分 P2，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；新增 13 个增量 OpenAPI 路由 `/api/organize-hub/*`，总计 `430` 路由；零破坏现有路由与存量书签）。
>
> **一、整理记录总账 + 全站统一「手动整理」抽屉 + 三档防复活彻底清理（零新表）**：
> 1. 新增 [organize_records.py](./backend/app/services/organize_records.py) 与 [organize_hub.py](./backend/app/api/routes/organize_hub.py)，复用存量 `monitor_organize_plan_items` 与 `task_execution_files` 实时聚合全站整理总账（支持 `*`/`?` 通配符检索、云盘/本地分栏、账号/来源/状态快筛、单条平铺与按作品聚合；按 `run_id` 精确关联源账号并中文化存储徽标）；
> 2. 新增前端 [OrganizeRecordsPage.vue](./frontend/src/pages/OrganizeRecordsPage.vue) 与全站复用 [ManualOrganizeDrawer.vue](./frontend/src/components/business/organize/ManualOrganizeDrawer.vue)、[ThoroughDeleteDialog.vue](./frontend/src/components/business/organize/ThoroughDeleteDialog.vue)：采用独立呼吸感卡片流（左侧状态色条 + 影视类型徽章 + 柔和 `源 → 新` 路径内嵌区 + 异常语义提示静默降噪，告别贴合式密集表格），支持 Shift 区间多选、一键转交「✨ AI 助手整理」、单条/批量手动重整（内嵌 TMDB 搜片、单条 AI 看图识片、整数与 `EP*2`/`-10` 集号偏移、撞名冲突预演与规则沉淀），以及 **三档彻底清理防复活**（① 仅删记录 / ② 删记录+媒体并即刻清缓存 / ③ 连根清理媒体+本地 `.strm/.nfo` 并自动识别暂停关联追剧任务防复活）。
>
> **二、统一「文件管理」中心（8 大网盘 + 授权本地媒体目录，零风控两层搜索与防幽灵缓存）**：
> 3. 新增 [file_manager.py](./backend/app/services/file_manager.py) 与 [FileManagerPage.vue](./frontend/src/pages/FileManagerPage.vue)：支持 8 大网盘与授权本地目录统一浏览、新建目录、重命名与白名单越界拦截（`400 FILE_MANAGER_PATH_FORBIDDEN`）；默认读取本地 `lsdir_cache` 零请求秒开并显示缓存新鲜度，按需单层刷新（1 次 API 请求即自动剔除本层幽灵项）；两层搜索支持当前目录 `*`/`?`/`Aa` 瞬时过滤、缓存全盘 0 风控检索与显式云端实时搜（含 5 秒冷却 `FILE_MANAGER_SEARCH_COOLDOWN`）；无损融合「批量重整 / 综艺重编」与「整理冗余区」并复用同一套手动整理抽屉与三档删除弹窗。
>
> **三、极简 5 大主导航 + 「播放与 302」三路归位 + 夸克 3 板块场景与优缺点**：
> 4. [navigation.ts](./frontend/src/constants/navigation.ts)、[routes.ts](./frontend/src/router/routes.ts)、[CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue)、[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue)、[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue) 与新增 [StrmSyncPage.vue](./frontend/src/pages/StrmSyncPage.vue)：
>    - 「整理」侧栏极简为 3 项（`整理记录` → `文件管理` → `工作流编排`）；
>    - 撤销「播放与 302」独立一级侧栏，三路归位：`STRM 同步` → 网盘分组（`/drives/strm`）、`播放记录` → 运维与日志（`/logs?tab=playback`）、`播放与 302 策略` → 系统设置（`/settings?section=dl302`，低频 CAS/反代折叠至底部「进阶引擎」）；
>    - 系统设置按使用频率重排为「识别与整理 / 媒体与通知 / 网络与系统」，并入「目录与监控」与「媒体库与刮削」；所有旧路径（`/dl302`、`/tasks/monitor-organize`、`/tools/library-repair`、`/tools/media-targets`、`/tools/strm-scrape`）100% 平滑重定向；
> 5. [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 夸克播放策略全面补齐 **3 大板块使用场景与优缺点卡片**（① 播放模式 / ② 原画下载降级取链接口 / ③ 原画下载传输策略）、**三模式完整对比表与单账号多 IP 并发风控边界说明**、**3 场景一键预设**（家庭内网看 4K 原盘 / 防下载限速全转码 302 / 多人外网兼顾流畅）及**实时组合冲突体检**。
>
> **四、实机反馈修复 + 后端重构二期 P2**：
> 6. **防和谐多段谐音目录与预览修复**：[monitor_organize.py](./backend/app/api/routes/monitor_organize.py)、[identify.py](./backend/app/services/monitor_organize/identify.py)、[identify_normalizers.py](./backend/app/services/monitor_organize/identify_normalizers.py) 与 [ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py) 修复 `厚毁/油期-` 被截断成 `油期-` 并被无关低分候选污染的问题，且纯日期分片预览不再渲染空集号 `S01E.`；
> 7. **手机端「片名纠正」新增规则自动滚屏定位**：[IdentifyWordsSection.vue](./frontend/src/components/business/settings/system/IdentifyWordsSection.vue) 移动端分类栏改为紧凑横向滑动胶囊，新增规则后自动平滑滚动至新卡片，消除「只看到分类数字 +1 找不到新行」困扰；
> 8. **后端 P2（AI 智能体工具按域拆薄）**：将 1,991 行 [tools.py](./backend/app/services/ai_agent/tools.py) 拆分为 135 行注册汇总 + `tool_groups/` 下 5 个领域模块，32 项 `TOOL_MAP` OpenAI Schema 与风险级别字节级 100% 一致。
>
> **验证基线**：新增 [test_v23912_features.py](./backend/tests/test_v23912_features.py)，定向回归 `17/17` 全绿；5 道静态门禁 0 报错（`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK 344/360 missing=0`、`SWALLOW_BASELINE_OK current=190 new=0`、`ARCHITECTURE_BOUNDS_OK totals=0`）；OpenAPI `430` 路由；`corepack pnpm build` 0 报错。

---

## [v2.39.11] - 2026-12-04（全站统一识别与命名引擎大升级 + 识别与命名中心收口 + 视频头 512KB 嗅探 & 按需 AI 看图识片五重防护 + 后端架构棘轮 12→0 清零与配置存储重构，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，新增 3 个增量 OpenAPI 路径 `/api/monitor-organize/naming-center/advanced`、`/api/monitor-organize/items/{item_id}/probe-header`、`/api/monitor-organize/items/{item_id}/vision-identify`，总计 `417` 路由；运行镜像增配 `ffmpeg` 与既有 `mkvtoolnix`/`exiftool` 协同支持按需视觉截帧与 512KB 头探测）。
>
> **一、全站统一识别与命名核心引擎（大类一 1–8 项全面落地，追剧与整理 100% 同源）**：
> 1. **剧集与文件夹互补增强 + 追剧/整理双端统一**：[identify.py](./backend/app/services/monitor_organize/identify.py)、[identify_words.py](./backend/app/services/monitor_organize/identify_words.py)、[guessit_fallback.py](./backend/app/extensions/runtime/guessit_fallback.py)、[task_share_preview.py](./backend/app/services/task_share_preview.py)、[task_executor.py](./backend/app/extensions/runtime/task_executor.py) 与 [drama_executor.py](./backend/app/extensions/runtime/drama_executor.py) 全面打通：支持父目录中文季号 + 纯数字集号（`/庆余年 第二季/05.mkv`）、紧凑季集（`S1-01` / `2-08` / `第一季08`）、综艺共享版本词单一事实源 `SHARED_VARIETY_VERSION_TAGS`（含 `剧透版`/`陪看版`/`衍生版`）及追剧共享全站「片名纠正」词表（屏蔽/替换/集号偏移/锁季）。
> 2. **电视剧/动漫独立特别篇与同集剪辑版本分治**：识别 `OVA`/`OAD`/`SP`/`番外`/`前传`/`总集篇`/`半集 12.5`/`S01E00.先导片` 归入 `Season 00`（支持全局 `tv_special_policy`：`season00` / `same_season` / `exclude`，严禁误编综艺 4 位槽位号）；识别 `导演剪辑版`/`未删减版`/`加长版`/`精编版`/`完整版` 留在当季并保留后缀防撞名。
> 3. **8 大识别盲区与长尾补强**：新增 [identify_normalizers.py](./backend/app/services/monitor_organize/identify_normalizers.py)，补齐 `[ANi]` 字幕组剥离、罗马/英文季号（`II`/`2nd Season`）、年份即片名保护（《1923》/《1883》/《1917》）、`>999` 绝对集号与 TMDB 通用跨季折算、双向综艺日期+上下+抢鲜/剧透版（彻底杜绝孤立「上/下」变片名）、繁简归一与 `alternative_titles` 匹配、平台前缀清洗、BDMV/VIDEO_TS 原盘整目录跳过（[scanner.py](./backend/app/services/monitor_organize/scanner.py)）、多语言与 Emby 字幕标志保留（[applier.py](./backend/app/services/monitor_organize/applier.py)）、`220` 字节 UTF-8 安全文件名截断（[naming.py](./backend/app/services/monitor_organize/naming.py)）、Emby 跨集 `S01E01-E02` / 电影双盘 `- cd1`、合集目录免投票与 `>=2/3` 多数投票防污染（[planner.py](./backend/app/services/monitor_organize/planner.py)）、既有本地 `tvshow.nfo` `<tmdbid>` 零 Token 复用、3D/双语/伪装 `.iso` 魔数/DV-HDR-SDR 同集共存分桶（[media_tags.py](./backend/app/services/media_tags.py)）以及防和谐谐音目录反推 + AI 单轮 3 次失败自动熔断（[ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py)）。
>
> **二、视频头 512KB 嗅探 & 按需 AI 看图识片（五重防护，支持本地与全 8 网盘）**：
> 4. 新增 [media_probe.py](./backend/app/services/monitor_organize/media_probe.py)：
>    - **极速 512KB 文件头探测**（`POST /api/monitor-organize/items/{id}/probe-header`）：仅读前 512KB（本地直读，全 8 网盘走 `/dl2/` Range 直链），提取 MKV/MP4 内嵌标题（`mkvinfo`/`exiftool` + 纯 Python EBML/MP4 兜底）并识别伪装 `.iso`，零 AI 消耗；
>    - **按需 AI 看图识片**（`POST /api/monitor-organize/items/{id}/vision-identify`）：严禁后台批跑，仅在「待确认」抽屉手动触发；落地五重防护（未配置阻断 `AI_NOT_CONFIGURED` / 已知纯文本模型或探测不可用前置阻断 `AI_VISION_NOT_SUPPORTED` / `ffmpeg` 720p 低体积截帧 + `try/finally` 必删临时目录 / 上游 400·422 或文字拒答回写 `vision_capable="unsupported"` 并清晰弹窗 / 识别后自动反查 TMDB 候选）；AI 配置新增可选独立 `vision_model` 与连通性测试自动探测视觉能力徽章（`支持看图` / `仅文本`）。
>
> **三、前端「识别与命名中心」收口与弹窗精简**：
> 5. **统一 3 步「识别与命名中心」**：[TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue)、[IdentifyWordsSection.vue](./frontend/src/components/business/settings/system/IdentifyWordsSection.vue) 与 [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 整合为 3 步清晰入口：①「片名纠正 & 试认」（Master-Detail 两栏 5 分类管理 + 未保存红点 + 内嵌「片名试认」实时沙盒）；②「输出命名风格」（3 张人话风格卡 + 可点击变量胶囊 + 3 条实时中文示例预览）；③「分版与特别篇」（综艺/剧集/动漫特别篇、DV/HDR 共存、伪装 ISO 还原 + 折叠收纳的「高级正则兼容老规则」）；
> 6. **待确认抽屉 & 任务弹窗减负**：[IdentifyOverrideDrawer.vue](./frontend/src/components/business/monitor/IdentifyOverrideDrawer.vue) 新增「探测文件头」、「✨ AI 看图识片」、「☐ 同时存为全局片名纠正规则」与「☐ TMDB 未收录按原名规范集号归档」；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 与 [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 默认只展示一行「命名与识别：跟随全站默认」，单任务高级覆写默认折叠。
>
> **四、后端重构二期（P1 架构棘轮 12→0 清零 + P5 `TypedConfigStore`）**：
> 7. **架构边界彻底清零**：新增 [retention_cleanup.py](./backend/app/services/retention_cleanup.py) 与 [sync_stream_runner.py](./backend/app/services/sync_stream_runner.py)，`selfcheck` 改用注册式 router provider，下沉 `dl2`/`drive_accounts`/`sync_tasks` 路由层裸 `SessionLocal` 与线程，`architecture_baseline.json` 全部棘轮清零（`NO_SERVICE_IMPORT_API=0`, `NO_ROUTE_RAW_THREAD=0`, `NO_ROUTE_RAW_SESSION=0`）；
> 8. **类型化配置存储 `TypedConfigStore`**：新增 [system_config_store.py](./backend/app/services/system_config_store.py) 统一处理损坏 JSON、坏密文与解密哨兵告警，首批迁入 `identify_words`/`playback_accel`/`quota_scheduler`。
>
> **验证基线**：新增 [test_v23911_features.py](./backend/tests/test_v23911_features.py) 与 [test_system_config_store.py](./backend/tests/test_system_config_store.py)，12 组关联回归 `126/126` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK baseline=218 current=190 new=0` 静默异常再净降 16 处、`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK missing=0`、`ARCHITECTURE_BOUNDS_OK totals=0`）；OpenAPI `417` 路由；`corepack pnpm build` 0 报错。

---

## [v2.39.10] - 2026-12-04（夸克全场景转码 302 + 综艺与短集号 3 层识别增强 & 全局可视化自定义识别词 + 分享预览勾选按选转存 + 追剧卡片/列表双视图 + AI 聊天位置记忆与拖拽快跳 + 监控源与整理任务一体化合并，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，新增 1 个 OpenAPI 路径 `/api/monitor-organize/identify-words` 共 `414` 路由，零新依赖；全局自定义识别词与夸克新配置均复用既有配置表零迁移落库）。
>
> **一、夸克全场景转码 302（避开下载流量额度限速）**：
> 1. **3 档夸克播放策略与内外网独立画质**：[dl302_settings.py](./backend/app/services/dl302_settings.py)、[schemas/dl302_settings.py](./backend/app/schemas/dl302_settings.py) 与 [dl2.py](./backend/app/api/routes/dl2.py) 新增 `quark_play_mode`（`all_streaming` 全场景转码 302 / `wan_streaming` 仅外网转码 / `download` 原画下载，自动兼容旧 `QuarkWanStreamingEnabled`）、`quark_lan_default_quality`（默认 `4k`）、`quark_wan_default_quality`（默认 `super`）及 `quark_streaming_fallback`（`fallback_raw` 温和降级原画 / `strict` 严格仅转码返回 `503 DL2_QUARK_STREAMING_UNAVAILABLE`）；
> 2. **TV 4K MP4 直链绝不拉回下载反代**：[quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py)、[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 与 [dl2.py](./backend/app/api/routes/dl2.py) 显式识别 `api_source == "tv_streaming"` 始终走真 307 直连，彻底绕过下载额度限速；前端 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 升级为三模式面板并移除重复的简易 Token 输入框。
>
> **二、综艺与不规范文件名 3 层识别增强 + 全局可视化自定义识别词（AI 兜底完整保留且更省 Token）**：
> 3. **完整 5 层识别流水线**：新增 [identify_words.py](./backend/app/services/monitor_organize/identify_words.py)，并增强 [identify.py](./backend/app/services/monitor_organize/identify.py)、[guessit_fallback.py](./backend/app/extensions/runtime/guessit_fallback.py)、[planner.py](./backend/app/services/monitor_organize/planner.py) 与 [ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py)：
>    - **第 1 层**：目录/文件名含 `{tmdb-12345}` / `{tmdb-tv-12345}` / `[tmdb=12345]` 直接强锁作品，跳过模糊搜索与 AI；
>    - **第 2 层**：新增 `GET/PUT /api/monitor-organize/identify-words`（零迁移落库 `SystemConfig` `global_identify_words`），支持 `ignore`（屏蔽词）/ `replace`（文本替换）/ `regex_replace`（安全正则替换）/ `tmdb_bind`（直绑 TMDB + 季号）/ `ep_offset`（集号偏移）5 类规则，同时作用于父目录与文件名；
>    - **第 3 层**：`parse_media_name` 与 `guessit_episode_numbers` 支持行首短集号（如 `/宝珠 (2026)/Season 1/26—老猫.iso` → `宝珠 (2026) S01E26`，排除年份/分辨率误伤）与多级父目录 `(YYYY)`/`Season N` 继承；
>    - **第 4 层**：`planner.normalize_prepared_groups` 支持同目录多数投票上下文继承（无片名加更/纯享自动归入同目录综艺）；
>    - **第 5 层（AI 兜底）**：保留在最后防线并自动注入同目录兄弟文件名样例辅助判断；前端新增 [IdentifyWordsSection.vue](./frontend/src/components/business/settings/system/IdentifyWordsSection.vue) 挂于「设置 → 重命名正则规则」双子页签及「监控整理」快捷入口。
>
> **三、分享预览文件多选转存 & 追剧任务卡片/列表双视图**：
> 4. **分享预览逐项勾选与按选转存**：[SharePreviewDialog.vue](./frontend/src/components/business/drama/SharePreviewDialog.vue) 新增文件勾选列与全选，勾选后底部提供 **「仅转存选中 (N)」**（一次性透传 `extra.selected_fids`，[drama_executor.py](./backend/app/extensions/runtime/drama_executor.py) 精确按选中 `fid` 转存并豁免 `only_after_episode` 且不写入持久化任务配置）与 **「从第 X 集起追」**（一键回填 `only_after_episode`）。
> 5. **追剧任务卡片 / 紧凑列表双视图**：新增 [TaskListRow.vue](./frontend/src/components/business/drama/TaskListRow.vue)，[TasksPage.vue](./frontend/src/pages/TasksPage.vue) 工具栏新增 `卡片 | 列表` 切换（持久化 `cloudautostrm_tasks_view_mode`），高密度单行呈现任务名、状态、账号/保存路径、TMDB 进度条、最近执行与全套快捷操作。
>
> **四、AI 聊天位置记忆 + 拖拽快速定位轨道 & 监控源与整理任务一体化合并**：
> 6. **AI 聊天退出重进精准恢复位置 + 右侧可拖动快速定位条**：修复 [AgentWorkspace.vue](./frontend/src/components/business/agent/AgentWorkspace.vue) `selectSession()` 在 `loadingDetail=true` 时提前滚底导致切回页面总跳回顶部的 Bug；持久化上次会话 ID（[useAgentDrawer.ts](./frontend/src/composables/useAgentDrawer.ts)）与各会话滚动位置；新增右侧 **一键回顶 / 按住上下拖动实时定位轨道（含消息内容预览气泡与每轮提问节点快跳） / 一键回底**（同时支持鼠标与触屏）。
> 7. **监控源与整理任务界面一体化合并（底层双表零破坏兼容）**：[OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 新建/编辑弹窗支持直接一站式配置监控源（含网盘账号下拉、目录、轮询、停稳扫描，仍可切换「复用已有监控源」），列表直接展示源类型/账号/目录/轮询并内嵌一键「扫描」预览弹窗；[MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue) 一级顶栏精简为 `监控与整理 / 库内重整 / 计划校对`（高级「监控源管理」收纳进「规则与工具」并保持 `?tab=sources` 兼容）。
>
> **验证基线**：新增 [test_v23910_features.py](./backend/tests/test_v23910_features.py)，关联 pytest 套件 `38/38` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK baseline=218 current=206 new=0` 静默异常净降 12 处、`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK missing=0`、`ARCHITECTURE_BOUNDS_OK`）；OpenAPI `414` 路由；`corepack pnpm build` 0 报错。

---

## [v2.39.9] - 2026-12-03（追剧自动搜源策略闭环与冷却间隔 + 库健康顶层目录过滤 + 整理看板更名「计划校对」与全站功能定位/使用说明补全 + 站内用户手册同步，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI `413` 路由零增删，零新依赖）。
>
> **一、后端逻辑优化（2 项）**：
> 1. **追剧自动搜源策略语义闭环与可配巡检冷却间隔**：[drama_share_autoupdate.py](./backend/app/services/drama_share_autoupdate.py) 新增 `_is_drama_task_caught_up_with_tmdb()` 与 `_is_in_auto_search_cooldown()`：
>    - `when_outdated`（落后新集时触发）在定时巡检及任务执行后均先核对快照与媒体库缓存兜底进度 vs TMDB 最新已播集，已追平且链接健康时直接跳过搜源；
>    - 新增单任务巡检冷却间隔 `extra.auto_search.min_interval_minutes`（默认 `180` 分钟 / 3 小时，可选 `0` 跟随 15 分钟至 24 小时），已有正常链接的常规巡检遵守冷却并记录 UTC `Z` `last_auto_search_at`，**缺链接或链接封禁时豁免冷却立即补救**。
> 2. **媒体库健康扫描目录净化**：[library_health.py](./backend/app/services/library_health.py) `list_library_health_candidate_roots()` 仅保留 `/` 与真正含子文件的顶层目录（路径段 `>= 2` 或本地 STRM 真实子目录），过滤网盘根目录自带单文件（如宣传 PDF/图片/视频）与空目录。
>
> **二、前端交互、去重与清晰使用说明（8 项）**：
> 3. **追剧搜源冷却选择器与动态说明**：[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 新增「巡检间隔」下拉与随触发模式切换的说明提示。
> 4. **追剧顶部「同步快照」按钮更名**：[TasksPage.vue](./frontend/src/pages/TasksPage.vue) 改为更直观的 **`刷新进度快照`** 并补充悬浮说明，消除「是否为全局定时同步」歧义。
> 5. **整理任务顶部去重**：移除 [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 顶部多余的「存量综艺重编（去库内重整）」按钮及 [MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue) 冗余跳转，统一只保留「库内重整 → 存量综艺重编号」。
> 6. **「整理看板」更名为 `计划校对` + 3 步使用说明卡**：同步更新 [MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue)、[CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue)（保留 `?tab=board` 与旧关键词搜索兼容）及 [OrganizeBoardSection.vue](./frontend/src/components/business/monitor/OrganizeBoardSection.vue) 顶部 3 步指引。
> 7. **「任务模板 / 冗余区 / 识别测试」统一使用说明卡**：[ItemTemplatesSection.vue](./frontend/src/components/business/monitor/ItemTemplatesSection.vue) 明确与「工作流」的一句话区别及官方套装/另存复用指引，[RedundantSection.vue](./frontend/src/components/business/monitor/RedundantSection.vue) 与 [IdentifyTestSection.vue](./frontend/src/components/business/monitor/IdentifyTestSection.vue) 同步补齐用途说明条。
> 8. **高频相近功能一句话划清定位**：为 `整理任务 / 库内重整 / NFO 刮削`（[OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue)、[LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue)、[StrmScrapeSection.vue](./frontend/src/components/business/scrape/StrmScrapeSection.vue)）及 `死链巡检 vs 三方对账`（[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue)、[ThreeWayReconcileCard.vue](./frontend/src/components/business/settings/ThreeWayReconcileCard.vue)）补齐清晰定位说明。
> 9. **站内用户手册全面同步至 `v2.39.9`**：[DocsPage.vue](./frontend/src/pages/DocsPage.vue) 补齐追剧自动搜源策略与冷却、进度快照、综艺/重命名同源规则、监控整理与计划校对/任务模板边界、库健康默认 `/` 扫描、播放直链 Token 开/关建议及死链巡检 vs 三方对账说明。
>
> **验证基线**：新增 [test_v2399_enhancements.py](./backend/tests/test_v2399_enhancements.py)，关联 pytest 套件 `25/25` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK 218/218 new=0`、`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK missing=0`、`ARCHITECTURE_BOUNDS_OK`）；OpenAPI `413` 路由零增删；`corepack pnpm build` 0 报错。

---

## [v2.39.8] - 2026-12-03（上线前全量审计 4 Major + 7 Minor + 线上库健康 404 收口 + 监控整理自定义规则 & 追剧命名/综艺规则同源同步 + HDR/SDR/杜比多版本自动识别与手机首页网格重构，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI `413` 路由零增删，零新依赖）。
>
> **一、线上库健康 Bug 与上线前深度审计（4 Major + 7 Minor + Info/K-1）全面收口**：
> 1. **[Bug-1] 修复库健康周报在非 `/媒体库` 结构下必报 404**：[library_health.py](./backend/app/services/library_health.py)、[routes/library_health.py](./backend/app/api/routes/library_health.py) 与 [task_scheduler.py](./backend/app/extensions/runtime/task_scheduler.py) 统一将 `/scan`、`/sync-mediainfo`、`/export` 与周一 08:07 定时周报默认 `root` 改为 **`/`**；新增 `list_library_health_candidate_roots(db)` 推导有效一级顶层目录并通过 `/latest` 的 `available_roots` 返回，404 报错附带可选顶层目录（保留非法路径校验）；前端 [LibraryHealthSection.vue](./frontend/src/components/business/mediaTargets/LibraryHealthSection.vue) 新增「扫描目录」下拉/输入框默认选中 `/` 或最近有效目录。
> 2. **[Major M1] 播放 Token 冷启动读库失败 Fail-Closed**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) `get_dl2_playback_options()` 新增 `token_state`（`configured`/`empty`/`unknown`），冷启动读库失败且无旧缓存时返回 `unknown`；[routes/dl2.py](./backend/app/api/routes/dl2.py) 据此 Fail-Closed 返回 **`503 DL2_CONFIG_UNAVAILABLE`**（已登记 [error_catalog.py](./backend/app/core/error_catalog.py)）。
> 3. **[Major M2] STRM 同步根锁单一互斥与消除 TOCTOU**：[dl302_strm.py](./backend/app/services/dl302_strm.py) 新增 `_strm_root_lock_key(root_dir)` 按规范化根目录单一互斥（全量与子集账号互斥）；`submit_strm_sync_job()` 在锁内原子完成运行态复检、根锁预占与作业登记，消除并发窗口。
> 4. **[Major M3] 根治库内重整 STRM/缓存/Emby 失败伪绿**：[library_repair/service.py](./backend/app/services/library_repair/service.py) 将 `strm_ok`（含 `cache_refresh_error`）与 `emby_ok`（`ok=False`/`failed>0`/`error`）严格纳入 `ok` 与 `status` 推导，失败标为 `partial` 并透出原因；[ai_agent/tools.py](./backend/app/services/ai_agent/tools.py) `_tool_apply_library_repair()` 同步透出真实 `ok`/`status`。
> 5. **[Major M4] AI 智能体工具参数敏感信息脱敏与加密落库**：[ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py) 落库前全量脱敏 `AgentMessage.tool_calls_json`；`AgentActionApproval.arguments_json` 在 `pending` 态以 `encrypt_secret()` (`enc:v1:`) 加密存储，执行时解密，审批终态覆写为脱敏明文；新增幂等 `sanitize_legacy_agent_secrets()` 于 [main.py](./backend/app/main.py) lifespan 自动清洗存量表。
> 6. **[Minor m1–m7 + Info I-1/I-3/K-1]**：
>    - **m1**：[ai_agent/tools.py](./backend/app/services/ai_agent/tools.py) 将 `update_notification_config`/`update_wecom_agent_config`/`manage_drive_account`（启用/停用/设默认）升为 `high` 风险，IM 渠道（[im_agent_bridge.py](./backend/app/services/im_agent_bridge.py)）禁止审批 `high` 风险返回 `403 AI_AGENT_HIGH_RISK_IM_FORBIDDEN`（仅允许 Web 端审批）；
>    - **m2 / m3**：[renumber.py](./backend/app/services/monitor_organize/renumber.py)、[background_jobs.py](./backend/app/services/background_jobs.py) 与 [native_cas.py](./backend/app/services/native_cas.py) 消除 `failed>0` / 全失败伪绿；
>    - **m4**：实核 `OpenListTeam/OpenList` `drivers/139/driver.go`，于 [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 标注 `/hcy/file/create` 协议固定前 100 片及 `>50 GiB` 未实机验证边界；
>    - **m5**：[default](./default) Nginx 访问日志移除 `$sent_http_location` 避免泄露预签名参数；[routes/dl2.py](./backend/app/api/routes/dl2.py) 仅在 `DL2_DEBUG_HEADERS=1` 时输出 `X-DL2-Account-Id`；
>    - **m6 / m7**：[runner.py](./backend/app/services/monitor_organize/runner.py) 异常分支先 `db.rollback()` 并重载 ORM 对象避免 `PendingRollbackError` 卡死；[library_repair/service.py](./backend/app/services/library_repair/service.py) 定向重刮削改为按文件名 SQL 分批精确筛选、仅允许完整相对路径或单层账号前缀匹配、拒绝多账号同名冲突；
>    - **I-1 / I-3 / K-1**：[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 补齐 `dl2_url_token` 显隐输入/一键 24 位随机生成/复制/清空与「开启 vs 不开启」双栏使用说明；[swallow_baseline.json](./backend/scripts/swallow_baseline.json) 净收紧至 **`218/218`**；清理残留 `backend/Users/` 测试目录并写入 [.dockerignore](./.dockerignore)。
>
> **二、4 项核心新功能与体验升级**：
> 7. **监控整理支持自定义 `$XXX` 魔法正则规则**：[naming.py](./backend/app/services/monitor_organize/naming.py)、[planner.py](./backend/app/services/monitor_organize/planner.py)、[runner.py](./backend/app/services/monitor_organize/runner.py) 与 [identify.py](./backend/app/services/monitor_organize/identify.py) 全面打通设置页内置及自定义 `$XXX` 规则；[OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 模板区新增「套用 `$规则`」下拉与「一键套用 MP 多版本格式」按钮。
> 8. **监控整理 ↔ 追剧任务综艺命名与重命名规则彻底同源同步**：[guessit_fallback.py](./backend/app/extensions/runtime/guessit_fallback.py)、[task_executor.py](./backend/app/extensions/runtime/task_executor.py)、[drama_executor.py](./backend/app/extensions/runtime/drama_executor.py)、[task_share_preview.py](./backend/app/services/task_share_preview.py) 与 [task_transfer_plan.py](./backend/app/services/task_transfer_plan.py) 统一读取全局/单任务覆写的 `variety_episode_mode`（`slot` Emby 4 位槽位编号 / `per_file` / `per_period`）与 `variety_extra_policy`（`same_season`/`season00`/`exclude`），共用 `compute_variety_slot_episode()`，并修复 `task_transfer_plan.py` 漏载 DB 自定义规则；新增内置规则 **`$VARIETY_SLOT`**；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 绑定 `$KEY` 实时同步并新增「🎭 综艺命名策略」配置区与示例说明。
> 9. **统一媒体画质标签引擎（HDR/SDR/杜比多版本分离）+ MoviePilot 风格自动保留预设**：新增共享提取器 [media_tags.py](./backend/app/services/media_tags.py)，精准区分 `DV.HDR`/`DV`/`HDR10+`/`HDR10`/`HDR`/`HLG`/`HDRVivid`/`SDR`、`60fps`/`120fps`、`10bit`、分辨率、片源、音视频编码与制作组，兼容全部标准变量与 MoviePilot 驼峰别名（`{videoFormat}`, `{videoCodec}`, `{audioCodec}`, `{effect}`, `{edition}`, `{resourceTeam}`, `{hdr}`, `{fps}`, `{media_tags}`）；`naming.render_template()` 改用宽容 `_SafeFormatDict` + 自动清理多余点号/空括号，根治单个未知变量导致整条模板退回默认；新增内置规则 **`$AUTO_MEDIA_TAGS`**（[magic_regex.py](./backend/app/services/magic_regex.py) / [magic_rename.py](./backend/app/extensions/runtime/magic_rename.py)）并同步更新 [TmdbSection.vue](./frontend/src/components/business/settings/system/TmdbSection.vue)、[MagicRegexSection.vue](./frontend/src/components/business/settings/system/MagicRegexSection.vue) 与 [DocsPage.vue](./frontend/src/pages/DocsPage.vue)。
> 10. **手机端首页 Hero 状态指标 2 列等宽网格重构**：[HomePage.vue](./frontend/src/pages/HomePage.vue) 移动端（`<sm`）由不均匀胶囊换行改为整齐 2 列双行等宽卡片网格（5 项时「空间使用」自动横跨 2 列避免落单），桌面端保持横向胶囊丝带。
>
> **验证基线**：新增 [test_v2398_bugfix_and_audit.py](./backend/tests/test_v2398_bugfix_and_audit.py)，13 个关联 pytest 套件 `105/105` 全绿；5 道静态门禁 0 报错（`F823_F821_STATIC_CHECK_OK`、`SWALLOW_BASELINE_OK 218/218 new=0`、`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK missing=0`、`ARCHITECTURE_BOUNDS_OK`）；OpenAPI `413` 路由零增删；`corepack pnpm build`（`gen-types` + `vue-tsc -b` + `vite build`）0 报错。

---

## [v2.39.7] - 2026-12-03（增量审计 4 项 Major + 4 项 Minor 全面收口：并行预取断连零泄漏/防刷链惊群/短读续拉 + 旧 CAS 迁移直达缓存与报错透出 + 反代 Content-Length/并发锁与探针降级，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI `413` 路由零增删）。
>
> **4 项 Major 修复**：
> 1. **[Major-1] 并行预取取消刷链连接防泄漏**：[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) `_open_segment()` 将 401/403/412 刷链与重试逻辑整体纳入 `try ... except BaseException:` 保护，客户端断连/seek 抛出 `asyncio.CancelledError` 时确保立即 `aclose()` 尚未移交的 `resp` / `retry_resp`，消除连接泄漏。
> 2. **[Major-2] 刷链失败单飞防惊群与防冷却误扣**：`_open_segment()` 在 `refresh_lock` 内引入 `refresh_attempt_epoch` 与 `last_refresh_ok`（无论成功或失败均推进 epoch），同批并发任务遇 401/403/412 且刷链失败时其余等待协程直接短路退出，且经 `_report_auth_error_once()` 仅上报一次 `on_auth_error()`，避免 N 路抖动瞬间打穿连续 3 次冷却阈值。
> 3. **[Major-3] 窗内短读自动续拉 + `Content-Range` 与字节上限校验**：`_fetch_window()` 补齐有限次（最多 3 次）窗内剩余区间续拉循环，避免 CDN 提前收流触发提前 EOF 断播；同时严格校验 206 `Content-Range` 起始偏移匹配当前请求起点，并按 `win_end - win_start + 1` 硬截断单窗缓冲上限。
> 4. **[Major-4] 旧 CAS 迁移直达已知缓存并杜绝下载异常伪报 `not_found`**：[native_cas.py](./backend/app/services/native_cas.py) `migrate_legacy_casx_files()` 直接把 `(account_id, fid, full_path)` 传入 `resolve_or_convert_legacy_cas_from_cloud()` 避免剥离 `cas/` 后二次查缓存失配；`_download_small_cloud_cas_bytes()` 同步补齐 `/{cas_root_dir}/{norm}` 候选路径兜底，并严格区分「缓存未命中（`not_found`）」与「侧车下载失败（`download_failed`，透出真实 HTTP 状态码或异常原因）」。
>
> **4 项 Minor 与线上影视发现修复收口**：
> 5. **[Minor-1] 反代未压缩 `HEAD`/`206` 保留 `Content-Length`**：[dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py) 仅在上游响应含 `content-encoding` 或 `transfer-encoding: chunked` 时剥离 `content-length`，其余未压缩透传响应原样保留 `Content-Length`。
> 6. **[Minor-2] 反代并发状态锁与保存期端口拦截**：`_STATE_LOCK` 升为 `threading.RLock()`，`get_reverse_proxy_status()` 加锁快照避免并发 `reload` 竞态，`_serve_one()` 回写状态前核对 `info.get("server") is server_obj`；[dl302_settings.py](./backend/app/services/dl302_settings.py) `validate_proxy_targets()` 兼容旧 `url`/`listen_port` 入参，并在保存阶段拦截越界端口与内置保留端口 `5115`/`8000`（新增注册错误码 `DL302_PROXY_TARGET_LISTEN_ADDR_INVALID`）。
> 7. **[Minor-3] 实事求是口径与峰值内存/响应头细节**：明确 `DL2_PROXY_PARALLEL` 默认 `1` 保持纯串行、`>1` 为实验性可选多路并行有界 Range 预取且对全部反代驱动（夸克/UC/光鸭）生效（NAS 实机高并发压测按需开启验证）；`_iter_parallel_windowed_segments()` 先释放 `view`/`data` 再 `_refill()` 严格收紧峰值内存；单窗已覆盖 `target_end` 时（0 并行任务）不输出 `X-DL2-Parallel` 头。
> 8. **[Minor-4] 探针如实反映反代异常**：[health.py](./backend/app/api/routes/health.py) `/api/health/probes` `dl302` 探针在 `REVERSE_PROXY_302_ENABLED=1` 时改为统计 `listening=True` 真实端口数，并在存在 `last_error` 时如实标记降级与原因。
> 9. **修复「影视发现」豆瓣电影榜空海报/仅 3 条兜底数据**：豆瓣上游 `rexxar/api/v2/subject/recent_hot/movie` 接口现已返回空列表，导致页面落入 3 条无海报模拟数据；[douban_client.py](./backend/app/thirdparty/douban_client.py) 现自动回退至豆瓣官方 `movie/recommend` 与 `subject_collection`（`movie_showing`/`movie_top250`），兼容提取 `pic` / `cover.url` 与 `card_subtitle` 年份并过滤广告卡，同步消除 1 处静默 `except`（`swallow_baseline` 由 `220` 净降至 `219`）。
> 10. **手机端系统设置二级分组对齐**：[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 手机端不再将 9 个设置项全铺成多行胶囊，改为与网页端一致的两级分类（顶行 3 大分组「识别与规则 / 通知与搜索 / 网络与系统」分段栏 + 次行当前分组子项横向胶囊，搜索态仍按分组展示匹配结果）。
>
> **验证基线**：在 [test_three_issues_proxy_parallel_cas139.py](./backend/tests/test_three_issues_proxy_parallel_cas139.py) 新增 6 条回归单测覆盖全部 Major-1..4 与 Minor-1..4，11 个关联 pytest 套件 `77/77` 全绿；5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK 220/220 new=0`、`CROSS_MODULE_CALLS_OK 0 issues`、`ERROR_CATALOG_OK missing=0`、`ARCHITECTURE_BOUNDS_OK`）；OpenAPI `413` 路由零增删。

---

## [v2.39.6] - 2026-12-03（后端架构重构 Batch C3+C1 + 反代 8097/流式并行预取/移动 139 秒传 3 项修复提速 + 前端「方案 A」归位与电影卡降噪，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 413 路由，Schema 零破坏）。
>
> **后端架构重构 Batch C（C3 + C1）与审计 Minor 收口**：
> 1. **监控整理流水线 4 阶段拆解（方案 C3）**：新增纯逻辑规划模块 [planner.py](./backend/app/services/monitor_organize/planner.py)（无 DB 依赖可直接单测），将 [runner.py](./backend/app/services/monitor_organize/runner.py) 1,008 行 `run_task()` 拆解为 `load_context` → `_run_scan_and_plan_stage` → `execute_plan` → `run_post_actions_stage`（缩至 127 行，统一 LF 换行并对齐 `execute_plan` 分批 `db.flush()` + R2-21 后处理前 `db.commit()` 事务边界注释）；顺手修复 `variety_extra_policy="exclude"` 决策精确计入 `stats["skipped"]`、`record.status="skipped"` 与 `dest_path=None`（Minor-1）。
> 2. **追剧路由瘦身与反向依赖消除（方案 C1）**：[api/routes/tasks.py](./backend/app/api/routes/tasks.py) 由 2,584 行拆薄至 **506 行**，业务下沉至 3 个独立 Service：[task_share_preview.py](./backend/app/services/task_share_preview.py)、[task_stream_runner.py](./backend/app/services/task_stream_runner.py)（内部短事务统一走 `session_scope(bind=..., auto_commit=False)`）与 [task_drama_ops.py](./backend/app/services/task_drama_ops.py)，清零 `tasks.py` 全部 4 处裸线程与 18 处裸 `SessionLocal()`；[telegram_bot/actions.py](./backend/app/services/telegram_bot/actions.py) 改调 `task_share_preview` 消除反向导入，并向下锁死 [architecture_baseline.json](./backend/scripts/architecture_baseline.json)（`NO_SERVICE_IMPORT_API: 4→3`、`NO_ROUTE_RAW_THREAD: 5→1`、`NO_ROUTE_RAW_SESSION: 26→8`）。
>
> **播放通道与 139 CAS 秒传 3 项线上修复/提速**：
> 3. **可选反代 8097 修复**：[dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py) 响应侧 `_HOP_BY_HOP` 剥离 `content-encoding`（解决 `httpx` 自动解压后仍透传 `Content-Encoding: gzip` 导致 yamby 等客户端报 `0x7b22 != 0x1f8b`）；加固 `_stop_all_locked()`（`timeout_graceful_shutdown=2` + `force_exit` + 底层 socket 释放轮询）保证连续 `reload_reverse_proxy()` 幂等；与 [dl302_settings.py](./backend/app/services/dl302_settings.py) 统一规整 `proxy_targets` 为 `target_url` + `listen_addr`（兼容读旧 `url` / `listen_port`）。
> 4. **流式反代多路并行有界 Range 预取（实验性可选）**：[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 新增 `DL2_PROXY_PARALLEL`（默认 `1` 保持纯串行兼容，`>1` 为可选并行预取且对全部反代驱动夸克/UC/光鸭生效），采用滑动窗口 N 路并发预取 + 严格 FIFO 按 offset 升序分块输出 + 背压控制；[dl2_redirect.py](./backend/app/services/dl2_redirect.py) `/api/dl2/stats` 新增 `parallel_windows` 与 `prefetch_bytes` 实时计数（并行取消泄漏/刷链惊群/短读续拉已于 `v2.39.7` 收口修复）。
> 5. **移动 139 旧版 CAS 秒传协议修复**：[cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 严格对齐官方 OpenList `drivers/139` 实现，修正 `/hcy/file/create` 的 `contentType="application/octet-stream"`、`parallelUpload=False` 并移除 `partInfos` 中非协议字段 `start`/`end`。
>
> **前端交互与功能归位（方案 A + 电影订阅降噪）**：
> 6. **「方案 A」功能归位与孤儿清理**：[SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 与 [TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue) 精简冗余二级 Tab 改为「重命名正则规则」（旧 `?section=transfer` 自动跳转并删除零引用孤儿 `TransferSection.vue`）；[TasksPage.vue](./frontend/src/pages/TasksPage.vue) 全局策略栏直接接入「跳过已转存历史」开关；[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue)「CAS 设置」接入 `CAS 复制下载模式（流式/下载）`；同步更新 [MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue) 与 [CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue) 深链。
> 7. **电影订阅卡片降噪**：[TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue) 对电影类订阅（`tmdb_media_type === 'movie'`）隐藏「未关联剧集 · 关联 TMDB 剧集后可显示更新进度」占位条并保持底部操作栏对齐。
>
> **验证基线**：新增 [test_monitor_organize_planner.py](./backend/tests/test_monitor_organize_planner.py) 与 [test_three_issues_proxy_parallel_cas139.py](./backend/tests/test_three_issues_proxy_parallel_cas139.py)，全部 5 道静态门禁 0 报错（`SWALLOW_BASELINE_OK 220/220`、`CROSS_MODULE_CALLS_OK 0 issues`、`ARCHITECTURE_BOUNDS_OK`）、OpenAPI 413 路由 Schema SHA-256 逐字节零回归、关联 pytest 全绿、`corepack pnpm build`（含 `vue-tsc`）0 报错。

---

## [v2.39.5] - 2026-12-03（后端架构重构 Batch A+B 底座与统一后台作业引擎 + 审计二轮收口 + 前端工作流编排归位「整理」，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 413 路由，Schema 零破坏）。
>
> **Batch A — 后端底座升级与架构边界棘轮门禁**：
> 1. **统一短事务封装（`session_scope` / `session_from_db`）**：[runtime.py](./backend/app/db/runtime.py) 与 [session.py](./backend/app/db/session.py) 支持自定义 `bind` 独立短会话与 `writer_module` 写锁追踪，完成 [drive_accounts.py](./backend/app/services/drive_accounts.py) 与 [workflows/engine.py](./backend/app/services/workflows/engine.py) 试点迁移（并确保步骤提交完整落于 `heavy_write_slot` 保护内，同时静默 `except` 基线由 `221` 净降至 `220`）。
> 2. **统一网盘 HTTP 重试与限流入口**：[base_adapter.py](./backend/app/extensions/adapters/base_adapter.py) `_request_with_retry()` 增强 `throttle`/`jitter`/`should_retry_response` 并收窄重试异常集合为瞬时网络故障（`InvalidURL` 等确定性配置错误快速失败）；[aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py)、[quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py)、[uc_adapter.py](./backend/app/extensions/adapters/uc_adapter.py)、[xunlei_adapter.py](./backend/app/extensions/adapters/xunlei_adapter.py) 统一收拢到基类重试，其中 UC/迅雷非幂等写请求不再对 HTTP `500` 盲目重试。
> 3. **惰性 gRPC 隔离**：[dl302_grpc_client.py](./backend/app/thirdparty/dl302_grpc_client.py) 新增零导入开销的 `is_grpc_error`/`is_transient_grpc_error`，消除 [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 与 [sync_execution_recovery.py](./backend/app/services/sync_execution_recovery.py) 顶层 `import grpc`（保留 `DL302_GRPC_ADDR` 外部惰性兼容）。
> 4. **新增第 5 道静态门禁**：新增 [check_architecture_bounds.py](./backend/scripts/check_architecture_bounds.py) 与基线 [architecture_baseline.json](./backend/scripts/architecture_baseline.json)（纳入 `check_static_f823.py` 与 `scripts/run_tests.sh`），锁死 `NO_EAGER_GRPC_IMPORT=0`（硬零上限）与 `NO_SERVICE_IMPORT_API`/`NO_ROUTE_RAW_THREAD`/`NO_ROUTE_RAW_SESSION` 棘轮基线并支持模块/符号别名追踪。
>
> **Batch B — 统一后台异步作业引擎与双试点迁移**：
> 5. **统一 `BackgroundJobManager`**：新增 [background_jobs.py](./backend/app/services/background_jobs.py)，提供有界线程池（`max_workers=8`）+ 按 namespace `deque` 待调度队列（排队作业零占全局工作线程防饥饿）、锁内原子复检取消（消除 `cancel/start` TOCTOU）、原子 `on_duplicate="raise"` 冲突保护、`task_heartbeat` 联动、有界历史淘汰、取消态运行日志准确记为 `stopped` 及 [main.py](./backend/app/main.py) lifespan 优雅停机；并在 `/api/system/overview` 的 `queue.background_jobs` 暴露实时作业池统计。
> 6. **双试点迁移与前端取消态对齐**：[selfcheck/runner.py](./backend/app/services/selfcheck/runner.py) 与 [monitor_organize/renumber.py](./backend/app/services/monitor_organize/renumber.py) 迁入 `BackgroundJobManager`（保留原接口字段、409 原子并发冲突保护与 404 错误码）；前端 [SelfcheckCard.vue](./frontend/src/components/business/ops/SelfcheckCard.vue) 与 [v218Ops.ts](./frontend/src/api/v218Ops.ts) 补齐 `'cancelled'` 终态停止轮询，`render_selfcheck_markdown` 明确区分取消未完成。
>
> **前端导航调整**：
> 7. **「工作流编排」归位「整理」分组**：[navigation.ts](./frontend/src/constants/navigation.ts) 与 [CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue) 将「工作流编排」从「系统」调回「整理 / 整理与媒体库」分组，便于与监控整理、媒体库刮削同区高频使用。
>
> **验证基线**：新增 [test_arch_foundation.py](./backend/tests/test_arch_foundation.py) 与 [test_background_jobs.py](./backend/tests/test_background_jobs.py) 并同步修复 [test_v2190_fixes.py](./backend/tests/test_v2190_fixes.py) 历史断言，12 个回归套件 93/93 全绿、5 道静态门禁 0 报错、OpenAPI 413 路由 Schema SHA-256 逐字节零回归、`vue-tsc` + `pnpm build` 零报错。

---

## [v2.39.4] - 2026-12-03（「手动重匹配并刮削」弹窗新增快捷搜索 TMDB 并一键回填 ID / 标题 / 年份，零新迁移）

> **数据库迁移**：**零新迁移**（OpenAPI 保持 413 路由）。
>
> **新增体验**：
> - [StrmScrapeSection.vue](./frontend/src/components/business/scrape/StrmScrapeSection.vue)：「手动重匹配并刮削」弹窗内置 **快捷搜索 TMDB** 输入框（打开时自动按当前标题/文件名预填关键词，支持回车搜索多类型候选并展示海报缩略图、电影/剧集徽标、TMDB ID 与评分），点选候选后自动回填 `媒体类型 / TMDB ID / 标题 / 年份`，无需再去 TMDB 官网手动查 ID。

---

## [v2.39.3] - 2026-12-03（修复手机端 iOS Safari 快捷搜索框自动放大网页分辨率与弹窗过大问题，零新迁移）

> **数据库迁移**：**零新迁移**（OpenAPI 保持 413 路由）。
>
> **修复内容**：
> 1. **根治 iOS Safari 聚焦输入框自动放大网页**：[globals.css](./frontend/src/styles/globals.css) 为移动端（`<768px`）全部文本输入框/选择框强制最小 `font-size: 16px` 并启用 `-webkit-text-size-adjust: 100%`；[index.html](./frontend/index.html) 补齐 `viewport-fit=cover` 安全区适配；
> 2. **手机端快捷搜索弹窗紧凑化**：[CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue) 移动端打开不再强制弹出键盘引发视口跳动，列表高度改用动态视口 `max-h-[46dvh]`，新增醒目移动端 `✕` 关闭按钮并隐藏桌面快捷键底栏。

---

## [v2.39.2] - 2026-12-03（系统设置二级子分类重组：4 组 11 项 → 3 组 9 项 + 通知/缓存内部降噪，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 413 路由；全部旧 `?section=` 书签自动兼容跳转）。
>
> **交付范围**：
> 1. **系统设置侧栏瘦身（4 组 11 项 → 3 组 9 项）**：
>    - [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue) 与 [CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue)：重组为 **`识别与规则`**（`TMDB 设置` / `AI 识别配置` / `转存与命名规则`）、**`通知与搜索`**（`通知与企微应用` / `资源搜索与 HDHive`）、**`网络与系统`**（`网络与连接` / `插件管理` / `缓存与维护` / `登录页外观`）3 大分组；
>    - 移除与「运维与日志 → 备份与安全」100% 重复的「安全与凭据」空壳页，旧链接 `/settings?section=security` 自动跳转 `/logs?tab=backup`。
> 2. **合并小页 & 拆分超长页**：
>    - 新增 [NetworkAndConnectionsSection.vue](./frontend/src/components/business/settings/system/NetworkAndConnectionsSection.vue) 合并 `出站代理` 与仅 2 个输入框的 `OpenList 对接` 为「网络与连接」（旧 `?section=openlist` 自动落入 OpenList 子视图）；
>    - [NotificationsSection.vue](./frontend/src/components/business/settings/NotificationsSection.vue) 拆为 **`推送渠道与企微`** \| **`事件模板与浏览器推送`**（F-042 模板/免打扰 + WebPush）2 个子 Tab，消除 1300 行单页长滚屏；
>    - [CacheSection.vue](./frontend/src/components/business/settings/CacheSection.vue) 由 4 个零碎子 Tab 收敛为 **`缓存总览与清理`**（图片/分享/TMDB 缓存一屏总览清理）\| **`数据库维护`** 2 个子 Tab，并附直跳「运维中心 → 备份与安全」。

---

## [v2.39.1] - 2026-12-03（手机端玻璃拟态弹性胶囊底栏 UI 美化 + 6 项二级功能区合并降噪 + 3 项 MoviePilot 启发式轻量联动，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 413 路由；全部旧路由与 `?tab=` / `?section=` 书签自动兼容跳转）。
>
> **交付范围**：
> 1. **手机端通透玻璃拟态 UI 与弹性胶囊底栏**：
>    - [globals.css](./frontend/src/styles/globals.css)、[MobileNav.vue](./frontend/src/components/layout/MobileNav.vue)、[AppLayout.vue](./frontend/src/layouts/AppLayout.vue)：新增深/浅双主题玻璃拟态 Token（深色 `44%` / 浅色 `56%` + `22px` 背景模糊 + `1px` 内描边 + `15%` 上沿白光高光）；重构手机端底部悬浮导航为**弹性展宽胶囊底栏**（选中项平滑展宽显示图标+文案，未选中仅图标），统一二级弹出菜单与 `Ctrl+K` 快捷面板（[CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue)）为同材质玻璃浮层，并新增底栏 `⌘ 直达` 快捷入口；
>    - [HomePage.vue](./frontend/src/pages/HomePage.vue) 与 [MediaDiscover.vue](./frontend/src/components/business/drama/MediaDiscover.vue)：手机端热门分类胶囊支持横向滑动；海报卡片底部升级为**底图透色磨砂信息条 + 实色高对比主操作按钮**（确保主 CTA 不被玻璃弱化）。
> 2. **6 项二级功能区合并降噪（旧链接零破坏）**：
>    - **STRM 运维 6 → 3**：[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 原 6 个三级子页收敛为 `同步与预览` / `巡检与对账` / `设置与地址迁移` 3 组（附前缀不一致琥珀提醒点，兼容 `?sub=` 参数）；
>    - **运维与日志中心 6 → 4**：[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue) 合并为 `日志中心`（运行+审计）、`调度管理`（顶部实时状态条 + 24h 日历 + 配额限流）、`系统探针`、`备份与安全` 4 个主 Tab（兼容旧 `?tab=calendar|quota|audit`）；
>    - **115 磁力统一收口**：[TasksPage.vue](./frontend/src/pages/TasksPage.vue) 整合 `离线下载任务` 与 `磁力订阅与广告过滤` 至「追剧任务 → 115 磁力与离线」；
>    - **HDHive 账号迁入资源搜索**：拆出 [HdhiveAccountSection.vue](./frontend/src/components/business/settings/system/HdhiveAccountSection.vue) 并入 [ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue)；[SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue) 彻底消除杂项分组，由 8 Tab（3 组）瘦身为 **6 Tab（2 组：`自动追更` + `协作与求片`）**（旧 `?tab=magnet|hdhive` 自动跳转）；
>    - **Telegram 监控 4 → 3**：[TelegramPage.vue](./frontend/src/pages/TelegramPage.vue) 合并 `捕获记录与测试` 与 `运行与诊断日志` 为「捕获与诊断日志」并附直跳统一日志中心（兼容 `?tab=logs`）；
>    - **系统设置「识别与整理」4 → 3**：新增 [TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue) 合并 `转存设置` 与 `重命名规则` 为「转存与命名规则」（全设置 12 → 11 项，兼容 `?section=magic_regex`）。
> 3. **3 项轻量联动体验优化**：
>    - [navigation.ts](./frontend/src/constants/navigation.ts)：将「工作流编排」从「整理」移入「系统」分组，使「整理」聚焦于「监控整理 + 媒体库与刮削」两大高频入口；
>    - [TransferAndRenameSection.vue](./frontend/src/components/business/settings/system/TransferAndRenameSection.vue) 与 [MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue)：在规则与识别测试区互挂快捷关联导航条，一键横跳 TMDB 模板 / 重命名正则 / 转存策略 / 二级分类规则；
>    - [DriveFileTrashDialog.vue](./frontend/src/components/business/settings/DriveFileTrashDialog.vue) 与 [LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue)：网盘文件浏览器顶栏与文件夹行新增一键 **「重整此目录」**，自动携带 `account_id` 与目录路径直达「监控整理 → 库内重整」。

---

## [v2.39.0] - 2026-12-03（前端信息架构全面重组 + AI 智能体 P0/OpenCode/Anthropic 协议修复 + 全仓 4 处 F821 地雷清零与 F821 静态门禁，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`，OpenAPI 413 路由；所有旧路由、旧 `?tab=` / `?section=` 参数自动重定向，零破坏外部书签）。
>
> **交付范围**：
> 1. **主导航全面瘦身（17 项 → 12 项）与全局 `Ctrl+K` 功能直达面板**：
>    - [navigation.ts](./frontend/src/constants/navigation.ts)、[routes.ts](./frontend/src/router/routes.ts)、[Header.vue](./frontend/src/components/layout/Header.vue)、[AppLayout.vue](./frontend/src/layouts/AppLayout.vue)、[OnboardingTour.vue](./frontend/src/components/onboarding/OnboardingTour.vue)：
>      - 精简「整理」与「系统」分组二级菜单，将「说明文档」收拢至顶栏右上角用户菜单（路由 `/docs` 保留）；
>      - 新增 [CommandPalette.vue](./frontend/src/components/layout/CommandPalette.vue)（顶栏 `⌘K` 按钮或全局快捷键 `Ctrl+K` / `Cmd+K` 随时呼出），内置 46 个覆盖全站页面、子 Tab 与设置项的带别名直达入口（支持键盘 `↑↓` / `Enter` / `Esc` 及无匹配时一键转入「影视发现」搜片）。
> 2. **「媒体库与刮削」与「运维与日志」两大复合页合并**：
>    - [MediaTargetsPage.vue](./frontend/src/pages/MediaTargetsPage.vue)：合并原「NFO 刮削」与「媒体库目标/库健康周报」为单一「媒体库与刮削」页（`NFO 刮削` / `库健康周报` / `媒体库目标` 3 Tab），旧路由 `/tools/strm-scrape` 自动跳转至 `/tools/media-targets?tab=scrape`；
>    - [OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue) 与 [SchedulerCalendarSection.vue](./frontend/src/components/business/ops/SchedulerCalendarSection.vue)：合并原「运行日志与运维」「调度日历」「系统审计日志」为统一「运维与日志中心」（`运行日志` / `调度日历` / `调度与配额` / `系统探针` / `备份与安全` / `审计日志` 6 Tab），旧路由 `/scheduler` 与 `/settings?section=audit` 自动跳转。
> 3. **三大高频多 Tab 页面精简降噪 & 「系统设置」4 分组实时搜索**：
>    - [MonitorOrganizePage.vue](./frontend/src/pages/MonitorOrganizePage.vue)：原 8 个平铺 Tab 收敛为高频 **4 主 Tab**（默认落「整理任务」，依次为 `整理任务` / `监控源` / `库内重整` / `整理看板`）+ 右侧「规则与工具 ▾」收纳菜单（`分类规则` / `任务模板` / `冗余区` / `识别测试`）；
>    - [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue)：原 7 个平铺 Tab 精简并按常用度重排为 **4 主 Tab**（`STRM 运维` 置顶第 1 位、`302 直链与加速`、`播放分析`[页内切换统计/日志/质量]、`进阶工具`[页内切换 CAS/反代]），兼容全部旧 `?tab=cas|proxy|telemetry|sessions|quality` 深链；
>    - [SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue)：原 8 个平铺 Tab 按场景归类为 **3 组**（`自动追更` / `协作与求片` / `磁力与扩展`）+ 组内胶囊切换；
>    - [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue)：将原 13 项平铺设置重组为 **4 大语义分组**（`识别与整理` / `通知与资源` / `网络与扩展` / `系统与外观`），默认落于高频「TMDB 设置」，顶部新增关键词实时过滤输入框（「审计日志」自动跳转至运维中心）。
> 4. **P0 AI 智能体对话 500 根因修复 + 全仓 4 处 F821 地雷清零 + OpenCode / Anthropic 协议收口 + F821 静态门禁**：
>    - **P0 修复**：[ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py) `_run_agent_loop()` 修正 `session.id` → `int(sess.id)`，根治 `/api/ai-agent/sessions/{id}/chat`、审批续跑、Telegram `/ai` 与企微 AI 对话 `NameError → HTTP 500`；
>    - **4 处 F821 未定义名称清零**：[telegram_capture.py](./backend/app/services/telegram_capture.py) 补 `from app.models.task import Task`（修复 TG 捕获分享链接后台异步转存 `NameError`）；[aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py) 补 `import random`（修复限流/网络抖动重试 `NameError`）；[drive_accounts.py](./backend/app/services/drive_accounts.py) 与 [task_heartbeat.py](./backend/app/services/task_heartbeat.py) 补 `import logging` 与 `logger = logging.getLogger(__name__)`；
>    - **OpenCode / Anthropic 协议修复**：[ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py) 收窄主动注入 OpenCode 请求头条件为仅 `_is_opencode_url(safe_base)`（停止向 DeepSeek/OpenAI 等普通供应商注入 `x-opencode-*` 与伪装 UA），为 `_call_responses()` 补齐 400 `MissingSessionID` 被动自愈重试；`_messages_to_anthropic_payload()` 合并同一轮并行 `tool_calls` 的多条 `tool_result` 进单条 `user` 消息并过滤空 `assistant` 文本块；[ai_agent/config.py](./backend/app/services/ai_agent/config.py) `test_agent_connection()` 补全 `anthropic_messages` 提示文案；
>    - **新增 F821 永久防回归门禁**：[check_static_f823.py](./backend/scripts/check_static_f823.py) 集成基于标准库 `symtable` 的全仓 F821 未定义名称扫描（兼容 Python 3.14 过滤 `__conditional_annotations__` 等合成符号）。
> 5. **验证与基线**：
>    - 新增 [test_v2390_fixes.py](./backend/tests/test_v2390_fixes.py)，`test_v2290_ai_agent.py` + `test_v2390_fixes.py` + `test_v2384_features.py` + `test_v2383_audit_fixes.py` 全部通过；F821 全仓扫描 **0 命中**，全部静态门禁与前端 `vue-tsc -b && vite build` 全绿，OpenAPI 保持 **413** 路由。

---

## [v2.38.4] - 2026-12-02（媒体库指定文件夹「重命名 / 移动位置 / 定向重刮削」三开关一站式重整 + Issue #4 综艺加更/衍生版独立归入 Season 00 或排除不入库，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`；全局及任务级综艺加更策略覆盖复用 `SystemConfig(config_key="monitor_organize_settings")`）。
>
> **交付范围**：
> 1. **媒体库「指定文件夹一键重整与定向重刮削」（三开关自由组合）**：
>    - [library_repair/service.py](./backend/app/services/library_repair/service.py)、[routes/library_repair.py](./backend/app/api/routes/library_repair.py)、[core/error_catalog.py](./backend/app/core/error_catalog.py) 与 [ai_agent/tools.py](./backend/app/services/ai_agent/tools.py)：
>      - 升级 `/api/library-repair/preview` 与 `/api/library-repair/apply`（含后台异步进度任务与内置 AI 智能体工具 `preview_library_repair`/`apply_library_repair`），新增 **`do_rename`**（可选规范重命名）、**`do_move`**（可选移动位置）+ **`target_dir`**（可选自定义目标目录，留空则按标准媒体库结构归档；拒绝 `/` 与 `..` 穿越，报错 `400 LIBRARY_REPAIR_INVALID_TARGET_DIR`）、**`do_scrape`**（可选定向重刮削 NFO + 海报/剧照）+ **`scrape_overwrite`**（默认覆盖）；三个开关全部关闭时返回 `400 LIBRARY_REPAIR_NO_ACTION`；
>      - 支持全部 7 种非空组合（纯重刮削 `action="scrape_only"` 免跑 TMDB/AI 识别直达、纯移动至自定义 `target_dir`、纯原地改名、或三合一）；定向重刮削严格仅匹配本批次选中的目标 `.strm` 路径（绝不盲扫全库），若本地未匹配到对应 `.strm` 则如实返回 `ok=False` 与明确提示（杜绝伪绿）；
>      - 真正接通 `refresh_emby=True` 调用 `media_post.refresh.refresh_all_enabled()` 刷新外部 Emby/Plex/飞牛媒体库，并把自定义 `target_dir` 同步纳入写后目录缓存刷新；
>    - [opsCenter.ts](./frontend/src/api/opsCenter.ts) 与 [LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue)：新增「重新命名 / 移动位置（含自定义目标目录输入）/ 重新刮削（含覆盖开关）」三独立卡片开关、`仅重刮削` 预览页签与标签、以及执行结果区的重刮削与媒体库刷新统计卡片。
> 2. **GitHub Issue #4 彻底收口：综艺加更/衍生版独立归入 `Season 00 (Specials)` 或排除不入库**：
>    - [episode_seq.py](./backend/app/services/monitor_organize/episode_seq.py) 与 [system_settings.py](./backend/app/services/system_settings.py)：新增 `variety_extra_policy`（`same_season` 同季保留 / `season00` 独立归入 `Season 00` 特别篇 / `exclude` 排除跳过不入库）与 `variety_extra_keywords` 自定义附加关键词（默认内置加更版、先导片、花絮、纯享版、未播版、抢先/抢鲜版、沉浸版、彩蛋、番外等，不影响正片上/中/下）；
>    - [runner.py](./backend/app/services/monitor_organize/runner.py) 与 [media_post/nfo.py](./backend/app/services/media_post/nfo.py)：实时监控整理按任务级优先于全局策略自动将加更版标为跳过（`exclude`）或自动切入 `Season 00` + `S00E...`（`season00`）；Season 00 特别篇写 NFO 时自动按真实期号回退查原季 TMDB 简介/剧照并写入 `<season>0</season>` 与 `<lockdata>true</lockdata>`；
>    - [renumber.py](./backend/app/services/monitor_organize/renumber.py)、[routes/monitor_organize.py](./backend/app/api/routes/monitor_organize.py)、[schemas/monitor_organize.py](./backend/app/schemas/monitor_organize.py) 与 [ai_agent/tools.py](./backend/app/services/ai_agent/tools.py)：存量综艺重编号（含异步进度与 AI 工具 `renumber_variety_library`）全面支持 `extra_policy`（`season00` 自动改名 `S00E...` 并移入同级 `Season 00` 目录含落地校验，`exclude` 跳过保留原文件不动，返回 `moved_to_specials` 与 `excluded` 统计）；`GET/PUT /api/monitor-organize/episode-mode` 与整理任务增改查克隆全链路同步打通；
>    - [monitorOrganize.ts](./frontend/src/types/monitorOrganize.ts)、[api/monitorOrganize.ts](./frontend/src/api/monitorOrganize.ts)、[VarietyRenumberPanel.vue](./frontend/src/components/business/tools/VarietyRenumberPanel.vue) 与 [OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue)：补齐全局/单任务/存量重编三处「加更/衍生版处理策略」与附加关键词配置界面，明细表支持 `待移 Season 00` / `已移 Season 00` / `已排除` 状态展示。
> 3. **验证与基线**：
>    - 新增 [test_v2384_features.py](./backend/tests/test_v2384_features.py) 覆盖库内重整 7 种开关组合、越界/全关拒绝、定向重刮削、Emby 刷新、综艺 `season00`/`exclude` 实时整理与存量重编、NFO 特别篇回退及零迁移配置持久化；OpenAPI **413** 路由，四道静态门禁与 `pnpm build` 全绿。

---

## [v2.38.3] - 2026-12-02（夸克 TV 真 302 与内外网多码率 + `/dl/` Token 鉴权 + 旧版 CASX 139 本盘秒传迁移 + STRM 目录预览 + Telegram 统一出站代理与透明代理文案 + 聚影/企微/D-53/O-4 及 22 项审计收口版，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`）。
>
> **交付范围**：
> 1. **Telegram 代理统一收敛与透明代理/业务报错分级优化（GitHub Issue #1）**：
>    - 移除 Telegram 机器人、MTProto 个人号监控与 Telegram 通知的独立代理表单项，全部统一复用「设置 → 出站代理」，保存出站代理后自动热重载 Bot 与 MTProto；
>    - [core/outbound.py](./backend/app/core/outbound.py) 新增环境代理检测（尊重 `NO_PROXY`、脱敏凭据、兼容 IPv6 与畸形端口防崩），出口摘要区分 `outbound_proxy` / `env_proxy` / `direct`（`直连（沿用容器/宿主机网络，兼容透明代理）`）；修复 `test_outbound_proxy()` 对已保存带密码代理掩码 `***@` 的口令还原；
>    - [telegram_bot/config.py](./backend/app/services/telegram_bot/config.py)、[telegram_bot_manager.py](./backend/app/extensions/runtime/telegram_bot_manager.py)、[routes/telegram.py](./backend/app/api/routes/telegram.py)：`humanize_telegram_error()` 先判网络/代理特征再判业务码，`409 Conflict`/`401`/`chat not found` 明确标注“已连通 Telegram API”并附 `409` 排查建议（`/deleteWebhook` 与旧实例）。
> 2. **STRM 目录预览（磁盘 vs 计划 Dry-Run）、80T 大库后台异步同步、可调扫盘间隔/并发与手动安全暂停续扫**：
>    - [dl302_strm.py](./backend/app/services/dl302_strm.py) 与 [routes/dl302_settings.py](./backend/app/api/routes/dl302_settings.py)：新增 `GET /api/dl302/strm/preview`（本地磁盘 vs 计划目录 6 项差异统计 + 各账号 `lsdir` 缓存诊断）与 `GET /api/dl302/strm/file-preview`（限 64 KiB 字节读、逐段拦截软链与 `.` 隐藏目录/文件）；新增后台异步 STRM 同步任务接口（`POST /api/dl302/strm/sync/jobs`、`GET /jobs/active`、`GET /jobs/{job_id}`、`POST /jobs/{job_id}/pause`），彻底消除超大云盘首次扫盘 HTTP 超时，支持按账号筛选、单账号请求间隔（`0.2–30s`，单账号内严格串行防 115 风控）与跨账号并发线程数（`1–4`）调优；修复 `mode="incremental"` 对已完成首扫的纯静态归档库误回退重扫的隐患；
>    - [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py)、[drive_account_lsdir_static_state.py](./backend/app/services/drive_account_lsdir_static_state.py) 与 [drive_account_lsdir_refresh_status.py](./backend/app/services/drive_account_lsdir_refresh_status.py)：为纯静态大库同步补齐断点保存/续扫与手动安全暂停（`status="paused"` 保留完整分片断点且强制保护禁删旧 `.strm`）；前端 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 升级实时可视化进度面板（已扫/队列剩余目录、已缓存条目、速率、写 `.strm` 进度、断点续扫横幅与安全暂停按钮），[DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 内嵌「动静分离路径推荐填法」指引，[StrmDirectoryPreviewCard.vue](./frontend/src/components/business/settings/StrmDirectoryPreviewCard.vue) 支持单账号一键刷缓存。
> 3. **夸克实战四项修复：空静态缓存首扫 + TV API 真 302 + 内外网多码率 + `/dl/` Token 鉴权**：
>    - [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py)：静态缓存为空时自动放行首次扫描（含 `static_lsdir_cache_path == lsdir_cache_path`），STRM 生成补充账号明细与空缓存告警，`dl2_redirect` 候选路径补齐 `strm_scan_path`；
>    - [quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py)：新增 `tv_get_download_info()`（TV OpenAPI 真 302）与 `tv_get_streaming_info()`（4k/super/high/low 转码流），新增实例级 `_tv_refresh_lock` 并发续期去重、刷新统一落库、异常保留 `[errno=...]`/`[status=...]` 支持中文报错自动续期；外网转码流不可用或纯 Cookie 账号自动平滑降级原画（`X-DL2-Quality: fallback-raw`）；
>    - [dl2_redirect.py](./backend/app/services/dl2_redirect.py)、[routes/dl2.py](./backend/app/api/routes/dl2.py)、[dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py)、[library_migrate.py](./backend/app/services/library_migrate.py)、[default](./default)、[backup_restore.py](./backend/app/services/backup_restore.py)：`.m3u8` 转码流 `HEAD` 禁止回填原片体积且不吐 `Accept-Ranges`；`is_ip_intranet` / `is_client_intranet` 解包 IPv4-mapped IPv6（`::ffff:192.168.x.x`）；新增 `QuarkIntranetTransport`（`auto/redirect/proxy`，默认 `auto`）与客户端 Range 形态决策——夸克无界 `bytes=N-` / 超大（>64 MiB）Range 强制走 8 MiB 窗口反代（彻底消除 Emby 播放 2–18 秒因夸克单连接 ~100 KB/s 限速卡停），小有界 Range 与 `HEAD` 保持 307；修复可选纯 Python 反代 `dl2_reverse_proxy.py` `listen_addr`（`:8097`）字段解析缺失、非主线程 uvicorn `install_signal_handlers` 导致未真实 bind 与伪绿 `running=True` 问题（新增本地 TCP 自连校验与真实 `last_error` 透出）；新增 `dl2_url_token` 常量时间鉴权（`?token=` / `X-DL2-Token` → `403 DL2_TOKEN_INVALID`），并全链路打通 `.strm` 拼接、预热/反代 `_STRM_DL_RE` 剥离 query、跨盘搬迁自动注入 `X-DL2-Token`、`POST /api/dl2/resolve` `proxy_url` 附 Token、Nginx `dl302_json` 日志改 `$uri` 脱敏、DB 瞬时异常保旧缓存防 Fail-Open 及备份脱敏清理 `Dl2UrlToken`。
> 4. **旧版 CASX `.cas` → 移动 139 本盘 SHA256 秒传 → 本地 `cas_store` → `/dl2/cas` 播放闭环**：
>    - [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 与 [native_cas.py](./backend/app/services/native_cas.py)：修复移动 139 秒传真实方法 `_personal_kd_post("/hcy/file/create", payload, parent_fid)` 与根目录 `"/"`，补齐 `/hcy/file/create` 必需的分片元数据 `partInfos`（<=30 GiB 按 100 MiB、>30 GiB 如 53.3 GB 原盘按 512 MiB 分片且初始封顶 100 片，附 `start`/`end` 与 `parallelHashCtx.partOffset`），彻底解决「分片列表不允许为空」导致的旧 `.cas` 秒传全失败问题，并在未命中/失败时透传上游原始 `code`/`desc`；独立解析旧版 CASX 侧车并将源账号排首位本盘秒传，严禁将 572B 侧车本身写入 `sources`；统一剥离 `strm_scan_path` 与大小写不敏感 `cas/`/`CAS/` 前缀消除双前缀死循环；新增 `/dl2/cas` `dl2_single_flight`、按路径互斥锁 + 锁内双检 + 同目录临时文件 `os.replace()` 原子写盘；新增 `POST /api/dl302/cas/migrate-legacy`（`dry_run` + 仅扫启用号 + 复用适配器 + 单批上限 200），STRM 生成自动跳过未纳管 `.cas` 及 `_legacy_casx` 目录，无法转换的旧 `.cas` 播放返回 `422 DL2_CAS_LEGACY_UNCONVERTED`。
> 5. **聚影 `X-App-Id` 清空、签到 401 暂停与指数退避、企微/飞书裸 Key 兼容、D-53 与 O-4 收口**：
>    - [resource_search.py](./backend/app/services/resource_search.py)、[resource_search_providers.py](./backend/app/services/resource_search_providers.py)、[ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue)：允许以 `""`/`None` 真正清除 `X-App-Id` 等非密文字段；定时签到遇 401/403 自动暂停并在更新凭据后自动恢复（`list_sources` 透出 `checkin_auth_paused`/`checkin_backoff_until`），5xx/网络失败按 30m→24h 指数退避；聚影/RE0 全路径补齐 `validate_outbound_url(..., resolve_dns=True)` 与 `allow_redirects=False`；
>    - [legacy_notify.py](./backend/app/services/notifications/legacy_notify.py)、[notifications/settings.py](./backend/app/services/notifications/settings.py)、[routes/notifications.py](./backend/app/api/routes/notifications.py)、[wecom_agent.py](./backend/app/services/wecom_agent.py)、[routes/ai_agent.py](./backend/app/api/routes/ai_agent.py)、[NotificationsSection.vue](./frontend/src/components/business/settings/NotificationsSection.vue)：`wecom_bot()` 与 `feishu_bot()` 同时支持裸 Key UUID 与完整 URL、保存期纳入 `FSKEY` URL 校验、异常经 `_mask_notify_error()` 全量脱敏；通知配置页重构为「6 个常用渠道置顶 + 12 个小众渠道默认折叠（已配置自动展开）」，将「企业微信应用（推送）」与「企业微信双向 AI 对话」**彻底收发合一为一张统一配置弹窗**（按字段填一份 CorpID/AgentID/Secret/API 代理地址自动同步 `QYWX_AM` 告别逗号拼接，修复 `POST /notifications/test` 显式测已配置未启用渠道误报 `CHANNEL_ID_UNKNOWN`）；新增 `/api/inbound/wecom` 最近回调诊断记录、白名单大小写容错与空白名单预警，并补齐**企业微信应用底部自定义菜单**（`GET/DELETE /api/ai-agent/wecom/menu`、`POST /api/ai-agent/wecom/menu/sync` 一键下发默认 3 栏菜单或自定义 JSON，`MsgType=event/Event=click` 回调直调 AI 智能体；针对 MoviePilot 类仅转发 `/cgi-bin/menu/create` 的代理自动兼容 `/cgi-bin/menu/get` 404 降级展示本地最近同步快照与友好提示）；
>    - **D-53 & O-4 & AI 智能体/OpenCode Zen 兼容 & 追剧详情选链/综艺 TMDB 兜底重命名 & `renumber` 崩溃修复**：
>      - [library_health.py](./backend/app/services/library_health.py) 拒绝 `..` 路径穿越、强校验 `is_path_within`、转义 SQL `LIKE` 并对不存在目录返回 `404 LIBRARY_HEALTH_ROOT_NOT_FOUND`；[workflows/engine.py](./backend/app/services/workflows/engine.py) 在冲突检测复用 `validate_workflow_steps()`；
>      - [ai_agent/tools.py](./backend/app/services/ai_agent/tools.py) 与 [ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py) 扩展至 **32 项业务工具**（新增 `get/update/test_notification_config` 与 `get/update/test_wecom_agent_config` 6 项通知与企微双向工具，审批卡片与审批表落库全量脱敏；新增 `query_drive_account_logs` 与 `manage_drive_account` 2 项网盘账号日志查询与运维管理工具，支持探测/签到/刷缓存/启停/设默认）；前后端统一为「出站代理 / 启用出站代理」文案；
>      - **网盘账号专属日志全链路 + 账号抽屉与日志中心联动**：[drive_accounts.py](./backend/app/services/drive_accounts.py)、[routes/drive_accounts.py](./backend/app/api/routes/drive_accounts.py)、[dl2_redirect.py](./backend/app/services/dl2_redirect.py)、[operation_logs.py](./backend/app/services/operation_logs.py) 与 [routes/operation_logs.py](./backend/app/api/routes/operation_logs.py) 补全 `module="drive_account"` 全链路脱敏埋点（账号签到成功/失败、连通探测、创建/更新/启停/设默认/删除、目录缓存刷新、302 播放冷却 10 分钟节流记录）并支持 `target_id` 精确按账号过滤；[DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue) 新增顶部「账号日志」直达入口、每账号卡片常驻「日志」按钮及右侧账号日志抽屉（支持动作筛选、脱敏详情展开与底部一键跳转运行日志中心），[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue) 新增快捷板块胶囊与 `target_id` 精确过滤标签；
>      - **GitHub Issue #3（OpenCode Zen & OpenCode Go 全兼容 + `/responses` & `/messages` 自动回退）**：[ai_provider.py](./backend/app/services/monitor_organize/ai_provider.py)、[ai_agent/config.py](./backend/app/services/ai_agent/config.py)、[ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py) 与 [AiConfigSection.vue](./frontend/src/components/business/monitor/AiConfigSection.vue) 新增 `OpenCode Zen`（`https://opencode.ai/zen/v1`）与 `OpenCode Go`（`https://opencode.ai/zen/go/v1`）双预设，`normalize_base_url()` 兼容剥离 `/chat/completions`、`/responses` 与 `/messages`；`post_openai_compatible()` 自动注入稳定 `x-opencode-session` / `x-opencode-client` / `User-Agent` 会话头（即使经自建中转遇 `400 MissingSessionID` 亦自动自愈重试），并自动处理 `max_tokens → max_completion_tokens`、去掉不支持的 `temperature`/`response_format`/`tool_choice` 及 `/responses` 与 Anthropic `/messages` 端点回退，`test_ai_connection()` 透出脱敏后的真实上游 400 报错明细；
>      - **GitHub Issue #6（P0 移动 139 分享链接与子目录路由保留修复）**：[task_share_links.py](./backend/app/services/task_share_links.py) 的 `sanitize_shareurl()` 按网盘白名单放行移动云盘 `#/w/...`/`#/m/...`/`#/share/...` 必填分享路由（根治 `https://yun.139.com/shareweb/#/w/i/...` 保存后被裁成裸域名导致 `share_parse` 报错）及各网盘非空子目录定位 `#/list/share/<fid>`，空壳 `#/list/share` 与无意义锚点仍清洗；
>      - **GitHub Issue #5（夸克播放链路 L1–L4 全闭环）**：[routes/dl2.py](./backend/app/api/routes/dl2.py)、[dl2_redirect.py](./backend/app/services/dl2_redirect.py)、[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 与 [04-dl2-ab.py](./audit/04-dl2-ab.py) 新增 `/dl2/quark?mode=302|proxy|auto` 单次临时覆盖、`/api/dl2/stats` 夸克细分统计 `quark_metrics`（`link_method`、`transport`、`window_bytes`、`fallback_total`），并取消 `04-dl2-ab.py` 对 `quark` 的硬编码跳过；
>      - **修复 `renumber_variety` 传 `account_name` 必崩**：[renumber.py](./backend/app/services/monitor_organize/renumber.py) 改用 `mgr.manager.get_adapter(name)`，同时在 [account_manager.py](./backend/app/extensions/runtime/account_manager.py) `DatabaseAccountManager` 补齐 `get_adapter()` 委托；
>      - **追剧任务搜索详情直达选链 + 综艺 TMDB 播出日期/多版本增强兜底重命名**：[SharePreviewDialog.vue](./frontend/src/components/business/drama/SharePreviewDialog.vue)、[ResourceSearchDialog.vue](./frontend/src/components/business/drama/ResourceSearchDialog.vue) 与 [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 支持在预览详情底部直接点击「替换主链接」「添加到备用链接」（自动携带当前定位子目录），搜索列表高亮 `刚看过` / `已添备用`；[guessit_fallback.py](./backend/app/extensions/runtime/guessit_fallback.py) 与 [identify.py](./backend/app/services/monitor_organize/identify.py) 升级中文季集/期数/播出日期解析，接入 TMDB `seasons_full` 播出日期 `air_date`（±2 天容差）精准映射 `SxxEyy`、`先导片` 映射 `S00`、按集标题反查期数偏移、自动跳过预告/花絮、对上/中/下/加更版/纯享版自动附加 Emby 原生多版本后缀（` - 上` / ` - 加更版`）防覆盖，并同步打通 `preview_share`、`drama_executor`、`task_savepath_snapshot`、`TmdbSection.vue` 与 `DocsPage.vue`；
>      - **综艺 Emby 槽位编号与真实期号 NFO 双链路改造（方案一，零新迁移）**：[identify.py](./backend/app/services/monitor_organize/identify.py)、[episode_seq.py](./backend/app/services/monitor_organize/episode_seq.py)、[runner.py](./backend/app/services/monitor_organize/runner.py)、[naming.py](./backend/app/services/monitor_organize/naming.py)、[media_post/nfo.py](./backend/app/services/media_post/nfo.py)、[strm_scrape/scraper.py](./backend/app/services/strm_scrape/scraper.py)、[renumber.py](./backend/app/services/monitor_organize/renumber.py)、[routes/monitor_organize.py](./backend/app/api/routes/monitor_organize.py)、[ai_agent/tools.py](./backend/app/services/ai_agent/tools.py)、[OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue)、[VarietyRenumberPanel.vue](./frontend/src/components/business/tools/VarietyRenumberPanel.vue)、[LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue) 与 [AlertDialogContent.vue](./frontend/src/components/ui/alert-dialog/AlertDialogContent.vue) 新增 `variety_episode_mode = "slot"`（按 `期号 × 100 + 档位偏移` 生成 4 位固定槽位集号 `S01E0301/0305/0310/0320/0325/0330/0340/0350`，先导片 `S01E0001`，纯月日 `S01E112601`，普通电视剧零影响；修复 `per_file` 模式下 `ep_seq` 被 `period_no` 覆盖与词表缺失 `"抢先版"`）；NFO 与独立 STRM 刮削双链路改用真实期号 `period_no` 查 TMDB 简介/播出日/分集剧照、保留槽位 `<episode>`、写入差异化标题与 `<lockdata>true</lockdata>` 防 Emby 覆盖；存量 `renumber_variety` 升级两阶段后台异步进度任务（新增 `GET /api/monitor-organize/renumber/state`、`GET /jobs/{job_id}`、`POST /jobs/{job_id}/cancel`），支持实时 `done/total`、当前改名文件、改名流水与安全停止；前端将存量综艺重编正式移入「监控整理 → 库内重整」并支持账号下拉选择与内联安全确认，将 `AlertDialog` 升级为 `z-[80]` 根治嵌套 `MonitorModal` 确认弹窗被遮挡卡死问题，并在「编辑整理任务」内为全部 4 种综艺集号策略提供实时动态说明与命名示例；
>      - **移动云盘签到升级 2026 新版营销认证协议 + 夸克签到清晰指引**：[cloud139_adapter.py](./backend/app/extensions/adapters/cloud139_adapter.py) `_query_market_jwt_token()` 优先切换至官方新版 `POST https://m.mcloud.139.com/ycloud/auth-service/auth/tyrzLogin`（对接 `/ycloud/api/timestamp`、`x-request-id`/`x-timestamp`/`x-nonce`/`x-signature` MD5 签名与 `activityId`/`appVersion` 请求头，并同步提取 `userDomainId` 与保留旧接口回退），彻底解决旧 `caiyun.feixin.10086.cn/portal/auth/tyrzLogin.action` 持续 502 导致签到报「缺少签到上下文」的问题；同时在上下文失败且零阶段成功时透出真实错误并消除伪绿 `ok: True`；[quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py) 修复成长接口覆写默认请求头问题并对无手机 App 参数（`kps/sign/vcode`）的纯网页扫码账号返回明确中文指引；
>      - `Dockerfile` `backend-builder`/`runtime` 统一升级清华优先三源自动回退（清华 → 阿里云 → 官方）。
> 6. **验证与基线**：
>    - 新增 [test_v2383_four_issues.py](./backend/tests/test_v2383_four_issues.py)、[test_strm_directory_preview.py](./backend/tests/test_strm_directory_preview.py)、[test_telegram_unified_proxy.py](./backend/tests/test_telegram_unified_proxy.py)、[test_resource_search_and_wecom_fixes.py](./backend/tests/test_resource_search_and_wecom_fixes.py)、[test_v2383_audit_fixes.py](./backend/tests/test_v2383_audit_fixes.py) 与 [test_variety_slot_and_nfo.py](./backend/tests/test_variety_slot_and_nfo.py)，关联回归测试全部通过；OpenAPI **413** 路由（同步刷新 `openapi.json` & `api.gen.ts`）；四道静态门禁全绿（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW baseline=221, current=221, new=0`）与 `pnpm build` 全绿。

---

## [v2.38.2] - 2026-12-02（`v2.38.1` 全量复审收口版：5 P1 + 7 P2 + 8 P3 全数闭环，全量 pytest 100% 全绿，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`）。
>
> **交付范围（20 项审计发现全数收口）**：
> 1. **P1 高危修复（5 项）**：
>    - **`/dl2/` Failover 实际账号缓存键与热直链缓存亲和（P1-1 / P1-2）**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 与 [routes/dl2.py](./backend/app/api/routes/dl2.py) 改为按实际解析成功的账号 ID 写入缓存键（确保 `evict_account_path` 精准逐出死链，流式代理刷链切号同步追踪当前活跃账号），并在非 `nocache` 请求下优先命中候选池热缓存（优先未冷却账号、不推进 SWRR），消除单次播放 `HEAD` + 多段 `Range` 触发 N 倍冷解析与快缓击穿；
>    - **`dl2_stream_proxy.py` 先建新流再关旧流（P1-3）**：[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 窗口模式 `_open_segment` 与小区间直传分支均改为先完成 `retry_resp = await client.send(...)` 再关闭旧流，彻底消除刷链重连异常时返回已关流触发 `httpx.StreamClosed`；
>    - **`is_workflow_running()` 绑定调用方 DB 引擎隔离（P1-4）**：[workflows/engine.py](./backend/app/services/workflows/engine.py) 改为绑定 `db.get_bind()` 启独立短会话，[routes/workflows.py](./backend/app/api/routes/workflows.py) `_to_out()` 透传 `db=db`，修复多库/内存测试库隔离；
>    - **通知渠道出站 SSRF 防大小写与重定向绕过（P1-5）**：[notifications/settings.py](./backend/app/services/notifications/settings.py) 改用大小写不敏感 `val.lower().startswith(("http://", "https://"))`；[notifications/legacy_notify.py](./backend/app/services/notifications/legacy_notify.py) 为 `go_cqhttp`/`gotify`/`pushdeer`/`chat`/`wecom_app`/`wecom_bot`/`pushme`/`chronocat`/`telegram_bot` 全部补齐发信期 `validate_outbound_url(..., resolve_dns=True)` + `allow_redirects=False`，并对 `TG_PROXY_HOST/PORT` 与 `SMTP_SERVER` 做主机端口安全校验。
> 2. **P2 中危安全、脱敏与可用性修复（7 项）**：
>    - **Web Push Fake-IP 兼容与 HTTPS/重定向/代理收口（P2-1）**：[net_safety.py](./backend/app/core/net_safety.py) 仅对真实域名经透明代理 Fake-IP（`198.18.0.0/15`）解析结果放行（字面 IP 与全部内网/回环/元数据仍严禁）；[webpush.py](./backend/app/services/webpush.py) 强制 `https://`、发信期复验、禁重定向（`max_redirects=0`）并继承全局 `notify` 出站代理；
>    - **备份快照补全 `authorization` 脱敏（P2-2）**：[backup_restore.py](./backend/app/services/backup_restore.py) `_scrub_sqlite_snapshot_secrets` 补齐 `authorization`（123/139 主凭据）并清理死项 `passWord`；
>    - **出站代理内嵌口令脱敏与探测防重定向（P2-3）**：[core/outbound.py](./backend/app/core/outbound.py) `mask_outbound_proxy_config` 脱敏 `url` 内嵌 `user:pass@` 且保存时自动保留原口令，`test_outbound_proxy` 开启 `resolve_dns=True` + `allow_redirects=False` 并改用 `mask_secrets`；
>    - **移除 `POST /api/tasks/{task_id}/run` 残留提前 `db.close()`（P2-4）**：[routes/tasks.py](./backend/app/api/routes/tasks.py)；
>    - **企微 AI 智能体白名单 UI 对齐默认拒绝（P2-5）**：[AgentSettingsPanel.vue](./frontend/src/components/business/agent/AgentSettingsPanel.vue) 与 [api/aiAgent.ts](./frontend/src/api/aiAgent.ts) 修正白名单提示并补齐 `allow_all_users` 显式开关；
>    - **更新 2 条既有测试过时 mock（P2-6）**：[test_v240_p0_and_playback.py](./backend/tests/test_v240_p0_and_playback.py)、[test_v290_features.py](./backend/tests/test_v290_features.py)；
>    - **全站 21 个路由文件 119 处审计 IP 统一迁移至 `get_client_ip(request)`（P2-7）**。
> 3. **P3 边界健壮性收口（8 项）**：
>    - `detect_workflow_conflicts()` 按任务维度去重多步骤轮询重叠、仅收录真实轮询任务、`plan` 模式不误报 `post_actions_duplicate`；
>    - `/dl2/` 移除过宽 `"vip"` 关键词、未建缓存备选号不因主号目录缓存提前 404；`cloud139_adapter` 在 `__init__` 初始化 `_refresh_lock` 并修正 `_persist_authorization` 回退账号名；`guangya_adapter` 并发 401 刷新加双检锁；
>    - `proxy_image_cache` 显式拒绝 `image/svg+xml` 并附加 `X-Content-Type-Options: nosniff`；`login_background` 读路径去同步 DNS 解析（保留写路径 `resolve_dns=True`）；`PUT /api/backup/schedule` 开启 `include_secrets=True` 要求 `USER_WRITE`；`notifications/sender.py` 扩展 `socks5://` 脱敏、`wecom_app` 第二次 POST 加 `try/except`、`wecom_agent` 加 `allow_redirects=False`；`library_migrate` 在 `dst_exists is None` 时准确透出查询失败原因；`routes/subreq.py` 验签前置避免无效 `INSERT`。
> 4. **验证与基线**：
>    - 新增 [test_v2382_audit_closure.py](./backend/tests/test_v2382_audit_closure.py)，**全量 `pytest tests -q` 100% 全绿（0 失败）**，OpenAPI **401** 路由，四道静态门禁（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW baseline=223, current=223, new=0`）与 `pnpm build` 全绿。

---

## [v2.38.1] - 2026-12-02（`/dl2/` 播放侧多账号权重负载均衡 + 智能最优健康选路 + `lsdir` 缓存精准路由 + 工作流防冲突方案 A + 「跨盘/本地同步」移入「网盘」分组，零新迁移）

> **数据库迁移**：**零新迁移**（保持单一 Alembic head `20260912_schema_align_bigint`），`dl2_weight` 复用 `DriveAccount.config_json`、`dl2_route_strategy`/`dl2_prefer_cached_account` 复用 `DL302Setting.config_kv`、`skip_post_actions` 复用工作流步骤 `config`。
>
> **交付范围**：
> 1. **`/dl2/` 播放侧多账号加权轮询负载均衡 + 智能最优健康选路 + `lsdir` 缓存精准亲和**：
>    - [dl302_settings.py](./backend/app/services/dl302_settings.py) 与 [schemas/dl302_settings.py](./backend/app/schemas/dl302_settings.py)：新增全局播放选路策略 `dl2_route_strategy`（`priority` 固定主备优先 / `weighted_rr` 平滑加权轮询 SWRR / `smart` 智能最优健康选路）与 `dl2_prefer_cached_account`（默认 `True`），每账号支持 `dl2_weight`（`0..100`，默认 `100`，`0` 表示仅作故障备胎）；
>    - [dl2_redirect.py](./backend/app/services/dl2_redirect.py) 与 [routes/dl2.py](./backend/app/api/routes/dl2.py)：实现 `_Dl2AccountRouter` 平滑加权轮询与智能最优动态调权（综合滑动窗口解析耗时 EWMA、错误率、401/403/429 指数退避冷却与 `>=500MB` 非会员限速降权），支持 `lsdir` 缓存精准命中分组优先（同网盘多账号目录结构一致时在命中组内负载均衡，仅单号有该文件时直达命中号零无效探盘），单号失败自动无缝 Failover 至其余候选与备胎账号；`GET /api/dl2/stats` 新增 `routing` 实时账号健康遥测；
>    - 前端 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 新增「多账号播放选路与负载均衡」策略卡片、缓存命中优先开关与实时账号健康表；[DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 与 [DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue) 新增 `302 播放权重 (0–100)` 编辑项与 `Wxx`/`仅备胎` 角标。
> 2. **工作流 vs 原生主链路防冲突机制（方案 A，零迁移）**：
>    - [monitor_organize/runner.py](./backend/app/services/monitor_organize/runner.py) `run_task()` 新增 `skip_post_actions: bool = False`，[workflows/modules.py](./backend/app/services/workflows/modules.py) 透传步骤配置 `skip_post_actions`，开启后跳过整理任务自带 STRM/NFO/刷库/通知，避免与工作流后续步骤重复执行；
>    - [workflows/engine.py](./backend/app/services/workflows/engine.py)、[schemas/workflows.py](./backend/app/schemas/workflows.py) 与 [routes/workflows.py](./backend/app/api/routes/workflows.py) 新增 `detect_workflow_conflicts()`、`WorkflowOut.conflicts` 与 `POST /api/workflows/check-conflicts`，实时识别 3 类风险：`monitor_poll_overlap`（定时工作流与监控源原生轮询重叠）、`post_actions_duplicate`（后置动作重复执行）与 `mode_override_plan`（工作流 `apply` 绕过任务 `dry_run` 仅计划保护）；
>    - [WorkflowsPage.vue](./frontend/src/pages/WorkflowsPage.vue) 新增「主链路为主、工作流为辅」定位横幅、工作流卡片冲突徽标、编辑器 300ms 防抖实时冲突预警、`skip_post_actions` 接管开关与「一键开启工作流接管」按钮（推荐流水线默认开启接管）。
> 3. **导航信息架构精简（「同步」→「跨盘/本地同步」并移入独立「网盘」分组）**：
>    - [navigation.ts](./frontend/src/constants/navigation.ts)、[routes.ts](./frontend/src/router/routes.ts)、[SyncPage.vue](./frontend/src/pages/SyncPage.vue) 与 [OnboardingTour.vue](./frontend/src/components/onboarding/OnboardingTour.vue)：新建独立一级分组「网盘」（收拢「网盘账号」与「跨盘/本地同步」），保留 `/sync` 路由路径零破坏兼容。
> 4. **验证与基线**：
>    - 新增 [test_v2381_routing_and_workflows.py](./backend/tests/test_v2381_routing_and_workflows.py)（21 项关联单测全绿），OpenAPI **401** 路由（同步刷新 `openapi.json` & `api.gen.ts`），四道静态门禁（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW baseline=223, current=223, new=0`）与 `pnpm build` 全绿。

---

## [v2.38.0] - 2026-12-02（全量代码与安全审计 28 项缺陷清零版：P0 安全/必崩修复 + P1 SSRF/反代/BigInteger + P2 并发/CAS/Emby/Alembic 零差异 + OpenAPI 400 路由对齐）

> **数据库迁移**：新增单一幂等迁移 `20260912_schema_align_bigint`（`down_revision = 20260911_ai_agent`），升级 `monitor_file_records.size` 为 64 位 `BigInteger`（适配 MySQL 8.0 `>= 2 GiB` 影片）并对齐 `sync_plugin_definitions.plugin_key` 唯一索引，与 `Base.metadata` 实测 **0 结构/索引差异**。
>
> **交付范围（28 项审计缺陷全数闭环）**：
> 1. **P0 阻断级安全与必崩修复（3 项）**：
>    - **企微 AI Agent 白名单默认拒绝 + IM 审批会话归属隔离**：[wecom_agent.py](./backend/app/services/wecom_agent.py) 新增 `allow_all_users`（默认 `False`），`allowed_users` 为空时默认拒绝，防全企业成员直通 admin；[im_agent_bridge.py](./backend/app/services/im_agent_bridge.py) 与 [runtime.py](./backend/app/services/ai_agent/runtime.py) 在审批/拒绝时强制核验 `ap.session_id == expected_session_id`，阻断跨会话枚举审批；
>    - **4 处跨模块必崩签名/字段修正**：[telegram_capture.py](./backend/app/services/telegram_capture.py) 对齐 `Task` 加载、`am.init_for_tasks([...])`、`TaskExecutor(db)` 与 `executor.run_task(task, ...)`；[offline_downloads.py](./backend/app/services/offline_downloads.py) 传入 `MonitorOrganizeTask` 实例且仅在真实唤醒成功时返回 `triggered=True`；[ai_agent/tools.py](./backend/app/services/ai_agent/tools.py) 修正整理工具 `mode="dry_run"` 与 STRM 刮削 `it.rel_path`；
>    - **配置导出提权封堵与全表脱敏**：[routes/backup.py](./backend/app/api/routes/backup.py) 限制 `config-export?include_secrets=true` 必须具备 `user:write`；[backup_restore.py](./backend/app/services/backup_restore.py) 对 `system_configs` 启用递归字段级脱敏（覆盖 `ai_agent_settings`/`outbound_proxy`/`emby_webhook`/`telegram_user_monitor`/`wecom_agent`/`webpush_vapid`），`_scrub_sqlite_snapshot_secrets` 补齐 `external_media_targets`/`users`/`refresh_tokens`/`workflows`/`push_subscriptions`/`tmdb_settings`/`openlist_settings`/`resource_search_sources`/`hdhive_accounts` 等全量凭据表清理。
> 2. **P1 高危安全边界、播放与能力修复（9 项）**：
>    - **AI Agent Fail-Closed 权限收口**：移除 [tools.py](./backend/app/services/ai_agent/tools.py) 与 [AgentSettingsPanel.vue](./frontend/src/components/business/agent/AgentSettingsPanel.vue) 的空权限集放行分支，审批接口按工具真实 `required_permission` 动态鉴权；
>    - **`/api/dl2/health` 补齐 `TASK_READ` 鉴权**（[routes/dl2.py](./backend/app/api/routes/dl2.py)），阻断匿名账号名泄露与全盘 `init()` DoS；
>    - **`/api/media/proxy-image` 防跳转 SSRF 与流控加固**（[media_discovery.py](./backend/app/api/routes/media_discovery.py)、[proxy_image_cache.py](./backend/app/services/proxy_image_cache.py)）：禁用自动跳转并逐跳校验豆瓣域名与出站安全，非 `image/*` 返 `415`，超限关流返 `413`，全局锁改为 128 分片固定锁池；
>    - **Web Push 与通知出站 SSRF/脱敏加固**：[webpush.py](./backend/app/services/webpush.py)、[notifications/settings.py](./backend/app/services/notifications/settings.py)、[legacy_notify.py](./backend/app/services/notifications/legacy_notify.py)、[sender.py](./backend/app/services/notifications/sender.py)、[outbound.py](./backend/app/core/outbound.py) 补全出站校验、禁用通知重定向、脱敏路径令牌与代理密码；
>    - **115 原生回收站清空补齐**：[cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) 补齐 `supports_recycle_clean = True`；
>    - **`/dl2/` 流式反代与缓存健壮性**：[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 与 [dl2_redirect.py](./backend/app/services/dl2_redirect.py) 改为先单键刷链重连、确认失效才逐出该账号路径缓存（不再清空全站缓存）且绝不返回已关流，续传段严格要求 `206`，补齐 HEAD 回退与小区间单次刷链，`.cas` 缓存纳入 `ua_bucket`，片头片尾快缓纳入 `account_id` 并移除 `"unknown"` 占位；
>    - **`monitor_file_records.size` 升 `BigInteger`** 与 **`guessit_fallback` 默认严格集号正则 2/2 零告警加载**；
>    - **登录报错与搜索外链 XSS 修复**：[LoginPage.vue](./frontend/src/pages/LoginPage.vue) 优先展示 `response.data.message` 中文报错；[ResourceSearchDialog.vue](./frontend/src/components/business/drama/ResourceSearchDialog.vue) 仅放行 `http/https/magnet` 外链并补齐 `rel="noopener noreferrer"`。
> 3. **P2 / P3 并发、CAS、Emby、契约与前端细节收口（16 项）**：
>    - `AdapterFactory` 与 `_get_or_init_adapter` 加锁防并发重初始化；光鸭与移动 139 接入 `set_config_saver` 刷新落库与刷新锁；修正 `aliyun_adapter.py` `return path.reverse()`；
>    - `cas_rapid_upload` 兼容 `data.fid` 且非根路径失败不落根目录、流式限字节防 OOM、命中缓存时支持惰性取源直链供 115/阿里云校验；`pan123_adapter` 与 `library_migrate` 改 `stream=True` 限字节且目标检查失败止损；`?nocache=1` 走 `single_flight`；
>    - `dl302_strm` 远端扫盘移出 `write_gate`；`workflows/engine.py` 锁清理改独立短事务；`im_agent_sessions` 加进程锁；`tasks.py` 去提前 `db.close()` 并校验链接协议；`login_background` 开 DNS 解析校验；`native_cas` 改用 `is_relative_to`；
>    - `emby_drift` 由目标与库状态严格推导 `ok`（消除全失败伪绿）；`emby_webhook` 强制过滤 `library_ids`、精确匹配 `.strm` 文件名并转义 SQL `LIKE`；
>    - `/api/subreq/*` 与求片 Agent 工具切齐 `SUBREQ_READ`/`SUBREQ_WRITE`；全站审计 IP 统一 `get_client_ip`；`library_health` CSV 防公式注入并向 `/latest` 返回活跃 `job_id`；`SubscriptionsHubPage`/`TasksPage`/`CreateTaskSheet`/`OfflineTasksSection`/`LibraryHealthSection` 修复静默异常、筛选空态错位与初载无限转圈；
>    - 刷新 `frontend/openapi.json` 与 `frontend/src/types/api.gen.ts` 至全部 **400 路由**；修正 `backup_restore.py` 默认全加密状态回报与过时 Go 文案。
> 4. **验证与基线**：
>    - 新增 [test_v2380_audit_fixes.py](./backend/tests/test_v2380_audit_fixes.py)，单一 Alembic head `20260912_schema_align_bigint`（`compare_metadata` **0 差异**），OpenAPI **400** 路由，四道静态门禁（`SWALLOW baseline=223, current=223, new=0` / `CROSS_MODULE issues=0`）与 `pnpm build` 全绿。

---

## [v2.37.19] - 2026-12-02（登录页豆瓣背景升级 1600px 高清横版剧照 + 默认 0 模糊清晰直出 + 移除登录卡顶部多余细线，零新迁移）

> **交付范围**：
> 1. **根治登录页豆瓣背景发糊问题**：
>    - [login_background.py](./backend/app/services/login_background.py)：原豆瓣列表 `pic.normal` 仅为 270px 竖版缩略图（`s_ratio_poster`，约 19 KB），拉伸至宽屏再叠加默认模糊会明显发糊；现改为优先并发拉取豆瓣条目相册 **1600px 级横版高清剧照**（`view/photo/l`，单张 ~300–500 KB，优先接近 16:9 比例），无横版剧照时自动将缩略图升级为高清 `l_ratio_poster`（~250 KB）；同时将默认模糊度 `blur_px` 从 `4` 调整为 **`0`**、默认遮罩浓度从 `0.42` 调整为 `0.32`（仍可在「设置 → 登录页外观」自由调节）。
> 2. **移除登录卡片「欢迎回来」上方多余装饰细线**：
>    - [LoginPage.vue](./frontend/src/pages/LoginPage.vue)：去除原卡片顶部的 `h-1` 渐变细线，使磨砂登录卡片在高清影视背景上更干净通透。
> 3. **验证与基线**：
>    - 单一 Alembic head `20260911_ai_agent`，OpenAPI **400** 路由，四道静态门禁（`SWALLOW new=0` / `CROSS_MODULE issues=0`）与单测、前端构建全绿。

---

## [v2.37.18] - 2026-12-02（登录页自定义全局背景默认豆瓣影视海报 + D-52 面板强制覆盖/预演按钮补齐 + 根治 `test_a3_r284` 锁竞态假失败 + 事件模板变量提示完善，零新迁移）

> **交付范围**：
> 1. **登录页全局背景自定义（默认豆瓣热门影视海报）**：
>    - 新增 [login_background.py](./backend/app/services/login_background.py)（基于 `SystemConfig("login_background")`，零新表/零迁移），支持 3 种模式：**豆瓣影视海报（默认，可选热门电影/豆瓣高分/最新电影/热门剧集，经站内 `/api/media/proxy-image` 缓存代理并内存缓存 6 小时）**、**自定义图片 URL（最多 10 条，校验防 `javascript:`/SSRF 回环）**、**纯色光晕（无图）**，并支持模糊度/遮罩浓度/轮播间隔微调；
>    - 新增公开接口 `GET /api/auth/login-background`（[routes/auth.py](./backend/app/api/routes/auth.py)）与管理接口 `GET/PUT /api/system-settings/login-background`、`GET /api/system-settings/login-background/preview`（[routes/system_settings.py](./backend/app/api/routes/system_settings.py)）；
>    - 前端更新 [LoginPage.vue](./frontend/src/pages/LoginPage.vue) 支持全屏平滑淡入轮播、左下角影片角标与手动切换、图裂/离线自动回退暖石光晕；新增「系统设置 → 登录页外观」（[LoginBackgroundSection.vue](./frontend/src/components/business/settings/system/LoginBackgroundSection.vue)）提供实时缩略预览与一键恢复默认。
> 2. **D-52 面板补齐「强制覆盖」开关与「预演补齐（dry_run）」入口**：
>    - [LibraryHealthSection.vue](./frontend/src/components/business/mediaTargets/LibraryHealthSection.vue)：新增「强制覆盖」勾选项（透传 `overwrite`）与「预演补齐」只读按钮（`dry_run=true`），预演卡片展示预计新建/按字段补全/覆盖计数、`planned_samples` 样例清单与「确认执行写入」一键入口。
> 3. **根治 `test_a3_r284_preview_parallel_timeout_budget_and_cache` 时序脆性假失败**：
>    - [test_v2160_fixes.py](./backend/tests/test_v2160_fixes.py)：定位根因为单账号 `acc_lock` 竞态下 `slow1` 偶发抢在 `fast4.get_detail` 之前持锁阻塞（外加未显式设置 `XXM_TESTING=1`）；补齐测试隔离与事件同步并放宽超时预算余量，实测连续 5 次 100% 稳定通过。
> 4. **事件通知模板变量提示完善**：
>    - [NotificationsSection.vue](./frontend/src/components/business/settings/NotificationsSection.vue)：在已有 F-042 11 类事件通知模板面板补全 `{applied}` `{skipped}` `{redundant}` 变量提示（适配 `organize_done` 监控整理入库模板）。
> 5. **验证与基线**：
>    - 新增 `test_v23718_login_background_douban_default_and_custom_validation`（[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)），45/45 单测、`test_a3_r284` 5/5 连续通过、四道静态门禁（`SWALLOW current=224, new=0` / `CROSS_MODULE issues=0`）与前端 `pnpm build` 全绿；单一 Alembic head `20260911_ai_agent`，OpenAPI **400** 路由。

---

## [v2.37.17] - 2026-12-02（光鸭云盘实机联测修复：修正 `/dl2/guangya/` 官方直链接口 `get_res_download_url` + 非会员限额提示 + 空盘容量 0 B 展示，零新迁移）

> **交付范围**：
> 1. **修复光鸭云盘 `/dl2/guangya/` 换链 `TypeError: json_body` 与旧猜测路径 `/file/download`**：
>    - [guangya_adapter.py](./backend/app/extensions/adapters/guangya_adapter.py)：新增 `GuangyaClientLite.fs_download_url()` 对接实机验证通过的官方接口 `POST https://api.guangyapan.com/nd.bizuserres.s/v1/get_res_download_url`（`json={"fileId": fid}`）；`get_download_info_by_fid()` 透传 `size` 兼容 `/dl2/` 0ms `HEAD` 元数据直出，并在上游返回非会员大文件限制（`code=254`）等业务码时清晰透出真实中文原因；空盘省略 `usedSpaceSize` 时自动补零显示 `0 B / Total`。
> 2. **验证与基线**：
>    - 新增 `test_v23717_guangya_official_download_url_and_code254_message`（[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)），44/44 单测与四道静态门禁全绿；单一 Alembic head `20260911_ai_agent`，OpenAPI **397** 路由。

---

## [v2.37.16] - 2026-12-02（D-52 收口：MediaInfo 同步不完整侧车按字段补全 + `dry_run` 只读预演 + `probe_missing` 与 `overwrite` 解耦，零新迁移）

> **交付范围**：
> 1. **D-52（P3）彻底收口**：[mediainfo_sync.py](./backend/app/services/mediainfo_sync.py) 与 [routes/library_health.py](./backend/app/api/routes/library_health.py)：
>    - **① 已存在但解析不出有效 `bit_rate` 的侧车走「按字段补全」**：复用 `library_health._parse_mediainfo_file()` 同口径校验现有 `*-mediainfo.json`；已有完整 `bit_rate > 0` 仍跳过（`skipped_existing`），缺失 `bit_rate` 时记入 `incomplete_existing` 并按字段合并补全（`merged`），同时完整保留原文件自定义字段，根治首次不完整后 `written=0` / `quality_unknown` 永远补不上的问题；
>    - **② 新增 `dry_run` 只读预演模式**：`POST /api/library-health/sync-mediainfo` 新增 `dry_run: bool = False`，预演时零落盘、零 `PlaybackInfo` 探测、零重扫，返回 `would_create` / `would_merge` / `would_overwrite` / `incomplete_existing` / `planned_samples`；
>    - **③ `probe_missing` 与 `overwrite` 彻底解耦**：即使 `overwrite=False`，只要目标无侧车或现有侧车缺 `bit_rate`、且 Emby 缓存仍缺码率，均可按低频配额触发 Emby `PlaybackInfo` 探测并按字段补全；同步更新前端 [opsCenter.ts](./frontend/src/api/opsCenter.ts) 与 [LibraryHealthSection.vue](./frontend/src/components/business/mediaTargets/LibraryHealthSection.vue)。
> 2. **验证与基线**：
>    - 新增 `test_d52_mediainfo_field_merge_dry_run_and_probe_decouple`（[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)），回归测试、四道静态门禁与前端 `pnpm build` 全绿；单一 Alembic head `20260911_ai_agent`，OpenAPI **397** 路由。

---

## [v2.37.15] - 2026-12-02（Telegram 机器人自然上下文聊天回复修复 + 空闲自然语言直连 AI 智能体，零新迁移）

> **交付范围**：
> 1. **修复 Telegram 机器人发 `/命令` 或文字时只静默修改顶部历史控制台、不在底部新消息回复的交互缺陷**：
>    - [telegram_bot/handlers.py](./backend/app/services/telegram_bot/handlers.py)：`_handle_message()` 收到任意新 `/命令` 或用户文字输入时，清空当前会话旧 `last_message_id` 并一律在聊天底部发送**新消息气泡**回复（仅点击消息内联按钮 `_handle_callback()` 时原地刷新当前卡片，保持正常的聊天上下文体验）；同步修复 `_enter_ai_mode` / `_show_quick_strm` / `_show_quick_health` / `_show_quick_offline` 持久化新消息 `last_message_id`。
> 2. **空闲态直接发送自然语言直连 AI 智能体对话**：
>    - 当用户在 Telegram 私聊中直接发送普通文字（非 `/` 命令、非磁力/网盘链接）且系统已启用配置 AI 智能体时，无需先输 `/ai`，直接自动进入多轮 AI 智能体上下文对话并在底部回复（未配置 AI 时发送新的主菜单卡片）；同步更新 [telegram_bot/formatters.py](./backend/app/services/telegram_bot/formatters.py) 欢迎文案。
> 3. **验证与基线**：
>    - 新增 `test_v23715_telegram_commands_and_chat_reply_as_new_messages`（[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)），回归测试与四道静态门禁全绿；单一 Alembic head `20260911_ai_agent`，OpenAPI **397** 路由。

---

## [v2.37.14] - 2026-12-02（8 盘实机联测修复：夸克 `/dl2/quark/` 补齐 `import re` + UC/反代通道 `HEAD` 免 502 直出与 1B Range 回退，零新迁移）

> **交付范围**：
> 1. **修复夸克 `/dl2/quark/` 换链 `NameError: name 're' is not defined`**：
>    - [quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py) 顶部补齐模块级 `import re`，修复 `resolve_download_by_path()` 路径规范化（第 1658 行）在真机播放时触发 `502 DL2_UPSTREAM_FAILED` 的缺陷；同步全量 AST 复扫全部网盘适配器确认无其他漏导 `re`。
> 2. **修复 UC 等流式反代通道 `HEAD` 返回 `502`（兼容 Emby / Infuse / mpv 开播前探测）**：
>    - [dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 与 [routes/dl2.py](./backend/app/api/routes/dl2.py)：`proxy_stream_response()` 新增 `file_size=link.size` 透传；当客户端发起无 `Range` 的 `HEAD` 且已知文件大小时，0 ms 零上游请求直出 `200 OK` + `Accept-Ranges: bytes` + `Content-Length`；当大小未知或带 `Range` 时，若上游 CDN 拒绝 `HEAD`（如 UC CDN 返回 `502`/`403`/`405`），自动回退 1 字节 `GET Range: bytes=0-0` 解析总长度返回 `200 OK`，并避免把 CDN 拒绝 `HEAD` 误判为账号凭据失效而误逐缓存。
> 3. **验证与基线**：
>    - 新增 `test_v23714_quark_get_download_url_no_nameerror_and_proxy_head_fallback`（[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)），回归测试与四道静态门禁全绿；单一 Alembic head `20260911_ai_agent`，OpenAPI **397** 路由。

---

## [v2.37.13] - 2026-12-01（Emby 一键补齐 MediaInfo + Telegram/企微 AI 智能体与诊断日志 + MTProto 会话保活 + UC 官方网页扫码自动得 Cookie，零新迁移）

> **交付范围**：
> 1. **媒体库健康一键从 Emby 补齐 `*-mediainfo.json`（零网盘流量 + 可选低频探测）**：
>    - 新增 [mediainfo_sync.py](./backend/app/services/mediainfo_sync.py) 与 `POST /api/library-health/sync-mediainfo`（[library_health.py](./backend/app/api/routes/library_health.py)）：直接读取 Emby 已有 `MediaSources` 在 `strm_root` 安全边界内原子写入 `*-mediainfo.json`，默认零网盘流量；可选 `probe_missing=true` 以 1.5s 间隔低频触发 Emby 探测缺失项（上限 15–30 项），补齐后自动重扫健康报告（日志归入 `module="strm_scrape"` 不污染健康周报历史）；顺手修复 [drive_trash.py](./backend/app/services/drive_trash.py) `op_logs.record` → `operation_logs.write_operation_log`；
>    - [LibraryHealthSection.vue](./frontend/src/components/business/mediaTargets/LibraryHealthSection.vue) 新增「补齐 MediaInfo」按钮、结果明细横幅及「让 Emby 低频探测缺失项（限 15 项）」入口。
> 2. **Telegram 机器人全局代理回退、Token 脱敏、双步连通诊断与「运行与诊断日志」页签**：
>    - [telegram_bot/config.py](./backend/app/services/telegram_bot/config.py) / [client.py](./backend/app/services/telegram_bot/client.py) / [session_store.py](./backend/app/services/telegram_bot/session_store.py) / [telegram_bot_manager.py](./backend/app/extensions/runtime/telegram_bot_manager.py)：未填专用代理时自动回退系统全局出站代理；全链路脱敏 `/bot<id>:<token>` 防明文泄漏；保存配置立即唤醒 `reload()`（消除 30s 退避卡滞）；异常写入 `operation_logs`（`module="telegram"`）；
>    - [routes/telegram.py](./backend/app/api/routes/telegram.py) 与 [TelegramPage.vue](./frontend/src/pages/TelegramPage.vue)：`POST /bot/test` 升级 `getMe` + `sendMessage` 双步诊断、`GET /bot/status` 透出 `healthy`/`last_error_hint`/`proxy_summary` 消除伪绿、新增 `GET /api/telegram/logs` 与 Tab 4「运行与诊断日志」。
> 3. **Telegram 机器人 10 键控制台 + Telegram / 企业微信双向 AI 智能体桥接（零新依赖）**：
>    - 新增 [im_agent_bridge.py](./backend/app/services/im_agent_bridge.py)（基于 `SystemConfig("im_agent_sessions")` 零迁移持久化各会话多轮上下文，完整继承 AI 智能体 24 项业务工具与三档安全审批）；
>    - [telegram_bot/formatters.py](./backend/app/services/telegram_bot/formatters.py) & [handlers.py](./backend/app/services/telegram_bot/handlers.py)：主菜单扩展为 10 键 5 行控制台（新增 `🤖 AI 智能体`、`🎬 生成 STRM`、`🩺 媒体库健康`、`🧲 115 离线` 等），支持 `/ai` / `/agent` 多轮对话模式、异步后台执行与 inline 按钮一键「✅ 批准执行 #id / ❌ 拒绝 #id」；
>    - 新增 [wecom_agent.py](./backend/app/services/wecom_agent.py)（纯 Python 官方 `WXBizMsgCrypt` SHA1 验签 + AES-256-CBC 加解密，复用 `cryptography` 零新依赖，`MsgId` 去重，<5s 立即回 `success` + 异步 AI 推送与 1800 字节分片，支持 `新对话`/`同意 <id>`/`拒绝 <id>` 与分享/磁力秒抓），新增 `GET/POST /api/inbound/wecom`、`GET/PUT /api/ai-agent/wecom`、`POST /api/ai-agent/wecom/test` 及 [AgentSettingsPanel.vue](./frontend/src/components/business/agent/AgentSettingsPanel.vue) 企微智能体配置卡片。
> 4. **MTProto 个人账号监控保存配置丢失登录态修复 + 静默刷新按钮反馈补全**：
>    - [telegram_user_monitor.py](./backend/app/services/telegram_user_monitor.py) `update_user_monitor_config()` 改为基于 `dict(existing)` 增量合并，保存监控频道/开关时完整保留 `session_string` 与未修改的 `api_hash`/`proxy_password`，彻底解决保存后「预演扫描」变灰及刷新后显示未登录的问题；
>    - 修复 [ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue)、[OpenListSection.vue](./frontend/src/components/business/settings/system/OpenListSection.vue) 与 [MagicRegexSection.vue](./frontend/src/components/business/settings/system/MagicRegexSection.vue) 刷新按钮点击无反馈的问题（加载旋转、防重复点击、强制重同步服务端表单并弹出 toast）。
> 5. **UC 网盘官方网页扫码自动获取 Cookie + 123 云盘短信入口实事求是收口 + 缓存报错中文美化**：
>    - [uc_adapter.py](./backend/app/extensions/adapters/uc_adapter.py) 对接 UC 官方网页 CAS 扫码链路（`api.open.uc.cn/cas/ajax/getTokenForQrcodeLogin` `client_id=381` → `su.uc.cn/1_n0ZCv` 二维码 → `getServiceTicketByQrcodeToken` → `drive.uc.cn/account/info?st=` + `pc-api.uc.cn` 预热自动提取含 `__puus/__pus` 完整网页 Cookie，兼容保留旧 TV 扫码方法）；[driveAuth.ts](./frontend/src/lib/driveAuth.ts)、[DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue)、[DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue)、[DriveAccountAuthDialog.vue](./frontend/src/components/business/settings/DriveAccountAuthDialog.vue) 全面升级 UC 为完整网页扫码（存量 UC TV 卡片也直接展示一键「扫码登录」升级按钮）；
>    - 核实 123 云盘短信发码受官方人机滑块限制无公开直发接口，从 `_SMS_LOGIN_SUPPORTED_DRIVES`（[drive_accounts.py](./backend/app/api/routes/drive_accounts.py)）与 `SMS_LOGIN_DRIVES`（[driveAuth.ts](./frontend/src/lib/driveAuth.ts)）移除失效的 `123pan` 短信登录入口，引导使用正常的账号密码或 Authorization 登录；同步更新 [DocsPage.vue](./frontend/src/pages/DocsPage.vue) 与 [lsdirCache.ts](./frontend/src/lib/lsdirCache.ts)（将 `account_unavailable` 等底层英文码翻译为清晰中文指引）。
> 6. **验证与基线**：
>    - 5 套相关后端单测（`test_v2300_sms_and_dl2.py`、`test_v2370_d37_to_d44.py`、`test_v2360_magnet_telegram_and_d14.py`、`test_qrcode_and_gap_fixes.py`、`test_v210_security_and_contract.py`）共 **87/87 passed**；四道静态门禁全绿（`ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW current=225, new=0`）；前端 `pnpm build` 0 错通过；单一 Alembic head `20260911_ai_agent`，OpenAPI **397** 路由。

---

## [v2.37.12] - 2026-12-01（聚影/RE0 主开关↔自动签到三层联动 + GitHub 版本检查零限额回退 + D-51 天翼官方原生回收站查看与清空，零新迁移）

> **交付范围**：
> 1. **聚影（`jying.top`）/ RE0（`re0.me`）主开关 ↔ 每日自动签到三层联动**：
>    - [resource_search.py](./backend/app/services/resource_search.py) 在 `update_source()` 中，关闭聚影/RE0 主开关时自动将 `checkin_enabled` 置为 `False`；`list_sources()` 同步按主开关推导展示态；`run_due_site_checkins()` 强制要求 `bool(row.enabled)` 才执行定时签到（主开关关闭时直接跳过返回 `source_disabled`，杜绝停用后继续撞 401/风控）；
>    - [ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue) 关闭聚影/RE0 主开关时立即将自动签到开关联动置关、禁用签到开关并给出「主开关已关闭，每日自动签到已联动停用」提示。
> 2. **GitHub 版本检查防共享代理 `403` 限流加固**：
>    - [health.py](./backend/app/api/routes/health.py) `GET /api/health/version-check` 新增可选 `GITHUB_TOKEN`/`GH_TOKEN` 认证头支持，并在 `api.github.com` 遇到 `403/429` 限流（如共享代理出口 IP 触发匿名 60 次/小时配额）或异常时，自动回退至零 API 限额的 `https://github.com/{repo}/releases/latest`（`302 Location` 提取标签）与 `https://github.com/{repo}/tags.atom`（XML 解析，空仓库稳定返回 `no_release`）；双通道皆失败仍诚实返回 `ok=False, status="error"`，绝不伪绿。
> 3. **D-51 收口：保留天翼 `/_回收/` 软删保护，同时支持面板查看与彻底清空官方原生回收站**：
>    - [drive_trash.py](./backend/app/services/drive_trash.py) 与 [drive_accounts.py](./backend/app/api/routes/drive_accounts.py) 扩展 `GET /api/drive-accounts/{id}/trash?scope=auto|soft_delete|native`（默认 `auto` 保持天翼 `/_回收/` 软删隔离区不变并返回 `native_recycle_available=True`；`scope=native` 实时列出天翼官方原生回收站并诚实标明 `restorable=False, cleanable=True`），新增 `POST /api/drive-accounts/{id}/trash/native-clean`（强制 `confirm=true` + 审计与操作日志）；
>    - [DriveFileTrashDialog.vue](./frontend/src/components/business/settings/DriveFileTrashDialog.vue) 与 [cloud189_adapter.py](./backend/app/extensions/adapters/cloud189_adapter.py) 新增「软删隔离区 (`/_回收`) / 官方原生回收站」切换栏、单条/全量彻底删除（显式二次确认）与不可恢复风险明示。
> 4. **验证与基线**：
>    - `test_v2370_d37_to_d44.py`（含 3 条 `v2.37.12` 新测试）与 `test_v2360_magnet_telegram_and_d14.py` 全绿；四道静态门禁全绿（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW current=232, new=0`）；前端 `pnpm build` 0 错通过；单一 Alembic head `20260911_ai_agent`，OpenAPI **392** 路由。

---

## [v2.37.11] - 2026-12-01（聚影个人 API Key 低频抗风控加固 + 顶栏 GitHub 图标直达与在线版本检查，零新迁移）

> **交付范围**：
> 1. **聚影（`jying.top`）个人 API Key 低频抗风控加固**：
>    - [resource_search_providers.py](./backend/app/services/resource_search_providers.py) 为个人 API Key 模式新增进程级单并发串行锁（`_JUYING_PERSONAL_KEY_LOCK`，并发恒为 `1`）；
>    - 详情扇出上限由默认 `3`（普通）/ `5`（深度）压低至 **`1`（普通）/ `2`（深度）**（支持 `JUYING_PERSONAL_DETAIL_LIMIT` / `JUYING_PERSONAL_DEEP_DETAIL_LIMIT` 环境变量微调，上限 `5`）；
>    - 聚影站点最小请求间隔由 `1.2–2.2s` 拉大至 **`2.5–4.0s`**，默认每小时安全配额由 `120` 次降至 **`40` 次/小时**（可由 `RESOURCE_SEARCH_JUYING_HOURLY_LIMIT` 覆盖）。
> 2. **顶栏 GitHub 项目直达图标与在线版本号检查（`https://github.com/hufangchao123/cloudautostrm`）**：
>    - [version.py](./backend/app/core/version.py) 新增 `APP_GITHUB_REPO`（默认 `hufangchao123/cloudautostrm`，支持 `APP_GITHUB_REPO` 环境变量覆盖）与 `get_github_repo()` / `get_github_url()`；
>    - [health.py](./backend/app/api/routes/health.py) 在 `GET /api/health` 输出 `github_repo` / `github_url`，并新增 **`GET /api/health/version-check`**（支持 `?refresh=true`、10 分钟 TTL 缓存、自动走全局出站代理；优先读 GitHub `/releases/latest`，404 时平滑回退 `/tags`，清晰区分 `up_to_date` / `update_available` / `no_release` / `error`，失败不伪绿）；
>    - [Header.vue](./frontend/src/components/layout/Header.vue) 与 [api/health.ts](./frontend/src/api/health.ts) 在顶栏右侧新增 GitHub Octocat 图标直达仓库主页（发现新版本时亮绿色更新提示圆点），并在用户菜单内提供 **「检查版本更新」**（带「最新 / 新 vX.Y.Z」角标）、**「查看新版本」**（有更新时直达 Release）与 **「GitHub 项目主页」** 入口。
> 3. **验证与基线**：
>    - `test_v2370_d37_to_d44.py`（含 `test_v23711_juying_personal_key_fanout_and_rate_limits`、`test_v23711_health_github_url_and_version_check`）与 `test_v2360_magnet_telegram_and_d14.py` 共 51/51 passed；四道静态门禁全绿（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW current=232, new=0`）；前端 `pnpm build` 0 错通过；单一 Alembic head `20260911_ai_agent`，OpenAPI **391** 路由。

---

## [v2.37.10] - 2026-12-01（修复 Alpine 线程栈 SIGSEGV 导致 /suggestions/verify 502 + 新建追剧表单防误关 + 天翼云盘原生回收站定时清空，零新迁移）

> **交付范围**：
> 1. **根治 `POST /api/tasks/suggestions/verify` 触发 `uvicorn SIGSEGV → HTTP 502` 故障**：
>    - [app/main.py](./backend/app/main.py) 启动时开启 `faulthandler.enable()` 并将新线程栈由 Alpine (musl) 默认 `128 KB` 提升至 `2 MiB`（`threading.stack_size(2 * 1024 * 1024)`），根治 `ThreadPoolExecutor` 内执行 OpenSSL/TLS + SQLAlchemy + `guessit` 正则的栈溢出崩溃；
>    - [share_preview_batch.py](./backend/app/services/share_preview_batch.py) 新增单账号适配器调用锁（`adapter_call_locks`），杜绝并发线程同时操作同一非线程安全 `requests.Session` 引发竞态或 C 扩展崩溃。
> 2. **修复「一键追剧 → 开启自动搜源 → 搜索资源」误触退出丢表单与校验异常误标不可选**：
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 遮罩层改用 `@mousedown.self="handleOverlayClick"`：子弹窗开启中、刚关闭的 350ms 保护期内、以及新建表单存在未保存输入（任务名/分享链接/自动搜源）时禁止点击空白处直接丢弃关闭，并给出明确引导提示；
>    - [ResourceSearchDialog.vue](./frontend/src/components/business/drama/ResourceSearchDialog.vue) 与 [api/resourceSearch.ts](./frontend/src/api/resourceSearch.ts) 遮罩改 `@mousedown.self`，校验接口加 `X-Silent-Toast: 1` 且网络/5xx 异常时不再把全部结果误标为失效不可选，改为保留可选并展示内联温和提示；
>    - [resource_search_providers.py](./backend/app/services/resource_search_providers.py) 聚影搜索区分 `401`（Key 无效）与 `403`（WAF/防爬盾/风控拦截），不再把风控 403 误报为 Key 失效。
> 3. **新增天翼云盘官方原生回收站定时自动清空（零迁移，复用每日 `03:15` 清理任务）**：
>    - [cloud189_adapter.py](./backend/app/extensions/adapters/cloud189_adapter.py) 实现实测验证通过的 `recycle_list()`（`/api/open/file/listRecycleBinFiles.action`）与 `recycle_clean()`（`/api/open/batch/createBatchTask.action` `type=CLEAR_RECYCLE` 分批彻底清理），零迁移新增账号配置 `recycle_auto_clean_enabled`（默认关闭）与 `recycle_keep_days`（默认 `30` 天，`0`=全量清空），同时完全保留 `/_回收/` 软删除隔离区防误删；
>    - [drive_trash.py](./backend/app/services/drive_trash.py) `purge_expired_soft_delete_items()` 统一支持 `115` 与 `cloud189` 原生回收站按天/全量定时清理；[DocsPage.vue](./frontend/src/pages/DocsPage.vue) 同步更新说明。
> 4. **验证与基线**：
>    - `test_v2370_d37_to_d44.py`（含 `test_v23710_cloud189_recycle_list_clean_and_scheduled_purge`）30/30 passed，四道静态门禁全绿，前端 `pnpm build` 0 错通过；单一 Alembic head `20260911_ai_agent`，OpenAPI 390 路由。

---

## [v2.37.9] - 2026-12-01（修复 Telegram 监控页与订阅中心宽屏排版比例 + 用户手册全面同步至 v2.37.9，零新迁移）

> **交付范围**：
> 1. **修复 `TelegramPage.vue` 宽屏铺满无边距与页头缺图标/副标题问题**：
>    - [TelegramPage.vue](./frontend/src/pages/TelegramPage.vue) 修正 `PageHeader` 传参（`description` → `subtitle` 并补齐 `:icon="Bot"`），将 3 个页签迁入 `#tabs` 胶囊标签栏（`.mp-tabs` / `.mp-tab`），主体改用与全站一致的 `flex h-full flex-col` + `px-4 py-6 sm:px-6` + `mx-auto max-w-7xl space-y-5` 居中容器，彻底解决宽屏下卡片与表单顶到左右边缘的比例失衡。
> 2. **同类排查联动修复 `SubscriptionsHubPage.vue`**：
>    - [SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue) 补齐 `mx-auto max-w-7xl` 主体居中容器，与页头及全站其余页面对齐。
> 3. **用户手册（[DocsPage.vue](./frontend/src/pages/DocsPage.vue)）全面刷新至 `v2.37.9`**：
>    - 新增 3 大完整章节（含目录分组与锚点直达）：**📺 追剧与 115 离线**（TMDB 全类型搜索、零链接订阅、「已完结」精准口径、完结自动删除、115 HTTP(S)/ed2k/FTP 直链离线、广告过滤与磁力 RSS/Torznab 订阅）、**✈️ Telegram 监控**（Bot 捕获 + MTProto 个人账号监听）、**🧹 监控整理与媒体库健康**（默认 3+9 分类规则含日韩剧、库内重整与 `ignore_path_prior` 解锁、分辨率分档健康巡检与 Emby 漂移对账）；
>    - 全面清理旧口径并更新既有章节：移除已下线的 Go `dl302 :9000` 与 `/dl/auto` 旧表述、补充纯 Python `/dl2/` 与 `/dl2/cas/`、单文件只读秒传试算与跨盘搬运、首次全量 STRM 4 项防护、115 原生回收站定时清空、聚影/Re0 115 专属源与 CloudSaver 25s 超时/60s 短熔断说明。
> 4. **115 离线直链主机校验与 `net_safety` 口径统一**：
>    - [offline_downloads.py](./backend/app/services/offline_downloads.py) `_is_blocked_direct_host()` 补齐 `ip.is_private`（10/8、172.16/12、192.168/16）、`is_reserved`、`is_multicast` 与 `*.local` 拦截，与全站 `net_safety` 校验口径完全一致。
> 5. **验证与基线**：
>    - `test_v2370_d37_to_d44.py` 29/29 passed，四道静态门禁全绿（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW current=232, new=0`），前端 `pnpm build`（`vue-tsc -b` + `vite build`）0 错通过；零数据库迁移（单一 Alembic head `20260911_ai_agent`，OpenAPI 390 路由）。

---

## [v2.37.8] - 2026-12-01（D-39 放开 115 离线下载 HTTP(S)/ed2k/FTP 直链 + 按网盘能力分协议校验，零新迁移）

> **交付范围**：
> 1. **115 离线下载放开 HTTP(S) / ed2k / FTP 直链（D-39）**：
>    - [base_adapter.py](./backend/app/extensions/adapters/base_adapter.py) 新增 `offline_supported_schemes = ("magnet",)`，[cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) 声明 `offline_supported_schemes = ("magnet", "http", "https", "ed2k", "ftp")`，同时 `query_offline` 兼容 `info_hash` 与 `url` 回退匹配；
>    - [offline_downloads.py](./backend/app/services/offline_downloads.py) 新增 `get_offline_supported_schemes()` 与 `validate_offline_url()`，并在 `list_offline_capable_accounts()` 返回每个账号的 `supported_schemes`：115 账号放开 `magnet:?` / `http://` / `https://` / `ed2k://` / `ftp://` 并拦截空主机、含空白及 `localhost`/回环/链路本地地址（`400 OFFLINE_URL_INVALID`）；仅支持磁力的网盘保持 `400 OFFLINE_MAGNET_REQUIRED`，不支持离线的网盘返回 `400 OFFLINE_UNSUPPORTED`；
>    - [offline_tasks.py](./backend/app/api/routes/offline_tasks.py)、[services/tasks.py](./backend/app/services/tasks.py) 与 [task_share_links.py](./backend/app/services/task_share_links.py) 统一接入 `validate_offline_url`，[error_catalog.py](./backend/app/core/error_catalog.py) 注册 `OFFLINE_URL_INVALID`；
>    - 前端 [opsCenter.ts](./frontend/src/api/opsCenter.ts) 与 [OfflineTasksSection.vue](./frontend/src/components/business/drama/OfflineTasksSection.vue) 按所选账号 `supported_schemes` 动态放开 HTTP(S)/ed2k/FTP 校验与表单提示。
> 2. **验证与门禁**：
>    - `test_v2370_d37_to_d44.py`（含 `test_v2378_d39_offline_115_direct_links_and_scheme_isolation`）29/29 passed，`test_v2160_fixes.py` 6/6 passed；
>    - 四道静态门禁全绿（`F823=0` / `ERROR_CATALOG missing=0` / `CROSS_MODULE issues=0` / `SWALLOW current=232, new=0`）；前端 `pnpm build`（`vue-tsc -b` + `vite build`）0 错通过；
>    - 数据库零新迁移（单一 Alembic head `20260911_ai_agent`，OpenAPI 390 路由）。

---

## [v2.37.7] - 2026-12-01（追剧「已完结」精准口径 + 自建 CloudSaver 读超时放宽与短熔断 + 默认分类规则日韩剧统一，零新迁移）

> **交付范围**：
> 1. **未实际转存/未追平的追剧任务不再误进「已完结」分组，并收紧「停止已完结」按钮**：
>    - [schemas/task.py](./backend/app/schemas/task.py) 与 [api/routes/tasks.py](./backend/app/api/routes/tasks.py) 新增 `subscription_completed: bool` 字段：电影需 TMDB 已上映（`Released`）且存在实际转存/成功执行/入库记录，剧集需 TMDB 已完结且 `drama_update_progress.is_latest=True` 才视为订阅已完成；`GET /api/tasks/progress-summary` 同步按相同口径统计 `ended`；
>    - `POST /api/tasks/drama/stop-completed` 接入 `evaluate_drama_task_completed()` 二次把关，仅停止或自动删除真正已完成转存的任务，绝不误停仍在等待自动搜源回填的零链接电影/未追平剧集；
>    - 前端 [TasksPage.vue](./frontend/src/pages/TasksPage.vue) 按 `subscription_completed` 划分「进行中 / 已完结」，[TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue) 对 TMDB 已上映但未转存的电影显示 **`已上映`**、对 TMDB 已完结但未追齐的剧集显示 **`全集已出`**，消除误导；[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 仅对已实际完成任务弹立即删除引导。
> 2. **自建搜索源 CloudSaver 读超时放宽与短熔断优化**：
>    - [resource_search_providers.py](./backend/app/services/resource_search_providers.py) 将 `CLOUDSAVER_TIMEOUT` 读超时由 `8s` 放宽至 **`25s`**（支持 `CLOUDSAVER_READ_TIMEOUT_SECONDS` 环境变量覆盖，范围 `3..120s`），不再掐断自建 CloudSaver 并发搜索 TG 频道，超时报错明确提示「`CloudSaver 搜索超过 25s 超时`」；
>    - [resource_search.py](./backend/app/services/resource_search.py) 将自建源（`cloudsaver` / `pansou`）的熔断窗口由 10 分钟缩短至 **60 秒**（外部公网/会员站保持 10 分钟），剩余 `< 60s` 时按秒精确提示。
> 3. **新用户默认分类规则第 7 条统一为 `日韩剧`**：
>    - [classify.py](./backend/app/services/monitor_organize/classify.py) `DEFAULT_CATEGORY_RULES["tv"]` 第 7 条默认名称与目录由 `韩剧`（`电视剧/韩剧`）统一改为 **`日韩剧`（`电视剧/日韩剧`）**（仅对全新部署空库生效，绝不覆盖存量用户自定义规则）。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增零链接已上映电影不进完结且不被 `stop-completed` 误停、`CLOUDSAVER_READ_TIMEOUT_SECONDS` 覆盖与精确超时文案、自建源 60s 短熔断单测，受影响 5 套测试 **72/72 passed**（`PYTEST_RC=0`）；四道静态门禁全绿（`SWALLOW_BASELINE_OK (baseline=305, current=233, new=0)`）；前端 `pnpm build` 0 错通过；OpenAPI 保持 **390 路由**，零新迁移、零新依赖。

---

## [v2.37.6] - 2026-12-01（D-12 媒体库健康方案 B + TMDB 关联搜索改搜全部 + 115 回收站查看/还原/定时自动清空，零新迁移）

> **交付范围**：
> 1. **D-12 媒体库健康巡检口径（方案 B：分辨率分档 + 两级忽略清单 + `quality_unknown` 独立桶 + 分级输出与收紧 `selfcheck` warn 口径）**：
>    - **分辨率分档码率阈值**（[settings.py](./backend/app/core/settings.py) + [library_health.py](./backend/app/services/library_health.py)）：`_parse_mediainfo_file()` 补齐 5 类 JSON 格式的 `width`/`height` 解析，按 `height >= 2000`（UHD）/ `>= 1000`（FHD）/ `< 1000`（SD/720p 及以下）自动分档；SD 档采用电影 3 Mbps / 剧集 2 Mbps，全部阈值支持 `LIBRARY_HEALTH_MOVIE_MIN_MBPS` / `LIBRARY_HEALTH_TV_MIN_MBPS` / `LIBRARY_HEALTH_MOVIE_SD_MIN_MBPS` / `LIBRARY_HEALTH_TV_SD_MIN_MBPS` 动态覆盖（零迁移）；
>    - **两级忽略清单**：支持 `LIBRARY_HEALTH_IGNORE_GLOBS`（逗号分隔或 JSON 数组，默认 `**/综艺/**,**/预告/**,**/花絮/**`）与库根 `.healthignore`（每行一条 glob、`#` 注释、支持 `!pattern` 反选且优先级高于 env），命中文件在扫描阶段直接跳过、不参与任何分类也不计数；
>    - **无 mediainfo 独立分桶**：缺 mediainfo 或缺码率字段的条目改归第 7 个桶 `quality_unknown`（`severity="info"`），保留原有 6 个 `counts` 键兼容，`low_bitrate` 仅保留 mediainfo 证实的真低码率；
>    - **分级输出与收紧自检口径**（[selfcheck/checks.py](./backend/app/services/selfcheck/checks.py)）：每条明细附带 `severity: "severe" | "info"`（`low_bitrate` 仅低于同档阈值一半才算 `severe`，`no_subtitle` 有 mediainfo 确认无字幕轨为 `severe`，`duplicate`/`no_poster`/`bad_naming` 为 `severe`）；`selfcheck` 仅当 `severe` 合计 > 0 才报 WARN，文案分两段展示「需处理 N 项 / 仅提示 M 项（内容本身如此）」，`evidence` 同时输出 `counts` 与 `severe_counts`；前端 [LibraryHealthSection.vue](./frontend/src/components/business/mediaTargets/LibraryHealthSection.vue) 同步增加「质量未知」卡片与 `需处理`/`仅提示` 徽标。
> 2. **追剧任务 TMDB 关联搜索框改搜全部（`multi`）**（[CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue)）：
>    - 搜索请求由按当前下拉框类型单查改为 `type: 'multi'`（同时检索电影与剧集），结果卡片新增醒目「电影 / 剧集」徽章，点选后自动带入 `tmdb_id` 并同步切换「类型」下拉框。
> 3. **115 网盘原生回收站查看 / 还原 + 定时自动清空**（[cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) + [drive_trash.py](./backend/app/services/drive_trash.py)）：
>    - 对齐 `SheltonZhu/115driver` 与 `p115client` 协议实现 `recycle_list`（`GET /rb?aid=7`）、`recycle_restore`（`POST /rb/revert`）与 `recycle_clean`（`POST /rb/secret_del`，支持 `tid` 分批按期清理或空 `tid` 全量清空 + 可选 6 位安全密钥 `password`），`Cloud115Adapter.supports_recycle = True`；
>    - 115 账号配置新增 3 项零迁移字段：`recycle_auto_clean_enabled`（定时自动清空开关，默认关闭防误删）、`recycle_keep_days`（保留天数，默认 `30` 天，`0` 表示每次清空全部）与 `recycle_password`（可选 6 位安全密钥，加密存储且不计入登录凭据检测）；
>    - 接入每日 `03:15` 定时清理任务与 `POST /api/drive-accounts/trash/purge-expired`：开启开关的 115 账号按保留天数自动清理到期回收站条目，未开启的清晰记入 `skipped_accounts`（`reason="recycle_auto_clean_disabled"`）并提示开启路径。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增 D-12 方案 B 全 5 条验收回归测试（SD 老片 info/PASS、480p 0.4 Mbps 糊片 severe/WARN、`LIBRARY_HEALTH_IGNORE_GLOBS` 与 `.healthignore` 优先级、缺 mediainfo 归 `quality_unknown`）及 115 回收站列表/还原/按 30 天与全量定时清空测试，受影响 5 套测试全绿（`PYTEST_RC=0`）；四道静态门禁全绿（`SWALLOW_BASELINE_OK (baseline=305, current=241, new=0)`）；前端 `pnpm build` 0 错通过；OpenAPI 保持 **390 路由**，零新迁移、零新依赖。

---

## [v2.37.5] - 2026-12-01（补齐卡片「运行」/ 批量运行 / 电影「停止已完结」自动删除追剧任务全入口，零新迁移）

> **交付范围**：
> 1. **补齐全部运行入口的完结自动删除闭环**（[api/routes/tasks.py](./backend/app/api/routes/tasks.py)）：
>    - **任务卡片「▶ 运行」**（`POST /api/tasks/run/stream`）执行已保存追剧任务（`existing_task_id > 0`）后自动接入 `maybe_auto_delete_completed_drama_task()`，满足条件时删除任务并记录 `operation_logs`，日志输出「自动清理」段落并在 SSE `done` 事件附带 `task_deleted: true` / `task_deleted_reason`（新建任务未落库试跑不触发）；
>    - **批量执行**（`POST /api/tasks/run-all` 与 `POST /api/tasks/run-all/stream`）在每个任务执行成功后同步检查完结自动删除；
>    - **一键「停止已完结任务」**（`POST /api/tasks/drama/stop-completed`）补全电影类型（`tmdb_media_type == "movie"` 且 TMDB 缓存状态为 `Released`），与剧集 `Ended`/`Canceled` 统一处理：已勾选 `完结自删` 且满足条件的直接删除，未勾选的停用。
> 2. **前端即时反馈优化**：
>    - [StreamLogDialog.vue](./frontend/src/components/business/common/StreamLogDialog.vue) 收到 SSE `done` 且 `task_deleted=true` 时弹出中文成功提示并输出明确日志，列表随即自动刷新移除卡片；
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 编辑已完结任务并开启 `完结自删` 保存时，提示用户可直接点击「▶ 运行」或顶部「停止已完结」触发清理。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增电影 `stop-completed`（自删 vs 停用）与卡片 `POST /api/tasks/run/stream` 自动删除并输出 `task_deleted: true` 回归单测，31/31 passed（`PYTEST_RC=0`）；四道静态门禁全绿（`F823=0` / `ERROR_CATALOG=0` / `CROSS_MODULE_CALLS=0` / `SWALLOW_BASELINE_OK (baseline=305, current=252, new=0)`）；前端 `pnpm build` 0 错通过；OpenAPI 保持 **390 路由**，零新迁移、零新依赖。

---

## [v2.37.4] - 2026-12-01（彻底根治 D-46 115 `initupload` `token invalid` 与 D-47 跨盘 `cas_hash_cache` 零下载秒传，零新迁移）

> **交付范围**：
> 1. **D-46（P1，彻底根治 115 `4.0/initupload.php` 恒报 `statuscode=400 msg=token invalid`）**：
>    - **终极根因实测确认**：115 服务端解密 AES-CBC 表单体时**不剥离尾部 PKCS#7 填充字节**，直接交给 PHP `parse_str()`。原先 Python `urlencode(form)` 未按 key 排序，导致无 `preid` 时 `token` 处于末尾、以及 `status=7` 二次校验时 `sign_val` 处于末尾，末尾字段值被追加 `\x01..\x10` 填充字节，从而必然触发 `statuscode=400 msg=token invalid`（而 Go `url.Values.Encode()` 与 `p115cipher` 均按 key 字典序编码，使 PHP 按整型解析的 `userid` 位于末尾）；
>    - **修复落点**（[cloud115_upload.py](./backend/app/services/cloud115_upload.py)）：① `init_upload()` 改为 `urlencode(sorted(form.items()))`（`userid` 恒在末尾）；② `status == 7` 二次校验分支缺失 `sign_range_reader` 或区间长度不足时明确抛 `Cloud115UploadError`（不再静默 `return result`）；③ 异常信息补充脱敏诊断上下文（`statuscode`/`statusmsg`/`size`/`fileid[:8]`/`target`/`has_preid`/`pre_len`/`has_sign_key`/`attempt`，零凭据明文）；④ `upload_stream()` 校验上游源流完整读取（`counted == actual_size`），发现截断立即中止上传。
> 2. **D-47（P2，修复 `sync_executor_dl302` 查询 `cas_hash_cache` 传参错位导致的 1.6 GB 白下载）**：
>    - [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 修正 `native_cas.lookup_cached_hashes(account_id, full_src, fid, size)` 调用（移除多余的 `SessionLocal` 首参），使已入缓存的大文件跨盘同步可直接零字节下载进入 `init_upload` 判秒传；
>    - [cloud115_upload.py](./backend/app/services/cloud115_upload.py) 在已知完整 `file_sha1` 但缺少 `pre_sha1` 时自动通过 `sign_range_reader(0, 131071)` 仅拉前 128 KiB 补齐 `preid`。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增字典序表单编码、`status=7` 完整闭环/缺 reader 报错与源流截断防护单测，受影响套件 **56/56 passed**（`PYTEST_RC=0`）；四道静态门禁全绿（`SWALLOW_BASELINE_OK (baseline=305, current=252, new=0)`）；OpenAPI 保持 **390 路由**，零新迁移、零新依赖。

---

## [v2.37.3] - 2026-12-01（追剧任务新增「订阅完成后自动删除追剧任务」开关，零新迁移）

> **交付范围**：
> 1. **后端完结判定与安全自动删除引擎**（[drama_update_progress.py](./backend/app/services/drama_update_progress.py)）：
>    - 基于 `Task.extra["auto_delete_on_complete"]`（默认关闭，零新迁移）提供 `evaluate_drama_task_completed()` 与 `maybe_auto_delete_completed_drama_task()`；
>    - 严格防误删口径：仅当执行状态为 `success` 且满足 **① 剧集关联 TMDB 时已完结（`Ended`/`Canceled` 或 `extra.ended`）且已追至最新集（或集齐全部集数且无缺集）**、**② 电影已实际转存完成**、或 **③ 未绑 TMDB 但显式设定 `total_episodes` 且全部集齐** 时才删除任务本身（并清理 `SyncTaskDramaLink`），绝不删除网盘文件与 `.strm`，同步落库 `operation_logs`（`module="drama", action="auto_delete_completed"`）留痕；
>    - 全链路挂接（均在通知、联动同步与工作流钩子执行完毕后触发）：[task_scheduler.py](./backend/app/extensions/runtime/task_scheduler.py)（定时追剧）、[api/routes/tasks.py](./backend/app/api/routes/tasks.py)（手动运行 `POST /api/tasks/{id}/run`、流式运行 `/run/stream` 返回 `task_deleted` 字段、以及「一键停止已完结」`POST /api/tasks/drama/stop-completed` 新增 `deleted` 统计）。
> 2. **前端配置开关与卡片标识**：
>    - [CreateTaskSheet.vue](./frontend/src/components/business/drama/CreateTaskSheet.vue) 新增「订阅完成后自动删除追剧任务」勾选框与清晰提示文案；
>    - [TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue) 对已开启该开关的追剧任务展示 `完结自删` 标签；[TasksPage.vue](./frontend/src/pages/TasksPage.vue) 「一键停止已完结」提示同时汇报自动删除数量。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增 6 场景安全回归测试（关闭开关/连载中/已完结但缺集/partial 失败均不删；完结且追平及电影转存成功自动删除并写日志），29/29 passed；四道静态门禁全绿（`SWALLOW_BASELINE_OK (baseline=305, current=252, new=0)`）；前端 `pnpm build` 0 错通过，OpenAPI 保持 **390 路由**。

---

## [v2.37.2] - 2026-12-01（修复 D-46 / D-47 / D-48 / D-49：115 4.0 `initupload` 秒级时间戳与 `userkey` 自动刷新 + 大文件上传预检防白下 + 库内重整越界整体 400 + 静态超时测试修复，零新迁移）

> **交付范围**：
> 1. **D-46（P1，115 原生上传 `initupload` 返回 `statuscode=400 msg=token invalid`）**：对照实时维护的 `p115client` / `p115cipher` 4.0 协议，定位根因为 `v2.37.1` 将 `t` 与 `k_ec` 改成了 13 位毫秒（导致 `encode_token` 的 4 字节 `uint32` 时间戳截断溢出并与表单 `t` 不一致）；[cloud115_upload.py](./backend/app/services/cloud115_upload.py) 恢复 **10 位秒级 UNIX 时间戳**、升级 `_APP_VER = "36.2.28"` 与对应 `User-Agent`、保持 `fileid` 40 位大写 SHA1；新增 `get_upload_info(..., force_refresh=True)`，遇 HTTP 401 或 `token`/`sig`/`auth` 失败时自动失效 `_upload_info_cache` 重拉 `userkey` 重试一次（日志仅记 `user_id` 与 `userkey_len`，绝不输出明文凭据）。
> 2. **D-47（P2，跨盘传 115 先整段白下载 1.6 GB 再 init）**：[cloud115_upload.py](./backend/app/services/cloud115_upload.py) 对大于 `64 MiB` 且无预知 SHA1 的上传在打开源流前先执行 `get_upload_info`（含单文件上限检查）与 `get_oss_token` 预检，并对未知体积流强制封顶 `64 MiB` 临时 spool；[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 与 [library_migrate.py](./backend/app/services/library_migrate.py) 改为延迟打开源流（`stream=None` + `stream_reopener`）并优先查询 `cas_hash_cache`（命中已缓存 SHA1 时零字节下载直接 `init_upload` 判秒传）。
> 3. **D-48（P3，库内重整 `apply` 传越界 `src_path`/`dst_path` 落入 `failed=1`）**：[error_catalog.py](./backend/app/core/error_catalog.py) 注册 `LIBRARY_REPAIR_PATH_OUT_OF_ROOT`；[library_repair/service.py](./backend/app/services/library_repair/service.py) 在同步 `apply_library_repair()` 与异步 `submit_library_repair_apply_job()` 启动前统一校验所有待操作项位于 `root` 内，越界直接返回 HTTP `400 LIBRARY_REPAIR_PATH_OUT_OF_ROOT`，不再创建后台任务或计入 `failed`。
> 4. **D-49（P3，`test_r2_55_no_requests_without_timeout` 误报 `library_migrate.py:439/450`）**：[library_migrate.py](./backend/app/services/library_migrate.py) 改为直接显式传递 `stream=True, timeout=(15, 180)` 关键字参数（仅可选 `headers` 走 `**req_hdr_kwargs`），无需放宽静态安全单测即全绿通过。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 新增 D-46 / D-47 / D-48 专项单测，连同 `test_v280_fixes_and_features.py`（含 D-49 `test_r2_55_no_requests_without_timeout`）、`test_v2270_migrate.py`、`test_v2160_fixes.py` 共 **54/54 passed**（`PYTEST_RC=0`）；四道静态门禁全绿（`F823_STATIC_CHECK_OK`、`ERROR_CATALOG_OK (used=323, catalog=336, missing=0)`、`CROSS_MODULE_CALLS_OK (files=407, calls=3904, issues=0)`、`SWALLOW_BASELINE_OK (baseline=305, current=256, new=0)`）；OpenAPI 保持 **390 路由**，零新迁移、零新依赖。

---

## [v2.37.1] - 2026-12-01（修复 D-45 跨盘 native 同步 + 库内重整有界异步引擎与平滑进度条 + 全仓 5 项限流防封号加固，零新迁移）

> **交付范围**：
> 1. **D-45（P1，跨盘 native 同步 `DetachedInstanceError`）与 115 双向协议加固**：
>    - [library_migrate.py](./backend/app/services/library_migrate.py) 新增 `_snapshot_account(row)` 在退出 `SessionLocal` / `commit` 前将 `DriveAccount` ORM 对象快照为纯内存对象；[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 同步完成 `src_row` 与 `_build_endpoint()` 跨会话快照；`_open_source_stream()` / `_read_source_range()` 捕获 `DetachedInstanceError` 并翻译为 `NATIVE_SOURCE_ROW_DETACHED` 中文业务错误（已注册至 [error_catalog.py](./backend/app/core/error_catalog.py)）；
>    - [cloud115_upload.py](./backend/app/services/cloud115_upload.py) 对齐 `SheltonZhu/115driver` 将 4.0 `initupload` 的 `t`/`k_ec` 时间戳修正为 **13 位毫秒**；[library_migrate.py](./backend/app/services/library_migrate.py) 统一 `/dl/` 与 `get_download_url_by_fid()` 的浏览器 `User-Agent` 保障 115→189 反向直链 UA 一致；[sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 接入节流单调 `progress_cb`、`recent_events` 与 `SyncExecutionFile` 明细行同步。
> 2. **库内重整后台有界线程池、平滑进度条与大批量冗余防护**：
>    - [task_heartbeat.py](./backend/app/services/task_heartbeat.py) 与 [operation_logs.py](./backend/app/services/operation_logs.py) 修复双心跳覆盖与 `"done/total"` 分数解析，彻底消除进度条死锁 `35%`；
>    - [library_repair/service.py](./backend/app/services/library_repair/service.py) 与 [api/routes/library_repair.py](./backend/app/api/routes/library_repair.py) 新增有界后台线程池（`max_workers=2`）、`async_mode` 异步作业、`GET /api/library-repair/jobs/{job_id}` 与 `POST /api/library-repair/jobs/{job_id}/cancel`（OpenAPI 增至 **390 路径**，注册 `LIBRARY_REPAIR_JOB_NOT_FOUND`）；执行与应用回滚均支持分盘写节流抖动、429 指数退避、连续失败熔断器（`≥10` 次中止并保留已完成台账）、目标目录文件名缓存与优雅安全停止；
>    - 前端 [useLongJob.ts](./frontend/src/composables/useLongJob.ts)、[opsCenter.ts](./frontend/src/api/opsCenter.ts) 与 [LibraryRepairSection.vue](./frontend/src/components/business/tools/LibraryRepairSection.vue) 升级为串行 `setTimeout` 轮询 + 僵尸恢复自收敛 + 实时阶段/数量/百分比/ETA/当前文件名/「安全停止」按钮 + 切页刷新自动接管回显 + D-40「忽略路径先验」勾选框。
> 3. **全仓 5 项限流防封号与线程安全加固**：
>    - **全局账号级节流锁**：[base_adapter.py](./backend/app/extensions/adapters/base_adapter.py) 将实例级锁升级为按 `(drive_type, cookie_sha256[:12])` 共享的进程级节流锁，同时提升过激默认间隔（`quark/uc: 0.20–0.35s`、`cloud189/cloud139/123pan: 0.15–0.28s`、`guangya: 0.12–0.22s`，115 维持 `0.70–1.00s`）；
>    - **带登录态资源站防掉 Cookie / 防封号**：[resource_search_providers.py](./backend/app/services/resource_search_providers.py) 为 `juying`（`1.2–2.2s` / 120 次/小时）与 `re0`（`1.5–2.6s` / 80 次/小时）新增站点级进程节流与 1 小时滑动窗口软配额，收紧详情页扇出并在遇 `401/403/429/CF` 时立即中止扇出；[drama_share_autoupdate.py](./backend/app/services/drama_share_autoupdate.py) 多关键词连续找源之间注入 `0.6–1.2s` 抖动休眠；
>    - **Telegram 捕获转存单通道有界队列**：[telegram_capture.py](./backend/app/services/telegram_capture.py) 移除无界 `threading.Thread`，改用 `ThreadPoolExecutor(max_workers=1)` 串行排队 + 队列上限 50 + 同任务去重 + `1.5–3.0s` 任务间抖动；
>    - **分享批量预览降并发与分盘节流**：[share_preview_batch.py](./backend/app/services/share_preview_batch.py) 默认并发由 `6` 降至 `2`（115 强制串行 `1`）并增加分盘提交抖动；
>    - **`/dl2/` 预热、监控整理与回滚收口**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 默认跳过 `ua_bound=True`（115）后台预热并增加单飞去重锁（并发 `1`、间隔 `450ms`）；[monitor_organize/applier.py](./backend/app/services/monitor_organize/applier.py) 与 [runner.py](./backend/app/services/monitor_organize/runner.py) 补齐重试退避（429 感知）、分盘写节流、连续失败熔断（`≥10`）与 `max_workers=2` 有界线程池。
>
> **本地验证**：[test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py) 扩充至 19 组专项回归测试，受影响套件全部通过（`PYTEST_RC=0`）；四道静态门禁全绿（`F823_STATIC_CHECK_OK`、`ERROR_CATALOG_OK (used=322, catalog=335, missing=0)`、`CROSS_MODULE_CALLS_OK (files=407, calls=3901, issues=0)`、`SWALLOW_BASELINE_OK (baseline=305, current=256, new=0)`，顺手清零 27 处历史静默 `except`）；前端 `pnpm build`（**390 路由**）0 错通过。

---

## [v2.37.0] - 2026-12-01（修复 D-43 / D-41 / D-42 / D-37 / D-38 / D-40 / D-44：115 真实移动与纯 Python 原生上传器 + STRM 按账号子集 prune 保护与图片 sidecar 清理 + 路径先验解除未分类锁死 + 跨盘错误码翻译 + 回收站跳过明细，零新迁移）

> **交付范围**：
> 1. **D-43（P0，115/阿里云盘 `move_files` 空实现 & 移动后核验）**：[cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) 真实实现 `POST https://webapi.115.com/files/move`（`pid` + `fid[i]`，200 条分批、严格检查 `state`、拒绝空参数）；顺查并补齐 [aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py) 真实批量 `/file/move`；[applier.py](./backend/app/services/monitor_organize/applier.py) 与 [library_repair/service.py](./backend/app/services/library_repair/service.py) 新增移动前 `supports_move` 防护与移动后 `verify_move_landed()` 目标目录 `ls_dir` 核验，彻底杜绝「假成功」。
> 2. **D-41（P1，`/strm/sync` 带 `account_ids` 时 `prune_orphans` 跨账号误删）**：[dl302_strm.py](./backend/app/services/dl302_strm.py) 在 `account_ids` 为活跃账号真子集时，自动计算其他账号的 `protected_keys` 与精准归属谓词（`account` 布局按账号目录隔离、`flat` 布局按独占驱动路由 `/dl2/<drive>/` 隔离，同驱动多账号或 `auto` 模式自动降级保护禁删并保留其他账号 manifest），彻底杜绝跨账号误删 `.strm`。
> 3. **D-42（P3，`prune_orphans` 残留空剧图片 sidecar）**：[dl302_strm.py](./backend/app/services/dl302_strm.py) 扩展 `_delete_managed_file_with_stats()` 与 `_is_orphan_strm_sidecar_file()`，删除孤儿 `.strm` 时同步清理同名 `-thumb/-poster/-fanart` 图片，并在目录已无 `.strm`/子目录仅剩 `tvshow.nfo`/`poster.jpg`/`fanart.jpg`/`season*-poster.jpg` 等元数据与图片时清空整个空剧目录（仍被其他集引用的目录级 sidecar 严格保留）。
> 4. **D-37（P1，新增纯 Python 115 原生上传器 & 跨盘搬运/同步支持 115 目标）**：新增 [cloud115_upload.py](./backend/app/services/cloud115_upload.py)（对齐 `SheltonZhu/115driver` 协议：ECDH P-224 + AES-128-CBC + 纯 Python LZ4 块解压 4.0 `initupload.php` 秒传/区间二次校验 + 阿里云 OSS HMAC-SHA1 单传与顺序分片上传 + `x-oss-callback` 回调入库 + STS 续期，零新依赖）；[library_migrate.py](./backend/app/services/library_migrate.py) 与 [sync_executor_dl302.py](./backend/app/extensions/runtime/sync_executor_dl302.py) 放开 `native` 支持目标 `cloud189` / `115`（及同账号不同路径快移），同步升级 [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 的 115 4.0 秒传。
> 5. **D-38（P2，跨盘/同步后端不可用报错翻译）**：[error_catalog.py](./backend/app/core/error_catalog.py) 注册 `MIGRATE_BACKEND_UNAVAILABLE` 与 `SYNC_BACKEND_UNAVAILABLE`；`library_migrate` 显式选 `dl302` 与 `sync_executor_dl302` 遇不支持目标盘或 Go dl302 移除 `RuntimeError` 时统一返回结构化 `400` 中文引导，彻底消除 `500 INTERNAL_ERROR`。
> 6. **D-40（P2，路径先验把「未分类」当强信号导致误分类锁死）**：[classify.py](./backend/app/services/monitor_organize/classify.py) 的 `match_rule_by_path()` 跳过 `match` 为空的兜底规则及「未分类/未分类电影/未分类剧集」类目录名；[library_repair](./backend/app/api/routes/library_repair.py) 预览新增 `ignore_path_prior: bool = False` 开关（同步透传至 AI 工具）。
> 7. **D-44（P3，回收站过期清理对不支持接口清理的账号静默成功）**：[drive_trash.py](./backend/app/services/drive_trash.py) `purge_expired_soft_delete_items()` 返回 `skipped_accounts`（含 `reason="supports_recycle=false"`）并在 `message` 明确提示「115 等网盘需到对应 App 手动清空回收站」。
> 8. **观测与交付顺手修复**：[overview.py](./backend/app/api/routes/overview.py) 补齐 `dl2` 节点（含 `p50_ms` / `p95_ms` / `hits` / `misses` / `warm_hit_ratio`）；`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.37.0`。
>
> **本地验证**：新增 [test_v2370_d37_to_d44.py](./backend/tests/test_v2370_d37_to_d44.py)（9 组核心单测），受影响回归集 **86 passed / 0 failed**；4 道静态门禁全绿（`F823_STATIC_CHECK_OK`、`ERROR_CATALOG_OK (used=320, catalog=333, missing=0)`、`CROSS_MODULE_CALLS_OK (files=407, calls=3883, issues=0)`、`SWALLOW_BASELINE_OK (baseline=305, current=284, new=0)`）；前端 `pnpm build`（388 路由）0 错通过。

---

## [v2.36.7] - 2026-12-01（修复 D-32 / D-33 / D-34：扫码登录串行轮询 + 退避重试 + 115 短超时/wait=0 缓存 + 未扫码保存拦截 + UC TV 扫码等待态修复，零新迁移）

> **交付范围**：① **D-32（P1，扫码登录轮询打满连接池 & 一次失败即永久停止）**：前端 [DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 与 [DriveAccountAuthDialog.vue](./frontend/src/components/business/settings/DriveAccountAuthDialog.vue) 将 `setInterval(2000)` 改为带代际令牌的**串行 `setTimeout` 轮询**（上一次返回后再排下一次，同源并发恒为 1），`catch` 区分 `410` 过期与瞬态网络/超时/5xx 异常（瞬态错误只做 `2s→4s→8s` 指数退避并显示中文「网络不稳，正在重试…」绝不永久终止），[driveAuth.ts](./frontend/src/lib/driveAuth.ts) 屏蔽 axios 原始英文 `Network Error` / `timeout`；后端 [cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) 将 115 上游 `/get/status/` 读超时由 `10s` 降至 `3.5s`（且超时不将 `SCANED` 回退为 `NEW`，实测单次 poll `~3.6s` 零 `slow >5000ms`），[drive_accounts.py](./backend/app/api/routes/drive_accounts.py) 与 [drive_account_auth_sessions.py](./backend/app/services/drive_account_auth_sessions.py) 为两条扫码 poll 路由增加 `?wait=0`（2s 内直接复用会话缓存状态 + 每会话串行锁）；② **D-33（P3，未扫码直接保存报错指向不清）**：[DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 提交前校验支持扫码的新建账号是否已完成扫码或填写登录凭据，未填直接前端中文提示「请先用手机扫码完成登录（或改填下方 Cookie/凭据参数）」不发 400 请求；③ **D-34（P2，UC TV 扫码首轮 poll 误报 HTTP 400）**：[uc_adapter.py](./backend/app/extensions/adapters/uc_adapter.py) 与 [quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py) 的 `_tv_api_request()` 改为先解析 JSON 业务错误再兜底 `raise_for_status()`，将 UC 上游正常等待态 `HTTP 400 {"errno":11003,"error_info":"用户未确认授权"}` 正确识别为 `WAITING / 等待扫码确认`。本版 **零数据库迁移、零新依赖**，OpenAPI 保持 **388 路径**，新增 3 条 D-32/D-34 回归单测并通过全部 4 道静态门禁（`SWALLOW 289/305, new=0`）与前端构建。

---

## [v2.36.6] - 2026-12-01（修复 D-31 全量 pytest 0 失败 + 补齐核心防线直接单测，纯绿收口版，零新迁移）

> **交付范围**：① **D-31（P3）彻底清零全量 pytest 失败项**：[resource_search.py](./backend/app/services/resource_search.py#L1168-L1180) `execute_re0_checkin_request()` 改为防御性读取 `getattr(resp, "text", "")`（为空回退解码 `resp.content`）与 `getattr(resp, "status_code", 200)`；同步补齐 [test_phase3_and_infra.py](./backend/tests/test_phase3_and_infra.py#L204-L208) 与 [test_runtime_wiring.py](./backend/tests/test_runtime_wiring.py#L302-L306) 测试桩的 `status_code`/`text`/`headers` 属性；② **根治并发单测偶发竞态**：[test_v2210_dl2_perf.py](./backend/tests/test_v2210_dl2_perf.py#L219-L221) 补全 `_select_accounts` 打桩消除 5 并发线程共用单 SQLite Session 竞态；③ **补齐 3 组核心防线直接单测**：[test_v2360_magnet_telegram_and_d14.py](./backend/tests/test_v2360_magnet_telegram_and_d14.py#L1644-L1760) 新增 `scan_is_complete()` 全 5 分支、`rapid-dry-run` `hash_confidence` 三态（含前 128 KiB `pre_md5` 抽样核验）与 `force=False/True` 300s 内存缓存严格隔离直接断言。本版 **零数据库迁移、零新依赖**，OpenAPI 保持 **388 路径**，全量 pytest **649 条测试 0 failed**（641 passed / 8 skipped），四道静态门禁全绿（`SWALLOW 290/305, new=0`）。

---

## [v2.36.5] - 2026-12-01（v2.36.4 核验包 6 条缺陷 D-28/D-25/D-29/D-26/D-27/D-30 全部闭环 + 收录 CAS 哈希一致性体检脚本，零新迁移）

> **交付范围**：① **D-28（P1，CAS 哈希跨账号复用防张冠李戴）**：[native_cas.py](./backend/app/services/native_cas.py) 彻底移除「仅凭末级文件名 + 同体积」的宽松跨账号匹配，检测同一 `(file_path, size)` 存在多 MD5 冲突时直接拒绝复用；`lookup_cached_hashes()`（真实写 `.cas` 与秒传）默认 `strict_cross_account=True` 仅在已知 `expected_md5`/`expected_pre_md5` 精确一致时才允许跨账号复用；只读试算 `dry_run_native_cas_rapid_probe()` 新增 `hash_confidence: "high"|"low"|"none"`（[dl302_settings.py](./backend/app/schemas/dl302_settings.py)），支持 `_verify_pre_md5_sample()` 读取前 128 KiB 抽样核验（一致升为 `cross_account_verified` + `high`，不一致拒复重算，未抽样如实标 `low`）；同步收录只读体检脚本 `backend/scripts/check-cas-hash-consistency.py`；② **D-25（P2，STRM 禁删保护统一提到分支外）**：[drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py) 新增统一判据 `scan_is_complete()` 统一收口 3 处自动扫盘触发点与 `run_strm_sync()`；[dl302_strm.py](./backend/app/services/dl302_strm.py) 将完整性校验移至 `if refresh_first` 之外，当 `refresh_first=False` 且 `mode="full"` + `prune_orphans=True` 时强制降级 `prune_orphans=False` 并返 `prune_downgraded_reason="stale_cache_without_refresh"`，当刷新失败或存在未完成扫盘状态时降级 `partial_refresh_incomplete`；③ **D-29（P2，`dedupe` 默认严格校验 MD5）**：[cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) `_find_existing_remote_replica(..., strict_hash=True)` 与 `attempt_rapid_upload(..., dedupe_strict=True)` 严格执行「有哈希且一致才复用；无哈希或不一致时禁止仅凭同目录同名同体积复用，降级走真实秒传/上传校验」；④ **D-26（P3，Checkpoint 超大库分片续扫）**：[drive_account_lsdir_static_state.py](./backend/app/services/drive_account_lsdir_static_state.py) 将 `visited_keys` 超过 10,000 条时自动按 10,000 条/片原子分片落盘（上限 50 片 / 50 万目录），持久化 `visited_total`、`truncated`、`visited_shards` 与 `missing_visited_count`，并在 `ScanStats` 中暴露 `resume_partial`，扫盘完成后自动清理分片；⑤ **D-27（P3，显式区分 `default` 与 `explicit` 空作用域）**：[resource_search.py](./backend/app/services/resource_search.py) 返回 `default_drive_scopes` 与 `drive_scopes_source: "default"|"explicit"`，新增 `reset_drive_scopes` 一键恢复默认；前端 [ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue) 在显式清空为空数组时展示红色警示「不限（可能触发风控）」并提供一键「恢复默认」；⑥ **D-30（P3，显式点名搜索源支持 `force=true` 旁路）**：[tasks.py](./backend/app/api/routes/tasks.py) `GET /api/tasks/suggestions` 新增 `force: bool = False`，[resource_search.py](./backend/app/services/resource_search.py) 分离显式点名被跳过提示并在 `force=true` 时豁免作用域发起真实请求，前端 [ResourceSearchDialog.vue](./frontend/src/components/business/drama/ResourceSearchDialog.vue) 提示条新增可点击「仍要强制尝试」按钮。本版 **零数据库迁移、零新依赖**，OpenAPI 保持 **388 路径**，静默 `except` 维持 **290/305**。

---

## [v2.36.4] - 2026-12-01（搜索源按网盘作用域请求前短路 + 大盘首扫与 STRM 四项生产防护，零新迁移）

> **交付范围**：① **搜索源适用网盘/能力作用域（`drive_scopes`）与请求前短路**：[resource_search_providers.py](./backend/app/services/resource_search_providers.py) 为 `SearchProvider` 新增 `default_drive_scopes`（`juying`/`re0`/`torznab`/`magnet_rss` 默认限定 `["115", "magnet"]`，存量已配置聚影/RE0 升级即自动生效），并补齐 Provider 内部 `drive_type` + `drive_types` 双重守卫；[resource_search.py](./backend/app/services/resource_search.py) 在发起并发 HTTP 前按「有效目标网盘 ∩ 搜索源作用域」短路跳过不匹配源（未启用 115 或夸克/天翼追番时零请求，不耗站点频次、不掉 Cookie、不触发熔断；显式点名或全跳过时清晰提示 `已按适用网盘跳过`，保存配置立即清搜索缓存）；前端 [ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue) 全部 5 张搜索源卡片新增「适用网盘范围」多选芯片与清空（不限）按钮，[MagnetSubscriptionsTab.vue](./frontend/src/components/business/subscriptions/MagnetSubscriptionsTab.vue) 新建 115 磁力订阅新增来源多选（含 `juying`/`re0`）；② **大盘首次全量扫盘与 STRM 生成四项生产防护**：[settings.py](./backend/app/core/settings.py) 与 [drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py) 新增跨账号全局扫盘并发闸门（`DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY`，默认 2，超限自动排队）、分网盘保守初始速率（115 默认 `0.5 req/s`）与 `±25%` 随机抖动；新增目录级限流/瞬时故障 3 级阶梯退避重试（`3s → 10s → 25s`）+ 速率自适应减半（最低 `0.2 req/s`）+ 偶发单目录容错跳过（连续 5 次失败或 401 凭据失效安全落盘断点退出）；[drive_account_lsdir_static_state.py](./backend/app/services/drive_account_lsdir_static_state.py) 新增原子持久化 Checkpoint（每 20 目录自动落盘，重启或中断恢复后直接从断点续扫，不重扫已完成目录）；[dl302_strm.py](./backend/app/services/dl302_strm.py) 新增半截刷新保护——无论自动触发或 `run_strm_sync(mode="full", prune_orphans=True)`，只要前置扫盘存在报错或 `failed_dirs > 0`，强制降级 `prune_orphans=False`（只增不删，标记 `prune_downgraded_reason="partial_refresh_incomplete"`）防止误删存量 `.strm`。本版 **零数据库迁移、零新依赖**，OpenAPI 保持 **388 路径**，静默 `except` 降至 **290/305**。

---

## [v2.36.3] - 2026-12-01（新增 RE0 `re0.me` 资源站 + 聚影/RE0 每日自动签到 + 出站代理 `juying`/`re0` 作用域 + D-19~D-24 全面修复，零新迁移）

> **交付范围**：① **新增 RE0 / 影巢（`https://re0.me/`）资源搜索源与每日/赌狗签到**：[resource_search_providers.py](./backend/app/services/resource_search_providers.py) 注册 `Re0Provider`（支持浏览器 Cookie 站内检索/详情提取 115/夸克/天翼等直链与 OpenAPI 兼容网关双模式，遇 Cloudflare Turnstile 403 明确提示绝不绕过）；[resource_search.py](./backend/app/services/resource_search.py) 与 [resource_search.py](./backend/app/api/routes/resource_search.py) 新增 `POST /api/resource-search/sources/re0/checkin`、`POST /api/resource-search/sources/juying/checkin`、`GET /api/resource-search/sources/juying/checkin-stats`，接入 [task_scheduler.py](./backend/app/extensions/runtime/task_scheduler.py) 每日 `08:17` `site_daily_checkins` 定时自动签到（聚影 + RE0 + HDHive 账号表）；同步升级 [hdhive.py](./backend/app/services/hdhive.py)、[ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue) 与 [SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue)（聚影/RE0 首填凭据自动启用 + 赌狗签到选项）；② **出站代理新增 `juying` 与 `re0` 独立作用域**：[outbound.py](./backend/app/core/outbound.py) 与 [OutboundProxySection.vue](./frontend/src/components/business/settings/system/OutboundProxySection.vue) 新增「聚影 (jying.top)」与「RE0 / 影巢 (re0.me)」独立代理开关并全量接入搜索/探活/签到请求；③ **D-19~D-24 + D-17 容错全面清零**：**D-19** 为 `rapid_results` 补 `confidence:"protocol"|"precheck"`/`file_id`/`remote_path`，`rapid-dry-run` 严格拆分 `rapid_hit_drives` 与 `rapid_ready_drives`；**D-20** `cas_hash_cache` 新增 `(file_path, size)` / `(size)` 索引并支持跨账号同文件零下载复用（`hash_source="cross_account_cache"`）；**D-21** [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 默认开启 `dedupe=True` 落副本前查目标目录复用同体积已有副本（`reused=true`），消除 `(1)(2)(3)` 重复落盘；**D-22** [library_migrate.py](./backend/app/services/library_migrate.py) `switch_strm=false` 时跳过全量 STRM 重建与刷库；**D-23** `GET /api/library-admin/migrate` 列表补全 `done_items`/`total_items`/`done_bytes`/`total_bytes`/`progress`/`current_file`；**D-24** [http.ts](./frontend/src/api/http.ts) 401 失效时去重弹出「登录已失效，请重新登录」提示并跳登录页；**D-17 容错** `read_local_cas_manifest()` 自动剥离 `/媒体库` 首段前缀。本版 **零数据库迁移、零新依赖**，OpenAPI 385 → **388 路径**，静默 `except` 降至 **296/305**。

---

## [v2.36.2] - 2026-12-01（修复 D-17 `/dl2/cas/` 播放全形状 & D-18 `purge` 清理 `done` + CAS 可观测性与只读秒传试算 + 搜索源凭据脱敏 + 聚影 jying.top 115 资源站，零新迁移）

> **交付范围**：① **D-17（P2）彻底打通 `/dl2/cas/` 与 `/dl2/<drive>/cas/` 全形状播放链路**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 与 [native_cas.py](./backend/app/services/native_cas.py) `read_local_cas_manifest()` 全面支持 `/dl2/cas/<rel_path>[.cas]`、`/dl2/cas/<preferred_drive>/<rel_path>[.cas]` 及 `/dl2/<drive>/cas/<rel_path>[.cas]`（自动补全 `.cas` 后缀、优先首选驱动并按多源自动故障转移，不存在时返回 404 而非 501 `DL2_DRIVE_UNSUPPORTED`）；② **D-18（P3）修复 `POST /api/dl302/cas/tasks/purge` 无法默认清理 `done` 任务**：[dl302_cas.py](./backend/app/services/dl302_cas.py) `_DEFAULT_PURGE_STATUSES` 升级为全部终态 `("failed", "done", "success", "cancelled", "canceled")`，无参调用即可一次性清掉已完成/已取消/已失败任务且绝不误删运行中任务；③ **CAS 任务详情与明细可观测性升级**：[native_cas.py](./backend/app/services/native_cas.py) 与 [dl302_settings.py](./backend/app/schemas/dl302_settings.py) 在 `GET /api/dl302/cas/tasks/{task_id}` 与 `/items` 返回中新增截断展示的 **`hashes`**（如 `01234567...cdef`），并将 **`rapid_hit_drives`**（真正命中秒传的盘，去重）与 **`rapid_probed_drives`**（探测过的目标盘）及逐目标明细 **`rapid_results`** 严格分离返回（`dl302.db` 幂等补列 `rapid_detail_json`，零主库迁移）；④ **单文件只读秒传试算接口**：新增 **`POST /api/dl302/cas/accounts/{account_id}/rapid-dry-run`**（`TASK_READ` 权限，严格保证 `file_created=false`、不写任务行与 `.cas`、不建远端目录）；天翼云盘（`cloud189`）通过 [cloud189_upload.py](./backend/app/services/cloud189_upload.py) `dry_run=True` 仅调用 `initMultiUpload(lazyCheck=0)` 而不调用 `commitMultiUploadFile` 返回协议级真实 `matched=true/false`；夸克/UC/115/123/139/阿里等命中即原子落文件的网盘通过 [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) `probe_rapid_upload_readonly()` 如实执行哈希完备性与凭据就绪只读预检（返回 `matched=null` 与 `probe_mode="read_only_precheck"`）；⑤ **安全加固——`GET /api/resource-search/sources` 全量凭据脱敏**：修复 [resource_search_providers.py](./backend/app/services/resource_search_providers.py) 中 `CloudSaverProvider.public_fields` 误暴露 `token` 导致 `TASK_READ` 权限可直接读出 CloudSaver JWT 明文的泄露面；[resource_search.py](./backend/app/services/resource_search.py) 统一将全部 `secret_fields`（`token`/`password`）脱敏为 `"***"` 并补全 `configured` / `token_configured` / `password_configured` 布尔标志，且 `PATCH` 收到 `"***"` 占位符时绝不覆盖存量真凭据；⑥ **新增 115 及多网盘影视资源站「聚影（https://www.jying.top/）」**：注册 `JuyingProvider`（`key="juying"`，默认预填 `https://www.jying.top`，支持个人 `X-API-Key` 与开发者 `X-App-Id + X-App-Key` 双模式、自动识别 115 等多盘链接并拼接 `?pwd=<提取码>`），同步落地「系统设置 → 资源搜索」前端配置卡片（[ResourceSearchSection.vue](./frontend/src/components/business/settings/system/ResourceSearchSection.vue)）与健康探测分支。本版 **零数据库迁移、零新依赖**，OpenAPI 384 → **385 路径**。

---

## [v2.36.1] - 2026-12-01（修复单 D-16 自研 CAS 终态 `status="done"` 对齐与历史 `success` 兼容 + 对称清理，零新迁移）

> **交付范围**：① **D-16（P1）彻底根治自研 CAS 完工后接口 500 故障**：[native_cas.py](./backend/app/services/native_cas.py) 任务与明细完工终态统一写入 `done`（对齐 `DL302CASTaskOut` / `DL302CASTaskItemOut` 与前端状态白名单），并新增 `_normalize_cas_status()` 在读取时兼容映射历史 Go/旧版残留的 `success`/`partial`/`completed`/`finished` → `done`、`canceled` → `cancelled`，根除 CAS 任务成功后 `GET /api/dl302/cas/tasks/{id}`、`/items`、`GET /api/dl302/drivers` 及 `POST /api/selfcheck/run`（`api.openapi_get_smoke`）触发 Pydantic `Literal` 校验 500 的问题；② **补全明细时间戳与对称终态清理**：[dl302_settings.py](./backend/app/schemas/dl302_settings.py) 为 `DL302CASTaskItemOut` 补全 `created_at`/`updated_at` 字段；[dl302_cas.py](./backend/app/services/dl302_cas.py) `_normalize_purge_statuses()` 补全 `done` ↔ `success` 双向映射，使 `POST /api/dl302/cas/tasks/purge` 传 `["done"]` 也可一并清理历史 `success` 任务；③ **D-16 回归测试锁死**：[test_v2360_magnet_telegram_and_d14.py](./backend/tests/test_v2360_magnet_telegram_and_d14.py) 新增 `test_d16_legacy_success_cas_status_does_not_500_on_all_endpoints`（直接写入历史 `status='success'` 行，断言 4 个 CAS/drivers 路由均返回 `done` 不 500 且可按 `done` 清理）。本版 **零数据库迁移、零新依赖**，OpenAPI 保持 **384 路径**。

---

## [v2.36.0] - 2026-12-01（115 磁力搜索订阅源 + 离线广告文件智能过滤 + Telegram 机器人自动捕获 & MTProto 个人号群组监控 + D-14/D-9/D-13 修复，零新迁移）

> **交付范围**：① **D-14（P1）彻底根治自研 CAS 提交必 500 故障**：[native_cas.py](./backend/app/services/native_cas.py) 对齐生产 Go 时代 `dl302.db` 真实表结构（`dl302_cas_task_items.created_at/updated_at NOT NULL` 与 `dl302_cas_tasks.options_json`），统一写入时间戳且空任务 `finished_at=None`，彻底打通自研 CAS 提交、多哈希计算与 `.cas` 播放全链路；② **D-9 日剧分类修正 + D-13 短信错码 400 单测**：[classify.py](./backend/app/services/monitor_organize/classify.py) 将日剧（`ja`/`JP`）归入 `电视剧/韩剧`（对齐 Emby「日韩剧」库），不再落入 `电视剧/未分类`；③ **115 磁力搜索订阅源 + 离线广告文件智能过滤**：[resource_search_providers.py](./backend/app/services/resource_search_providers.py) 新增 `torznab`（Prowlarr/Jackett）与 `magnet_rss`（DMHY/Nyaa/AcgnX 及自定义 BT RSS）两大磁力搜索源；新增 [magnet_subscriptions.py](./backend/app/services/magnet_subscriptions.py)（关键词+正则+体积筛选+`info_hash` 幂等去重+每 30 分钟定时巡检自动提交 115 离线）与 [offline_ad_filter.py](./backend/app/services/offline_ad_filter.py)（拦截危险/推广扩展名、广告关键词/自定义正则、小体积广告视频、小型 `.txt` 推广页与空广告目录，绝不误删正片/字幕/NFO；在 `poll_offline_tasks` 离线完成后、整理入库前自动执行，并支持手动 `dry_run` 预览清理）；④ **Telegram 机器人自动捕获 + 个人号 MTProto 群组/频道监控**：新增 [telegram_capture.py](./backend/app/services/telegram_capture.py)、[telegram_user_monitor.py](./backend/app/services/telegram_user_monitor.py)（引入纯 Python `telethon==1.38.1`，Web 面板手机号验证码/2FA 登录，会话经 Fernet 加密落库，实时监听勾选群组/频道 + 一键扫描最近消息）及 [telegram.py](./backend/app/api/routes/telegram.py)（`/api/telegram/*`），增强 Bot 支持 `channel_post`、白名单群组捕获及管理员私聊直丢磁力/网盘链接秒级提交；⑤ **前端页面落地**：新增独立页面 **`/telegram`**（[TelegramPage.vue](./frontend/src/pages/TelegramPage.vue)）并在 [SubscriptionsHubPage.vue](./frontend/src/pages/SubscriptionsHubPage.vue) 新增「115 磁力与广告过滤」标签页（[MagnetSubscriptionsTab.vue](./frontend/src/components/business/subscriptions/MagnetSubscriptionsTab.vue)）。本版 **零数据库迁移**，OpenAPI 365 → **384 路径**，静默 `except` 基线再降 4 处（305 → **301**）。

---

## [v2.35.1] - 2026-12-01（修复单 D-8 解密精准定位与坏密文一键清理 + 红队体检 6 项核心加固，零新迁移）

> **交付范围**：① **D-8（P3 可观测性）彻底闭环**：[crypto.py](./backend/app/core/crypto.py) 与 [base.py](./backend/app/db/base.py) 新增密文安全指纹 `key_hint` 与 ORM `load/refresh` 零开销哨兵钩子，任意表字段解密失败均精准输出 `table.field id=<row_id> label=<name> key_hint=<前6位...(len=N)>`（零明文泄露）；新增 `POST /api/credentials/cleanup-undecryptable`（支持 `dry_run` 预演、指定目标或全量清理、默认强制前置含密钥安全备份，绝不触碰正常密文与明文）及前端 [CredentialsHealthCard.vue](./frontend/src/components/business/settings/CredentialsHealthCard.vue)「一键清理异常密文」按钮，根除历史旧密钥残留导致的持续 `凭据解密失败` 日志噪音；② **红队 P1 #1 修复自研 CAS 夸克/UC 100 KB/s 慢车道**：[native_cas.py](./backend/app/services/native_cas.py) 新增 `_iter_source_stream_chunks()`，对 `quark`/`uc`/`guangya` 流式反代盘改为 **8 MiB 有界 Range 窗口循环 + 会话长连接复用 + 中途 401/403 无感续链**，1.7 GB 单集哈希耗时由 ~4.7 小时降至 ~2 分钟；③ **红队 P1 #2 修复自研 CAS `AdapterFactory.create_adapter` 参数错位**：修正两处误把 `dict` 当位置参数 `cookie` 传入导致跨盘秒传与天翼 `.cas` 上传静默失败的真 Bug；④ **红队 P2 #3 消除 `/dl2/` 异步事件循环阻塞**：[dl2.py](./backend/app/api/routes/dl2.py) 与 [dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 将同步 `resolve_for_redirect`（线程独立 `SessionLocal`）、`probe_redirect_head_meta` 与 `refresh_upstream` 全部下沉 `asyncio.to_thread`；⑤ **红队 P2 #4 加固自定义插件 `/test` 接口权限与频控**：补齐超管校验 `ensure_custom_plugin_upload_allowed` 与 20 次/分钟干跑频控；⑥ **红队 P2 #5 补全令牌锁落库加密**：[drive_account_token_lock.py](./backend/app/models/drive_account_token_lock.py) `refresh_token` 升级 `EncryptedText` 并纳入静态加密体检（11 表 → **12 表**）；⑦ **红队 P3 #6 反代安全上限与热重载收尾**：[dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py) 为非 GET 请求体增加 50 MiB 流式上限（超限返回 `413`）并在 `_stop_all_locked()` 等待旧监听线程安全退出。本版 **零数据库迁移、零新依赖**，OpenAPI 364 → **365 路径**。

---

## [v2.35.0] - 2026-12-01（修复单 D-7 P0 夸克/UC/光鸭播放卡死根治 + 路线 B 体验闭环，零新迁移）

> **交付范围**：① **根治 D-7（P0）夸克/UC/光鸭开放式 Range 播放卡死**：针对阿里系 CDN（夸克/UC）对无 `Range` / 开放式 `Range: bytes=0-` / 超大区间限速 ~100 KB/s 的特性，[dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 升级为**上游 8 MiB 有界窗口连续流式转发**（`DL2_PROXY_WINDOW_MB=8`，零整段缓冲、零额外首包 RTT、零 sleep 节拍，保持精确 `200`/`206`/`416` 与片头 2 MiB/片尾 1 MiB 快缓，并支持长片中途 401/403 无感续链），同时覆盖 `/dl/{quark|uc|guangya}/` 与 `/dl2/{quark|uc|guangya}/`；② **`/dl2/` 同盘备用账号自动故障切换 + 连续 401/403 去重告警**：主号换链遇鉴权失效或文件缺失时自动无缝切至同网盘类型启用备号；单账号 10 分钟内连续 3 次 401/403 自动推送去重通知（默认 6 小时冷却）提醒续期 Cookie；③ **自定义插件在线「干跑测试 + 运行日志/熔断状态查看」**：新增 `POST /api/(sync-)plugins/{key}/test` 与 `GET /api/(sync-)plugins/{key}/logs` 及前端 [PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue) 干跑按钮与日志弹窗；④ **单作品 / 指定路径 CAS 前端入口**：[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 为每个账号卡片新增「单作品 CAS」弹窗（支持填 `dir_paths` / `file_paths` + `fast_compute` 精准生成 `.cas`）。本版 **零数据库迁移、零新依赖**，OpenAPI 360 → **364 路径**。

### 一、D-7（P0）夸克 / UC / 光鸭流式反代窗口循环（吞吐 0.09 MB/s → 满速）
- [dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py) 新增 `parse_client_range_for_windowing()` 与 `_proxy_windowed_stream_response()`：对无 Range、开放式 `bytes=N-` 及跨度大于 `DL2_PROXY_WINDOW_MB`（默认 8 MiB）的请求自动改写为上游连续 8 MiB 有界 Range 流式拉取（256 KiB chunk 零缓冲 `yield`），客户端断开立即关闭上游连接无泄漏；8 MiB 及以下有界请求与片头 2 MiB / 片尾 1 MiB 快缓保持原路径零退化；[dl2.py](./backend/app/api/routes/dl2.py) 接入 `refresh_upstream` 回调实现长片中途直链过期自动续链。

### 二、路线 B 三项实用体验闭环
- **`/dl2/` 自动备号故障切换与 401/403 去重告警**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 新增 `_select_accounts()`、`record_dl2_auth_failure()`（10 分钟内连续 ≥3 次触发后台异步 `send_runtime` 通知 + 操作日志，6 小时冷却去重），并在 `/api/dl2/stats` 暴露 `failover_switches`、`auth_alerts_sent`、`proxy_cache.windowed_requests`。
- **自定义插件在线干跑与最近 20 条运行日志**：[custom_plugins.py](./backend/app/services/custom_plugins.py) 新增 `_EXEC_HISTORY` 环形日志缓冲、`get_custom_plugin_runtime_logs()` 与 `dry_run_custom_plugin()`（有界线程池 10s 超时 + AST 复检 + 实例化与 `task_before([])` 安全探测）；[plugins.py](./backend/app/api/routes/plugins.py)、[sync_plugins.py](./backend/app/api/routes/sync_plugins.py) 暴露 `/test` 与 `/logs` 接口，[PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue) 增加「干跑」与「日志」操作及熔断状态展示。
- **单作品 / 指定路径 CAS 前端入口**：[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 新增「单作品 CAS」弹窗直接透传 `dir_paths` / `file_paths` / `fast_compute`。

---

## [v2.34.0] - 2026-12-01（路线 A · 工程基建、死代码收口、依赖探针修复与一键明文凭据加密，零新迁移）

> **交付范围**：① 固化**第四道静态门禁** [check_cross_module_calls.py](./backend/scripts/check_cross_module_calls.py)（AST 全仓扫描跨模块 import / 属性访问 / 函数调用参数签名，接入 `scripts/run_tests.sh` 与 `tests/test_cross_module_calls.py`），首次上线即捕获并修复 `app/core/http.py:38`（`allow_private` 错名）与 `app/services/backup_restore.py:491`（位置参数传参）2 处隐藏生产缺陷；② 修复用户实机反馈的 **`/api/health/probes` 两大缺陷**：将失效的旧 Go `dl302 :9000/:9001` TCP 探针替换为真实纯 Python **自研 302 / CAS 引擎探针**，修正探针总状态仅判 `database` 导致“存在报错仍显示全部健康”的逻辑错误，并支持精确识别 TMDB 密文主密钥不匹配；③ 新增**11 张凭据表静态加密审计与一键安全加密存量明文**（`GET /api/credentials/encryption-audit`、`POST /api/credentials/encrypt-plaintext` + 前端 [CredentialsHealthCard.vue](./frontend/src/components/business/settings/CredentialsHealthCard.vue) 静态加密体检卡片与异常密文定位列表，加密前强制生成含 `secrets.json` 安全备份）；④ 收口 [dl302_grpc_client.py](./backend/app/thirdparty/dl302_grpc_client.py) 与 [dl302_cas.py](./backend/app/services/dl302_cas.py) 不可达的默认 `127.0.0.1:9001` gRPC 死路径（0ms 快速报错，仅显式配 `DL302_GRPC_ADDR` 时惰性加载 `grpc`）；⑤ 压降核心模块静默 `except:` **41 处**（基线 `346` → **`305`**，其中 `dl302_strm.py` 14→0 清零）、消除 `IdentifyTestIn` 的 2 条 Pydantic v2 告警、刷新 `frontend/openapi.json` 至 **360 路径**并同步生成 `api.gen.ts`。本版 **零数据库迁移、零新依赖**，OpenAPI 358 → **360 路径**。

### 一、第四道静态门禁 & 跨模块隐藏缺陷修复
- 新建 [check_cross_module_calls.py](./backend/scripts/check_cross_module_calls.py) 与 [test_cross_module_calls.py](./backend/tests/test_cross_module_calls.py)，接入 [run_tests.sh](./scripts/run_tests.sh)，覆盖 401 文件 / 2982 导入 / 3651 跨模块调用，永久阻断“改了实现、漏改调用方”。
- 修复 [http.py](./backend/app/core/http.py) `validate_outbound_url(url, allow_private_networks=allow_private)` 错参；修复 [backup_restore.py](./backend/app/services/backup_restore.py) `update_notification_setting(db, config=n_cfg)` 位置参数错误。

### 二、依赖连通性探针修复 & 死 gRPC 路径清理
- [health.py](./backend/app/api/routes/health.py) 将旧 `:9000`/`:9001` TCP 探针升级为「自研 302 / CAS 引擎」真实探针；`overall_ok` 改为全部探针均正常方为 `ok`，新增 `failed_count`/`ok_count` 并区分 TMDB 未配置与密文不匹配；[OperationLogsPage.vue](./frontend/src/pages/OperationLogsPage.vue) 顶部总状态精确显示「存在 N 项异常」。
- [dl302_grpc_client.py](./backend/app/thirdparty/dl302_grpc_client.py) 与 [dl302_cas.py](./backend/app/services/dl302_cas.py) 移除默认顶层 `import grpc` 与 `127.0.0.1:9001` 拨号重试。

### 三、一键加密存量明文凭据 & 静默异常压降 & OpenAPI 同步
- [crypto.py](./backend/app/core/crypto.py) 新增 `verify_encrypted_secret()`；[credentials_health.py](./backend/app/services/credentials_health.py) 与 [credentials.py](./backend/app/api/routes/credentials.py) 新增 11 表静态加密体检与一键幂等加密接口（默认强制前置含 `secrets.json` 备份，跳过且列出异常密文行供管理员定位）；[CredentialsHealthCard.vue](./frontend/src/components/business/settings/CredentialsHealthCard.vue) 上线可视化体检卡片与一键加密按钮。
- 清理 `dl302_strm.py`（14→0）、`sync_executor.py`（-16）、`cloud189_adapter.py`（-10）、`health.py`（-1）共 41 处静默吞错（基线 `346` → **`305`**）；[monitor_organize.py](./backend/app/schemas/monitor_organize.py) `IdentifyTestIn` 改用 `@model_validator(mode="before")` 消除 2 条 Pydantic v2 告警；刷新 `frontend/openapi.json`（346 → **360 路径**）。

---

## [v2.33.0] - 2026-12-01（100% 纯 Python 架构里程碑：彻底移除 84 MB Go `dl302` + 可选纯 Python 反代 302 插件 + 全站 10 盘 Fernet 加密 + 全局前后端审计清零，零新迁移）

> **交付范围**：① **彻底移除 84 MB 闭源 Go `dl302` 二进制**（删除 `dl302-master-linux-amd64`/`arm64`、`Dockerfile` `[program:dl302]` 及 Nginx `127.0.0.1:9000`），容器仅保留 `uvicorn` + `nginx` 双常驻进程，镜像体积大幅瘦身，消除 `:9000`/`:9001` 内部端口；② Nginx `/dl/` 与 `/dl2/` 统一通过 `upstream python_backend (keepalive 32)` 无缝路由至纯 Python FastAPI，补齐 `/dl/{drive}/{path}` 与 `/dl/auto/{path}` 全兼容路由，历史 `.strm` 零修改无缝播放；③ 新增**可选纯 Python 播放器反代 302 插件**（`dl2_reverse_proxy.py`，默认 `REVERSE_PROXY_302_ENABLED=0` 关闭零内存/CPU 开销，开启后复用 UI「反代设置」支持 Emby/Jellyfin 302 劫持与 CIDR 内网旁路）；④ 解除 Go 二进制明文读库限制，**全部 10 大网盘默认启用 Fernet 落库加密**（`DRIVE_CREDENTIALS_ENCRYPT_ALL` 默认 `1`，透明向后兼容存量明文）；⑤ CAS 任务接口支持单作品/文件粒度范围提交（`base_path`/`dir_paths`/`file_paths`）；⑥ 完成**全局前后端功能与安全代码审计**（前端 `vue-tsc -b && vite build` 0 错、`v-html=0`、路由菜单 100% 对齐、清理占位内网 IP；后端全量回归测试 100% 通过、OpenAPI 155/168 GET 0 个 5xx、358 路由权限矩阵全审计、三道静态门禁全绿）。本版 **零数据库迁移、零新依赖**，OpenAPI 356 → **358 路径**。

### 一、彻底移除 Go `dl302` 与全兼容纯 Python `/dl/` 路由
- **二进制与进程清理**：永久移除 `fork-full/dl302-master-linux-amd64` 与 `dl302-master-linux-arm64`（共 ~84 MB），移除 [Dockerfile](./Dockerfile) 中的 `[program:dl302]`；[default](./default) 新增 `upstream python_backend { server 127.0.0.1:8000; keepalive 32; }`，`/dl2/` 与 `/dl/` 均直通 `python_backend` 保持零缓冲与 HTTP/1.1 长连接复用；[settings.py](./backend/app/core/settings.py) 与 [library_migrate.py](./backend/app/services/library_migrate.py) 默认 `migrate_dl_base_url` 由 `http://127.0.0.1:9000` 切换为 `http://127.0.0.1:8000`。
- **历史 `.strm` 零中断兼容**：[dl2.py](./backend/app/api/routes/dl2.py) 新增 `/dl/{drive}/{path:path}` 别名路由，[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 新增 `_resolve_auto_drive_key()` 自动按 `lsdir` 缓存与账号优先级匹配 `/dl/auto/<path>`，全面兼容老 `.strm` 文件。

### 二、可选纯 Python 播放器反代 302 插件（默认关闭零开销）
- 新建 [dl2_reverse_proxy.py](./backend/app/services/dl2_reverse_proxy.py)，默认 `REVERSE_PROXY_302_ENABLED=0`（不监听任何额外端口、零运行时开销）；开启 `REVERSE_PROXY_302_ENABLED=1` 后按现有「反代设置」的 `proxy_targets` 在独立监听端口启动纯 Python Starlette + `httpx` 反代，支持 Emby/Jellyfin `.strm` 302 劫持复用自研 `/dl2/` 引擎及 CIDR 内网直连旁路；[dl302_grpc_client.py](./backend/app/thirdparty/dl302_grpc_client.py) `reload_dl302()` 改为热重载纯 Python 反代插件（不再连接已移除的 `127.0.0.1:9001`）；新增监控与热重载路由 `GET /api/dl2/reverse-proxy/status`、`POST /api/dl2/reverse-proxy/reload`。

### 三、全站 10 大网盘默认 Fernet 加密 + 单作品 CAS 范围提交 + 全局审计收口
- **全站 10 盘凭据加密**：[crypto.py](./backend/app/core/crypto.py) 将 `DRIVE_CREDENTIALS_ENCRYPT_ALL` 默认值由 `"0"` 切换为 `"1"`，解除 Go `dl302` 共享读明文的历史包袱，全部 10 大网盘新写入/更新凭据默认落 `enc:v1:` Fernet 密文（读取侧仍透明兼容历史明文行，可显式设 `0` 回退）。
- **单作品/指定文件 CAS 提交**：[dl302_settings.py](./backend/app/schemas/dl302_settings.py) `DL302CasGenerateIn` 新增可选 `base_path` / `dir_paths` / `file_paths`，支持小范围快速生成与验证单作品 `.cas` 清单。
- **全局前后端审计收口**：统一 AI 智能体工具数文档为 **24 项**（`tools.py`、`DocsPage.vue`、`README.md`、`DEPLOYMENT.md`）；通用化前端 `Dl302Section.vue` 与后端 `inbound.py` 个人内网 IP 占位示例；修复全部 7 项全量回归/基线与 Nginx 配置测试，达成后端全量 620+ 回归测试 **0 失败**、静态门禁全绿、OpenAPI **358 路径**。

---

## [v2.32.0] - 2026-12-01（自研 Python CAS 秒传引擎 + `.cas` 多源故障转移播放 + 全仓跨模块调用体检修复 + 用户手册全面完善 + D-5 清理，零新迁移）

> **交付范围**：① 上线**纯 Python 自研 CAS 秒传引擎**（单遍流式多哈希 + `fast_compute` 本地 WAL 哈希复用 + 7 盘原生秒传 + `.cas` 多源自动故障转移播放 + 跨盘搬运天翼秒传优先），默认全面接管 `/api/dl302/cas/*`（支持全部 8 大网盘，零 Go `dl302` 依赖，保留 `CAS_BACKEND=dl302` 回退开关）；② 执行**全仓跨模块调用 AST 深度体检**，一举修复 AI 智能体 [tools.py](./backend/app/services/ai_agent/tools.py) 13 处函数名/解包/参数签名不匹配（含实机暴露的 `check_strm_and_emby_health`、`query_operation_logs`、`run_system_selfcheck`），以及工作流 CAS 节点（`workflows/modules.py` `start_cas_task`）、`library_episode_dedup.py`、`scheduler_calendar.py`、`resource_grouping.py` 共计 18 处跨模块隐患，实现全仓 **0 处失效跨模块引用**；③ 修复 **D-5**（自动清理仓内已移除内置旧插件 `alist_strm`/`alist_strm_gen`/`alist_sync`/`smartstrm` 残留 DB 幽灵行）；④ 全面完善站内**用户手册（`/docs`）**，补齐自研 `/dl2/` 8 盘播放、自研 CAS 秒传、扫码/短信登录与回收站隔离区、AI 智能体助手与自定义插件 5 层安全护栏完整指南。本版 **零数据库迁移、零新依赖**，OpenAPI 355 → **356 路径**。

### 一、自研 Python CAS 秒传引擎与 `.cas` 多源播放
- **单遍流式多哈希与 `fast_compute` 缓存复用**：新建 [native_cas.py](./backend/app/services/native_cas.py)，通过自研 `/dl2/` 直链 1 MiB 流式单遍同时计算 `MD5` / `SHA1` / `SHA256` / `115 pre_sha1(128 KiB)` / `pre_md5(128 KiB)` / `天翼 10 MiB slice_md5`（大视频绝不落盘），持久化至独立 WAL 模式 SQLite `cas_hash_cache`（零主库锁竞争、零 Alembic 迁移），支持 `fast_compute=true` 零下载复用与实时 `pause`/`resume`/`cancel`。
- **7 盘零流量原生秒传**：在 [cloud189_upload.py](./backend/app/services/cloud189_upload.py) 新增 `rapid_upload_file()`（`initMultiUpload(lazyCheck=0)` 命中 `fileDataExists=1` 后直接 `commitMultiUploadFile`），并新建 [cas_rapid_upload.py](./backend/app/services/cas_rapid_upload.py) 覆盖 `cloud189` / `115`（含 `sign_check` Range 区间校验）/ `cloud139` / `123pan` / `quark` / `uc` / `aliyun` 7 盘原生秒传；[library_migrate.py](./backend/app/services/library_migrate.py) 跨盘搬运至天翼时自动优先尝试 CAS 缓存秒传，命中即 0 流量秒级完成。
- **`.cas` 多源自动故障转移播放与监控**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 新增 `_resolve_cas_manifest_link()`，支持 `/dl2/{drive|cas}/.../*.cas` 按「真 302 优先 → 请求驱动优先 → 单源失败自动切换备源」调度播放；新增 `GET /api/dl302/cas/engine` 并在 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 展示自研 CAS 引擎与哈希缓存实时指标。

### 二、全仓跨模块调用体检修复 & D-5 幽灵插件清理
- **AI 智能体 22 项业务工具全面修复**：[tools.py](./backend/app/services/ai_agent/tools.py) 修正 `check_strm_and_emby_health`（`reconcile_orphan_strm_files` + `dl2_stats.snapshot()` + 附带 CAS 引擎指标）、`query_operation_logs`（修复 dict 解包 `ValueError`）、`run_system_selfcheck`（移除无效 `actor` 参数）、`sync_strm_files`（`run_strm_sync`）、`refresh_drive_lsdir_cache`（`trigger_drive_account_lsdir_scan`）、`list_monitor_organize`（`SystemConfig.config_key`）、`identify_media_filename`（`parent_dir`/`ai_enabled`）、`run_monitor_organize_task`（传 `task` 实例）、`scrape_strm_nfo`（`missing_only`）、`search_cloud_resources`（三元组解包）、`run_workflow_now`（传 `wf` 与 `trigger_source`）、`manage_subreq_requests`（`list_subreqs`/`approve_subreq`/`reject_subreq`）、`browse_drive_files`（`app.schemas.task_browse.DriveBrowseIn`）与 `delete_library_media`（`deleted_by`）。
- **全仓其他跨模块调用修复**：修复 [workflows/modules.py](./backend/app/services/workflows/modules.py) CAS 步骤误调 `start_cas_task`（改为 `submit_dl302_cas_task` 并支持全 8 盘）；清理 [library_episode_dedup.py](./backend/app/services/library_episode_dedup.py)、[scheduler_calendar.py](./backend/app/services/scheduler_calendar.py)、[resource_grouping.py](./backend/app/services/resource_grouping.py) 遗留失效引用。
- **D-5 修复**：[plugin_loader.py](./backend/app/extensions/runtime/plugin_loader.py) 与 [sync_plugin_loader.py](./backend/app/extensions/runtime/sync_plugin_loader.py) 在同步目录时自动移除已从镜像下线的旧内置插件残留 DB 行（用户自定义 `custom_py` 缺失文件则保留为禁用+缺失提醒）。

### 三、站内用户手册（`/docs`）全面完善与验证基线
- [DocsPage.vue](./frontend/src/pages/DocsPage.vue) 新增并更新「自研 `/dl2/` 8 盘播放与提速」「自研 CAS 秒传与多源故障转移」「扫码/短信登录与回收站隔离区」「AI 智能体助手（22 项工具与三档安全分级审批）」「自定义插件上传与 5 层防瘫痪/防爆破护栏」完整章节。
- **验证基线**：新增 [test_v2320_native_cas_and_audit.py](./backend/tests/test_v2320_native_cas_and_audit.py) 联跑 `test_v2311` / `test_v2310` / `test_v2280` / `test_v2264` 共 **26 passed**；全仓跨模块 AST 审计 **0 issues**；三道静态门禁全绿（`F823`、`ERROR_CATALOG 308/321 missing=0`、`SWALLOW 346/346 new=0`）；OpenAPI **356 路径**；前端 `vue-tsc -b && vite build` 0 错误通过。

---

## [v2.31.1] - 2026-12-01（自定义插件安全上传 + 5 层防瘫痪/防爆破护栏 + `/dl2/` 缺陷 D-3/D-4 修复，零新迁移）

> **交付范围**：① 修复 `v2.31.0` 实机验收报告的两条 P3 缺陷：**D-3**（`HEAD /dl2/189/...` 服务端直出 `200 OK` + `Content-Length` + `Accept-Ranges: bytes`，消除跟随 `307` 触发 S3 GET-only 预签名 `403`）与 **D-4**（`POST /api/dl2/resolve` 默认不暴露 `account_name`、返回精确 `expires_in`/`expires_at` UTC `Z` 并支持 `?include_account=1`；`/dl2/*` 响应头去 `X-DL2-Account` 改为数字 `X-DL2-Account-Id`）；② 新增**自定义转存/同步插件安全上传系统**（持久化至 `<APP_DATA_DIR>/custom_plugins/{cas|sync}/`，升级镜像不丢失，内置 5 层容器防瘫痪与防网络爆破护栏 + 标准模板一键下载）。本版 **零数据库迁移、零新依赖**，OpenAPI 350 → **355 路径**。

### 一、自研 `/dl2/` 缺陷修复（D-3 / D-4）
- **D-3（`HEAD` 兼容性修复）**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 新增 `probe_redirect_head_meta()`，[dl2.py](./backend/app/api/routes/dl2.py) 对 `redirect` 驱动的 `HEAD` 请求改为服务端直接返回 `200 OK` + `Accept-Ranges: bytes` + 精确 `Content-Length` + `Content-Type`（命中 `lsdir` 缓存体积 0 ms 直出；未命中时服务端通过 `_HOP_SESSION` 发起 `GET Range: bytes=0-0` 探测总大小），彻底解决 `curl -sIL` / Emby / mpv 跟随 307 触发天翼 S3 预签名 `403` 问题。
- **D-4（直链解析脱敏与有效期契约）**：[dl2_redirect.py](./backend/app/services/dl2_redirect.py) 新增 `_parse_url_expiry()` / `_compute_link_expires_at()`（解析 AWS S3 `X-Amz-Date`+`X-Amz-Expires` 与 Unix `Expires`，与缓存 TTL 取更小值并同步约束内存缓存有效期）；`POST /api/dl2/resolve` 默认省略 `account_name`（仅传 `?include_account=1` 时返回）、补充 `account_id` / `expires_in` / `expires_at`（UTC `Z`）；`/dl2/*` 响应头移除 `X-DL2-Account` 改为 `X-DL2-Account-Id`。

### 二、自定义插件安全上传与 5 层防瘫痪/防爆破护栏
- **持久化双目录加载与热更新**：新建 [custom_plugins.py](./backend/app/services/custom_plugins.py)，扩展 [plugin_loader.py](./backend/app/extensions/runtime/plugin_loader.py)、[plugin_registry.py](./backend/app/extensions/runtime/plugin_registry.py)、[sync_plugin_loader.py](./backend/app/extensions/runtime/sync_plugin_loader.py) 与 [sync_plugin_registry.py](./backend/app/extensions/runtime/sync_plugin_registry.py) 扫描 `<APP_DATA_DIR>/custom_plugins/{cas|sync}/`（`source_type="custom_py"`，支持大驼峰与首字母大写双命名约定，升级容器镜像自动保留）。
- **5 层容器防瘫痪与防网络爆破护栏**：
  1. **权限与全局开关**：仅超级管理员可上传/删除（`PLUGIN_UPLOAD_ADMIN_ONLY`），环境变量 `ALLOW_CUSTOM_PLUGIN_UPLOAD=0` 可一键锁死；新上传插件**默认禁用（`enabled=false`）**且严禁覆盖或删除内置核心插件；
  2. **静态 AST 安全扫描**（`CUSTOM_PLUGIN_STRICT_AST=1` 默认开启）：上传前拦截 `subprocess` / `ctypes` / `pty` / `multiprocessing` / `signal` / `eval` / `exec` / `os.system` / `shutil.rmtree` / 危险魔术属性与模块顶层 `while True` 死循环，单文件上限 256 KB，加载校验超时 10s 失败自动回滚；
  3. **超时与线程池隔离**（`CUSTOM_PLUGIN_TIMEOUT_SEC=30`）：[plugin_hooks.py](./backend/app/extensions/runtime/plugin_hooks.py) 对所有 `custom_py` 钩子使用有界 4 线程池执行并限时 30s（初始化 10s），绝不阻塞调度器或拖垮主进程；
  4. **频控防网络爆破**（`CUSTOM_PLUGIN_MAX_CALLS_PER_MIN=30` + 上传 10 次/分钟 + 外联 URL 合法性校验）：单插件超频自动跳过限流，配置保存时扩展校验 `webhook_url` / `callback_url` / `api_url` / `server_url`；
  5. **异常彻底隔离与自动熔断**（`CUSTOM_PLUGIN_MAX_CONSECUTIVE_ERRORS=5`）：单插件异常绝不影响主任务及其他插件，连续失败/超时 5 次自动落库置为 `enabled=False, runtime_status='circuit_open'`；管理员修复后手动重新开启自动复位熔断器。
- **接口与前端管理台**：[plugins.py](./backend/app/api/routes/plugins.py) 与 [sync_plugins.py](./backend/app/api/routes/sync_plugins.py) 新增 `GET /api/plugins/upload-policy`、`GET /api/(sync-)plugins/template`、`POST /api/(sync-)plugins/upload`、`DELETE /api/(sync-)plugins/{plugin_key}`（全部审计留痕，13 个新错码全量登记至 [error_catalog.py](./backend/app/core/error_catalog.py)）；[PluginsSection.vue](./frontend/src/components/business/settings/PluginsSection.vue) 新增「下载模板」「上传插件（带 5 层护栏说明弹窗）」「自定义徽标」「已自动熔断状态」与自定义插件删除按钮。

### 三、验证基线
- 新增 [test_v2311_dl2_and_custom_plugins.py](./backend/tests/test_v2311_dl2_and_custom_plugins.py) 联跑 `test_v2310_d1_d2_dl2_proxy.py` + `test_v2300_sms_and_dl2.py` + `test_v2210_dl2_perf.py`：**16 passed**；
- 三道静态门禁全绿：`F823_STATIC_CHECK_OK`、`ERROR_CATALOG_OK (used=308, catalog=321, missing=0)`、`SWALLOW_BASELINE_OK (baseline=346, current=346, new=0)`（较上版净降 2 处历史静默异常）；OpenAPI **355 路径**；前端 `vue-tsc -b && vite build` 0 错误通过。

---

## [v2.31.0] - 2026-12-01（自研 `/dl2/` 8 盘全原生播放 + 3 项 STRM 提速优化 + 缺陷 D-1/D-2 修复 + 抽屉内嵌短信登录 + 上游死文件清理，零新迁移）

> **交付范围**：① 彻底修复实机验收缺陷 **D-1**（`migrate _dst_exists` 三态防误判）与 **D-2**（夸克/UC 回收站还原端点 `recycle/recover` + 异步任务轮询）；② 自研 `/dl2/` 补齐 **夸克 / UC / 光鸭 Range 流式反代**（至此 8 大网盘播放 100% 自研）并落地 **3 项 STRM 提速优化**（播放时异步预热下一集、天翼 >950 MiB 短路直调 `getFileInfo`、流式反代长连接池 + 片头 2 MiB/片尾 1 MiB 内存快缓）；③ 开放标准直链解析接口 `POST /api/dl2/resolve`（供外部反代/未来可选反代插件对接）与 Python 原生天翼家庭云接口；④ 在「添加/编辑网盘账号」抽屉内嵌短信验证码登录与编辑保存自动触发二次短信弹窗；⑤ 清理上游遗留死文件与冗余旧插件（`frontend-old/`、`dockerignore`/`gitignore`/`github/`、旧 `alist-strm`/`smartstrm` 等）。本版 **零数据库迁移、零新依赖**，OpenAPI 347 → **350 路径**。

### 一、P2 缺陷修复（D-1 / D-2）与网盘登录体验补齐
- **D-1 修复（`migrate` 防重复上传）**：[library_migrate.py](./backend/app/services/library_migrate.py) 新增 `_walk_path_fid()` 逐级实时解析目录 fid（不再依赖易失进程内路径缓存），`_dst_exists()` 升级为三态（`True` 确存在 / `False` 确不存在 / `None` 无法确认）；遇到 `None` 时 `preflight()` 返回 `allowed=false` 与清晰中文 `reason` 拦截，绝不再把列举失败当成目标不存在。
- **D-2 修复（夸克 / UC 回收站还原）**：[quark_adapter.py](./backend/app/extensions/adapters/quark_adapter.py) 与 [uc_adapter.py](./backend/app/extensions/adapters/uc_adapter.py) 将 404 错误端点 `/1/clouddrive/file/recycle/restore` 修正为真实端点 `/1/clouddrive/file/recycle/recover` 并短轮询异步 `task_id`；[drive_trash.py](./backend/app/services/drive_trash.py) 同步校验 `status != 200` 并在异步未完成时返回 `ok=true, pending=true, task_id` 与操作日志留痕（天翼 `/_回收` 软删还原零回归）。
- **添加/编辑账号抽屉内嵌短信登录 + 账密保存自动弹二次短信**：新增预创建短信接口 `POST /api/drive-accounts/auth/sms/start` 与 `POST /api/drive-accounts/auth/sms/{session_id}/submit`；[DriveAccountSheet.vue](./frontend/src/components/business/settings/DriveAccountSheet.vue) 内嵌手机号短信登录卡片（含 60s 倒计时与发送前图形码衔接）；[DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue) 在编辑保存更新账密后自动探测并在触发 409 二次短信校验时立刻弹出验证码窗口。

### 二、自研 `/dl2/` 8 盘全原生播放引擎 + 3 项 STRM 提速优化 + `/api/dl2/resolve`
- **全网盘播放原生化**：新建 [dl2_stream_proxy.py](./backend/app/services/dl2_stream_proxy.py)，在 [dl2_redirect.py](./backend/app/services/dl2_redirect.py) 与 [dl2.py](./backend/app/api/routes/dl2.py) 接入 **夸克 (`quark`) / UC (`uc`) / 光鸭 (`guangya`)** 服务端 `GET`/`HEAD`/`206 Range` 流式反代（加上 5 大真 302 盘 `189/115/139/123/aliyun`，全站 8 盘全覆盖）；[Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 升级展示全部 8 盘开关与片头片尾快缓指标。
- **3 项 STRM 播放提速优化**：
  1. **下一集自动预热（`schedule_next_episode_prewarm`）**：播放当前集时后台线程自然排序查找同目录下一集并预热直链入缓存，切集命中 5 ms 秒开；
  2. **天翼 >950 MiB 大文件短路**：[cloud189_adapter.py](./backend/app/extensions/adapters/cloud189_adapter.py) 对已知 >=950 MiB 文件跳过必败的 `getFileDownloadUrl.action` 直调 `getFileInfo.action`，冷启动省 ~250 ms；
  3. **流式反代长连接池 + 片头 2 MiB / 片尾 1 MiB 内存快缓**（默认上限 128 MiB，`DL2_PROXY_HEAD_TAIL_MB` 可配）：复用 `httpx.AsyncClient` 连接池，Emby `ffprobe`/Infuse 探测与 seek 1 ms 内存秒回 206。
- **外部反代扩展接口与去 `dl302` 准备**：新增 `POST /api/dl2/resolve`（鉴权、绝不泄露 Cookie）；新增 `Cloud189Adapter.list_families()` 优先 Python 原生查天翼家庭云（仅失败回退 gRPC）。

### 三、上游遗留死文件与冗余旧插件清理
- 删除废弃的 `fork-full/frontend-old/`（107 文件）、重复无点前缀配置（`dockerignore` / `gitignore` / `github/`）、历史散件 `发布说明-v2.25.3.md` 及已被内置 STRM 替代的 6 个外部旧插件（`alist_strm*`、`smartstrm*`、`alist_sync`），保留 `auto_unarchive.py`、`aria2.py`、`openlist.py` 等实用插件。

### 四、验证基线
- 新增 [test_v2310_d1_d2_dl2_proxy.py](./backend/tests/test_v2310_d1_d2_dl2_proxy.py) 联跑 `test_v2300_sms_and_dl2.py`、`test_v2210_dl2_perf.py` **13 passed**；`F823` / `ERROR_CATALOG (used=295, catalog=308, missing=0)` / `SWALLOW (baseline=348, current=348, new=0，较上版减少 3 处遗留静默异常)` 全绿；OpenAPI **350 路径**；前端 `pnpm build` 0 错误通过。

---

## [v2.30.0] - 2026-12-01（多网盘手机短信验证码登录 + 自研 `/dl2/` 302 引擎扩展至 5 大直链网盘，零新迁移）

> **交付范围**：① 补齐 **天翼云盘 (`cloud189`) / 中国移动云盘 (`cloud139`) / 123 云盘 (`123pan`)** 手机号 + 短信验证码一键登录闭环（含前端「短信登录」入口与 60 秒防超发倒计时）；② 将自研 `/dl2/` 真 302 引擎从仅天翼单盘扩展至 **5 大直链网盘（天翼 189 / 115 / 移动 139 / 123 / 阿里云盘）**，并新增 Web UI 可视化各网盘 `/dl2/` STRM 路由开关与运行态监控，向逐步替代内置 Go `dl302` 迈出核心一步。本版 **零数据库迁移、零新增第三方依赖**（Alembic 保持单一 head `20260911_ai_agent`），OpenAPI 346 → **347 路径**。

### 一、全网盘「手机号 + 短信验证码登录」闭环
- **统一后端接口**：新增 `POST /api/drive-accounts/{account_id}/auth/sms/start`（支持 `cloud189` / `cloud139` / `123pan` / `guangya`，允许传 `phone` 覆盖），升级 `POST /api/drive-accounts/auth/{session_id}/sms/send` 支持弹窗内直接修改手机号发送并自动处理发送前图形码挑战（409）；校验失败返回 `400 DRIVE_ACCOUNT_AUTH_SMS_FAILED` 且保留会话允许重试，成功后自动落库配置并驱逐 `/dl2/` 适配器缓存。
- **天翼云盘 (`cloud189`)**：在 [cloud189_adapter.py](./backend/app/extensions/adapters/cloud189_adapter.py) 新增直接手机号 + 短信登录（`smsNeedcaptcha.do` → `sendSmsCode.do` → `loginSubmit.do` `dynamicCheck=TRUE`），免输密码一键拿到 SSON 网页 Cookie；完整保留「获取 302 令牌」二次短信闭环。
- **中国移动云盘 (`cloud139`)**：对齐 `OpenList drivers/139` 协议，在 [cloud139_adapter.py](./backend/app/extensions/adapters/cloud139_adapter.py) 新增 `mail.10086.cn` RSA 2048 加密登录名 + `login:sendSmsCodeByScene` 短信下发 + `/login/inlogin.action` 校验换取 `sid`/`RMKEY` → 接力 `_step2_get_artifact` → `_step3_third_party_login` 自动落库完整 `Authorization`（免手动抓包）；账密登录遇风控码（`PML401010062`/`MW0016`/`S025`/`S035`）时自动弹出短信认证挑战。
- **123 云盘 (`123pan`)**：在 [pan123_adapter.py](./backend/app/extensions/adapters/pan123_adapter.py) 升级支持 `login.123pan.com/api/user/sign_in` 与手机号短信登录（`send_sms` + `sign_in` `type=2`），若触发官方阿里云滑块人机风控则返回清晰中文指引提示。
- **前端体验升级**：[DriveAccountsSection.vue](./frontend/src/components/business/settings/DriveAccountsSection.vue) 为支持短信登录的 4 家网盘新增「短信登录」快捷按钮；[DriveAccountAuthDialog.vue](./frontend/src/components/business/settings/DriveAccountAuthDialog.vue) 支持手机号编辑、**60 秒重发倒计时**、回车提交与短信前图形码无缝衔接。

### 二、自研 `/dl2/` 多网盘真 302 引擎（5 大网盘全接入）
- **多网盘直链解析实现**：
  - **115 网盘 (`/dl2/115/`)**：[cloud115_adapter.py](./backend/app/extensions/adapters/cloud115_adapter.py) 内置零依赖纯 Python `m115` RSA+XOR 加解密（对齐 `SheltonZhu/115driver`），调用 `proapi.115.com/app/chrome/downurl`（失败回退 Android 接口）并透传播放器 `User-Agent`；`/dl2/` 对 115 自动启用 **`ua_bound` 按 UA 分桶缓存**，彻底杜绝 Emby / Infuse / mpv 跨客户端 403。
  - **中国移动云盘 (`/dl2/139/`)**：[cloud139_adapter.py](./backend/app/extensions/adapters/cloud139_adapter.py) 对齐 `OpenList personalGetLink`，调用 `/hcy/file/getDownloadUrl`（优先 `cdnUrl`，失败回退 `downloadRequest`）。
  - **123 云盘 (`/dl2/123/`)**：[pan123_adapter.py](./backend/app/extensions/adapters/pan123_adapter.py) 实现 `signPath` 时间 CRC32 签名 + `/b/api/file/download_info` + `?params=` Base64 解包与最终 `302 Location`/`redirect_url` 提取。
  - **阿里云盘 (`/dl2/aliyun/`)**：[aliyun_adapter.py](./backend/app/extensions/adapters/aliyun_adapter.py) 支持开放平台 `openFile/getDownloadUrl` 优先，回退 `/v2/file/get_download_url`。
- **通用引擎与 STRM 路由可控切换**：
  - [dl2_redirect.py](./backend/app/services/dl2_redirect.py) 重构为基于 `DL2_DRIVE_SPECS` 的通用多网盘引擎；`/api/dl2/stats` 返回完整 `drive_specs`，`/api/dl2/health` 预热所有已配置账号的真 302 驱动。
  - [dl302_settings.py](./backend/app/services/dl302_settings.py) 与 [dl302_strm.py](./backend/app/services/dl302_strm.py) 新增 `dl2_strm_drives` 配置项（支持环境变量 `STRM_DL2_DRIVES` 及 Web UI 勾选，默认保持 `["cloud189"]` 零回归），支持按网盘逐步切换 `.strm` 输出至自研 `/dl2/<drive>/`；同步在 [Dl302Section.vue](./frontend/src/components/business/settings/Dl302Section.vue) 上线「自研 `/dl2/` 多网盘真 302 引擎」状态监控与网盘路由开关面板。
  - **架构边界如实说明**：夸克网盘 CDN 直链绑定登录 Cookie 无法纯 302（`/dl2/quark/` 返回 501），夸克服务端流代理（`/dl/quark/`）与 CAS 加速仍由内置 Go `/app/dl302` 承担。

### 三、线上排查缺陷修复（STRM `flat` 幽灵目录与搬运预检提示）
- **修复 STRM `flat` 布局跨盘搬运后生成 `<账号名>/` 幽灵目录**：[dl302_strm.py](./backend/app/services/dl302_strm.py) 在 `strm_layout=flat` 且多账号存在同名相对路径（例如保留源盘副本的跨盘搬运：`天翼` 与 `夸克` 同时有《冬季》）时，改按驱动优先级去重（高优先级如天翼 `/dl2/189` 保留唯一 `.strm`，低优先级重复项计入 `collisions` 并跳过），不再在 STRM 根目录生成 `夸克/电视剧/...` 重复幽灵目录，并在下次 `POST /api/dl302/strm/generate` 时自动清掉历史幽灵文件。
- **完善跨盘搬运预检 `allowed=false` 原因文案**：[library_migrate.py](./backend/app/services/library_migrate.py) 在 `dst_exists=true` 且 `conflict_policy!=overwrite` 时显式返回中文 `reason`（提示目标已存在同名内容及如何传 `conflict_policy=overwrite`）。

### 四、验证基线
- 新增 [test_v2300_sms_and_dl2.py](./backend/tests/test_v2300_sms_and_dl2.py) 联跑 `test_v2210_dl2_perf.py` 与 `test_v210_security_and_contract.py` 全部通过；`F823` / `ERROR_CATALOG (used=295, catalog=308, missing=0)` / `SWALLOW (baseline=351, current=351, new=0)` 全绿；OpenAPI **347 路径**；前端 `pnpm build` 0 错误通过。

---

## [v2.29.0] - 2026-12-01（全新特性：内置 AI 智能体助手 `/agent` + 全局悬浮抽屉 + 24 项全站业务工具 + 三档安全分级审批，1 个单一迁移）

> **交付范围**：新增全项目 **AI 智能体（Agent）** 能力，接入任意 OpenAI 兼容大模型 API 后可直接通过自然语言调度全站 4 大领域 **24 项真实业务工具**（媒体库刮削 NFO、重命名与库内重整、STRM/302 巡检同步、跨盘搬运、追剧任务/工作流/求片审批、系统自检/日志排障与安全软删除）。新增 **1 个单一双库幂等迁移**（`20260911_ai_agent`，`down_revision="20260910_task_variety_mode"`，新增 `agent_sessions` / `agent_messages` / `agent_action_approvals` 3 表），OpenAPI 338 → **346 路径**，零新增第三方依赖。

### 一、大模型 API 接入与配置（复用 + 独立覆写）
- 新建 [ai_agent/config.py](./backend/app/services/ai_agent/config.py)：配置持久化于 `system_configs["ai_agent_settings"]`（Fernet 透明加密落库、SSRF `validate_outbound_url` 防护、脱敏回显）。
- 默认无缝复用「设置 → AI 识别配置」，支持单独覆写更强模型名（`model_override`），也可一键切换独立 API 配置（内置 DeepSeek / OpenAI / OpenRouter / 阿里云百炼 / 硅基流动 / 智谱 GLM / 本地 Ollama / 自定义 8 套预设）并提供一键连通性与 Tool Calling 兼容检测（`POST /api/ai-agent/settings/test`）。

### 二、24 项全站业务工具与 ReAct 多轮执行引擎
- 新建 [ai_agent/tools.py](./backend/app/services/ai_agent/tools.py) 与 [ai_agent/runtime.py](./backend/app/services/ai_agent/runtime.py)：
  - **整理与刮削（7 项）**：查看监控源/整理任务、单条文件名识别测试、监控整理预览/应用、库内重整与批量重命名预览/应用、综艺存量库重编号、NFO 与海报元数据刮削（查状态/刷索引/补刮与全量刮削）。
  - **STRM 与 302 播放（6 项）**：STRM 巡检+三方对账+Emby 漂移一站式体检、同步生成 STRM、刷新网盘目录缓存、刷新 Emby 媒体库、查看搬运任务、跨盘搬运（夸克→天翼，默认 native 含预检与提交）。
  - **任务与工作流（6 项）**：查看/运行追剧任务、搜索网盘资源、查看/手动触发工作流、查看/审批或拒绝订阅求片。
  - **系统与网盘运维（5 项）**：系统概览、浏览网盘账号与目录、检索运行与异常日志、11 项全量只读自检、安全删除媒体库作品或单集（五层联动）。
- **三档安全分级闸门**：
  - `read`（只读查询与 `dry_run=true` 预演）：自动执行；
  - `medium`（刮削/重命名/STRM/刷缓存/工作流/搬运不删源等）：默认弹窗确认，可在智能体设置中开关 `auto_execute_medium`；
  - `high`（删除网盘作品或单集、搬运并删源）：**无条件强制挂起为待审批卡片**，须人工点击「批准执行」后才真实执行并写入审计日志。
- **兼容性与写锁保护**：原生支持 OpenAI Function Calling，遇不支持 `tools` 字段的网关自动降级 JSON 工具调用模式；每次 LLM 请求与长耗时工具执行前均提交释放 SQLite 事务锁；全量校验当前用户 RBAC 权限不越权。

### 三、后端 API 与前端双入口 UI
- 新增 8 组 `/api/ai-agent/*` 路由（[ai_agent.py](./backend/app/api/routes/ai_agent.py)），新增 9 个错误码全部登记至 [error_catalog.py](./backend/app/core/error_catalog.py)。
- 前端新增 **独立完整页面 `/agent`**（[AgentPage.vue](./frontend/src/pages/AgentPage.vue)，已注册至 `routes.ts` 与 `navigation.ts` 同步覆盖桌面顶栏/侧栏与移动端底部导航）与 **全局悬浮对话抽屉**（[AgentFloatingDrawer.vue](./frontend/src/components/business/agent/AgentFloatingDrawer.vue)，顶栏新增一键「AI 助手」按钮随手唤起，ESC 可关）：支持多会话管理、6 项一键快捷指令、可折叠工具调用结果卡片、高/中危审批操作卡片（批准执行/拒绝）、内嵌 API 配置与 24 项能力清单浏览。

### 四、验证基线
- 新增专项单测 [test_v2290_ai_agent.py](./backend/tests/test_v2290_ai_agent.py)（**5 passed**）；Alembic 单一 Head `20260911_ai_agent` 升级通过；
- 三道静态门禁全绿：`F823_STATIC_CHECK_OK (app)`、`ERROR_CATALOG_OK (used=295, catalog=308, missing=0)`、`SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)`；
- OpenAPI **346 路径**，`gen-types` + `vue-tsc -b` + `vite build` 零错误零警告通过。

---

## [v2.28.4] - 2026-12-01（实机验收修复：天翼 >1GB 大文件 `/dl2/189` 302 播放回退 `getFileInfo.action` + 搬迁递归刷缓存与源盘 `.strm` 切换，零迁移）

> **交付范围**：`v2.28.3` 在 NAS 实机打通《冬季 (2026)》3.34 GB（2 集）自研搬运落盘天翼后，实播验证暴露天翼大文件取链与搬迁后置钩子 3 处边界问题，本版一次性根治。**零数据库迁移、零新增依赖**（单一 Alembic Head `20260910_task_variety_mode`，OpenAPI 338 路径）。

### 修复
- **天翼 >1 GB 大文件 `/dl2/189/` 播放报 502（`HTTP 400 FileTooLarge`）**：天翼网页端 `/api/open/file/getFileDownloadUrl.action` 对超过 1 GB 文件固定返回 `HTTP 400 {"res_code":"FileTooLarge"}`；[cloud189_adapter.py](./backend/app/extensions/adapters/cloud189_adapter.py) `get_download_url_by_fid()` 在主接口失败时自动回退 `/api/open/file/getFileInfo.action` 提取 `fileDownloadUrl`（NAS 实测 1.6 GB 文件纯 302 → `cloudcube.wuxi.cn` → 无 Cookie `206` + MKV 魔数 `1a45dfa3`）。
- **搬迁完成钩子漏扫新上传子目录**：[library_migrate.py](./backend/app/services/library_migrate.py) `_run_hooks()` 调用 `refresh_drive_account_lsdir_paths()` 改为 `savepath=dst_path, recursive_savepath=True`，确保目标作品下 `Season 01` 等子目录及新上传视频全部写入 `drive_account_lsdir_cache`。
- **不删源（`delete_src=false`）时 `.strm` 未从 `/dl/quark/` 切至 `/dl2/189/`**：`_rewrite_dl2_prefix()` 新增 `src_drive_type` 参数，开启 `switch_strm=True` 时同步将目标作品 `.strm` 中的 `/dl/<src_drive>/` 切换为 `/dl2/189/`。

---

## [v2.28.3] - 2026-11-30（P0 修复：天翼自研上传协议对齐 OpenList + 同步 v2.28.2 修复 + 短信校验错码 400，零迁移）

> **交付范围**：接手 `v2.28.2` 交接清单，根治线上唯一 P0 阻塞（自研天翼上传 `decrypt encryptionText failed` / `analysis params failed`），完整合入 `v2.28.2` 线上三项修复，并顺带修复 §6.3 天翼短信二次校验错码返回 `500` 的缺陷。**零数据库迁移、零新增依赖**（单一 Alembic Head 保持 `20260910_task_variety_mode`，OpenAPI 实测 **338 路径**，新增环境变量 `STRM_CLOUD189_VIA_DL2` 默认 `true`）。

### 一、P0 修复 · 自研天翼上传协议全面对齐 OpenList `drivers/189`
- **根因定位（[cloud189_upload.py](./backend/app/services/cloud189_upload.py)）**：逐行核对 `OpenListTeam/OpenList` `drivers/189/util.go` 与 `help.go`，定位 6 处精确协议偏差：
  1. **`EncryptionText` 编码错误**：原实现输出大写 HEX 导致天翼服务端 RSA 解密直接报 `decrypt encryptionText failed`；实际协议要求对 `RSA-PKCS1v15(pubKey, l)` 结果做**标准 Base64**（`rsa_encrypt_b64()`）。
  2. **`params` 密文与 `Signature` 大小写与密钥长度**：对齐 OpenList 使用 16..31 位随机小写十六进制串 `l`，`params = AES-128-ECB(params_str, l[:16])` 输出**小写 hex**，`Signature = HMAC-SHA1(key=l, payload)` 输出**小写 hex**（原实现均输出大写 hex）。
  3. **`partInfo` 二次转义错误**：`getMultiUploadUrls` 的 `partInfo=1-<md5Base64>` 必须原样拼入待加密串，严禁对 `+`/`/`/`=` 做 `quote()`；仅对 `initMultiUpload` 的 `fileName` 做 `quote_plus()`。
  4. **`requestHeader` 缺少 URL 解码**：天翼返回的 `requestHeader` 为 URL 编码后的 `&` 分隔串（`Host%3D...%26Content-MD5%3D...`），`parse_upload_headers()` 补齐 `unquote()`（对齐 `decodeURIComponent`）后再拆分 `k=v`。
  5. **`commitMultiUploadFile` MD5 口径**：分片收集使用大写 hex，提交的 `fileMd5` 与聚合 `sliceMd5` 统一输出小写 hex。
  6. **RSA 公钥过期自愈 + 参数顺序修复**：同步 `v2.28.2` `_request_with_retry("GET", url, session=session, ...)` 正确调用顺序，并在 403 `pkId`/`rsa`/`expire`/`encryptionText` 错误时自动 `force_refresh=True` 刷公钥重试 1 次，后续分片自动复用缓存新公钥。

### 二、同步合入 `v2.28.2` 线上修复
- **天翼 `.strm` 默认改走自研旁路 `/dl2/189`**：[dl302_strm.py](./backend/app/services/dl302_strm.py) 新增 `_drive_route_for()` 与配置开关 `STRM_CLOUD189_VIA_DL2`（[settings.py](./backend/app/core/settings.py)，默认 `true`，设 `0`/`false` 可回退 `/dl/189`），避免 dl302 缺开放平台令牌时直接 500。
- **单集删除 sidecar 前缀清理（R2-161）**：[library_delete.py](./backend/app/services/library_delete.py) `_cleanup_episode_sidecars()` 改为按 `stem.` 与 `stem-` 前缀遍历同目录清理 `-poster.jpg` / `-thumb.jpg` / `-mediainfo.json` / `.nfo` 等全部 sidecar 并准确计入本集 `.strm`，跳过视频本体与其它集（兼容含 `[` `]` 等特殊字符文件名）。

### 三、P2 修复 · 天翼短信二次校验错码返回 400（§6.3）
- [drive_accounts.py](./backend/app/api/routes/drive_accounts.py) `POST /api/drive-accounts/auth/{session_id}/sms/send` 与 `/sms/submit` 捕获 `(RuntimeError, ValueError)`，写失败审计并返回 `400 DRIVE_ACCOUNT_AUTH_SMS_FAILED` 中文提示（不再冒泡 `500 INTERNAL_ERROR`）；验证码输错时不销毁 `auth_session`，支持直接重输。新增错误码已登记至 [error_catalog.py](./backend/app/core/error_catalog.py)。

### 四、验证基线
- 新增专项单测 [test_v2283_fixes.py](./backend/tests/test_v2283_fixes.py)（4 例，含模拟服务端 RSA 私钥解密 + HMAC 验签 + AES 解密全链路）并更新 [test_v2280_features.py](./backend/tests/test_v2280_features.py)；定向回归 `test_v2283_fixes` + `test_v2280_features` + `test_v2270_migrate` + `test_v2260_fixes`（**44 passed**）与 `-k "strm or cloud189"`（**32 passed**）全部通过；
- 三道静态门禁：`F823_STATIC_CHECK_OK (app)`、`ERROR_CATALOG_OK (used=286, catalog=299, missing=0)`、`SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)`；
- Alembic 单一 Head：`20260910_task_variety_mode`（零迁移）；OpenAPI 实测 **338 路径**；前端 `gen-types` + `vue-tsc -b` + `vite build` 零错误通过。

---

## [v2.28.2] - 2026-11-30（运维侧直改：自研上传参数顺序 + 天翼 `.strm` 默认走 `/dl2/189` + R2-161 单集删除 sidecar 清理，零迁移）
- 详见 `v2.28.3` 同步合入记录；线上验证 `/api/health` 为 `v2.28.2`，`.strm` 63/63 健康、`/dl2/189/` 307→206 正常，仅自研天翼上传卡 `decrypt encryptionText failed`（已于 `v2.28.3` 根治）。

---

## [v2.28.0] - 2026-11-30（F-152 天翼自研流式搬运 native + 失败 CAS 任务可清理 + 订阅请求设置页 UI + CHANGELOG 基线修正，零迁移）

> **交付范围**：基于 `v2.27.1` 基线完整落地 `v2.28.0` 交付单全部 3 项代码功能 + 1 项文档修正；**零数据库迁移、零新增表、零新增第三方依赖**（单一 Alembic Head 保持 `20260910_task_variety_mode`，OpenAPI 实测 **338 路径**，新增环境变量 `MIGRATE_DL_BASE_URL` / `MIGRATE_DEFAULT_BACKEND` / `DL302_DB_PATH`）。
> **实机专项说明（项 5 & 项 6）**：本机为 Windows 开发环境且禁止连入外部现网实例，因此项 5（`后会友期.S01E03.抢鲜版.mp4` 线上单集删除实测）与项 6（夸克 TV `/open/v1/` 现网取链探测）需在 NAS 宿主机容器内执行；单集删除作用域判定（`episode` vs `work`）已补齐单测覆盖，交付汇报附可直接运行的 NAS 实测命令。

### 一、代码交付（3 项）
- **项 1 · F-152 自研搬运（`transfer_backend=native`，默认启用）**：
  - 新建 [cloud189_upload.py](./backend/app/services/cloud189_upload.py)：实现天翼云盘网页端流式分片上传 `upload_stream()`，覆盖 `getUserBriefInfo` 获取 `sessionKey`、`generateRsaKey` 动态 RSA 公钥缓存、AES-128-ECB + RSA-PKCS1v15 + HMAC-SHA1 参数签名、`initMultiUpload`（`lazyCheck=1` 无需先落盘算全文件 MD5）、10 MiB 分片 `getMultiUploadUrls` + `PUT`（含 `429/5xx`/网络瞬断 3 次退避重试与协同取消）及 `commitMultiUploadFile`（聚合 `sliceMd5` 提交落盘）。
  - 改造 [library_migrate.py](./backend/app/services/library_migrate.py) 与 [library_admin.py](./backend/app/api/routes/library_admin.py)：`MigrateIn` 与 `submit()` 新增 `transfer_backend` 开关（`"native"` 默认 / `"dl302"` 保留兼容）；`native` 后台线程按账号 `302_path` 构造本机 `/dl/<drive>/` 流式读取（默认直连容器内 `http://127.0.0.1:9000`，支持 `MIGRATE_DL_BASE_URL` 覆盖，失败时回退适配器直链）→ 流式直传天翼目标目录 → 自动执行既有完成钩子（刷目标盘 `lsdir` 缓存 → 重建 `.strm` → 切换 `/dl2/189/` 前缀，兼容 `flat`/`account` 布局与 `302_path` 前缀剥离 → 刷 Emby → 可选软删源）；`refresh_job` / `cancel_job` / `list_jobs` 完整适配 `native` 实时进度与取消信号。
  - 新增错误码：`MIGRATE_BACKEND_INVALID`、`MIGRATE_BACKEND_UNSUPPORTED`。
- **项 2 · 失败 CAS 任务可清理（后端 API + 前端弹窗）**：
  - 后端 [dl302_cas.py](./backend/app/services/dl302_cas.py) 与 [dl302_settings.py](./backend/app/api/routes/dl302_settings.py) 新增 `DELETE /api/dl302/cas/tasks/{task_id}` 与 `POST /api/dl302/cas/tasks/purge`（同时兼容 SQLite `dl302.db` 与 MySQL `dl302_cas_tasks`/`dl302_cas_task_items` 双库，并记录审计日志 `dl302.cas.delete` / `dl302.cas.purge`）；严格限制仅可清理终态（`success` / `failed` / `cancelled`），运行中或已暂停任务强制拒绝返回 `400 DL302_CAS_TASK_NOT_TERMINAL`（须先 cancel）。
  - 前端 [dl302.ts](./frontend/src/api/dl302.ts) 与 [Dl302CasTaskDialog.vue](./frontend/src/components/business/settings/Dl302CasTaskDialog.vue) 工具栏新增「清理失败任务 (N)」一键批量清理按钮，选中任务卡片新增终态「删除记录」按钮（运行中自动禁用并给出中文提示）。
  - 新增错误码：`DL302_CAS_TASK_NOT_TERMINAL`、`DL302_CAS_STORE_UNAVAILABLE`。
- **项 3 · 订阅请求界面（subreq 设置页）**：
  - 后端 [subreq.py](./backend/app/services/subreq.py) 与 [routes/subreq.py](./backend/app/api/routes/subreq.py) 新增零迁移全局总开关 `GET/PUT /api/subreq/settings`（存 `system_configs` 键 `subreq_settings`，默认开启；关闭后提交与入站 Webhook 返回 `400 SUBREQ_GLOBAL_DISABLED`）。
  - 前端新增 [SubreqSection.vue](./frontend/src/components/business/settings/SubreqSection.vue) 并注册至 [SettingsPage.vue](./frontend/src/pages/SettingsPage.vue)「设置 → 订阅请求」页签（桌面侧栏与移动端胶囊同步生效）：包含总开关与状态计数、4 张通道配置卡（`web` / `telegram` / `webhook` / `emby`，支持启用、自动审批、默认网盘账号与脱敏 Webhook 密钥/一键复制入站地址）、手动新建求片表单，以及待审/已通过/已拒绝筛选列表与一键通过（自动建追剧任务）/拒绝/删除操作。

### 二、文档修正（项 4）与验证基线
- **CHANGELOG 尾注修正**：将文末历史基线「`pytest 147 passed`」更新为当前 `v2.28.0` 真实全量基线并保留历史对照说明。
- 全量后端 `pytest -q`：**573 passed, 8 skipped, 0 failed（581 collected，在 v2.27.1 574 基线上新增 `tests/test_v2280_features.py` 6 例）**；
- 三道静态门禁：`ERROR_CATALOG_OK (used=285, catalog=298, missing=0)`、`F823_STATIC_CHECK_OK (app)`、`SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)`；
- Alembic 单一 Head：`20260910_task_variety_mode`（零迁移）；OpenAPI 实测 **338 路径**；前端 `gen-types` + `vue-tsc -b` + `vite build` 零错误零警告通过。

---

## [v2.27.1] - 2026-11-30

### 修复
- **F-152 预检恒报 `MIGRATE_NO_FILES`（两处）**
  - `_list_entries()` 只认 `raw["items"]`，而各驱动 `ls_dir()` 返回结构不同（夸克为 `{"data": {"list": [...]}}`）。新增 `_extract_items()` 兼容 `items` / `list` / `file_list` / `files`、嵌套 `data.*` 与裸列表。
  - 夸克 `ls_dir()` 只接受 fid，不认路径。新增 `_path_to_fid()`（经 `applier.path_to_fid` → `adapter.get_fids`）先解析 fid 再列目录，失败时退回路径方式。

### 测试与门禁
- `tests/test_v2270_migrate.py` 增 `test_extract_items_understands_adapter_shapes`（13 例全过）。
- `F823_STATIC_CHECK_OK`；`SWALLOW_BASELINE_OK (351/351)`；`ERROR_CATALOG_OK (280/293)`。

## [v2.27.0] - 2026-11-30（运维侧直改：F-152 入库搬迁 + 同步任务三处修补 + 多根目录写入侧修正，零迁移）

### 新增
- **F-152 入库搬迁（跨盘搬家，仅后端 API）**：把已入库作品从慢盘（如夸克，只能代理播放）复制到支持 302 的盘（天翼），完成后自动把该作品的 `.strm` 指向 `/dl2/189/`，播放走直链（实测 38–108 MB/s vs 夸克代理 13–20 MB/s）。
  - 新服务 `services/library_migrate.py`：`preflight()`（预检：单集拒绝、同账号拒绝、文件/bate 上限、目标已存在）、`submit()`（调 dl302 `submit_copy_task`，不复制字节到本地）、`refresh_job()`（轮询进度，成功后跑钩子）、`cancel_job()`、`list_jobs()`；状态写 `operation_logs(module="library_migrate")`，`detail.hooks_done` 保证钩子幂等。
  - 钩子顺序：刷新目标账号 lsdir 缓存 → 重建 `.strm` → 把该目录下 `.strm` 首行 `/dl/<drive>/` 换成 `/dl2/<drive>/`（仅目标盘启用旁路时）→ 刷新媒体库目标 → 可选删源（走软删除进 `/_回收`，30 天可还原）。
  - 新路由：`POST /api/library-admin/migrate`、`GET /api/library-admin/migrate`、`GET /api/library-admin/migrate/{job_id}`、`POST /api/library-admin/migrate/{job_id}/cancel`；`dry_run` 默认 **true**（只预检不提交）。
  - 安全线：只整部作品粒度；不跨账号混搬；删除源默认关闭且只做软删；超过 `MIGRATE_MAX_BYTES`(默认 50 GiB)/`MIGRATE_MAX_FILES`(默认 200) 拒绝；`_回收` 路径不可作为源。
  - 新增错误码：`MIGRATE_UNSUPPORTED_SCOPE` / `MIGRATE_SAME_ACCOUNT` / `MIGRATE_NO_FILES` / `MIGRATE_TOO_LARGE` / `MIGRATE_TOO_MANY_FILES` / `MIGRATE_DST_EXISTS` / `MIGRATE_SUBMIT_FAILED` / `MIGRATE_JOB_NOT_FOUND`。

### 修复
- **删除同步任务时先取消正在跑的执行**：`services/sync_tasks.py` 新增 `_cancel_running_executions()`，`delete_sync_task()` 开头调用——之前「先删任务再取消」会得到 `SYNC_EXECUTION_NOT_FOUND`，dl302 侧 copy task 会一直挂 `running` 直到容器重启。
- **同步任务建档支持只给账号名**：新增 `_resolve_account_id()`（int / 数字串 / 账号名三态解析，同名多个报新码 `SYNC_NETDISK_ACCOUNT_AMBIGUOUS`），`_validate_endpoint()` 四处调用点都带上 `account_name`；之前只传 `account_name` 必 400 `SYNC_NETDISK_ACCOUNT_INVALID`。
- **R2-158 写入侧**：`services/drive_accounts.py::_normalize_account_payload()` 不再把多同步根目录写成 Python 列表（kv 型驱动会被 `str()` 成 `['/媒体库', '/转存目录']`，进而污染 CAS/STRM 链路），统一写逗号分隔字符串；读取侧 `_coerce_list_literal()` 已有兼容（v2.26.4）。

### 其它
- `core/settings.py` 新增 `migrate_max_bytes`（env `MIGRATE_MAX_BYTES`）、`migrate_max_files`（env `MIGRATE_MAX_FILES`）。
- 门禁：`F823_STATIC_CHECK_OK` / `SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)` / `ERROR_CATALOG_OK (used=280, catalog=293, missing=0)`；pytest **574 例全过**（新增 12 例 `tests/test_v2270_migrate.py`）；OpenAPI **340** 路径，`frontend/src/types/api.gen.ts` 已重生成。
- **本版只有后端 API**：前端没有加「入库搬迁」按钮/页面（交付单里画了交互，实际留到下一版），当前用 curl 调用上述 4 个路由。


## [v2.26.4] - 2026-11-30（运维侧直改：多根目录脏数据兼容 + 空根目录不阻塞 CAS + dl302 报错中文化，零迁移）

> 用户反馈「天翼 CAS 任务管理里 11 条全失败、错误是 parse time: Nov 29, 2026, 1:36:52 AM」。追下去发现是**多同步根目录被写成了 Python 列表字面量字符串**，把 CAS/缓存链路一起带偏了。

- **根因**：F-110 多根目录功能早期把 `lsdir_cache_path` / `strm_scan_path` 存成了 `"['/媒体库', '/转存目录']"`（Python list 的 `str()` 结果），而下游 `extract_dl302_strm_scan_base_paths()` 按逗号切分 ⇒ 得到 `/['/媒体库'` 与 `/'/转存目录']` 两个垃圾路径 ⇒ 缓存就绪检查永远查不到文件 ⇒ `POST /api/dl302/cas/accounts/{id}/tasks` 恒 400 `DL302_CAS_LSDIR_CACHE_NOT_READY`，错误消息里还漏出 repr 残渣。
- **修复 1（R2-158 根治）**：`services/dl302_settings.py::_normalize_account_posix_paths()` 先调新增的 `_coerce_list_literal()`——值是字符串但以 `[`/`(` 开头时，先按 JSON 再按 `ast.literal_eval` 还原成列表，再走原有分隔符拆分；解析不出来就按旧规则处理，不抛错。这样历史脏数据无需迁移即可正确解析，也避免再次写坏。
- **修复 2（空根目录不阻塞）**：`services/dl302_cas.py::_ensure_media_lsdir_cache_ready()` 从「要求每个根目录都有缓存」改为「**至少一个根目录有缓存即放行**」；空根目录只尽力补一次定向刷新（失败仅 `logger.warning`，不阻塞）。天翼的 `/转存目录` 本身是空目录，旧逻辑会让 CAS 永久提交不了。
- **修复 3（R2-159 一部分）**：新增 `_humanize_dl302_error()`，把 dl302 的 `parse time: ...` 原样文案后补一句中文说明（「dl302 无法解析该时间字段：通常是同步根目录配置异常，或网盘返回的文件时间为空」），任务级与条目级 `last_error` 都生效。
- **配套数据修复（已在生产执行）**：账号 9「电信网盘」的 `lsdir_cache_path` / `strm_scan_path` 由 `"['/媒体库', '/转存目录']"` 改为 `/媒体库,/转存目录`（容器内直连 ORM 改，绕开 PATCH 掩码回写）。修后缓存按正确根重扫，`.strm` 由 53 → 64（11 集《父子刑警》此前根本没被扫到），`health-check 64/64`、`reconcile 64/64 orphan 0`。
- 新增测试 8 例（列表字面量解析 3 例、空根放行/全空仍报错/入队失败不影响提交 3 例、报错中文化 2 例）⇒ pytest **562 passed / 0 failed / 8 skipped**；门禁三件套绿（swallow 基线 351 条不变，仅行号位移后重写基线）；OpenAPI 仍 333 路径（无新端点）。
- 版本号 `v2.26.4`；**零迁移**（head 仍 `20260910_task_variety_mode`）。

## [v2.26.3] - 2026-11-30（运维侧直改：追剧卡片「未知」修复——快照为空时回落媒体库缓存，零迁移）

> 用户截图：任务卡「后会友期（综艺·订阅）」显示「**未知** → S01E12」「快照 11/30 00:32 快照未记录已存最新集数」，但 TMDB 剧集已关联。

- **根因**：`services/drama_update_progress.py::resolve_saved_latest_episode_from_snapshot()` 只认 `TaskSavepathSnapshot.saved_latest_season/episode`，而快照抓的是**任务的 savepath**（`/转存目录/后会友期`）。该目录在整理完成、文件搬进媒体库后已不存在（`GET /api/drive-accounts/8/files?path=/转存目录/后会友期` → 404），抓不到文件 ⇒ 快照里 `saved_*` 恒为 null ⇒ 卡片显示「未知」「快照未记录已存最新集数」。真实文件在 `/媒体库/电视剧/综艺/后会友期 (2026)/Season 01`。另一条口径（F-045 的追剧进度视图）走 lsdir 缓存，所以那个页面是对的，只有卡片错。
- **修复**：新增 `apply_library_fallback(progress, *, library_episode_numbers)`——快照链路拿不到时，用**媒体库缓存里的集号**补齐，并按 TMDB 已播期数封顶（`min(max(eps), tmdb_episode)`，避免综艺「每文件一集」显示「已存 E36 / 最新 E12」），`reason` 写「已存集数取自媒体库缓存（转存目录快照为空）」。
- **落点**：`api/routes/tasks.py` 新增 `_load_library_eps_map()`（任务列表页一次批量算、单任务详情按需算，异常只 `logger.warning` 不中断），`_task_out()` 增 `library_eps_map` 参数并在快照不可用时兜底。
- 新增测试 5 例（补齐、封顶、已是最新、已可用不改、无数据不动）⇒ pytest **554 passed / 0 failed / 8 skipped**；门禁三件套绿。
- 版本号 `v2.26.3`；**零迁移**。

## [v2.26.2] - 2026-11-30（运维侧直改：删除管线支持「单集级」+ 隔离区路径保护，零迁移）

> 用户提问「删除支持整部作品或者只删其中一集吗」——v2.26.0/1 只支持整部作品，本版补上单集级。

- **新增单集级删除**：`POST /api/library-admin/delete` 的 `work_path` 末段是视频文件（`.mp4/.mkv/.ts/...`，见 `VIDEO_EXTS`）时按 **单集口径** 处理，响应带 `scope: "episode"`：
  - 网盘只删这一个文件（走既有回收站/软删除语义）；
  - `.strm` 只清**该集**那一个（按 `.strm` 首行 URL 末段匹配），刮削产物只清同名前缀（`<stem>.nfo` / `<stem>-mediainfo.json` / `<stem>-thumb.jpg`），**不动同目录其它集**；目录空了才删；
  - 容器记录：`drive_account_lsdir_cache` 按精确路径删 1 行，`monitor_file_records` 按该文件的 `fid` 精确删。
- **加固**：路径校验除了拒绝 `/_回收` 根本身，现在还拒绝**任何层级**出现 `_回收` 段的路径（防止对隔离区里的文件二次删除）。
- 作品级行为不变（`scope: "work"`，仍按整棵子树清）。
- **修复（真实删除 H&M-dynastin 时暴露）**：作品级删除只清了「季目录」里的产物，**作品目录这一层**的 `poster.jpg`/`fanart.jpg`/`tvshow.nfo` 与空目录留在盘上。现在季目录清完后再清作品层产物，空了才删目录；单集删除若把整季删空，也会顺手清作品层。
- **修复**：清理步骤原本在 `rebuild_dl302_strm` + prune **之后**重新扫 `.strm` 来定位目录，但那时 `.strm` 已被 prune 掉 → 一个都扫不到（实测 `sidecar.removed_files: 0`）。改为复用**删除前**扫到的目录/文件清单。
- **修复（对账仍会误报）**：`GET /api/library-admin/emby-drift` 把**其它业务线**的媒体库（如 `/media/115/...`）条目也拉进比对，导致 `emby_only` 报出两万多条假「死条目」。现在只对账「本项目 strm 目录下」的条目（匹配 `/strm/` 或 strm 根目录名），其余计入 `ignored_items` 不再参与比对。
- 新增测试 5 例（scope 判定与路径校验、单集只清单集产物、作品级清整目录、作品层产物清理、prune 后仍能按 stem 清产物）⇒ pytest **549 passed / 0 failed / 8 skipped**；门禁三件套绿；OpenAPI 仍 333 路径（无新端点）。
- 版本号 `v2.26.2`；**零迁移**。

## [v2.26.1] - 2026-11-30（运维侧直改：v2.26.0 上线复查的两处修正 + 回归测试，零迁移）

> v2.26.0 部署后立刻用它做第一次真实删除（`H&M-dynastin (2026)`）时，暴露了两个「判定逻辑没对上真实数据」的问题。

- **修复**：`services/library_delete.py::_find_strm_dirs()` 用 `quote()` 生成的 percent-encoded 片段去匹配 `.strm` 首行 URL，但真实 URL 里中文原样、空格 `%20`、`&` 是 `%26` 混着出现 ⇒ 作品名含 `&`/空格时定位失败（dry_run 报 `strm_files: 0`，刮削产物不会被清理）。改为**两边都 `unquote` 后比较**。
- **修复**：`services/emby_drift.py` 只用「条目的相对路径」直接与本地 rel 比对，但 Emby 媒体库的 `Locations` 可能指向 strm 根的**子目录**（如 `/media/strm/cloudautostrm/电影/外语电影`），相对路径会少几级 ⇒ 对账把 55 个本地文件全判成「Emby 缺失」、并把整库 25,426 条判成「死条目」。改为建立**后缀索引**对齐层级。
- 新增回归测试 2 例（percent-encoded 路径定位、深层 Locations 的对账对齐）；pytest **544 passed / 0 failed / 8 skipped**。
- 版本号 `v2.26.1`；**零迁移**（head 仍 `20260910_task_variety_mode`）；OpenAPI 仍 333 路径。

## [v2.26.0] - 2026-11-30（运维侧直改：Emby 删除联动三件套 A 删除管线 / B webhook 入口 / C 反向对账，零迁移）

> 用户诉求：在 Emby 里删条目后，`.strm` 还在本地 → 下一次工作流会把它重新扫回 Emby（「删了又复活」）；云盘源文件与容器记录永远不清理。

- **新增 A：作品级删除管线 `POST /api/library-admin/delete`** —— 一次调用清五层：网盘（`drive_trash.trash_drive_files`；夸克/UC/115 进回收站，天翼默认软删除进 `/_回收/<日期>/…` 30 天可还原）→ lsdir 缓存定向刷新 → `.strm` 全量重建 + 孤儿 prune → 刮削产物（`.nfo`/`poster.jpg`/`-thumb.jpg`/`-mediainfo.json`）与空目录 → 容器记录（`drive_account_lsdir_cache`、`monitor_file_records`）→ 外部媒体库刷新。`dry_run` 默认 `true`（只预览）；只接受作品级路径（≥2 级，拒绝 `/`、`/_回收`）；`permanent` 默认 `false`；失败写 `operation_logs(module=library_delete)` 并中止；幂等。
- **新增 `services/account_resolver.py`** —— 统一「按账号名/默认账号取可写适配器」，先 `db.commit()` 释放写锁再 `init()` 登录（避免网络 I/O 占锁，R2-65 教训）。
- **新增 B：Emby webhook 入口 `POST /api/inbound/emby/{token}`** —— 默认**关闭**；核心安全判据「同名 `.strm` 还在=用户主动删（可联动）/ 已不在=我们自己 prune（跳过，绝不删网盘）」；按作品去抖 600 s；`dry_run` 默认 `true`；`permanent` 硬编码 `False`。配置读写 `GET|PUT /api/library-admin/emby-webhook`（token 脱敏）。
- **新增 C：Emby 反向对账 `GET /api/library-admin/emby-drift`** —— 对比 Emby 条目 vs 本地 `.strm`，输出 `strm_only`（Emby 缺失，多为未刷库）与 `emby_only`（死条目），只报告不自动删；自检新增第 11 项 `data.emby_drift`（无目标 `skip`，有漂移 `warn`）。
- 新增错误码：`LIBRARY_DELETE_INVALID_PATH`、`LIBRARY_DELETE_PROTECTED_PATH`、`DRIVE_ACCOUNT_UNAVAILABLE`、`DRIVE_ACCOUNT_INIT_FAILED`。
- 版本号 `v2.26.0`；**零迁移**（head 仍 `20260910_task_variety_mode`）；OpenAPI 329 → **333 路径**；前端无功能改动（仅重生成 `api.gen.ts`）。
- 自测：pytest **542 passed / 0 failed / 8 skipped**（新增 14 例）；`F823_STATIC_CHECK_OK`；`SWALLOW_BASELINE_OK (351/351)`；`ERROR_CATALOG_OK (used=271, catalog=284)`。

## [v2.25.3] - 2026-11-30（运维侧直改：PATCH 取值校验 + renumber 默认账号与排序幂等 + 自检缺函数 `_is_db_busy_response`，纯后端零迁移）

> 补 v2.25.2 上线复查发现的两处漏检，无新增功能、无迁移。

- **修复**：`PATCH /api/monitor-organize/tasks/{id}` 对 `variety_episode_mode` 不做校验，任意字符串都返回 200 并被写入库（下次整理静默回落）。现在非法值 → `400 MONITOR_EPISODE_MODE_INVALID`，空值规范为 `NULL`（=继承全局）。落点 `app/api/routes/monitor_organize.py::update_task()`。
- **修复**：`POST /api/monitor-organize/renumber` 不传 `account_name` 时必然 `400 MONITOR_RENUMBER_FAILED`「取不到网盘账号适配器」——空账号名被直接交给 `get_adapter_for_task()` 匹配。现在未指定账号时用 `AccountManager.get_default_adapter()`，`commit()` 之后再 `init()` 登录，失败带 `last_init_error`。落点 `app/services/monitor_organize/renumber.py::renumber_variety()`。
- 版本号 `v2.25.3`；head 仍 `20260910_task_variety_mode`。
- **修复（第三次，我自测发现）**：`renumber` 的排序把「抢鲜/加更」排到了「上/下」之前，且对**已经规整过的库**会再洗一遍（实测 dry_run `changed=33`）。现在改为「按期判定该期是否存在上/下」：有上下 → 上正片/上沉浸/中正片/中沉浸/下正片/下沉浸/抢鲜/加更；无上下 → 正片/沉浸/抢鲜/加更。文件名已无「期号」时按现有集号幂等排序，`changed=0`。落点 `app/services/monitor_organize/renumber.py`。
- 测试增至 **527 例**（新增 3 例：规整库幂等、同集号多版本拆分与顺序、带期号排序）。

## [v2.25.2] - 2026-11-30（运维侧直改：自检误报 R2-155 + 存量库一键重编号 R2-156/F-149 剩余 + 任务级集号策略 + 首页异常按模块 R2-123 + 回收站 keep_days，1 个迁移）

> **背景**：v2.25.1 上线验收时发现的 7 件遗留小事一次性清完 —— 自检在长任务持锁期会误报、综艺存量库缺少批量重排入口、集号策略只能全局设、首页异常看不到分布、`GET /trash` 缺 `keep_days`。**1 个 Alembic 迁移**（`20260910_task_variety_mode`，`down_revision="20260909_soft_delete_items"`，给 `monitor_organize_tasks` 加 `variety_episode_mode` 列，`inspect().get_columns` 守卫 + `batch_alter_table` 幂等），OpenAPI 328 → **329 路径**（新增 `POST /api/monitor-organize/renumber`），零新增第三方依赖。

### R2-155 · 自检把「写锁保护」当成服务故障
- 现象：订阅同步/长任务持锁时跑自检，`api.openapi_get_smoke` 报「68 处 5xx」判 FAIL。
- 根因：写锁保护返回 `503 DB_BUSY`（设计行为、带 `Retry-After`），冒烟把所有 `>=500` 一律计入 `server_errors`。
- 修法：新增 `_is_db_busy_response(resp)`（`503` 且 body 含 `DB_BUSY`）；命中则计入 `db_busy`、`sleep(1.0)` 重试一次，重试后 <500 记 `db_busy_recovered`，仍 5xx 且非 DB_BUSY 才算失败；evidence 增 `db_busy_503` / `db_busy_recovered`，message 追加「期间 N 条路由命中文档锁保护 503 DB_BUSY（已重试，M 条恢复），不计为 5xx」。
- 落点：`app/services/selfcheck/checks.py::check_api_openapi_get_smoke`。

### R2-156 / F-149 剩余 · 存量库一键重编号
- 新接口 `POST /api/monitor-organize/renumber`（权限 `TASK_WRITE`），入参 `{root, account_name?, dry_run=true, max_depth, max_dirs, stop_after}`，默认**只预览**。
- 排序规则：按期分组先判定该期是否存在「上/下」——有上下 → 上正片/上沉浸/中正片/中沉浸/下正片/下沉浸/抢鲜/加更；无上下 → 正片/沉浸/抢鲜/加更/未删减/加长版。
- **幂等**：文件名已不含「期号」时按现有集号排序，规整过的库 `changed=0`（实测《后会友期》55 个文件 `changed:0 / skipped:52`）。
- 落点：`app/services/monitor_organize/renumber.py`（`renumber_variety()`，走 `AdapterFactory`/`DatabaseAccountManager` 真身 `app.extensions.runtime.account_manager` + `applier.path_to_fid`/`norm_join` + `adapter.rename(fid, new)`），路由 `app/api/routes/monitor_organize.py`，错误码 `MONITOR_RENUMBER_INVALID` / `MONITOR_RENUMBER_FAILED` 登记进 `error_catalog._V219_EXTRA_CATALOG`，审计 `monitor_organize.renumber`。

### F-149 剩余 · 任务级集号策略 + 模板占位符
- `monitor_organize_tasks` 新增 `variety_episode_mode`（`String(16)`，可空）；优先级 **任务级 > 全局（`system_config.monitor_organize`）> 环境变量 `MONITOR_VARIETY_EPISODE_MODE` > 默认 `per_period`**；非法值回落全局并写日志；建任务/克隆（`POST /tasks/{id}/clone`）都带上该字段。
- 模板占位符新增 `{period}`（两位期号）、`{period_num}`、`{part}`、`{variant}`、`{variant_suffix}`；`naming.build_template_values()` / `build_name_plan()` 增参并透传到 `identify.py` 调用处。
- 注：v2.25.3 补上了 `PATCH /tasks/{id}` 对该字段的**取值校验**（非法 → `400 MONITOR_EPISODE_MODE_INVALID`）。

### R2-123 · 首页「24h 异常」可看分布
- `GET /api/system/overview` 的 `oplogs` 段新增 `by_module`（窗口内 `failed` 且 `id > acked_until_id`，按 `module` 分组取前 10）。
- 前端首页异常卡按钮 `:title` 改为「按模块：xxx 12 / yyy 3」，点击仍直达 `/logs?status=failed&hours=24`。
- 落点：`app/api/routes/overview.py`、`frontend/src/pages/HomePage.vue`。

### 小瑕疵
- `GET /api/drive-accounts/{id}/trash` 的两个分支（live / soft_delete）都补上 `keep_days`（取 `get_soft_delete_keep_days(account)`）。
- 任务卡操作栏在 640–1024 px 区间溢出（R2-153）也在此版修掉：`.drama-card__foot{flex-wrap:wrap}`、`.exec{flex:1 1 auto;min-width:0;text-overflow:ellipsis}`、`.actions{flex:0 1 auto;flex-wrap:wrap;justify-content:flex-end;min-width:0;margin-left:auto}`（零断点零魔法数字）。

### 验证
- 门禁：`F823_STATIC_CHECK_OK`、`SWALLOW_BASELINE_OK (351/351,new=0)`、`ERROR_CATALOG_OK (used=269,catalog=282,missing=0)`
- `pytest` **524 passed / 0 failed / 0 errors / 8 skipped / 84.3 s**；前端 `vite build` 13.3 s；`api.gen.ts` 按 329 路径重生成
- 真机：`PATCH` 设置/回读 `variety_episode_mode` 正常；`renumber` dry_run 200

## [v2.25.1] - 2026-11-30（运维侧直改：综艺集号策略 F-149 + 命名冲突巡检 F-150 + 任务卡自适应 R2-153 + 剩余天数取整 R2-154，零迁移）

> **背景**：v2.25.0 上线后发现 Emby 把《后会友期》36 个 `.strm` 归成 7 集、每集 4~6 个「版本」（Same `SxxEyy` 即「同一集的多版本」是 Emby 的官方语义），根因是集号分配阶段把同一期的上/下与沉浸/抢鲜/加更压成同一个集号。本版从「分配策略」层面修掉该类问题，并补一道自检让它以后能自己暴露；同时带上两条 UI/文案小修。**零数据库迁移**（策略开关存在既有 `system_config` KV 表里，`config_key="monitor_organize"`），OpenAPI 327 → **328 路径**（新增 `GET/PUT /api/monitor-organize/episode-mode`），新增可选环境变量 `MONITOR_VARIETY_EPISODE_MODE`，零新增第三方依赖。

### F-149 · 综艺/多版本资源的「集号分配策略」可切换（核心）
- **现象**：同一期的 `上/下` 与 `沉浸版/抢鲜版/加更版` 共用同一个集号（`后会友期.S01E03.上.mp4` 与 `后会友期.S01E03.下.mp4` 同为 `S01E03`），Emby 视为「同一集的多个版本」并合并展示；一季 36 个文件只显示 7 集。
- **根因**：`app/services/monitor_organize/episode_seq.py` 文件头规则第 1 条「同一「期」的多个版本共用同一个集号」；`build_episode_key()` 只用 `period_no > date_period > episode > 文件名` 建键，`part` / `version_tag` 不参与建键。
- **修法**：
  - `episode_seq.py` 新增 `VARIETY_EPISODE_MODE_PER_PERIOD`（`per_period`，默认、历史行为）/ `VARIETY_EPISODE_MODE_PER_FILE`（`per_file`）、`normalize_variety_mode()`；`build_episode_key(state, *, mode=...)` 在 `per_file` 下返回 `p{期号}:{上/下}:{版本词}`，让每个版本各自成键 → `assign_sequences()` 自然各分一个集号（**已落库的集号仍沿用，绝不重排**）。
  - 配置三层：`GET/PUT /api/monitor-organize/episode-mode`（DB 里的 `system_config` KV，`source` 回显 `db|env|default`）→ 环境变量 `MONITOR_VARIETY_EPISODE_MODE` → 默认 `per_period`。
  - `runner.py` 每次运行开头解析一次策略并传入 `build_episode_key()`；普通剧集（无期号）行为**完全不变**。
- **验收**：`pytest tests/test_v2251_fixes.py -k episode` 覆盖「默认策略同期共用集号」「per_file 下 6 个版本拿到 6 个互不相同且连续的集号」「无期号的剧集不受影响」「非法值回落默认」；线上验证：`PUT /api/monitor-organize/episode-mode {"mode":"per_file"}` 后新一期文件各占一集。

### F-150 · 命名冲突巡检（同目录重复 `SxxEyy`）
- **现象**：集号撞车后只有进 Emby 才发现（合并成一集多版本），面板与自检都没有信号。
- **修法**：`app/services/selfcheck/checks.py` 新增纯函数 `find_naming_conflicts(entries)` 与 `check_data_naming_conflicts(db)`（遍历 `.strm` 树，按「目录 + 季 + 集」分组，重复即 `warn`，`evidence.conflicts` 给出最多 10 组样例），并在 `selfcheck/runner.py` 注册为第 10 项 `data.naming_conflicts`。
- **验收**：`pytest tests/test_v2251_fixes.py -k naming`；线上 `POST /api/selfcheck/run` 的 `total` 由 9 变 **10**，本次实测该项 `pass`（库里已无重复集号）。

### R2-153 · 追剧任务卡底部操作栏溢出（窄卡片自适应）
- **现象**：卡片宽度 300~360 px 时，8 个文字按钮把「最近执行」压成 0 宽、`编辑/删除` 冲出卡片右边界。
- **根因**：`TaskCard.vue` 的 `.drama-card__foot` 无 `flex-wrap`、`.drama-card__actions` 为 `flex-shrink: 0`（宽度永不让步）、`.drama-card__exec` 未声明 `flex`。
- **修法（零断点、零魔法数字）**：`.drama-card__foot{flex-wrap:wrap;gap:.4rem .5rem}`、`.drama-card__exec{flex:1 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}`、`.drama-card__actions{flex:0 1 auto;flex-wrap:wrap;justify-content:flex-end;min-width:0;margin-left:auto}`。不新增 `@media` 断点、不用 px 阈值、不加横向滚动。
- **验收**：任意宽度下末按钮右边界不超出卡片；收缩时「最近执行」显示省略号而不是消失；浏览器字号放大到 150% 时换行点同步后移。

### R2-154 · 软删除列表「剩余天数」向上取整
- **现象**：刚删除的文件显示「还剩 29 天」（实际保留 30 天），看起来像配置没生效。
- **根因**：`app/services/drive_trash.py` 用 `//86400` 向下取整，`purge_after - now` 是「29 天 23:59:5x」。
- **修法**：抽出 `compute_left_days(purge_after, now_utc)`，改用 `math.ceil` 并夹到 `>= 0`。
- **验收**：`pytest tests/test_v2251_fixes.py -k left_days`（首日 30 天、剩 1 小时算 1 天、已过期算 0）。

### 门禁与回归
- `check_static_f823.py app` → `F823_STATIC_CHECK_OK`；`check_swallow.py --baseline` → `SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)`（基线仅因行号位移重写，**逐文件条数完全未变**）；`check_error_catalog.py` → `ERROR_CATALOG_OK (used=267, catalog=280, missing=0)`（新码 `MONITOR_EPISODE_MODE_INVALID`）。
- `pytest`：**518 passed / 0 failed / 8 skipped**（v2.25.0 为 509，新增 `tests/test_v2251_fixes.py` 9 例含接口用例 + 自检项断言 9→10）。
- 迁移：**零新增**（`alembic heads` 仍为单 head `20260909_soft_delete_items`）。

---

## [v2.25.0] - 2026-11-30（多网盘可靠性加固 R2-146/147/148/150 + 删除语义分级与回收站防误导 R2-151/149 + 天翼软删除隔离区 R2-152，1 个单一迁移）

> **交付范围**：完成 `v2.25.0` 交付单 **7 项功能与修复**（A 块适配器稳定性 4 项 + B 块删除语义/回收站体验 2 项 + C 块天翼软删除闭环 1 项）；新增 **1 个单一 Alembic 迁移**（`20260909_soft_delete_items`，`down_revision="20260908_identify_cache"`，SQLite / MySQL 8.0 双库幂等可回滚），OpenAPI 更新为 **327 路径**（新增 `POST /api/drive-accounts/trash/purge-expired`），新增可选环境变量 `SOFT_DELETE_KEEP_DAYS`（默认 `30`），零新增第三方依赖。
> **架构边界与延期说明（F-148 夸克转码直链旁路）**：需求单明确要求先在 NAS 生产容器内执行 Step 0 实机探测（`docker exec -it cloudautostrm ...` 用真实夸克 Cookie 请求 `/1/clouddrive/file/v2/play` 验证是否返回可播 `.m3u8`），并约定「探测拿不到可播 m3u8 就只交其余 7 项」。本机为 Windows 开发环境无本地 Docker 且规范禁止连入外部现网实例，因此 **F-148 未盲写、明确延后至 `v2.26.0`**（待在 NAS 容器内跑完 Step 0 探测确认有效 `.m3u8` 负载后再行接入）。

### A 块 · 多网盘可靠性与代码审视修复（4 项）
- **R2-146（P1 · 123 网盘 `ls_dir` 只取第一页，超过 100 文件丢数据）**：
  - 现象：123 网盘目录下超过 100 个文件/子目录时只返回首页数据，目录浏览、监控扫描与缓存刷新均漏文件。
  - 根因：`app/extensions/adapters/pan123_adapter.py:801` `ls_dir()` 写死 `"next": "0"` 单次请求，未读取响应里的 `Next`/`next` 游标继续翻页。
  - 修法：改为循环请求并跟随响应 `data.Next` / `data.next`（非空且不为 `"-1"` / `"0"` 时继续，内置重复游标与 200 页死循环防护），合并全部 `InfoList` 条目，按 `max_items` 准确截断并累计 `metadata._total`。
  - 验收：`pytest tests/test_v2250_fixes.py -k r2_146` 验证 2 页与 `max_items` 截断场景均准确合并返回。
- **R2-147（P2 · 光鸭适配器完全没有请求节流，高频易触发 429/风控）**：
  - 现象：全仓仅光鸭适配器未走 `BaseCloudDriveAdapter._throttle_request()`，连续扫描/列目录无 QPS 限速。
  - 根因：`app/extensions/adapters/guangya_adapter.py:216` `GuangyaClientLite._request()` 直接调用 `self.session.request(...)`，未接入基类节流钩子。
  - 修法：`GuangyaClientLite` 新增 `throttle_fn` 与 `request_fn` 构造注入，`GuangyaAdapter` 传入 `self._throttle_request` 与 `self._request_with_retry`，确保每次出网请求前均触发基类单账号节流。
  - 验收：`pytest tests/test_v2250_fixes.py -k r2_147` 构造 `qps=20`（最小间隔 `0.05s`）验证连续两次请求时间差 `>= 0.045s`。
- **R2-150（P3 · 天翼云盘 `delete()` 批任务轮询写死 120 次上限）**：
  - 现象：批量删除较多文件时，固定 `range(120)` 轮询可能提前报超时，且未在报错前复核最终状态或携带 `taskId`。
  - 根因：`app/extensions/adapters/cloud189_adapter.py:2658` `delete()` 轮询上限写死 120 次，且退出循环后直接抛无上下文超时错误。
  - 修法：将轮询上限改为 `max(120, len(task_infos) * 2)`；若循环耗尽仍未完成，在抛异常前额外执行 1 次最终状态复核（已成功则返回成功，否则抛出携带 `taskId` 与已等待秒数的错误）。
  - 验收：`pytest tests/test_v2250_fixes.py -k r2_150` 验证「先忙后成功」不误报、以及持续忙碌时错误信息含 `taskId` 与等待秒数。
- **R2-148（P2 · 除夸克外的 6 个核心网盘适配器缺少统一瞬断/5xx/429 重试）**：
  - 现象：123 / 光鸭 / 天翼 / 百度 / 115 / 移动网盘在单次网络抖动、`429` 或 `5xx` 时直接失败，缺乏与夸克对齐的退避重试策略。
  - 根因：`BaseCloudDriveAdapter` 缺少公共 HTTP 重试封装，6 个适配器各自分散直接调用 `session.request()`。
  - 修法：在 `app/extensions/adapters/base_adapter.py:82` 新增 `_request_with_retry()`（默认 3 次尝试，仅对 `429/500/502/503/504` 与 `Timeout`/`ConnectionError` 按 `(0.6s, 1.4s)` 退避重试，确定性 `4xx` 立刻返回不重试；每次重试打 `logger.warning` 仅记录 `url_tail`/`status`/`attempt`，剥离 query 参数杜绝凭据泄露；重试耗尽原样抛错，不引入任何静默 swallow），并接入 `pan123` / `guangya` / `cloud189` / `baidu` / `cloud115` / `cloud139` 6 个适配器。
  - 验收：`pytest tests/test_v2250_fixes.py -k r2_148` 验证「2 次 503 + 1 次 200」最终成功且记录 2 条不含 query 秘密的 warning，「3 次 503」尝试 3 次后返回/抛错。

### B 块 · 网盘文件删除语义分级与回收站防误导（2 项）
- **R2-151（P1 · 天翼等永久删除网盘在删除弹窗仍提示「移入回收站」）**：
  - 现象：天翼云盘开放接口删除不进回收站且不可恢复，但旧版接口和弹窗文案统一写「移入回收站」，易导致误删资料。
  - 根因：`BaseCloudDriveAdapter` 未声明删除语义能力位，`app/services/drive_trash.py:354` 与 `frontend/src/components/business/settings/DriveFileTrashDialog.vue` 写死「移入回收站」文案。
  - 修法：① 在 `BaseCloudDriveAdapter` 新增 `delete_semantics: "recycle" | "permanent" | "unknown"` 与 `supports_recycle: bool`（夸克/UC=`recycle, True`、115=`recycle, False`、天翼=`permanent, False`、其余=`unknown, False`）；② `list_drive_files` / `trash_drive_files` / `list_drive_trash` 统一透出 `delete_semantics` 与 `supports_recycle`；③ 真正执行不可逆永久删除时（如显式 `permanent=true` 或未启用软删的 `permanent`/`unknown` 盘），日志与接口统一写 `stage="permanent_delete"` 与明确中文提示「永久删除（该网盘开放接口不进回收站，无法恢复）」，绝不出现「回收站」字样；④ 前端弹窗按语义展示红框强警告、按钮文案「永久删除」及默认未勾选的确认复选框。
  - 验收：`pytest tests/test_v2250_fixes.py -k "r2_151 or r2_149"` 验证能力位分级与永久删除文案不含「回收站」。
- **R2-149（P2 · 仅夸克/UC 支持原生回收站，其他网盘切到回收站 Tab 体验割裂）**：
  - 现象：百度、123、光鸭、115 等不支持回收站列表/恢复的网盘，前端仍允许点击「回收站」页签并在内部呈现混淆的空态或恢复入口。
  - 根因：`list_drive_trash` 未基于统一能力位返回清晰结构化状态，前端未根据 `supports_recycle`（与软删支持态）禁用页签及隐藏恢复按钮。
  - 修法：后端 `list_drive_trash()` 对不支持回收站的网盘稳定返回 `supported: false, source: "none"` 及对应网盘官方 App/网页端回收站引导提示；前端 `DriveFileTrashDialog.vue` 对不支持账号禁用「回收站」Tab（附 `title`/`aria-label` 提示）并隐藏「恢复选中」按钮。
  - 验收：前端 `pnpm build` 通过，单测验证不支持网盘返回 `supported=False` 与非空中文引导文案。

### C 块 · 天翼云盘软删除隔离区（新功能 · R2-152）
- **R2-152（天翼等 `delete_semantics="permanent"` 网盘软删除 + 一键还原 + 到期自动彻底清理）**：
  - 现象：天翼云盘原生删除接口直接永久删除、无法反悔，缺乏应用层安全缓冲。
  - 根因：缺少软删除隔离目录移动、元数据落库表、还原接口与到期清理调度。
  - 修法：① 新增 ORM 模型 `app/models/soft_delete_item.py`（表 `soft_delete_items`，含 `(account_id, purged_at)` 与 `(drive_type, purge_after)` 索引）及单一可逆迁移 `backend/alembic/versions/20260909_soft_delete_items.py`（SQLite/MySQL 8.0 双库幂等）；新增 `SOFT_DELETE_KEEP_DAYS`（默认 `30`）；② `app/services/drive_trash.py:354` `trash_drive_files()` 对 `delete_semantics=="permanent"` 且未传 `permanent=true` 的账号默认执行软删除：将选中 `fid` `move_files` 至 `/_回收/<YYYY-MM-DD>[/<原父目录末段>]/<原名>`（目标冲突自动追加 `__<fid[:8]>` 防覆盖），写入 `soft_delete_items`（`purge_after = now + keep_days`），返回 `soft_deleted: true, source: "soft_delete", dst_path`；显式传 `permanent: true` 时仍走原生 `delete()` 并遵循 R2-151 强警告；③ `GET /api/drive-accounts/{id}/trash` 返回 `source: "soft_delete", supported: true`，展示原路径、隔离路径、删除时间与剩余保留天数；④ `POST /api/drive-accounts/{id}/trash/restore` 按 `src_path` 自动补齐缺失父目录并反向 `move_files` 原路归位，写回 `restored_at`；⑤ 新增 `purge_expired_soft_delete_items()`（`drive_trash.py:1187`），既挂入 `task_scheduler.py:966` `run_daily_retention_cleanup()` 每日自动彻底清理到期条目（调原生 `adapter.delete()`、写 `purged_at` 与 `stage="soft_delete_purge"`），又提供手动触发接口 `POST /api/drive-accounts/trash/purge-expired`（`drive_accounts.py:1449`）；⑥ 夸克/UC/115 等 `delete_semantics="recycle"` 账号完整走原路径 `source="native"`，零回归；⑦ 前端弹窗对软删账号默认展示「移入软删除隔离区（保留 N 天可恢复）」及可选「跳过隔离区，直接永久删除」复选开关，回收站页签展示原路径/隔离路径/剩余天数并支持一键还原。
  - 验收：`pytest tests/test_v2250_fixes.py -k r2_152` 全链路验证软删移入 `/_回收/...`、重名 `__fid` 去重、列表 `source="soft_delete"`、原路还原与 `restored_at`、到期清理调用 `delete()` 与 `purged_at`、夸克 `native` 不受影响以及 Alembic `20260909_soft_delete_items` 单 head 升级/降级/再升级闭环。

### 验证基线
- 全量后端 `pytest -q`：**501 passed, 8 skipped, 0 failed（509 collected，较 v2.24.0 增 +7 项，基线只增不减）**；
- 三道静态门禁：`ERROR_CATALOG_OK (used=266, catalog=279, missing=0)`、`F823_STATIC_CHECK_OK (app)`、`SWALLOW_BASELINE_OK (baseline=351, current=351, new=0)`（总静默 except 净降 1 条）；
- 前端构建：`gen-types`（327 paths）+ `vue-tsc -b` + `vite build` 零错误零警告通过；
- Alembic 单一 Head：`20260909_soft_delete_items`（支持 `upgrade -> downgrade -> upgrade` 双库幂等）；OpenAPI 实测 **327 路径**。

---

## [v2.24.0] - 2026-11-29（R2-144 启动恢复扫描与工作流抢锁修复 + R2-145 监控源账号不存在/已停用区分提示，纯后端零迁移）

> **交付范围**：严格聚焦 `v2.24.0` 交付单 2 项纯后端修复（R2-144 必修 + R2-145 排查文案优化）；**零数据库迁移、零新增表、零新增依赖、零前端改动**（单一 Alembic Head 保持 `20260908_identify_cache`，OpenAPI 保持 **326 路径**）。

### 两项变更（现象 / 根因 / 修法 / 验收）
- **R2-144（P2 · 重启后 60–90s 内触发工作流必失败：启动恢复扫描与工作流抢锁，等待上限写死 60s）**：
  - 现象：容器启动后 `startup.recover_static_lsdir` 立即发起 targeted 扫描（耗时 88.5s）并全程持锁，同期触发工作流在第 2 步「刷新 lsdir 缓存」等锁 60s 后报英文异常 `drive account lsdir targeted scan busy account_id=8 ... waited=60.0`，整轮失败并把第 3 步「STRM 增量生成」掐掉。
  - 根因：`app/services/drive_account_lsdir_scan.py:661` 同类异步刷新默认等待 `600.0s`，但 `app/services/workflows/modules.py:312` 写死 `max_wait_seconds=60.0` 且遇锁超时抛错返回 `ok=False`，导致 `engine.py:676` 触发 `on_failure=stop` 掐断后续步骤；同时 `engine.py:546` 步骤默认超时仅 `120.0s`。
  - 修法：① 新增环境变量 `WORKFLOW_LSDIR_WAIT_MAX_SECONDS`（[settings.py](./backend/app/core/settings.py)）支持覆盖；`modules.py:_run_refresh_cache()` 默认等待上限对齐 `600.0s`（已知 `pending_dirs > 0` 时按 `min(600.0, max(180.0, pending_dirs * 2.0))` 动态计算），`engine.py:546` 同步将 `refresh_cache` 默认步骤超时对齐至 `660.0s`；② 新增 `DriveAccountLsdirScanBusyError`（[drive_account_lsdir_scan.py](./backend/app/services/drive_account_lsdir_scan.py)）携带 `account_id`/`savepath`/`pending_dirs`/`waited` 并输出中文上下文文案；③ `modules.py` 捕获锁超时后降级返回 `status="partial"` 与文案 `缓存刷新跳过（扫描进行中：account={id} pending_dirs={N}），STRM 使用现有缓存`（等待后成功时也附带 `pending_dirs` 说明），`engine.py:662` 新增 `partial` 步骤态（不计失败、不触发 `on_failure=stop`，继续执行第 3 步 STRM，整轮仍为 `success`）。
  - 验收：`pytest tests/test_v2240_fixes.py -k r2_144` 验证中文上下文异常、`WORKFLOW_LSDIR_WAIT_MAX_SECONDS=0.1` 降级 `partial` 且 STRM 继续执行整轮 `success`、以及 600s/动态等待上限逻辑。
- **R2-145（P3 · 监控源绑定不存在/已停用账号时误报「适配器登录失败」）**：
  - 现象：新建监控源绑定不存在的 `account_name` 时返回 `400 MONITOR_ADAPTER_ERROR "取不到网盘账号适配器：xxx（适配器登录失败，稍后重试）"`，误导排查凭据/网络。
  - 根因：`app/services/monitor_organize/runner.py:337` `get_source_adapter()` 未先按名称查 `drive_accounts` 表区分账号是否存在或已停用。
  - 修法：① `app/core/error_catalog.py` 新增 `MONITOR_ACCOUNT_NOT_FOUND`（`retryable=False`）；② `MonitorOrganizeError` 支持携带错误码，`get_source_adapter()` 先查 `drive_accounts`：不存在抛 `MONITOR_ACCOUNT_NOT_FOUND`（「网盘账号不存在或已被删除：{name}」），`enabled=False` 抛 `DRIVE_ACCOUNT_INACTIVE`（「网盘账号已停用：{name}…」）；③ `app/api/routes/monitor_organize.py:267` 透传 `exc.code`。
  - 验收：`pytest tests/test_v2240_fixes.py -k r2_145` 验证不存在账号返回 `400 MONITOR_ACCOUNT_NOT_FOUND`、停用账号返回 `400 DRIVE_ACCOUNT_INACTIVE`。

### 验证基线
- 全量后端 `pytest -q`：**全绿通过（502 collected / 0 failed，基线只增不减）**；
- 三道静态门禁：`ERROR_CATALOG_OK (used=266, catalog=279, missing=0)`、`F823_STATIC_CHECK_OK (app)`、`SWALLOW_BASELINE_OK (baseline=352, current=352, new=0)`；
- Alembic 单一 Head：`20260908_identify_cache`（零迁移）；前端零改动，OpenAPI 保持 **326 路径**。

---

## [v2.23.0] - 2026-11-29（R2-143 重启后监控链哑火修复 + F-145 识别测试走缓存 + F-146 `/api/dl2/stats` 冷未命中样本 + F-147 一键防错部署脚本，纯后端零迁移）

> **交付范围**：严格聚焦 `v2.23.0` 交付单 4 项任务（R2-143 必修 + F-145 / F-146 优化 + F-147 部署防错）；**零数据库迁移、零新增表、零新增依赖、零前端改动**（单一 Alembic Head 保持 `20260908_identify_cache`，OpenAPI 保持 **326 路径**）。

### 一、必修（1 条）
- **R2-143（P1 · 重启后监控链哑火：`get_source_adapter()` 从不登录适配器）**：
  - 现象：容器重启后，未先运行任何转存任务时直接调 `POST /api/monitor-organize/sources/{id}/scan` 恒返 `400 MONITOR_ADAPTER_ERROR`「取不到网盘账号适配器：夸克（适配器登录失败，稍后重试）」（0.0–0.2s 秒失败），工作流「待整理→整理→STRM」立即失败；但只要先跑一次任意转存任务即可恢复。
  - 根因（五环链）：

| # | 位置 | 关键代码/行为 |
|---|---|---|
| ① | `app/extensions/adapters/base_adapter.py:53` | 构造时 `self.is_active = False`，**构造函数不发登录请求** |
| ② | `app/services/monitor_organize/runner.py:341` | `mgr = DatabaseAccountManager(db)`（`no_login` 默认 False）**且从不调用 `init_for_tasks()`** |
| ③ | `app/extensions/adapters/adapter_factory.py:348` | 候选里 `"is_active": True if adapter.no_login else adapter.is_active` ⇒ `False` |
| ④ | `app/services/account_selector.py:354-365` | `_inactive_reason()`：`is_active=False` ⇒ 返回 `"inactive"` |
| ⑤ | `app/services/monitor_organize/runner.py:1116` | `get_adapter_for_task()` 返回 `None` ⇒ 抛 `MonitorOrganizeError` |

  - 修法：在 `app/services/monitor_organize/runner.py:337-363` 的 `get_source_adapter()` 中，创建 `DatabaseAccountManager(db)` 后立即执行 `mgr.init_for_tasks([task_spec])`（与 `task_executor.py:763` 对齐）；当 `get_adapter_for_task(task_spec)` 仍为 `None` 时，优先读取 `mgr.get_last_init_error(task_spec)` / `raw_adapter.last_init_error` / `last_error`——存在具体登录错误（如 Cookie 失效）时直接抛出 `MonitorOrganizeError("取不到网盘账号适配器：{name}（{reason}）")` 透出真实原因，仅在无明确登录报错且账号未禁用时按 `allow_inactive=True` 兜底继续并打 warning 日志。
  - 验收：`pytest tests/test_v2230_fixes.py -k r2_143` 覆盖冷态重启自动 `init_for_tasks`、Cookie 损坏透出具体原因与无错 `allow_inactive` 兜底；上线后重启容器直接调 `POST /api/monitor-organize/sources/1/scan`（200 且 `dirs_scanned > 0`）与 `POST /api/workflows/1/run`（success 3/3），人为改坏 Cookie 时报错明确包含具体失效原因。

### 二、小优化（2 条）
- **F-145（P3 · `POST /api/monitor-organize/identify/test` 走缓存并返回命中元信息）**：
  - 现象：实测连测两次 `POST /api/monitor-organize/identify/test` 均耗时 1.6–1.8s，且 `/api/monitor-organize/identify/cache/stats` 的 `total` 不增长、`session_misses` 每次 +1。
  - 根因：`app/api/routes/monitor_organize.py:1065-1077` 的 `identify_test()` 未在结束前 `db.commit()`，导致 `identify_cache.save_identify_cache()` 在请求内做的 `db.flush()` 随只读会话关闭被 SQLAlchemy 回滚；且 `IdentifyTestOut` 未透出缓存命中状态与来源。
  - 修法：① `app/services/monitor_organize/identify_cache.py` 升级为进程内 LRU/TTL（1024 条，命中同步回写 DB `hits+1`）+ DB 双层缓存，`purge_identify_cache()` 同步清空内存层，返回 `IdentifyCacheHit(..., source="memory"|"db")`；② `app/services/monitor_organize/identify.py` 导出 `identify_with_cache` 并在 `IdentifyResult` 上记录 `cache_hit` / `cache_source`；③ `app/schemas/monitor_organize.py` 新增 `IdentifyCacheMetaOut` 挂入 `IdentifyTestOut.cache`；④ `app/api/routes/monitor_organize.py:1066` 切换 `identify.identify_with_cache()` 并在识别后执行 `db.commit()`。
  - 验收：`pytest tests/test_v2230_fixes.py -k f145` 验证同一参数连测两次，第二次 `cache.hit=True`、`source="memory"`、0 新增 TMDB 请求且 `cache/stats.total` 不增长；清空内存模拟重启后第三次命中 `source="db"`。
- **F-146（P3 · `/api/dl2/stats` 新增 `cold_miss_samples`）**：
  - 现象：`/api/dl2/stats` 仅有聚合分位，无法直观区分冷启动未命中与热命中的分布样本。
  - 根因：`app/services/dl2_redirect.py:308-428` 的 `_Dl2StatsCollector` 未单独保留冷 miss 明细样本。
  - 修法：在 `_Dl2StatsCollector` 新增 `deque(maxlen=20)` 环形缓冲 `cold_miss_samples` 及 `record_cold_miss(path, resolve_ms, hop_ms)`（UTC `Z` 时间戳，纯进程内存不落库），在 `app/api/routes/dl2.py:80` 仅当 `cache_state == "miss"` 时追加 1 条，并随 `/api/dl2/stats` 返回。
  - 验收：`pytest tests/test_v2230_fixes.py -k f146` 验证新文件首访追加 1 条、重复访问（`hit`）不新增、超 20 条自动环形淘汰。

### 三、部署防错（1 条）
- **F-147（P2 · 新增一键防错部署脚本 `scripts/deploy.sh`）**：
  - 现象：手工分步构建与 `compose up -d --force-recreate` 多次出现未对齐目标 tag 或误启旧 `:latest` 镜像的问题。
  - 根因：缺少把「构建指定 tag → 校验镜像内 `APP_VERSION` → 强制重建 compose → 轮询 `/api/health` 核验 `build_tag`」串成原子门禁的部署脚本。
  - 修法：新增 `deploy/scripts/deploy.sh`（同步内置于 `fork-full/scripts/deploy.sh`，LF 换行 + `0755` 权限），依次执行构建、容器内 `grep APP_VERSION` 硬断言（不符立刻退出不重启容器）、同步 `:latest` 与 `compose up -d --force-recreate`、最长 120s 轮询 `build_tag == 目标版本`（失败打印容器 `ImageID` 与 `docker images`）。
  - 验收：`pytest tests/test_v2230_fixes.py -k f147` 验证脚本完整性；宿主机用旧 tag 试跑在第 2 步直接退出并打印实际版本。

### 验证基线
- 全量后端 `pytest -q`：**全绿通过（498 collected / 0 failed，基线只增不减）**；
- 三道静态门禁：`ERROR_CATALOG_OK (used=266, catalog=278, missing=0)`、`F823_STATIC_CHECK_OK (app)`、`SWALLOW_BASELINE_OK (baseline=352, current=352, new=0)`；
- Alembic 单一 Head：`20260908_identify_cache`（零迁移）；前端零改动，OpenAPI 保持 **326 路径**。

---

## [v2.22.0] - 2026-11-29（A 块 F-062-UI 库内重整前端页 + B 块 F-046 AI 识别缓存与人工纠正抽屉 + C 块 7 项小缺陷批 + D 块 F-144 顶栏三档容器查询真自适应）

> **交付范围**：按 A / B / C / D 四块落地 `v2.22.0` 交付单全部 10 项能力与修复；新增 **1 个单一 Alembic 迁移**（`20260908_identify_cache`，`down_revision="20260907_push_subscriptions"`，SQLite / MySQL 8.0 双库幂等可回滚），OpenAPI 路径数更新为 **326**（新增 `GET /api/monitor-organize/identify/cache/stats`、`POST /api/monitor-organize/identify/cache/purge`、`POST /api/monitor-organize/items/{item_id}/identify-override`）。

### A 块 · F-062-UI 库内重整前端页（P0）
- **F-062-UI（库内重整完整页面与工具入口）**：
  - 现象：库内重整后端 6 条接口已齐备，但独立工具路由缺失，且原有监控整理页签内组件字段（`stats.scanned`/`fid`/旧回滚 URL）与真实契约不一致；同时 `library_repair/service.py:628` 固定截断 `items` 为 200 条，前端无法感知截断；
  - 根因：`frontend/src/router/routes.ts` 与 `constants/navigation.ts` 缺少 `/tools/library-repair` 注册，`frontend/src/api/opsCenter.ts:971-1105` 类型与回滚路径漂移，`backend/app/services/library_repair/service.py:628` 写死 `flat_items[:200]` 且未返回 `item_total`；
  - 修法：① 后端 `service.py:628` 放宽为 `flat_items[:max(200, capped_max)]` 并新增 `item_total`；② 重构 `frontend/src/components/business/tools/LibraryRepairSection.vue` 与独立页 `frontend/src/pages/LibraryRepairPage.vue`，注册 `/tools/library-repair` 及「整理」分组下「库内重整」导航（同步生效于顶栏/侧边栏/移动端导航），并接入 `MonitorOrganizePage.vue`；③ 实现 `GET /state` 互斥锁横幅、参数栏、`useLongJob` 进度条、6 Tab 计数（`same` 仅计数不渲染表格）、表头「显示 N / 共 M 行」截断提醒、安全全选（严格排除 `conflict`/`needs_confirm`，手勾危险项二次确认）、双阶段执行确认弹窗、红框前 5 条错误汇总、历史批次明细与一键回滚弹窗，390px 视口表格可横滑；
  - 怎么验：访问 `/tools/library-repair` 预览默认参数得 `summary` 与 `plan_id>0`；改错单集名后预览见 `rename_only` 且默认勾选，单勾执行 `renamed=1` 后回滚恢复；确认 `conflict` 行无法被「全选」勾中且 390px 视口可横滑。

### B 块 · F-046 AI/TMDB 识别缓存 + 待确认项人工纠正（P1）
- **F-046 ① 识别缓存（`identify_cache` 表 + 统计/清理接口）**：
  - 现象：同一作品反复扫描会重复触发 TMDB 多轮检索（含双语扩展最多 6 次请求），浪费配额并拉慢扫描；
  - 根因：`backend/app/services/monitor_organize/identify.py:1008` 无跨次识别结果缓存表；
  - 修法：① 新增 ORM `app/models/identify_cache.py` 与 Alembic 迁移 `20260908_identify_cache.py`（`cache_key` 唯一约束、无 `Text` 默认值、双库幂等可回滚）；② 新增 `app/services/monitor_organize/identify_cache.py`，按 `sha1(f"{归一标题}|{media_type}|{year or ''}|{season or ''}")` 构造键（归一复用 `identify._clean_tokens`），TTL 走 `IDENTIFY_CACHE_DAYS`（默认 90 天，`0` 关闭）；③ 仅当 `stage == "tmdb"` 且有 `tmdb_id` 时写缓存（绝不固化 AI/规则兜底结果），并保存 `details`/`candidates`/`no_year_ambiguous` 保证命中前后 `target_dir` 100% 一致；④ 新增 `GET /api/monitor-organize/identify/cache/stats` 与 `POST /api/monitor-organize/identify/cache/purge {older_than_days}`（幂等）；
  - 怎么验：`pytest tests/test_v2220_features.py -k "f046"` 验证连扫两次命中缓存且 TMDB 请求数不增、`target_dir` 一致、AI/规则不写缓存、`purge` 幂等、Alembic 单 head `upgrade -> downgrade -> upgrade` 可逆。
- **F-046 ② 待确认项人工纠正（接口 + 右侧 480px 抽屉）**：
  - 现象：计划明细中的 `needs_confirm` 条目缺少一键回填与在线重检索入口；
  - 根因：缺少单条目识别纠正接口与复用右侧 Sheet 抽屉的纠正交互；另外 `runner.py:794` 传 `None` 给 `classify.match_rule` 在无 TMDB 详情时存在 `AttributeError` 隐患；
  - 修法：① 新增 `POST /api/monitor-organize/items/{item_id}/identify-override`（设置 `identify_stage="manual"`、重算 `target_dir`/`target_name`、清 `needs_confirm` 并写 `operation_logs(module="monitor_organize", action="identify_override")`），同时加固 `classify.py:287` 与 `runner.py:794` 的空 `details` 兜底；② 扩展 `components/ui/sheet/Sheet.vue` 支持 `side="right"` 与 `widthClass`；③ 新增 `components/business/monitor/IdentifyOverrideDrawer.vue`（480px 右侧抽屉，支持编辑标题/年份/类型/季集、点击「重新检索」调 `POST /api/monitor-organize/identify/test` 选候选并保存），挂载至 `OrganizeRunDrawer.vue` 与 `OrganizeBoardSection.vue` 的 `needs_confirm` 行；
  - 怎么验：在运行详情或整理看板的 `needs_confirm` 行点击「纠正」，修改片名点「重新检索」选择候选并保存，确认状态转为 `planned`、`identify_stage="manual"`、`target_dir` 正确且 `/logs` 留下 `identify_override` 记录。

### C 块 · 小缺陷批 7 项（P2/P3）
- **R2-142（旁路 302 连接池未真正复用）**：
  - 现象：v2.21 实测 `/dl2/189/` 二跳仍耗时 ~160ms，连接未回 keep-alive 池；
  - 根因：`backend/app/services/dl2_redirect.py:550` 使用 `_HOP_SESSION.get(..., stream=True)` 后直接 `resp.close()`，未消费完响应体导致 urllib3 放弃复用连接；
  - 修法：改为 `stream=False`（302 响应体为空，读完立即归还连接池），并更新单测断言 `stream is False`；
  - 怎么验：`pytest tests/test_v2210_dl2_perf.py` + 实测 `/dl2/189/` 连续请求 `X-DL2-Hop-Ms` 由 ~160ms 降至 ~50ms。
- **R2-119（plan 统计 `unmatched` 文案混淆）**：
  - 现象：`planned=4` 且 `unmatched=4` 易被误读为「未识别」；
  - 根因：`backend/app/services/monitor_organize/runner.py:924 / :1090` 与前端看板未显式区分「TMDB 未命中」；
  - 修法：后端 `stats_json` 与 `build_run_board` 同时输出 `tmdb_unmatched` 与兼容别名 `unmatched`，前端 `OrganizeRunDrawer.vue`、`OrganizeBoardSection.vue` 统一展示「TMDB 未命中」；
  - 怎么验：查看整理看板与运行详情筛选胶囊与计数卡文案为「TMDB 未命中」，API 返回同时含 `tmdb_unmatched` 与 `unmatched`。
- **R2-120（网盘适配器初始化失败丢失底层原因）**：
  - 现象：偶发登录失败仅抛「取不到网盘账号适配器：夸克」，无法定位 Cookie 过期还是网络超时；
  - 根因：`backend/app/services/monitor_organize/runner.py:345 / :1109` 未拼接 `last_init_error` / `last_error`；
  - 修法：从 `DatabaseAccountManager.get_last_init_error` / `adapter.last_init_error` / `last_error` 提取原因拼接至异常消息，缺失时回落「适配器登录失败，稍后重试」；
  - 怎么验：`pytest tests/test_v2220_features.py -k r2_120`。
- **R2-121（零链接首次搜源缺少绝对质量下限）**：
  - 现象：无主链任务首次自动搜源曾自动采纳 2 文件 / 2.3 GB 低质量源；
  - 根因：`backend/app/services/drama_share_autoupdate.py:422` 仅做 200 MiB 下限而未设文件数/总容量绝对门槛；
  - 修法：在 `core/settings.py` 新增 `DRAMA_INITIAL_SEARCH_MIN_FILES=10` 与 `DRAMA_INITIAL_SEARCH_MIN_BYTES=5368709120`（5 GiB），仅当任务零主链首次搜源且同时低于两项门槛时返回 `(False, "needs_manual", diff)` 转人工确认；
  - 怎么验：`pytest tests/test_v2220_features.py -k r2_121`。
- **R2-123（首页「24h 异常」下钻与口径过滤）**：
  - 现象：首页「24h 异常」将探针失败与预期 4xx 校验错混入计数，且 `/logs?hours=24` 未按 `hours` 过滤列表；
  - 根因：`backend/app/services/operation_logs.py:394` 未排除 probe/4xx，`frontend/src/pages/OperationLogsPage.vue` 未透传 `route.query.hours` 至 `fetchOperationLogs`；
  - 修法：后端新增 `_is_expected_failure_log()` 从 `by_status["failed"]` 与 `failed_new` 剔除 `probe`/`health_probe` 与预期 4xx（新增 `expected_failed_excluded` 与 `scope_detail` 字段）；前端 `opsCenter.ts` 与 `OperationLogsPage.vue` 支持并透传 `hours` 查询参数，首页异常卡点击直达 `/logs?status=failed&hours=24`；
  - 怎么验：`pytest tests/test_v2220_features.py -k r2_123`，点击首页「24h 异常」跳转 `/logs?status=failed&hours=24` 并见列表仅拉近 24h 失败项。
- **R2-124（任务卡 8 个纯图标按钮移动端可读性）**：
  - 现象：移动端无 hover，任务卡 8 个纯图标按钮无法辨认功能；
  - 根因：`frontend/src/components/business/drama/TaskCard.vue:293-350` 仅渲染图标，缺少 `aria-label` 与移动端短文字；
  - 修法：为 8 个操作按钮补齐 `aria-label` + `title`，并在 `md:hidden` 下以 10px 中文短标签（预演/修复/换链/日志/暂停/恢复/编辑/删除）垂直排布在图标下方；
  - 怎么验：390px 移动端视口查看追剧任务卡操作栏，每个按钮均显示清晰 10px 中文短标签。
- **R2-137（复核 `SYNC_BROWSE_REQUIRES_SHARE` 提示）**：
  - 现象：复核 `POST /api/sync-tasks/netdisk/browse` 无 `shareurl` 时的 400 提示；
  - 根因与结果：确认 `backend/app/api/routes/sync_tasks.py` 与 `app/core/error_catalog.py` 已正确返回 `400 SYNC_BROWSE_REQUIRES_SHARE` 并明确指向 `GET /api/drive-accounts/{id}/files?path=`。

### D 块 · F-144 顶栏三档容器查询真自适应（P1）
- **F-144（`@container topbar` 三档密度真自适应，取代 F-143 横滑方案）**：
  - 现象：中等宽度（~800–1024px）顶栏导航胶囊挤占右侧用户菜单或被横向滚动裁切下拉菜单；
  - 根因：`Header.vue` 导航分组下拉绝对定位挂在 nav 内部，加 `overflow-x: auto` 会整块裁切下拉，且用户名 `sm:inline` 过早占用 78px；
  - 修法：① `globals.css` 为 `.cinema-topbar` 启用 `container-type: inline-size; container-name: topbar`（严禁 `overflow: hidden/clip`），实现 full（`>1023px`）、compact（`<=1023px` 隐藏箭头、收紧 pill 40px/13px/14px 字、ghost 38px）、icons（`<=819px` 仅图标 + `title` 提示）三档容器查询，并附 `@supports not (container-type: inline-size)` 老浏览器降级块；② `Header.vue` 补齐 `<span class="nav-label">`、`nav-chevron`、`:title`/`:aria-label`、下拉边缘对齐（首项 `left-0`、末项 `right-0`、其余居中），用户名与 chevron 改为 `min-[1120px]:inline`；
  - 怎么验：在 1440 / 1280 / 1106 / 1050 / 1024 / 950 / 900 / 860 / 820 / 800 / 768 / 390px 12 个宽度检查无横向滚动（`scrollWidth === clientWidth`）、头像完整、下拉不被裁、icons 档 `title` 正确。

### 验证基线
- 全量后端 `pytest -q`：**全绿通过（492 collected / 0 failed，基线只增不减）**；
- 三道静态门禁：`ERROR_CATALOG_OK (used=266, catalog=278, missing=0)`、`F823_STATIC_CHECK_OK (app)`、`SWALLOW_BASELINE_OK (baseline=352, current=352, new=0)`；
- Alembic 单一 Head：`20260908_identify_cache`（实测 `upgrade head -> downgrade -> upgrade head` 可逆通过）；
- 前端 `corepack pnpm build`（`gen-types` 326 路径 + `vue-tsc -b` + `vite build`）：零报错零告警通过（`dist` 不入包）。

---

## [v2.21.0] - 2026-11-29（R2-141 错误码补齐与门禁 + R2-136 旁路 302 首播慢深度优化：连接池复用 / 1800s 长缓存 / Single-Flight / STRM 异步预热，纯后端零迁移）

> **交付范围**：严格聚焦 `v2.21` 交付单 2 项纯后端任务（R2-141 错误码门禁、R2-136 旁路 302 首播优化）；**零数据库迁移、零新增表、零新增依赖、零前端改动**（单一 Alembic Head 保持 `20260907_push_subscriptions`，OpenAPI 保持 **323 路径**）。  
> **三条死线不变**：不动 `/dl/`、不改 `.strm` 内容、`DL2_ENABLED=0` 仍一键 503 下线（默认仅支持 189，quark 继续 `501 DL2_DRIVE_NOT_REDIRECTABLE`）。

### 两项变更（问题 / 根因 / 修法 / 影响面）
- **R2-141（P2 · 业务错误码漏登记 + 新增 `check_error_catalog.py` 门禁）**：
  - 问题：线上 `operation_logs` 出现 `module=system, action=unknown_error_code, summary="遇到未登记错误码 media_target_not_found"`，抬高首页「24h 异常」统计；
  - 根因：`app/api/routes/media_targets.py:118 / :149 / :192` 使用了 `media_target_not_found` 与 `media_target_kind_invalid`，未登记在 `app/core/error_catalog.py:_KNOWN_CODES` 中；
  - 修法：① 在 `app/core/error_catalog.py:_KNOWN_CODES` 按字母序补齐 `MEDIA_TARGET_KIND_INVALID`、`MEDIA_TARGET_NOT_FOUND`（配合已有 `_DOMAIN_LABELS` 项 `("MEDIA_TARGET", "媒体库目标")` 自动生成中文文案）；② 新增 AST 门禁脚本 `backend/scripts/check_error_catalog.py`（扫描 `app/**/*.py` 全部 `bad_request|unauthorized|forbidden|not_found|conflict|ApiError` 字面量错误码与 `CATALOG` 比对，输出 `ERROR_CATALOG_OK (used=265, catalog=278, missing=0)`）并接入 `scripts/run_tests.sh`；③ 新增 `backend/tests/test_error_catalog.py`；
  - 影响面：`app/core/error_catalog.py`、`backend/scripts/check_error_catalog.py`、`scripts/run_tests.sh`、`backend/tests/test_error_catalog.py`。
- **R2-136（P1 · 旁路 302 `/dl2/189/` 首播慢优化：连接复用 + 1800s 缓存 + Single-Flight + STRM 异步预热）**：
  - 问题：v2.20.0 实测 `/dl2/189/` 首次访问达 `403 / 407 / 641 ms`（p95 `641 ms`），显著高于 `/dl/` 冷启 `190–210 ms`；
  - 根因：`app/services/dl2_redirect.py:370-395` 的 `_resolve_189_final_cdn_url()` 使用裸 `requests.get()` 每次新建 TCP + TLS 连接（固定 ~146 ms 握手成本 + RTT）；且直链缓存仅 300s、缺少同文件并发去重与 `.strm` 生成后预热；
  - 修法：① 在 `app/services/dl2_redirect.py` 建立模块级 `_HOP_SESSION = requests.Session()`（挂载 `HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)`），`_resolve_189_final_cdn_url()` 全走 `_HOP_SESSION.get(..., stream=True)` 并确保 `finally: resp.close()` 回池；② 最终 CDN 直链缓存升级为 **TTL 1800s + maxsize 4096**，key=`(account_id, clean_path, size)`，遇 403/412 自动驱逐适配器缓存并重解析一次；③ 新增 `_SingleFlight` 同 key 并发去重（同一文件并发 N 路仅触发 1 次上游解析）；④ 新增 `prewarm_dl2_urls_async()` 挂入 `services/dl302_strm.py` 的 `rebuild_dl302_strm()` 与 `sync_dl302_strm()` 写完 `.strm` 之后异步限速预热（并发 2、间隔 200ms、支持 `DL2_PREWARM_ENABLED` 默认 `true` 与 `DL2_PREWARM_LIMIT` 默认 `50`，失败仅 debug 日志）；⑤ 响应头新增 `X-DL2-Resolve-Ms` / `X-DL2-Hop-Ms` 与 `X-DL2-Cache: hit|miss|prewarm`，`/api/dl2/stats` 新增 `by_stage`（`resolve_p50_ms`/`resolve_p95_ms`/`hop_p50_ms`/`hop_p95_ms`）、`resolve_count`、`prewarm_hits`、`prewarm_populated` 与 `warm_hit_ratio`（纯进程内存，绝不落库）；
  - 影响面：`app/core/settings.py`、`app/services/dl2_redirect.py`、`app/api/routes/dl2.py`、`app/services/dl302_strm.py`、`backend/tests/test_v2210_dl2_perf.py`。

### 验证基线
- 全量后端 `pytest -q`：**全绿通过（0 failed）**，含新增 `test_error_catalog.py` 与 `test_v2210_dl2_perf.py`（并同步修正历史用例 `test_r2_26_sync_netdisk_browse_rejects_disabled_account` 适配 `v2.20` `shareurl` 契约）；
- 三道静态门禁：`F823_STATIC_CHECK_OK (app)`、`ERROR_CATALOG_OK (used=265, catalog=278, missing=0)`、`SWALLOW_BASELINE_OK (baseline=352, current=352, new=0)`；
- 前端零改动，OpenAPI 保持 **323 路径**。

---

## [v2.20.0] - 2026-11-29（夸克可靠性 Q1~Q6 + S1 冷启动优化 R2-136 + API/重整/统计 4 项修复 + 日志右侧抽屉与文档目录可滚，零迁移/零新依赖）

> **交付范围**：按 5 个阶段（A ~ E）一次性落地 `v2.20.0` 交付单全部 12 项代码改动（含 Q1–Q6、R2-131/136/137/138/139、F-140/F-141）；**零数据库迁移、零新增表、零新增依赖**（单一 Alembic Head 保持 `20260907_push_subscriptions`，OpenAPI 路径数更新为 **323**，新增 `GET /api/dl2/health` 预热探针）。  
> **Q7 架构边界确认**：实测夸克 CDN 直链绑定登录会话（裸链 412），夸克不适合做纯 302 重定向，继续由 `/dl/quark/`（内置 `dl302` 服务端代理）承担；`/dl2/` 仅覆盖真 302 驱动（当前：天翼 `189`）。

### 阶段 A：夸克请求可靠性与错误码体系（Q1 / Q2 / Q4 / Q6）
- **Q1（P2 · 夸克请求无重试且异常伪装成 `request error`）**：
  - 现象：`QuarkAdapter._send_request()` 网络超时或连接波动时无重试，并吞掉异常伪造 `HTTP 500 {"code": 1, "message": "request error"}`；
  - 根因：`extensions/adapters/quark_adapter.py:695-707` 直接 `except Exception` 构造 `fake_response`；
  - 修法：引入 3 次指数退避重试（`0.5s / 1.0s / 2.0s`），覆盖 `requests.RequestException`、HTTP `429/5xx` 与风控业务码 `410013`；确定性错误（`410031` / `31001` / `410048` / `410001` / `410004`）不重试；退避耗尽后原样抛出真实异常（如 `Timeout`），彻底移除伪造 `request error`；
  - 验收：`pytest tests/test_v2200_fixes.py -k "q1"`（断网 mock `ls_dir` 经 3 次退避后直接抛 `requests.Timeout`；`410031` 仅请求 1 次；`410013` 自动退避重试成功）。
- **Q6（P2 · 夸克 TV token 长任务中途 401 不自动续期）**：
  - 现象：TV 扫码凭据仅在 `init()` 换一次 token，长任务中途过期返回 401 直接失败；
  - 根因：`extensions/adapters/quark_adapter.py:_send_request()` 与 `init()` 未保存/续期 `access_token`；
  - 修法：`init()` 保存 `self.access_token`；`_send_request()` 命中 HTTP `401` 或 TV 鉴权错误码且存在 TV 凭据时，自动调用一次 `_tv_exchange_token(is_refresh=True)` 更新 `access_token`/`refresh_token` 并重放原请求一次；若第二次仍 401 则置 `last_init_error="TV 令牌已失效，请重新扫码"` 抛出，绝不死循环；
  - 验收：`pytest tests/test_v2200_fixes.py -k q6`。
- **Q4（P3 · 夸克 HTTP 超时写死 15s）**：
  - 现象：`ls_dir` 大目录与 `query_task` 轮询固定 15s 易误超时且无法调参；
  - 根因：`extensions/adapters/quark_adapter.py:698` 硬编码 `timeout=15`；
  - 修法：在 `core/settings.py` 新增 `QUARK_HTTP_TIMEOUT`（默认 `15`）与 `QUARK_HTTP_TIMEOUT_LS`（默认 `30`）；`ls_dir` 与 `query_task` 走 `long_op=True`（30s），其余走 15s；请求日志固定输出 `timeout=<值>`；
  - 验收：`pytest tests/test_v2200_fixes.py -k q4`（设 `QUARK_HTTP_TIMEOUT_LS=5` 后日志打印 `timeout=5`）。
- **Q2（P3 · 夸克业务码未翻译中文）**：
  - 现象：上游英文/裸数字业务码透出到任务日志，无法直观排障；
  - 根因：`extensions/adapters/quark_adapter.py:_clean_message()` 未建业务码映射表；
  - 修法：新增 `QUARK_ERROR_CODE_MAP` 映射 `410004`（文件已存在，转存遇此码静默按成功处理）、`410031`（分享已取消或过期）、`410048`（文件名含非法字符，附带原名）、`31001`（空间不足）、`410013`（触发风控，请稍后重试）、`410001`（参数错误），其余未映射非 0 业务码保留上游文案并追加 `quark_code=<code>`；
  - 验收：`pytest tests/test_v2200_fixes.py -k q2`。

### 阶段 B：空间/配额降级与风控文件感知（Q3 / Q5）
- **Q3（P3 · 转存前未校验剩余空间 & 命中 31001 未优雅降级）**：
  - 现象：账号空间不足仍直接开跑，或中途命中 `31001` 整任务失败丢失已转进度；
  - 根因：`services/task_transfer_plan.py` 缺少容量前置校验，`extensions/runtime/drama_executor.py` 遇 `31001` 直接抛错中断；
  - 修法：① 预演阶段按 `transfer_bytes * 1.05 > remaining_bytes` 前置拦截，返回 `ok: false, reason: "insufficient_space"` 与「剩余 X、本次需要 Y（含 5% 余量）」；② 执行阶段任一批次命中 `31001` 或配额错误不再重试，保留已转存文件，任务置 `status="partial"`、`reason="quota_exhausted"` 并正常列出 `missing_episodes`；不做脆弱的每日转存次数猜测；
  - 验收：`pytest tests/test_v2200_fixes.py -k q3`。
- **Q5（P3 · `ls_dir` 请求了 `fetch_risk_file_name=1` 却未解析使用）**：
  - 现象：响应中 `risk_file_name` 被丢弃，用户无从得知有风控文件被跳过；
  - 根因：`extensions/adapters/quark_adapter.py:905` 未解析 `risk_file_name`，预演与执行链路也未汇总；
  - 修法：`ls_dir` 与 `get_detail` 兼容解析字符串/列表格式的 `risk_file_name` 并挂载 `data["risk_file_count"]`；预演与执行命中 `> 0` 时在 `reason`/摘要追加「风控文件 N 个已跳过」，并写入 `module="monitor_organize", status="partial"` 的 `operation_log`；
  - 验收：`pytest tests/test_v2200_fixes.py -k q5`。

### 阶段 C：API 契约、库内重整与统计修复（R2-139 / R2-131 / R2-137 / R2-138）
- **R2-139（P2 · `POST /api/credentials/cleanup-legacy` 的 `dry_run: true` 仍真改库）**：
  - 现象：传 `{"dry_run": true}` 仍直接改写 `drive_accounts.config_json` 并落库；
  - 根因：`api/routes/credentials.py:59-79` 与 `services/credentials_health.py:342` 未接收 `dry_run` 参数；
  - 修法：新增 `CredentialCleanupLegacyIn(dry_run: bool = False)`，当 `dry_run=True` 时只读统计拟清理账号与字段、不修改 ORM 对象且不写库不落审计；
  - 验收：`pytest tests/test_v2200_fixes.py -k r2139`（`dry_run: true` 前后 `config_json` 字节不变）。
- **R2-131（P3 · `library-repair/apply` 的 `dry_run` 报 `planned: 0` / 未区分 `unchanged`）**：
  - 现象：`action == "same"` 条目混入 `skipped`，缺少 `unchanged` 统计且 `dry_run` 越界/冲突计数与契约不一致；
  - 根因：`services/library_repair/service.py:695-767` 未单独统计 `unchanged`；
  - 修法：新增 `unchanged` 计数（`action == "same"`），`dry_run=True` 明确返回 `planned`（可执行 move/rename/merge 条数）、`unchanged`、`skipped`（真正因 invalid/越界/冲突跳过条数）、`failed`、`conflicts`；真跑语义不变；
  - 验收：`pytest tests/test_v2200_fixes.py -k r2131`。
- **R2-137（P3 · `POST /api/sync-tasks/netdisk/browse` 无 `shareurl` 时恒返回空）**：
  - 现象：仅传 `dir_path` + `account_name` 时返回空列表，易与账号目录浏览混淆；
  - 根因：`api/routes/sync_tasks.py:417` 未校验 `shareurl` 必填；
  - 修法：无 `shareurl` 时直接返回 **400 `SYNC_BROWSE_REQUIRES_SHARE`**（指引改用 `GET /api/drive-accounts/{id}/files?path=`）并登记至 `core/error_catalog.py`；同步将前端同步任务创建页 `CreateSyncSheet.vue` 的网盘目录选择器切换至 `GET /api/drive-accounts/{id}/files`；
  - 验收：`pytest tests/test_v2200_fixes.py -k r2137`。
- **R2-138（P3 · `/api/dl2/stats` 的 `p50_ms` 恒 0）**：
  - 现象：统计接口 `p50_ms` 常年显示 `0.0`；
  - 根因：`api/routes/dl2.py:81` 用 `int(round(...))` 将亚毫秒缓存命中截断为 `0`，且 `services/dl2_redirect.py` 将 501/400 等瞬时错误响应也混入延迟样本；
  - 修法：改为保留最近 200 条成功重定向浮点延迟样本（环形队列），`p50_ms` / `p95_ms` 共享同一份样本；样本 `= 0` 返回 `null`、样本 `< 2` 取该样本本身；
  - 验收：`pytest tests/test_v2200_fixes.py -k r2138`。

### 阶段 D：S1 旁路 302 冷启动优化（R2-136）
- **R2-136（P2 · S1 天翼 189 冷启动比 `/dl/` 慢 80%）**：
  - 现象：首次冷请求每次重建 189 适配器并重新登录，且返回的是 189 中转地址多一跳重定向；
  - 根因：`services/dl2_redirect.py:_resolve_189_link()` 未缓存适配器实例、未预解析二跳最终 CDN `Location`，且默认 TTL 仅 60s；
  - 修法：三项同步落地：① `_resolve_189_final_cdn_url()` 对换得的 URL 发一次非跟随 `GET(stream=True, timeout=5)` 提取最终 CDN `Location` 返回（失败安全退回原 URL）；② 新增进程内 `_AdapterTTLCache(maxsize=8, ttl=300)` 按 `account_id` 缓存 189 适配器实例，`init` 失败或命中 401/会话失效自动驱逐；③ `DL2_CACHE_TTL` 默认由 `60` 提升至 **`300`**，并新增 `GET /api/dl2/health` 预热受支持网盘的适配器缓存；
  - 验收：`pytest tests/test_v2200_fixes.py -k r2136` + NAS 侧 `audit/04-dl2-ab.py --drives 189 --limit 20`。

### 阶段 E：纯前端交互改进（F-140 / F-141）
- **F-140（P3 · 运行日志明细改为右侧抽屉）**：
  - 现象：`OperationLogsPage.vue` 点击「查看」后明细渲染在列表最底部，需长距离滚动查看；
  - 根因：`frontend/src/pages/OperationLogsPage.vue:805-819` 采用页底内联卡片布局；
  - 修法：改为 `Teleport to="body"` 右侧滑出抽屉（`max-w-2xl`、遮罩点击与 `ESC` 关闭、打开时锁 body 滚动、内部独立滚动、高亮当前选中行、支持整行点击打开、顶栏「上一条/下一条」快速切换与「一键复制 JSON」）；
  - 验收：`pnpm build` 通过 + 页面点击任意日志行右侧滑出抽屉、ESC/遮罩关闭正常。
- **F-141（P3 · 说明文档页左列目录超出视口无法滚动）**：
  - 现象：目录项较多时，左列 `sticky` 目录被视口截断无法独立滚动；
  - 根因：`frontend/src/pages/DocsPage.vue:269` 缺少高度约束与独立滚动类；
  - 修法：在 `DocsPage.vue:269` 追加 `lg:max-h-[calc(100dvh-9rem)] lg:overflow-y-auto lg:overscroll-contain`；
  - 验收：`pnpm build` 通过 + 桌面端左侧目录可独立滚到底且不带动右侧正文滚动穿透。

### 验证基线
- 定向回归（`test_v2200_fixes.py` / `test_v2190_fixes.py` / `test_episode_dedup.py` / `test_v2180_features.py` / `test_v2181_selfcheck_fixes.py`）：**74 passed / 0 failed**；
- 静态门禁：`check_static_f823.py app` 通过；`check_swallow.py --baseline` 通过且静默异常总数由 `353` 收紧至 **`352`（`new=0`）**；
- 前端生产构建：`gen-types`（323 paths）+ `vue-tsc -b` + `vite build` 零报错。

---

## [v2.19.1] - 2026-11-29（v2.19.0 实测 4 条补丁 + 需求-032 S1 修订二收口：天翼真 302 修复 / 夸克 501 分流 / savepath 历史真清空 / 备份历史 include_secrets 自动收敛，零迁移/零新表）

> **交付范围**：针对 `v2.19.0` 实测反馈的 4 条缺陷（R2-133 / R2-134 / R2-129 / R2-135）与需求-032 修订二（「只做真正的 302 驱动」）做精准收口；**零数据库迁移、零新增表、零新增依赖**（单一 Alembic Head 保持 `20260907_push_subscriptions`，OpenAPI 保持 **322 路径**）。  
> **物理隔离不变**：`/dl/`、`dl302` 与 `.strm` 生成链路一字未动，`DL2_ENABLED=0` 仍可一键 503 下线。

### 四条实测补丁（现象 / 根因行号 / 修法 / 自测方式）
- **R2-133（P1 · S1 天翼 189 分支恒 502 `detail:"success"`）**：
  - 现象：`/dl2/189/<path>` 恒返回 `502 DL2_UPSTREAM_FAILED` 且 `detail="success"`，同文件走 `/dl/189/` 正常 302；
  - 根因：① `extensions/adapters/cloud189_adapter.py:2866` 写成了 `if int(listed.get("code", 1) or 1) != 0:`，在 `code=0` 时 `0 or 1 == 1` 恒判失败并抛出 `listed["message"]`（`"success"`）；② `cloud189_adapter.py:2741 / 2819 / 2913` 使用 `if j.get("errorCode") or ...`，当接口返回字符串 `"0"` 时被当成真值误判失败；③ `services/dl2_redirect.py:_resolve_189_link()` 未完整遍历全部 `_candidate_drive_paths()` 且未透出异常类型名；
  - 修法：① 在 `cloud189_adapter.py` 新增 `_has_api_error()` 统一按 `str(x) not in ("", "0")` 判定 `errorCode`/`res_code`，修复 `ls_dir` 返回 `code` 判 0 逻辑，抽出 `get_download_url_by_fid()` 并在 `resolve_download_by_path()` 补齐返回 `fid`；② `dl2_redirect.py:_resolve_189_link()` 优先只读复用 `lsdir` 缓存 `fid` 快速换链（失败降级遍历），并完整遍历全部 `_candidate_drive_paths()` 后再汇总定 404/502；③ 异常 `detail` 透出 `type(exc).__name__: 原文`（同时保留 URL 脱敏）；
  - 自测：`pytest tests/test_v2190_fixes.py -k "r2133 or dl2"`，实测 `GET /dl2/189/<path>` 返回 307 + `Range: bytes=0-1023` 跟随后 206 + MKV/MP4 魔数校验通过。
- **R2-134（P1 · 需求-032 修订二：S1 仅保留真 302 驱动，夸克直接返 501）**：
  - 现象：实测夸克 CDN 直链绑定登录会话，客户端带 4 种 UA + Referer 请求 307 裸链一律 412，dl302 对夸克实为带 Cookie 的服务端代理；
  - 根因：夸克平台直链不可移植，属于平台限制而非实现缺陷；
  - 修法：① `services/dl2_redirect.py` 将 `DL2_SUPPORTED` 收紧为 `{"189": "cloud189"}`，移除 `_resolve_quark_link()` / `_extract_quark_download_url()` 死代码；新增 `DL2_NON_REDIRECTABLE = {"quark": ...}` 与 `Dl2DriveNotRedirectableError`（HTTP 501 `DL2_DRIVE_NOT_REDIRECTABLE`，`message` 说明夸克直链绑定会话无法 302、`hint` 明确指回 `/dl/quark/`，与未实现驱动 `501 DL2_DRIVE_UNSUPPORTED` 清晰区分），并在 `core/error_catalog.py` 登记；② `GET /api/dl2/stats` 新增 `supported_drives: ["189"]` 与 `non_redirectable: ["quark"]`；③ `audit/04-dl2-ab.py` 新增 `--drives`（默认 `189`），`quark` 行标注 `SKIP(not_redirectable)` 不计入失败，按修订二判据校核 189 成功率 100% 且 `/dl2/189` p95 不高于 `/dl/189` p95；
  - 自测：`pytest tests/test_v2190_fixes.py -k dl2`，以及 `python3 audit/04-dl2-ab.py --base http://127.0.0.1:5116 --strm-dir /vol2/1000/Media/strm/cloudautostrm --drives 189 --limit 20`。
- **R2-129（P2 · 改 `savepath` 后重跑仍报「无可转存文件」且未建新目录）**：
  - 现象：建任务 `savepath=/转存目录/r129a` 首跑落地后，`PATCH {"savepath":"/转存目录/r129b"}` 再 `run` 报 success 但 `tree_summary="无可转存文件"` 且 `/转存目录/r129b` 未创建（同刻 `plan-transfer` 仍报 11 个）；
  - 根因：`services/tasks.py:328-335` 仅清理了 `addition_json["transferred_history"]`，漏清了真正存储已转存历史的数据库列 `Task.transferred_history_json`（`models/task.py:35`），导致重跑时被 `_is_history_transferred()` 全部跳过；同时 `library_episode_dedup.py:483` 读取 `DriveAccountLsdirCache` 时未排除 `/转存目录` 暂存路径；
  - 修法：① `services/tasks.py:update_task()` 在 `savepath` 变更时将 `task.transferred_history_json = None`（同时清旧 `addition` 残渣与 `TaskSavepathSnapshot`）；② `services/library_episode_dedup.py` 收集 `DriveAccountLsdirCache` 时调用 `dl302_strm.is_staging_path(fp)` 排除 `/转存目录` 等暂存目录；③ `extensions/runtime/drama_executor.py` 执行前全清 `adapter.savepath_fid`（保留 `"/"`），且 `tree.size() <= 1` 且 `plan` 非空时文案统一为「落点目录不可写/未创建」；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2129`。
- **R2-135（P3 · `include_secrets` 默认改 `false` 未覆盖历史记录）**：
  - 现象：升级后 `GET /api/backup/schedule` 仍返回 `include_secrets: true`（`v2.18.x` 历史 `SystemConfig(backup_schedule)` 行保留旧默认值）；
  - 根因：`services/backup_scheduler.py:load_backup_schedule_config()` 直接使用历史 JSON 中的 `include_secrets: true` 覆盖了新默认值；
  - 修法：在 `services/backup_scheduler.py` 新增无 schema 一次性收敛函数 `migrate_legacy_backup_schedule_secrets()`（在 `main.py` 启动生命周期与 `GET /api/backup/schedule` 自动执行），将未显式标记 `_include_secrets_explicit` 的历史 `include_secrets: true` 自动收敛为 `false` 并输出 warning 日志；用户后续通过 `PUT /api/backup/schedule` 显式勾选 `true` 的保留其设置并在读取时持续打 warning 提醒；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2135`，以及升级后查询 `GET /api/backup/schedule` 确认 `include_secrets == false`。

---

## [v2.19.0] - 2026-11-29（25 条全阶段闭环发版：判重/真移动/缓存差集回收/多同步根目录/天翼契约/旁路 302 S1/凭据硬化，零迁移/零新表）

> **交付范围**：按 7 个阶段（A ~ G）一次完成 `v2.19.0` 全部 **25 条**修复、小功能、凭据硬化与需求-032 S1 旁路 302 通道；**零数据库迁移、零新增表、零新增依赖**（单一 Alembic Head 保持 `20260907_push_subscriptions`，`lsdir_cache_path` 直接存进既有 JSON 字段 `drive_accounts.config_json`）。  
> **OpenAPI 路由数**：**322 路径**（新增 `POST /api/drive-accounts/lsdir-cache/refresh`、`GET /api/dl2/stats`、`POST /api/credentials/cleanup-legacy`；根路径旁路路由 `GET|HEAD /dl2/{drive}/{path:path}` 不侵入 `/api` 与 `/dl/`）。  
> **新增可选环境变量**：`DL2_ENABLED`（默认 `true`，设 `0` 立即 503 `DL2_DISABLED`）、`DL2_CACHE_TTL`（默认 `60` 秒）、`DL2_TIMEOUT`（默认 `15` 秒）；`BACKUP_INCLUDE_SECRETS` 默认值由 `true` 收紧为 **`false`**。

### 阶段 A：判重与转存过滤（R2-106 / R2-125 / R2-108）
- **R2-106（全角括号分片判重）**：
  - 现象：`第4期（上）`、`第4期（上篇）` 与库内 `S01E04.上` 不相等导致重复转存；
  - 根因：`services/library_episode_dedup.py:_PART_RE` 边界字符类与 `MonitorFileRecord` 查表列名不匹配（原代码误查不存在的 `target_path`/`title`/`season`/`episode` 被 `except` 吞掉）；
  - 修法：补齐 `_PART_RE` 全角/半角括号与 `篇|部` 边界，并修复 `collect_library_existing_episodes()` 改为读取 `MonitorFileRecord` 真实列 `dest_path` / `identified_json` / `size`；
  - 自测：`pytest tests/test_episode_dedup.py tests/test_v2190_fixes.py -k r2106`，以及 `POST /api/tasks/3/plan-transfer`。
- **R2-125（电影三级退化判重）**：
  - 现象：电影已入库（如沙丘 2 `.nfo` 含 `<tmdbid>693134</tmdbid>`），预演与运行仍判为库内 0 拟转存全片；
  - 根因：`services/library_episode_dedup.py:extract_episode_signature()` 与 `should_skip_by_episode_dedup()` 仅处理含集号/期号的剧集，电影返回空签名 `()`；
  - 修法：在 `library_episode_dedup.py` 实现电影三级退化判重（T1 本地 STRM 目录 `.nfo` `<tmdbid>` 与整理台账 `tmdb_id` → T2 双语标题+年份 → T3 文件体积 ±1% 且带同语种异名防误杀守卫），`task_transfer_plan.py`（预演）与 `task_executor.py` / `drama_executor.py`（执行）共用同一实现；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2125`，以及 `POST /api/tasks/1/plan-transfer` 验证 `skipped_library_count>=1, transfer_count=0`。
- **R2-108（转存媒体扩展名白名单过滤）**：
  - 现象：分享根无媒体文件触发自动递归时将 `.zip`/`.md`/说明图等非媒体文件一并转存；
  - 根因：`library_episode_dedup.py:is_transfer_junk()` 原采用黑名单而非媒体白名单；
  - 修法：改为视频 + 字幕扩展名白名单（`_VIDEO_EXTS | _SUBTITLE_EXTS`），压缩包（未开 `allow_archives`）、文档、图片及无扩展名说明文件（如 `README`）一律在预演与根/子目录递归转存中记 `skipped_junk` 并跳过；
  - 自测：`pytest tests/test_v2151_fixes.py tests/test_v2190_fixes.py -k r2108`。

### 阶段 B：移动能力与能力位（R2-128）
- **R2-128（基类假成功根除 + 天翼真实 MOVE + 能力位守门）**：
  - 现象：天翼整理任务 `apply` 报 `success` 但目标目录为空、文件仅在原目录改名；所有未实现 `move_files` 的驱动（123/百度/迅雷/光鸭/移动）均谎报成功；
  - 根因：`extensions/adapters/base_adapter.py:436-445` 默认 `move_files()` 直接返回 `{"code": 0, "message": "success"}`，且 `cloud189_adapter.py` 未覆写；
  - 修法：① `BaseCloudDriveAdapter` 新增 `supports_move: bool = False`，默认 `move_files()` 改为抛 `NotImplementedError`；`QuarkAdapter` / `Cloud115Adapter` / `UCAdapter` / `AliyunAdapter` / `Cloud189Adapter` / `LocalAdapter` 显式置 `supports_move = True`，其余驱动保持 `False`；② `Cloud189Adapter.move_files()` 复用 `_open_batch_create_task("MOVE", task_infos, target_folder_id=...)` + `_open_batch_check_task()` 轮询 `taskStatus==4`，失败兜底单文件 `POST /api/open/file/moveFile.action`；③ `applier.py` 在 `rename` 之前先校验 `supports_move` 并捕获 `NotImplementedError` 落 `status="unsupported"`（提示「该网盘不支持移动，请改用转存直落」）；④ `monitor_organize.py` 在 `POST/PATCH /tasks` 创建或修改 `action_type="move"` 任务时直接拦截不支持移动的驱动返回 400 `DRIVE_MOVE_UNSUPPORTED`；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2128`；线上用 123/百度建整理任务应被拒，用天翼真移动核对源空目标有文件。

### 阶段 C：缓存差集回收 + 每账号多同步根目录（R2-130 / F-110）
- **R2-130（定向扫描差集回收 + STRM 孤儿真实收敛）**：
  - 现象：云盘删除目录后 `drive_account_lsdir_cache` 残留多行，`strm sync --prune` 报 `pruned=0` 且磁盘留死链 `.strm`；
  - 根因：`drive_account_lsdir_cache.py:upsert_drive_account_lsdir_items` 仅比对直接子项，对缺失目录行的孤儿后代或空父目录后代未清理；`dl302_strm.py:run_strm_sync` 在独立 Session 刷新缓存后未调用 `db.expire_all()` 且全量 prune 未合并磁盘脱管 `.strm`；
  - 修法：升级 `upsert_drive_account_lsdir_items()` 按扫描父目录的第一级子路径做全子树差集回收（含空目录后代清理），新增 `POST /api/drive-accounts/lsdir-cache/refresh` 支持按 `paths` 定向刷新；`run_strm_sync()` 刷新全根目录后执行 `db.expire_all()` 且全量 `prune_orphans=True` 合并磁盘实际 `.strm` 清单彻底清理死链；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2130`；删云盘测试目录后调用 `/api/drive-accounts/lsdir-cache/refresh` 与 `/api/dl302/strm/sync`（`prune_orphans=true, refresh_first=true`）核对 `pruned >= 2`。
- **F-110（每账号多同步根目录，零迁移）**：
  - 现象：单账号仅支持单一 `lsdir_cache_path`，无法同时纳入 `/媒体库` 与 `/转存目录`；
  - 根因：`dl302_settings.py:extract_dl302_cache_base_path()` 仅取单值，前端为单行输入；
  - 修法：零迁移复用 `config_json`，新增 `extract_dl302_cache_base_paths()` 与 `validate_non_overlapping_sync_roots()` 支持数组/换行/逗号多值；严格落地 3 条死线：① 父子重叠根目录直接拒绝 400 `DRIVE_SYNC_ROOTS_OVERLAP`；② `dl302_strm.py` 新增 `include_staging=False` 开关默认排除 `/转存目录` 等暂存目录不生成 `.strm`；③ 根目录变更或清空时触发该账号缓存全量清空重建；前端 `DriveAccountSheet.vue` 将根目录字段改为多行输入并保存为数组；
  - 自测：`pytest tests/test_v2190_fixes.py -k f110`；多根配置后核对暂存目录不生成 `.strm`、清空根目录后缓存归零。

### 阶段 D：转存/天翼契约（R2-126 / R2-129）
- **R2-126（分享预览独立 `passcode`/`pwd` 字段）**：
  - 现象：单独传 `passcode` 调用 `/api/tasks/share/preview` 被 Pydantic 丢弃导致天翼报「提取码不能为空」；
  - 根因：`schemas/task_browse.py:SharePreviewIn` 未定义 `passcode`/`pwd`；
  - 修法：`SharePreviewIn` 新增 `passcode` / `pwd`，`tasks.py:_merge_shareurl_passcode()` 自动去重拼接 `?pwd=`/`&pwd=` 并透传至 `get_stoken()`；前端 `SharePreviewDialog.vue` 新增访问码输入框；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2126`；传 `{shareurl, passcode}` 预览带码天翼分享返回 200。
- **R2-129（`PATCH savepath` 后 `run` 重解析落点）**：
  - 现象：修改任务 `savepath` 后 `run` 报「无可转存文件」而 `plan-transfer` 仍报可转存；
  - 根因：`services/tasks.py:update_task()` 未清理旧目录的 `transferred_history` 与 `TaskSavepathSnapshot`，且 `DramaExecutor.execute()` 复用适配器残留 `savepath_fid`、空树时文案未区分 `plan` 非空；
  - 修法：`savepath` 变更时清理 `transferred_history` 与快照；`DramaExecutor.execute()` 执行前清除对应 `savepath_fid` 缓存并实时解析；空树且 `plan` 非空时输出「落点已存在或解析失败，请检查 savepath」；
  - 自测：`pytest tests/test_v2190_fixes.py -k r2129`。

### 阶段 E：状态口径、默认值与文案（13 条：R2-112 / F-086 / F-093 / R2-118 ~ R2-124 / R2-127 / R2-131 / R2-132）
- **R2-112 / F-086**：确认电影 `Released` 完结判定（`tasks.py:_derive_is_ended`）与 `post_actions` 默认 `["strm", "nfo"]`（`schemas/monitor_organize.py:158`）全链生效。
- **F-093**：`notifications/sender.py` 新增 `find_unknown_template_vars()` 告警未知变量并安全回退，`PUT /api/notifications/templates` 显式返回 `warnings` 列表。
- **R2-118**：`scripts/check_static_f823.py` 新增 `--f823-only` 参数，`selfcheck/checks.py:check_static_f823()` 仅输出 `F823_STATIC_CHECK_OK`，不再与 `SWALLOW_BASELINE_OK` 互串。
- **R2-119**：`monitor_organize/runner.py` 与 `OrganizePlanStatsOut` 在保留 `unmatched` 基础上补齐 `tmdb_unmatched` 与 `unmatched_label="TMDB 未匹配"`。
- **R2-120**：`adapter_factory.py` / `account_manager.py` 新增 `get_last_init_error()`，`task_executor.py` 与 `task_transfer_plan.py` 适配器不可用时透传具体 `last_init_error`。
- **R2-121**：`drama_share_autoupdate.py` 为零链接首次搜源增加绝对质量下限（拦截 `<200 MiB` 或单文件虚标高集号占位源）与覆盖率优先排序，全集高容量源不再输给残缺 2 文件源。
- **R2-122**：`core/error_catalog.py` 全量登记所有业务错误码（含 `DRIVE_MOVE_UNSUPPORTED` / `DRIVE_SYNC_ROOTS_OVERLAP` / `DL302_CAS_INVALID_ARGUMENT` / `INVALID_MEDIA_TYPE` 及 6 个 `DL2_*` 码），全仓 0 个未登记错误码。
- **R2-123**：`HomePage.vue` 首页「24h 异常」徽章支持点击直接下钻 `/logs?status=failed&hours=24`。
- **R2-124**：`TaskCard.vue` 为任务卡全部 8 个操作按钮补充简短中文文字标签（搜源/预演/运行/暂停/克隆/模板/编辑/删除），手机端清晰可辨。
- **R2-127**：`cloud189_adapter.py:get_stoken()` 区分失效/无权限分享与缺提取码，失效链接统一返回 404「分享已失效或无权限」。
- **R2-131**：`library_repair/service.py` 在 `dry_run=True` 时单列 `planned` 计数与记录，不再把可执行项全计入 `skipped`。
- **R2-132**：`drama_executor.py` 对确定性分享失效/提取码错立即熔断不退避重试，并在子目录递归中接入单次执行截止预算与连错 10 次熔断，确保 `run` 不挂起且必落 `TaskExecution` 失败记录。

### 阶段 F：需求-032 S1 旁路 302 通道（第 25 条）
- **完全物理隔离**：新增 `services/dl2_redirect.py`、`api/routes/dl2.py`、`audit/04-dl2-ab.py`，在 `main.py` 挂载根路径 `GET|HEAD /dl2/{drive}/{path:path}`、在 `api_router` 挂载 `GET /api/dl2/stats`，在 Nginx `default` 仅新增 `location ^~ /dl2/` 转发至 `127.0.0.1:8000`；现有 `location ^~ /dl/` 与 `.strm` 生成链路一字未改。
- **严格契约与零持久化**：S1 仅支持 `quark` / `189` 返回 307 + CDN `Location` + `X-DL2-{Drive,Fid,Cache,Elapsed-Ms,Account}`（中文账号名自动 Latin-1 安全编码防头异常），其余驱动返回 501 `DL2_DRIVE_UNSUPPORTED`，路径穿越返回 400 `DL2_INVALID_PATH`，不存在/目录返回 404 `DL2_PATH_NOT_FOUND`，`DL2_ENABLED=0` 立即返回 503 `DL2_DISABLED`；进程内 `TTLCache(maxsize=2048, ttl=60s)` 与内存统计不建表不落盘。
- **自测**：`pytest tests/test_v2190_fixes.py -k stage_f`；NAS 侧运行 `python3 audit/04-dl2-ab.py --base http://127.0.0.1:5116 --strm-dir <strm目录> --limit 20`。

### 阶段 G：凭据硬化（第 22 / 23 / 24 条）
- **第 22 条（600/700 权限与 `umask 077`）**：新增 `docker-entrypoint.sh`（设 `umask 077` 并将 `data/`、`data/backups/` 收紧为 `700`，`app.db`/`dl302.db`/`secrets.json`/`backups/*.zip` 收紧为 `600` 后 `exec supervisord`），更新 `Dockerfile` 使用该入口，并在 `backup_restore.py` 中对新建备份目录/压缩包自动落 `700`/`600` 权限。
- **第 23 条（备份默认不含凭据）**：`settings.backup_include_secrets`、`BackupCreateIn.include_secrets`、`backup_scheduler.py` 及 `create_backup_snapshot()` 默认全部改为 `False`；`include_secrets=False` 时不打 `secrets.json`，并对备份临时 SQLite 副本执行脱敏与 `VACUUM`（清除 `drive_accounts.cookie`、敏感配置键、`media_targets.token` 与通知密钥，保留根目录等非密配置以便恢复整理/STRM）。
- **第 24 条（清理 `config_json` 历史明文与掩码残渣）**：新增 `sanitize_drive_config_legacy_secrets()` 与 `POST /api/credentials/cleanup-legacy`，登录刷新拿到有效 token 后自动清空残留明文 `password` 及 `xxxx****yyyy` 掩码残渣，一次性清理动作完整落库 `operation_logs`。

### 验证基线
- **四道门禁全绿**：
  - 独立临时 `APP_DATA_DIR` + `alembic upgrade head`（单一 Head `20260907_push_subscriptions`）+ 全量 `pytest -q`：**461 passed / 8 skipped / 0 failed**（含新增 `tests/test_v2190_fixes.py` 9 项全阶段验收）；
  - `python scripts/check_static_f823.py app`：`F823_STATIC_CHECK_OK`；
  - `python scripts/check_swallow.py --baseline`：`SWALLOW_BASELINE_OK (baseline=353, current=353, new=0)`（基线由 358 进一步收紧至 353）；
  - `corepack pnpm build`（`gen-types` 322 路径 + `vue-tsc -b` + `vite build`）：0 错误通过。

---

## [v2.18.1] - 2026-11-29（T5 一键自检四处缺陷 + 时区语义补丁：R2-113 ~ R2-117，零迁移/零新表）

> **交付范围**：本版为 `v2.18.0` 线上验收修复补丁，**零数据库迁移、零新增表**（保持单一 Alembic Head `20260907_push_subscriptions`），仅将 `httpx==0.28.1` 从测试依赖提升为运行依赖，使 `POST /api/selfcheck/run` 能端到端跑完全部 9 项检查并输出自洽结论。

### 依赖变动与接口说明
- **运行依赖调整**：`httpx==0.28.1` 由 `backend/requirements-dev.txt` 提升至 `backend/requirements.txt`（运行镜像内建 `TestClient` 依赖，镜像体积增量约 1.5 MB），移除 `requirements-dev.txt` 重复声明。
- **OpenAPI 路由数**：保持 **319 路径**不变；无新增/破坏性接口变更。

### 缺陷修复明细（R2-113 ~ R2-117）
- **R2-113（P1，自检三方对账崩在 5/9）**：修复 `selfcheck/checks.py` `check_data_three_way_reconcile()` 向 `build_three_way_reconcile()` 误传不存在的 `include_drive_scan` 关键字参数导致的崩溃；保留 `build_three_way_reconcile` 既有签名不变，自检统一走同步快速路径（`sample_limit=200`），当 `include_drive_scan=True` 时仅合并最近一次实时扫描缓存（`get_latest_drive_scan_report()`），绝不在自检中触发实时网盘列举，并在 `evidence` 与 Markdown 报告中显式标注 `drive_scan_source`（`cached` / `skipped_no_cache` / `not_requested`）；同步修复 `check_data_library_health` 计数读取与 `check_resources_db_integrity` 计数 SQL 语法缺陷，并更新前端 `SelfcheckCard.vue` 复选框文案。
- **R2-114（P1，全量接口 GET 冒烟缺少 `httpx`）**：将 `httpx==0.28.1` 提升至生产运行依赖；`api.openapi_get_smoke` `evidence` 明确暴露 `tested` / `skipped` / `server_errors` 字段；并顺带修复端到端冒烟实测暴露的 3 处隐藏 5xx/502 边界（`checks.py` 冒烟虚拟用户补 `email="selfcheck@local"` 修复 `/api/auth/me` 500、`media_discovery.py` 非法 `media_type` 改抛 400 `INVALID_MEDIA_TYPE` 而非 500、`dl302_cas.py` 将 gRPC `NOT_FOUND` 映射为 404 `DL302_CAS_TASK_NOT_FOUND` 并消除 3 处静默 `except`）。
- **R2-115（P3，自检异常中断时状态与结论自相矛盾）**：`selfcheck/runner.py` 异常分支补记 `runner.error`（`status="fail"`）检查项并统一重算 `summary`（保证 `summary.fail >= 1`）与 `recommendations`，`progress.stage` 标记为 `aborted`（区别于完整跑完的 `done`）并保留实际 `done/total`；`render_selfcheck_markdown()` 在 `status != "completed"` 时强制输出「**自检未完成**（执行中断：…），以下结果不完整」，杜绝假健康结论；全部通过时输出「全部通过」。
- **R2-116（P3，`POST /api/push/test` 无订阅假成功）**：无活跃 Web Push 订阅（`total == 0`）时保持 HTTP 200 并返回 `ok: false` 与中文引导文案（`当前没有已订阅的浏览器（Web Push）：请在支持通知的浏览器打开本站并点『开启通知』`），不改动订阅/退订语义；前端 `WebPushCard.vue` 同步透出后端提示。
- **R2-117（P3，定时备份计划时区显式标注）**：`GET/PUT /api/backup/schedule` 响应新增 `"timezone": "Asia/Shanghai"`，接口文档字符串写明 `hour/minute 为 Asia/Shanghai 本地时间（北京时间）`。

### 验证基线
- **四道门禁全绿**：
  - 独立临时 `APP_DATA_DIR` + `alembic upgrade head` + `pytest -q`：**452 passed / 8 skipped / 0 failed**（含新增 `tests/test_v2181_selfcheck_fixes.py` 6 项专项验收，涵盖端到端 9/9 自检与 137 条 GET 路由 0 个 5xx 冒烟）；
  - `python scripts/check_static_f823.py app`：`F823_STATIC_CHECK_OK`；
  - `python scripts/check_swallow.py --baseline`：`SWALLOW_BASELINE_OK (baseline=358, current=355, new=0)`；
  - `corepack pnpm build`（`gen-types` + `vue-tsc -b` + `vite build`）：0 错误通过。

---

## [v2.18.0] - 2026-11-28（第二次功能与运维闭环发版：T5~T12 + T16/T17 + R2-112 + T19~T21，新增单一迁移 `20260907_push_subscriptions`）

> **交付范围**：本版在 `v2.17.0` 加固基线上完成第二次全部功能交付与现网运维配套，包含：
> - 阶段 ④ 前端工具链与模板（**T12 / T11 / T10**）
> - 阶段 ⑤ 观察与体检（**T5 / T6 / T7 / T8**）
> - 阶段 ⑥ 浏览器推送（**T9**）
> - 验收收尾与运维配套（**T16 / T17 / R2-112 / T19 / T20 / T21**）

### 数据库迁移、新增依赖与环境变量变更
- **新增 1 个 Alembic 迁移（单一 Head）**：`20260907_push_subscriptions`（基于 `20260906_item_templates`），新增 `push_subscriptions` 表（SQLite / MySQL 8.0 双库兼容，幂等升降级，`endpoint` 唯一约束 `VARCHAR(512)`）。
- **新增 2 个依赖**：
  - 后端生产依赖：`pywebpush==2.0.3`（T9 Web Push，复用已装 `cryptography` 与 `requests`）；
  - 前端开发依赖：`openapi-typescript@7.6.1`（T12 离线从静态 `openapi.json` 生成 TypeScript 类型，不进入运行镜像）。
  - 后端测试依赖文件：`backend/requirements-dev.txt`（`pytest==8.4.1` / `pytest-asyncio==1.2.0` / `httpx==0.28.1`，仅用于 `Dockerfile` 的 `--target test` 阶段，默认运行镜像体积不变）。
- **新增可选环境变量（全部有默认值）**：
  - T20 定时备份：`BACKUP_SCHEDULE_ENABLED=true`、`BACKUP_CRON_HOUR=4`、`BACKUP_CRON_MINUTE=50`、`BACKUP_KEEP=7`、`BACKUP_INCLUDE_SECRETS=true`；
  - T21 保留策略：`OPERATION_LOGS_RETENTION_DAYS=90`、`MONITOR_FILE_RECORDS_RETENTION_DAYS=180`、`PLAYBACK_RECORDS_RETENTION_DAYS=90`。
- **新增接口（OpenAPI 303 → 319 路径）**：
  - T5 一键体检：`POST /api/selfcheck/run`（202）、`GET /api/selfcheck/jobs`、`GET /api/selfcheck/jobs/{job_id}`、`GET /api/selfcheck/report/{job_id}.md`；
  - T6 调度日历：`GET /api/system/scheduler-calendar`；
  - T7 播放质量：`GET /api/playback/quality-summary`、`GET /api/playback/quality/top`；
  - T8 凭据健康：`GET /api/credentials/health`、`POST /api/credentials/rotate/{key}`；
  - T9 Web Push：`GET /api/push/vapid-public-key`、`GET /api/push/subscriptions`、`POST /api/push/subscribe`、`POST /api/push/unsubscribe`、`POST /api/push/test`；
  - T20/T21 运维配套：`GET /api/backup/schedule`、`PUT /api/backup/schedule`、`GET /api/system/retention`。

### 阶段 ④：前端工具链与内置模板（T12 / T11 / T10）
- **T12（前端类型从 OpenAPI 生成）**：新增 `backend/scripts/export_openapi.py` 导出静态 `frontend/openapi.json`（319 路径）与 `frontend/scripts/gen-types.mjs` 生成 `frontend/src/types/api.gen.ts`，纳入 `pnpm gen:types` 与 `pnpm build` 前置步骤；率先锚定 `opsCenter.ts`、`tasks.ts`、`dl302.ts` 与 `v218Ops.ts`。
- **T11（长请求可见与进度条）**：新增 `composables/useLongJob.ts` 与 `components/common/LongJobProgressBar.vue`（阶段 + `done/total` + 已用秒数 + ETA + 超 30s 提示「仍在运行，可切走，完成后通知」+ `sessionStorage` 切页恢复 + 接入 T14 人话错误），已接入 STRM 同步/孤儿对账与系统全量体检；`@long_task` 同步补写 `elapsed_ms` 与 `stage`。
- **T10（5 个内置官方模板）**：`item_templates.py` 幂等初始化 5 个内置模板（`电影单片` / `剧集追更` / `综艺` / `离线磁力（115）` / `本地目录入库`，通过 `payload_json.__meta__.is_builtin=true` 标识，零新增列）；支持 `GET /api/templates?builtin=true`、按 `id` 或 `uid` 实例化（如 `builtin-drama-follow`）与只读删除保护（DELETE 返回 400 `TEMPLATE_BUILTIN_READONLY`）。

### 阶段 ⑤：观察与体检（T5 / T6 / T7 / T8）
- **T5（一键全量自检）**：新增 `app/services/selfcheck/`（静态检查 / 319 路径 GET 冒烟 / 账号凭据+STRM+三方对账+库健康 / DB 完整性+WAL+备份清单），180s 硬超时自动 `timeout` 不挂死，产出按 `▶ P1/P2/P3` 排序的 Markdown 报告；前端运行日志「系统探针与指标」页签新增 `SelfcheckCard`。
- **T6（调度日历与错峰）**：新增 `app/services/scheduler_calendar.py` 与 `GET /api/system/scheduler-calendar?hours=24`（聚合 APScheduler + 工作流 Cron + 三项调度器配置 + oplog 耗时/失败数，同分钟 ≥3 任务标红冲突）；内置任务统一错峰（`2-59/5` / `4-59/5` / `3-59/10` / `4-59/15` + 0~30s jitter）；新增独立页面 `pages/SchedulerPage.vue`（`/scheduler`，已注册至路由与桌面/移动端导航）。
- **T7（播放质量回流看板）**：新增 `GET /api/playback/quality-summary?hours=24|7d` 与 `GET /api/playback/quality/top?kind=error|slow&limit=20`；新增 `PlaybackQualityTab.vue` 挂载于「302 代理 → 质量」与「订阅与播放 → 播放质量」页签，每行支持「去换链」直开 `ResourceSearchDialog`。
- **T8（凭据健康与安全轮换）**：新增 `app/services/credentials_health.py` 与 `/api/credentials/{health,rotate/{key}}`；严禁轮换 `credential_encryption_key`（返回 400 `CREDENTIAL_KEY_ROTATION_FORBIDDEN`）；仅允许轮换 `jwt_secret_key` / `refresh_token_pepper` / `internal_runtime_notify_token`，轮换前强制执行 `include_secrets=True` 安全备份并立即热更新内存密钥；前端挂载于「设置 → 安全与凭据」及「运行日志 → 备份、配置与安全」。

### 阶段 ⑥：Web Push（T9）
- **T9（PWA Web Push 浏览器推送）**：新增 `push_subscriptions` 表与迁移 `20260907_push_subscriptions`、`services/webpush.py`（VAPID 自动生成与持久化、410/404 自动禁用订阅不报错）与 `/api/push/*` 路由；`sender.py` 增加 `webpush` 渠道自动遵循夜间静默与聚合队列；`sw.js` 升级 `CACHE_NAME='cloudautostrm-shell-v2.18.0'` 并监听 `push` / `notificationclick`；前端「设置 → 通知配置」新增 `WebPushCard` 开关与测试按钮。

### 验收收尾与运维配套（T16 / T17 / R2-112 / T19 / T20 / T21）
- **T16（T3 收尾：单次 fetch 硬超时 + 进度严格递增）**：`_search_candidates` 新增 `fetch_timeout_s=12.0`（支持 `extra.auto_search.fetch_timeout_s` 覆盖），单次 fetch 超时不中断整轮并记 `fetch_timeout=true`、oplog 含「单次检索超时」；fetch 返回后立刻补 emit，候选预览逐个 emit `preview:{share_id[:8]}`（`校验候选 k/n`），保持 T4 `skip_downgrade` 守门零回退。
- **T17（测试可跑性 G1/G2）**：`Dockerfile` 新增 `FROM backend-builder AS test` 安装 `requirements-dev.txt`（默认最终 `runtime` 镜像体积不变）；`scripts/run_tests.sh` 与 `settings.py` 支持独立 `APP_DATA_DIR=$(mktemp -d)` + `alembic upgrade head` 干净目录一键跑通；`conftest.py` 补充测试库自动初始化兜底。
- **R2-112（电影完结判定与集数语义）**：`tasks.py` 新增共用 `_derive_is_ended(media_type, tmdb_status)`（电影 `Released` 为完结，`Post Production`/`In Production`/`Planned`/`Rumored` 仍为未完结，电视剧保持 `Ended`/`Canceled` 且完整保留原有 snapshot 分支）；电影 `saved_episodes` 归 `0`、保留 `saved_files_count`；`TasksPage.vue` 电影完结徽标显示「已入库」且显示「单片 · N 个文件」（无集数进度条）。
- **T19（通知可用性）**：`/api/system/overview` 增加 `notifications: {configured, enabled_count}`，首页 `HomePage.vue` 在未配置通知渠道时展示可关闭横幅（`localStorage['notifyBannerDismissed']='1'`）并直达通知设置；首次配置渠道时 `PATCH /api/notifications/config` 自动启用 4 个关键事件并返回 `auto_enabled_events`；`POST /api/notifications/test` 无论成功失败均脱敏留痕 `operation_logs(module="notify", action="test")`；`GET /api/operation-logs` 支持 `action` 筛选并返回 `message` 字段。
- **T20（内置定时备份）**：新增 `services/backup_scheduler.py`、`GET/PUT /api/backup/schedule` 与每日 `04:50`（`jitter=60`，错开 04:17 与 04:30）`daily_backup` 定时任务；复用 `create_backup_snapshot(tag="auto")`，按 `backup_keep` 仅清理历史 `auto` 备份（永不删 `pre-restore` 与手动备份），失败时触发新增事件 `backup_failed` 告警。
- **T21（保留策略补全）**：`run_retention_cleanup` 与 `daily_retention_cleanup` 改为读取环境变量可配保留天数，新增 `playback_records` 90 天清理（绝不动 `monitor_redundant_items` / `task_savepath_snapshots` / `.strm`），写入三项清理数量摘要，并新增 `GET /api/system/retention`（同步展示于 `/api/system/db-size`）。

---

## [v2.17.0] - 2026-11-28（第一次加固发版：T1 测试进仓 + T2 统一写门 + T3 可中断预算/结构化进度 + T4 R2-111 换链守门 + T13 长任务装饰器 + T14 错误目录 + T15 时间统一，零迁移/零新依赖）

> **明确范围说明**：按双批次方案，本版（**v2.17.0**）交付全部 7 项内部加固与硬伤修复（阶段 ①②③：**T1 / T2 / T3 / T4 / T13 / T14 / T15**），**零新增数据库迁移、零新增 Python/npm 依赖**。**T5~T12**（一键自检 / 调度日历 / 播放质量回流 / 凭据健康 / Web Push / 官方模板 / 长请求可见 / 前端 OpenAPI 类型生成）按计划留至 **v2.18.0**（第二次交付）。

### 数据库迁移、环境变量与接口变更
- **无新增数据库迁移**：Alembic Head 保持 `20260906_item_templates`（75 表）。
- **无新增生产依赖 / 无强制新环境变量**：新增可选调试环境变量 `WRITE_GATE_STRICT_IO=1`（默认关，用于检测写门内误发 HTTP 请求）。
- **新增接口（OpenAPI 301 → 303 路径）**：
  - `POST /api/tasks/{task_id}/shareurl/rollback`：一键回滚追剧任务主链接至上次换链前的旧主链；
  - `GET /api/errors/catalog`：公开只读返回全站错误码人话文案、建议动作与可重试标记。

### 阶段 ①：地基（T1 测试进仓 + T2 统一写门）
- **T1（测试进仓与发布四道门禁）**：
  - 移除 `.dockerignore` 与打包脚本中对 `backend/tests`、`scripts/` 的过滤，正式将全量回归测试与 `backend/pytest.ini`、`scripts/run_tests.sh` 纳入构建包；
  - 新增 5 套参数化核心回归用例：`test_identify_cases.py`（40 例，顺带修复 `identify.py` 中 `_RE_MMDD` 误吞 `S01E03-04` 的缺陷）、`test_episode_dedup.py`（36 例，含 R2-106 括号分片边界）、`test_rbac_matrix.py`（12 例）、`test_query_robustness.py`（10 例）、`test_write_gate.py`（3 例）。
- **T2（统一写门 `write_gate`）**：
  - 新增 `app/services/write_gate.py`（`write_gate` / `run_in_write_gate`）与 `app/core/errors.py` `DBBusyError`（固定映射 HTTP 503 `DB_BUSY` + `Retry-After: 3`）；
  - 统一收敛心跳、持锁者追踪（`overview.queue.writer_holder`）、撞锁 rollback 退避与退出回滚保护；接入 `app/core/http.py` 的 `WRITE_GATE_STRICT_IO=1` 事务内 I/O 警告检测；
  - 首批迁移调用点：`workflows/engine.py`、`dl302_strm.py`、`library_repair/service.py`、`drive_account_lsdir_scan.py`。

### 阶段 ②：修掉两个硬伤与 P1 事故（T3 + T4）
- **T3（R2-81 / R2-84 结构化 progress + 可中断预算）**：
  - 新增 `app/core/deadline.py`（`run_with_deadline` 基于单工作线程 + `future.result(timeout)` 立即中断阻塞调用）；
  - `drama_share_autoupdate.py` 将单次 `fetch_task_suggestions` 纳入 `run_with_deadline`，`preview_current` 阶段加 8s 上限、端到端默认预算收口至 22s（支持 `extra.search_budget_s` 覆盖），超时必在 ≤25s 内返回并落 `operation_logs(status="partial")`（含「检索超预算」）；
  - `share_preview_batch.py` 候选预检增加开始/结束双向 `_emit`；`task_heartbeat.py` 与 `/api/operation-logs/running` 的 `progress` 升级为结构化对象 `{stage, done, total, message}`（保留 `progress_text` 兼容），前端 `OperationLogsPage.vue` 同步渲染可视化进度条；新增 `tests/test_deadline.py`。
- **T4（R2-111 换链质量守门 + 一键回滚）**：
  - `share_preview_batch.py` 扩展返回 `video_count` / `total_bytes` / `max_file_size` / `sample_names`，并优先走 `extract_episode_signature()` 解析集号；
  - `drama_share_autoupdate.py` 修复 `_resolve_current_progress()`（识别「沉浸版第N期」等前缀）及 `title_match.py` 对 `更新至第N期` 的支持；新增多维质量守门 `evaluate_share_candidate_upgrade()`（覆盖集数 / 总容量 / 单集大小 / 4K 分辨率），文件数或总容量低于当前 50% 或覆盖缩水一律判定 `skip_downgrade` 拦截并落 `operation_logs(module="drama_auto_search", action="skip_downgrade")`；`allow_downgrade` 默认 `false`；
  - 正常换链落结构化 `diff` 至 `operation_logs.detail` 与 `task.extra_json.auto_search.last_switch_diff`，并新增 `POST /api/tasks/{id}/shareurl/rollback` 一键回滚；新增 `tests/test_share_scoring.py`（6 例，含 `c9a1e7d398af` vs `8a68b43411ea` 真实数据复现）。

### 阶段 ③：收口（T13 + T14 + T15）
- **T13（长任务装饰器 `@long_task`）**：新增 `app/api/deps/long_task.py`，将 S5 扫描的 6 条长任务路由（`sync_tasks.post_run_sync_task`、`dl302_settings.patch_dl302_config` / `post_dl302_strm_generate` / `post_dl302_strm_reconcile`、`library_repair.post_preview` / `post_apply`）统一纳入心跳、持锁者追踪、503 `DB_BUSY` 兜底与 oplog 留痕，响应结构 100% 兼容。
- **T14（统一错误目录）**：新增 `app/core/error_catalog.py`（覆盖全仓 100% 既有错误码）与 `GET /api/errors/catalog`，`exception_handlers.py` 统一附带 `hint` / `retryable` / `rid` 且未知错误码安全回退「服务内部错误（code=XXX）」绝不 500；前端新增 `lib/errorCatalog.ts` 并升级 `Toast.vue` / `http.ts` 展示建议动作与「复制诊断」按钮。
- **T15（时间统一收尾）**：逐条审计前端 39 处 `new Date(`，将 11 处解析服务端时间串的调用点（`CreateTaskSheet` / `DramaCalendar` / `DramaDashboard` / `ShareLinkCachePanel` / `TmdbCachePanel` / `DriveAccountsSection`）统一迁移至 `parseServerDate()`；在 `scripts/check_static_f823.py` 新增路由层裸 `str(datetime)` AST 静态门禁（0 违规）。

---

## [v2.16.0] - 2026-11-28（A1~A3 性能与稳定性 + B1 PWA + B2 多账号负载均衡/Failover + C1/C2 代码门禁，零迁移）

> **明确范围说明**：本版交付 **A1（F-093）/ A2（R2-81）/ A3（R2-84）/ B1（F-052）/ B2（F-044）/ C1（BUG-008）/ C2（BUG-019）** 共 7 项，**零新增数据库迁移、零新增 Python/npm 依赖**。**B3（F-046 AI 增强）** 与 **B4（F-056 123/139/光雅扫码登录）** 延后至 `v2.16.1`；**F-048 / F-054 / R2-103** 因需 Go `/app/dl302` 源码继续冻结。

### 数据库迁移、环境变量与接口变更
- **无新增数据库迁移**：Alembic Head 保持 `20260906_item_templates`（75 表），OpenAPI 路径数保持 **301**。
- **无新增环境变量**：沿用既有配置（支持在任务 `extra.search_budget_s` 按任务覆盖单次搜源总预算，默认 `45` 秒）。
- **接口增量字段**：
  - `GET /api/system/overview`（`accounts.items[*]`）与 `GET /api/drive-accounts` 新增 `inflight`（当前并发任务数）、`cooldown_until`（冷却截止 ISO 时间）、`free_ratio`（可用空间占比）；
  - `task_heartbeat.snapshot_active_tasks()` 新增结构化 `progress_done` / `progress_total` / `progress_detail`（兼容既有 `progress` 文本字段）；
  - `operation_logs` 新增 `account_select`（「账号调度」）模块，记录指定账号异常/冷却回落事件。

### 核心改动明细（A1 / A2 / A3 / B1 / B2 / C1 / C2）
- **A1（F-093，通知模板渲染失败回退默认文案）**：
  - `services/notifications/sender.py` 中 `_safe_render_template()` 渲染遇到未知变量或格式异常时记 `debug` 并返回空串，由 `render_event_message()` 回退调用方传入的 `default_title` / `default_content`，不再向推送渠道暴露原始 `{xxx}` 占位符。
- **A2（R2-81，自动搜源真实采集进度与结构化心跳）**：
  - `services/task_heartbeat.py` 扩展 `beat(stage, progress=..., done=..., total=...)` 并透出结构化 `progress_done` / `progress_total` / `progress_detail`；
  - `services/drama_share_autoupdate.py` 在 `fetch_task_suggestions` 返回后立即上报真实已采集条数与关键词/候选校验 `done/total` 进度。
- **A3（R2-84，候选预览并发 + 单项超时 + 总预算 + TTL 缓存）**：
  - `services/share_preview_batch.py` 与 `services/drama_share_autoupdate.py` 升级候选链接预览为 `ThreadPoolExecutor(max_workers=6)` 保序并发，新增单候选超时 `per_item_timeout_s=5.0`、总搜源预算 `total_budget_s=45.0`（支持任务 `extra.search_budget_s` 覆盖）与既有 300s 内存 TTL 缓存，单链接卡死不再拖垮整体搜源。
- **B1（F-052，纯前端手写 PWA，零新增依赖）**：
  - 新增 `frontend/public/manifest.webmanifest`（复用现有 `icon-192x192.png` / `icon-512x512.png`，`display: standalone`、`#0b0b0f` / `#d4af6a`）、`frontend/public/offline.html` 与 `frontend/public/sw.js`（<80 行，同源静态资源 network-first + 5s 超时回退缓存、导航离线回退 `/offline.html`，**严禁缓存 `/api/**`**）；
  - 更新 `frontend/index.html`、`frontend/src/main.ts`（注册 SW 并监听 `controllerchange`）、`frontend/src/layouts/AppLayout.vue`（「有新版本，点此刷新」轻提示条）与 `fork-full/default`（Nginx 精确 MIME 与 `/sw.js` `no-cache` 响应头）。
- **B2（F-044，多账号负载均衡、自动冷却与失败切换 Failover）**：
  - 新增 `services/account_selector.py`：提供 `select_for_task()`、`record_outcome()`、`acquire_inflight()` 与账号级错误识别（401/403/429/空间不足/登录失效/限流）；同类型多账号按 `(priority, inflight, -free_ratio, is_default, id)` 选优，并发任务均衡分摊；账号级失败首次冷却 5 分钟、连续失败 ≥3 次冷却 30 分钟、成功后清零；
  - 接线至 `AccountManager.get_adapter_for_task()`、`DatabaseAccountManager` 与 `TaskExecutor`（失败自动排除故障号重试一次备用账号；指定账号处于 `inactive`/冷却期时自动回落同类型健康账号并记 `operation_logs(module="account_select", action="fallback")`）；单账号场景行为与 `v2.15.4` 完全一致；
  - 前端 `DriveAccountsSection.vue` 账号卡片展示「冷却中（至 HH:MM）」与实时「并发 N」状态徽标。
- **C1（BUG-008，静默 `except` 增量基线门禁）**：
  - 升级 `backend/scripts/check_swallow.py` 支持 `--update-baseline` 与 `--baseline` 模式，生成当前仓基线快照 `backend/scripts/swallow_baseline.json`（不改历史存量，只拦截基线之外新增的静默 `except` 并 `exit 1`），并接入 `backend/scripts/check_static_f823.py` 联跑。
- **C2（BUG-019，动态/用户正则全量走 `safe_compile_regex` 防 ReDoS）**：
  - 统一 `services/extended_subscriptions.py`、`extensions/runtime/magic_rename.py`、`extensions/runtime/guessit_fallback.py`、`api/routes/tasks.py`、`services/task_transfer_plan.py` 全部用户/动态正则编译点走 `safe_compile_regex(..., max_length=2048)`，非法或灾难回溯正则（如 `(a+)+$`）记 `warning` 并安全跳过或返回 400。

### 验证与交付
- 单一 Alembic head：`20260906_item_templates (head)`；`scripts/check_static_f823.py app` + `scripts/check_swallow.py --baseline` 均通过；
- 后端回归：`tests/test_v21*_fixes.py`（含新增 `tests/test_v2160_fixes.py`）全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误，构建产物含 `manifest.webmanifest` / `sw.js` / `offline.html`；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.16.0`。

---

## [v2.15.4] - 2026-11-28（F-088 新做 + F-045 / F-042 / F-071 精准补洞，零迁移）

> 说明：本次 **F-045 / F-042 / F-071 均为基于既有主体的精准补洞（非重写）**，F-088 为新增配置项与截断可见性。

### 数据库迁移、环境变量与接口变更
- **无新增数据库迁移**：Alembic Head 保持 `20260906_item_templates`（75 表），OpenAPI 路径数保持 **301**。
- **新增环境变量**（`app/core/settings.py`）：
  - `MONITOR_MAX_WALK_DIRS`（默认 `2000`）：监控整理本地/网盘目录扫描上限；
  - `NOTIFY_DEDUP_TTL_S`（默认 `120`）：通知内容去重时间窗（秒）。

### 核心改动明细（F-088 / F-045 / F-042 / F-071）
- **F-088（本地/网盘监控源目录上限可配置 + 截断显式可见）**：
  - `services/monitor_organize/scanner.py` 删除硬编码 `MAX_WALK_DIRS = 2000`，改为从 `MONITOR_MAX_WALK_DIRS` 读取；`ScanOutcome` 与 `ScanPreviewOut` 新增 `truncated: bool`、`max_walk_dirs: int` 字段并透出给扫描接口。
  - 前端 `MonitorSourcesSection.vue` 在 local 源目录输入框下补充「建议指向具体分类目录（如 `/media/电视剧`），整根 `/media` 容易触发目录上限」提示，扫描结果 `truncated=true` 时弹出告警提示并在结果弹窗置顶黄色警示条。
- **F-045（追剧进度视图数据源补洞 + 缺集与版本明细）**：
  - `services/drama_update_progress.py` 与 `GET /api/tasks/progress-summary` 不再用 `TaskSavepathSnapshot` 行数充当已入库集数，改为复用 `library_episode_dedup.extract_episode_signature()` 扫描 `drive_account_lsdir_cache` 真实媒体库文件：输出正片去重集数 `saved_episodes`、`saved_episode_numbers`、`variant_counts`（按版本词去重统计，如沉浸版/加更版/抢鲜版）、TMDB 权威 `total_episodes` + `total_source`（`tmdb`/`extra`/`unknown`/`movie`）、`missing_episodes`（上限 200）及电影/剧集区分（`is_series=false` 或 `total_episodes=0` 时 `progress_percent=null`）。
  - 前端 `TasksPage.vue` 追剧进度卡片将电影任务单独分组展示（「电影 · 已入库 N 部」），剧集卡片补充「缺 E05/E06」提示与版本计数标签。
- **F-042（事件通知模板正式接入发信链路）**：
  - `services/notifications/sender.py` 抽离统一 `load_notify_templates()` 与 `render_event_message()`，在 `send_runtime(..., event_key=..., ctx=...)` 中按事件渲染标题与正文（支持 `{task_name}/{episode}/{count}/{status}/{reason}/{time}/{account}`，未知变量记 `debug` 并回退原串绝不抛错；禁用事件跳过发送并落 `operation_logs(module="notify", status="skipped")`）。
  - 已在工作流失败（`workflow_failed`）、监控整理完成/失败（`organize_done`/`organize_failed`）、追剧任务完成/异常（`task_done`/`task_partial`）、库健康周报（`library_health_weekly`）、三方对账异常（`reconcile_partial`）全链路补齐 `event_key`；`POST /api/notifications/test` 新增可选 `event_key`，前端 `NotificationsSection.vue` 为每个事件行补充可用变量说明与「发送本事件测试」按钮。
- **F-071（静默聚合窗口实装，内存零迁移方案）**：
  - `services/notifications/sender.py` 新增 `_PENDING` 内存队列（上限 50 条）与 `flush_pending_notifications()`：静默时段内且 `aggregate_window_s > 0` 时暂存通知，离开静默窗口后合并为单条「夜间合并通知（N 条）」发出（`task_scheduler.py` 每 5 分钟定时巡检 + `send_runtime` 顺手触发）；`aggregate_window_s = 0` 保持原行为直接跳过；去重 TTL 接入 `NOTIFY_DEDUP_TTL_S`。

### 验证与交付
- 单一 Alembic head：`20260906_item_templates (head)`；全仓 F823 静态检查：`F823_STATIC_CHECK_OK (app)`；
- 后端回归：`tests/test_v21*_fixes.py`（含新增 `tests/test_v2154_fixes.py`）全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.15.4`。

---

## [v2.15.3] - 2026-11-28（v2.15.2 验收补丁 4 项全闭环：F-089 + F-090 + F-091 + F-092，零迁移）

### 数据库迁移与接口变更
- **无新增数据库迁移**：Alembic Head 保持 `20260906_item_templates`（75 表），OpenAPI 路径数保持 **301**。

### 核心修复明细（F-089 / F-090 / F-091 / F-092）
- **F-089（P1，修复三方对账网盘实时扫描第三腿 + 防假绿）**：
  - `services/three_way_reconcile.py` 将不存在的 `AdapterFactory.create(...)` 改为真实方法 `AdapterFactory.create_adapter(drive_type, runtime_cookie, config=spec["runtime_config"], account_name=acc_name)` 并保留 `is_active` 检查后再 `init()`。
  - 新增防假绿收口：当 `drive_scan.enabled=True` 且 `account_count == 0` 或存在 `skipped_accounts` 时，显式返回 `ok: false` 与非空 `warnings`（运行日志记 `failed`/`partial`），前端 [ThreeWayReconcileCard.vue](./frontend/src/components/business/settings/ThreeWayReconcileCard.vue) 同步展示告警条。
- **F-090（P2，消除库健康「无字幕」全量假阳性）**：
  - `services/library_health.py` 将缺少 mediainfo（`mi is None`）且无外挂字幕的条目拆分为独立 `unknown_subtitle` 分桶，不再混入 `no_subtitle`；运行摘要、周报推送通知（含 mediainfo 补齐提示）、CSV 导出与前端「库健康周报」页签（六类汇总卡 + 趋势表）同步适配，并向后兼容历史日志行。
- **F-091（P2，修复电影命名规范误报）**：
  - `services/library_health.py` 将 `_MOVIE_NAMING_RE` 调整为 `^.*\.(?:19|20)\d{2}(\..*)?\.(mkv|mp4)$`，合规文件名如 `沙丘2.2024.mkv` / `末世行者.2026.mkv` / `惊声尖叫7.2026.mkv` 不再误判，无年份或年份前无点分隔仍准确拦截，综艺/剧集继续走 `_TV_NAMING_RE`。
- **F-092（P3，模板占位符提示与未知变量告警）**：
  - `services/item_templates.py` 在 `instantiate_template()` 检测 `name_pattern` / 目录覆盖串中不在 `{template}/{idx}/{date}/{src}` 集合内的占位符，不阻断实例化但在响应中返回 `warnings`；前端 `ItemTemplatesSection.vue` 在名称模板输入框下方常驻显示可用变量说明并展示 `warnings`。

### 验证与交付
- 单一 Alembic head：`20260906_item_templates (head)`；全仓 F823 静态检查：`F823_STATIC_CHECK_OK (app)`；
- 后端回归：`tests/test_v21*_fixes.py`（含新增 `tests/test_v2153_fixes.py`）全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.15.3`。

---

## [v2.15.2] - 2026-11-28（运维提效三大核心功能：F-069 任务套装模板 + F-070 含网盘实时三方对账 + F-072 媒体库健康周报）

### 数据库迁移与接口变更
- **新增单一 Alembic head 迁移**：`20260906_item_templates`（`down_revision = 20260905_audit_actor_orphan`），新增 `item_templates` 表存储声明式任务套装模板（仅存配置、不存凭据，SQLite & MySQL 8.0 双库兼容，支持幂等升降级）。
- **OpenAPI 路径数**：由 292 增至 **301**（新增 `/api/templates*`、`/api/dl302/reconcile/jobs/{job_id}`、`/api/dl302/reconcile/export`、`/api/library-health/*`）。

### 核心功能明细（F-069 / F-070 / F-072 / F-085）
- **F-069（任务套装模板：一键克隆「源 + 整理任务 + 工作流 / 追剧任务」N 份）**：
  - 后端新增 `models/item_template.py`、`services/item_templates.py` 与 `api/routes/templates.py`（全部鉴权 `TASK_WRITE`）：支持 `GET /api/templates`、`GET /api/templates/{id}`、`POST /api/templates`（支持传 `from_task_id` / `from_source_id` / `from_organize_task_id` / `from_workflow_id` 自动反推整套关联配置并剥离密钥）、`POST /api/templates/{id}/instantiate`（1~20 份顺序独立 `db.commit()`、单条失败记 `skipped` 不整批回滚、`{template}/{idx}/{date}/{src}` 替换与重名自动 `-2` 后缀、默认 `enabled=False`、追剧任务 `force=True` 绕过同链接守卫、工作流 Cron 自动避开整点且互不重叠、写 `operation_logs(module="template", action="instantiate")`）与 `DELETE /api/templates/{id}`（不影响已生成对象）。
  - 前端在「追剧任务」「监控源」「整理任务」「工作流」均补充「另存为模板」按钮，并在「监控整理 → 任务模板」页签提供模板管理与「新建 N 份」批量实例化弹窗及结果表。
- **F-070（三方对账报告：数据库缓存 ↔ 网盘实时清单 ↔ `.strm`）**：
  - 扩展 `services/three_way_reconcile.py` 与 `/api/dl302/reconcile/three-way`：默认调用保持原有同步行为与字段（<1s）；传入 `include_drive_scan=true` 时立即 **HTTP 202** 返回 `job_id`，后台任务挂 `task_heartbeat(module="reconcile")` 在事务外只读列举启用网盘账号（绝不修改缓存/网盘/STRM），产出 `drive_scan`、`drive_missing`、`drive_extra`、`size_mismatch` 真实差集并落运行日志；新增 `GET /api/dl302/reconcile/jobs/{job_id}` 与 `GET /api/dl302/reconcile/export?format=csv|json`（UTF-8 BOM CSV）。
  - 前端「302 代理 → STRM 运维 → 三方差集对账」升级为 5 项差集概览卡 + 50 条分页明细表 +「含网盘实时扫描」202 轮询开关 +「导出 CSV」。
- **F-072（媒体库健康周报：重复 / 低码率 / 无字幕 / 无封面 / 命名不规范）**：
  - 新增只读服务 `services/library_health.py` 与接口 `GET /api/library-health/latest`、`POST /api/library-health/scan`（**HTTP 202**，持 `heavy_write_slot()` 且全程短只读会话不阻塞前台写请求）、`GET /api/library-health/jobs/{job_id}`、`GET /api/library-health/export?format=csv|json`；不新增表，历史周报落 `operation_logs(module="library_health")`。
  - 调度器 `task_scheduler.py` 注册 `library_health_weekly`（每周一 **08:07** Asia/Shanghai，避开整点 `:00` + `jitter=25`），扫描完成后通过 `send_runtime()` 推送「媒体库健康周报 Wxx」汇总及前 3 条样本（无通知渠道或发送失败仅记 warning，不影响任务成功）。
  - 前端「媒体库目标」页新增「库健康周报」页签：五类汇总卡、样本明细表、「立即扫描」、「导出 CSV」与最近 8 次扫描趋势表。
- **F-085（本地媒体卷说明）**：`deploy/cloudautostrm.compose.yaml` 已预置 `${MEDIA_DIR:-/vol2/1000/Media}:/media:ro` 只读挂载示例，NAS 侧启用后重建容器即可令 `local` 监控源扫到宿主机媒体文件。

### 验证与交付
- 单一 Alembic head：`20260906_item_templates (head)`（含独立 SQLite 升级/降级/再升级往返验证）；
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` → `F823_STATIC_CHECK_OK (app)`；
- 定向后端回归：`tests/test_v2152_fixes.py` + `tests/test_v2151_fixes.py` + `tests/test_v2150_fixes.py` + `tests/test_v2140_fixes.py` 全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.15.2`。

---

## [v2.15.1] - 2026-11-28（v2.15.0 验收补丁 4 项全闭环：R2-108 + R2-109 + R2-107 + R2-110）

### 数据库迁移与接口变更
- **新增单一 Alembic head 迁移**：`20260905_audit_actor_orphan`（`down_revision = 20260904_fk_orphan_cleanup`），补齐 `audit_logs.actor_user_id`（`SET NULL` 保留历史审计行）及全部 74 张表的外键动态兜底清理（SQLite & MySQL 8.0 双库兼容，支持幂等升降级）。
- **OpenAPI 路径数**：保持 **292**。

### 核心修复明细（R2-108 / R2-109 / R2-107 / R2-110）
- **R2-108（P1，判重支持归档文件名 + 递归转存过滤归档/垃圾文件 + 0 新增不建空目录）**：
  - `services/library_episode_dedup.py` 新增公共过滤函数 `is_transfer_junk(name, allow_archives=False)`，默认跳过 `.zip`/`.rar`/`.7z`/`.tar`/`.gz`/`.bz2`/`.xz`/`.part`/`.tmp`/`.td`/`.!qb`/`.!ut`/`.aria2`/`.torrent`/`.md`/`.txt`/`.url`/`.lnk`/`.exe`/`.apk`；`_strip_video_ext()` 与 `should_skip_by_episode_dedup()` 同步支持归档后缀（`2026.10.29-第3期下.zip` → `('se','1','3','下','')`），避免将来允许转存归档时重复转存。
  - `extensions/runtime/drama_executor.py` 移除 `VIDEO_EXTENSIONS` 中的 `.zip`，在根文件规划 `_plan_transfer()` 与子目录递归 `_sync_share_dir()` 中均接入 `is_transfer_junk()`，取消无条件整目录兜底转存，并将保存根目录与子目录改为「真有文件需转存时才按需创建」，避免 0 新增时留下空目录。
  - `services/task_transfer_plan.py` 同步接入 `is_transfer_junk()` 与 4 层子目录遍历，新增 `skipped_junk_count` 字段，保证预演结果与真实执行一致。
- **R2-109（P2，修复 F-087 转存预演 500 报错）**：
  - `services/task_transfer_plan.py` 移除不存在的 `mgr.get_adapter_for_shareurl()` 调用，改为遵循事务隔离红线的 `DatabaseAccountManager(db, no_login=True)` → 释放事务 → `mgr.init_for_tasks()` → `mgr.get_adapter_for_task({"shareurl": ..., "account_name": ...})`。
- **R2-107（P2，清理 `audit_logs` 及全库残余外键孤儿行）**：
  - 新增迁移 `20260905_audit_actor_orphan`，先将 `audit_logs.actor_user_id` 等所有 `SET NULL` 外键悬空引用置为 `NULL`（完整保留历史审计记录），再清理 `20260904` 遗漏的子表外键并做 3 轮全表动态外键巡检，确保开启 `PRAGMA foreign_keys=ON` 后 `PRAGMA foreign_key_check` 严格返回 0 行。
- **R2-110（P3，还原预演文案对齐 8 类声明式配置）**：
  - `services/backup_restore.py` 抽取 `_DECLARATIVE_CONFIG_SECTIONS`（8 类配置键），`available_modes[].scope`、`warning` 与恢复日志/返回文案均由常量自动拼装，与 `config_diff` 8 项键集合完全一致。

### 验证与交付
- 单一 Alembic head：`20260905_audit_actor_orphan (head)`；含 `audit_logs.actor_user_id=0` 孤儿行测试库升级后 `PRAGMA foreign_key_check == []` 且历史审计行完整保留；
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` → `F823_STATIC_CHECK_OK (app)`；
- 定向后端回归：`tests/test_v2151_fixes.py` + `tests/test_v2150_fixes.py` + `tests/test_v2140_fixes.py` 全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.15.1`。

---

## [v2.15.0] - 2026-11-28（交接单 14 项源码修复全闭环：R2-106 + R2-93~R2-102 + R2-104~R2-105 + F-087 + F-085）

### 数据库迁移与接口变更
- **新增单一 Alembic head 迁移**：`20260904_fk_orphan_cleanup`（`down_revision = 20260903_ui_ack_state`），幂等清理全部 22 张子表历史孤儿外键行并将 `task_savepath_snapshots.drive_account_id` 孤儿引用置空（SQLite & MySQL 8.0 双库兼容，支持幂等升降级）。
- **OpenAPI 路径数**：由 291 增至 **292**（新增只读转存预演接口 `POST /api/tasks/{id}/plan-transfer`）。

### P1 阻断修复与数据库/时间一致性（R2-106 / R2-95 / R2-93）
- **R2-106（P1，综艺括号分片判重防 120 GiB 重复转存）**：
  - `services/library_episode_dedup.py` `_PART_RE` 扩展支持全角/半角括号分片标注（`（上）（下）`、`(上)(下)`、`[上]`、`【上】`），修复分享名 `第4期（上）` 无法匹配库内 `S01E04.上.mp4` 导致重复转存的问题。
- **R2-95（P2，SQLite 正式开启外键约束并清理历史孤儿行）**：
  - `db/drivers/sqlite.py` `configure_engine()` 连接事件显式执行 `PRAGMA foreign_keys=ON`；配套迁移 `20260904_fk_orphan_cleanup` 升级前先清理 `task_savepath_snapshots` 等子表历史孤儿行，确保开启后 `PRAGMA foreign_key_check` 为空。
- **R2-93（P2，全后端时间统一 UTC 基准）**：
  - 全仓批量统一约 97 处本地 naive `datetime.now()` 至 UTC（保留文件名 `strftime`、`.date()` 与 CST 显式适配调用，JWT `core/security.py` 保持时区感知 UTC 计算 epoch），彻底消除 `audit_logs`、`operation_logs` 与 `/api/health.time` 之间 8 小时漂移。

### 搜源、备份还原与监控识别精度修复（R2-94 / R2-96 / R2-97 / R2-98~R2-101）
- **R2-94（P2，自动搜源关键词去噪与自定义词）**：
  - `services/drama_share_autoupdate.py` 新增 `_clean_search_keyword()` 剥离任务名中的括号备注与「订阅/追更/合集」后缀（如 `后会友期（综艺·订阅）` → `后会友期`），并支持通过 `extra.search_keywords` 显式覆盖搜源关键词。
- **R2-96 & R2-97（P3，备份清单对齐与声明式配置完整还原）**：
  - `services/backup_restore.py` `create_backup_snapshot()` 与 `list_backup_snapshots()` 统一在 `files` 中包含 `manifest.json`（与 ZIP 实有 4 文件一致）；
  - `import_declarative_config()` 从 4 类补齐至 8 类完整还原：新增 `monitor_organize_tasks`、`category_rules`、`media_targets`（脱敏 `***` 自动保留既有密钥）与 `notification_channels`（恢复 `__channel_enabled` 开关）。
- **R2-98 / R2-99 / R2-100 / R2-101（P2/P3，监控识别引擎四大边界修复）**：
  - **R2-98**：日期型综艺文件名（如 `11.26上.mp4`）不再误拼为 `S01E1126`，保持 `episode=None` 并标记 `needs_confirm=True`；非 `SxxExx` 且非 8 位日期的集号上限约束为 `<= 500`。
  - **R2-99**：电影分卷标记（`CD1`/`CD2`）保留电影类型，不再清空 `media_type`。
  - **R2-100**：识别新增 `_RE_EXTRA_OR_TRAILER` 与 `is_extra` 标记，预告片/花絮/制作特辑降权（`confidence=0.1, needs_confirm=True, episode=None`）不再冒充正片；`schemas/monitor_organize.py` 为 `account`/`local` 监控源补齐默认排除词（含预告/花絮/特辑等）。
  - **R2-101**：无年份电影文件名（如 `经典老片 BluRay 1080p.mkv`）在无季集信息时依据画质/压制/来源标签兜底判定为 `movie`。

### 并发保护、通知诊断与转存预演（R2-102 / R2-104 / R2-105 / F-087 / F-085）
- **R2-102（P3，库内重整 `preview` 补齐同目录并发互斥锁）**：
  - `services/library_repair/service.py` `preview_library_repair()` 与 `apply` 共享 `_ACTIVE_ROOTS` 互斥锁，同 `root` 并发请求返回 `409 LIBRARY_REPAIR_BUSY`。
- **R2-104 & R2-105（P2/P3，通知渠道 ID 统一、未知渠道 400 与错误脱敏重试）**：
  - `GET /api/notifications/channels` 新增 `test_id` 字段与测试接口对齐；`services/notifications/legacy_notify.py` 支持大写渠道码（如 `WEBHOOK`/`TG_BOT`/`QYWX_KEY`）与别名大小写无关映射；`POST /api/notifications/test` 传入全部未知渠道时返回 `400 CHANNEL_ID_UNKNOWN` 并附 `available` 列表；
  - `services/notifications/sender.py` `send_test()` 失败自动重试 1 次（共 2 次），报错统一转人话并脱敏内网 IP/端口/Webhook URL，原始脱敏调试串放 `detail_debug`。
- **F-087（P3，追剧任务只读转存预演）**：
  - 新增 `services/task_transfer_plan.py` 与 `POST /api/tasks/{id}/plan-transfer`，不落盘、不建目录、不调用 `save_file`，返回拟转存文件数/总体积与库内判重/目标已存在/正则过滤跳过明细；前端 `TaskCard.vue` 新增「转存预演」图标按钮与结果预览弹窗。
- **F-085 / F-083 补齐**：
  - `deploy/cloudautostrm.compose.yaml` 补充 `local` 监控源按需只读挂载 `/media:ro` 注释说明；`PluginsSection.vue` 补齐 `loading: '加载中'` 中文状态映射。

### 架构边界与运维提示（如实说明）
- **R2-103（302 上游偶发 502 自动重试）**：302 直链转发与反代由预编译 Go 二进制 `/app/dl302`（`dl302-master-linux-amd64` / `arm64`）承载，当前仓库无 Go 源码，该项无法在 Python 侧改写上游 502 重试行为。
- **跨机整库还原提示**：使用 `mode="full_database"` 跨机还原备份包时，会同步覆盖目标机 `data/secrets.json`（含 Fernet 加密密钥与 JWT 密钥）以保证数据库密文可解密，还原后原登录会话将失效并需重新登录。

### 验证与交付
- 单一 Alembic head：`20260904_fk_orphan_cleanup (head)`，孤儿行清理 + `PRAGMA foreign_key_check` 空结果 + 升降级往返实测通过；
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` → `F823_STATIC_CHECK_OK (app)`；
- 定向后端回归：`tests/test_v2150_fixes.py` + `tests/test_v2140_fixes.py` + `tests/test_v2130_fixes.py` 23/23 全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.15.0`。

---

## [v2.14.0] - 2026-11-28（交接单 14 项全闭环：R2-84~R2-92 + DQ-01 + F-080~F-083）

### 数据库迁移与接口变更
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260903_ui_ack_state`（SQLite & MySQL 8.0 平滑升级）；OpenAPI 路径数由 290 增至 **291**（新增 `POST /api/dl302/strm/backfill-nfo`）。

### 时间、元数据与备份核心修复（R2-91 / R2-90 / R2-92）
- **R2-91（P2，全站时间早 8 小时彻底根治）**：
  - 后端新增 `app/core/json_utc.py`（`UTCJSONResponse`）并注册为 `FastAPI(default_response_class=UTCJSONResponse)`，自动将所有响应中的无时区 naive UTC ISO-8601 字符串补齐 `Z` 后缀；
  - 前端新增公共时间解析工具 `src/lib/datetime.ts`（`parseServerDate`）并全面接入 `monitorOrganize.ts`、`capacity.ts`、`TaskCard.vue`、`AuditLogSection.vue`、`SyncTaskCard.vue`、`SharePreviewDialog.vue`、`SyncPage.vue`，消除浏览器将无时区 UTC 按本地时间解析导致的 8 小时偏差。
- **R2-90（P2，`.strm` 库自动补齐本地 NFO 与海报封面）**：
  - `services/media_post/nfo.py` 图片下载自动挂载 `tmdb` 出站代理（`core.outbound.build_proxies`）；`write_nfo_for_items()` 默认开启 `download_images=True`，且剧集 `tvshow.nfo` / `poster.jpg` / `fanart.jpg` 自动落盘至剧集根目录（`Season XX` 自动上移一级）；`media_post/pipeline.py` 启用图片下载，新建整理任务默认 `post_actions=["strm", "nfo"]`；
  - 新增 `backfill_strm_nfo_and_artwork()` 与 `POST /api/dl302/strm/backfill-nfo` 一键补齐存量 `.strm` 目录的 NFO 与海报；`rebuild_dl302_strm()` 写入新增/变更 `.strm` 时后台异步补齐缺失的 NFO 与封面（防重入、零阻塞写锁）。
- **R2-92（P2，备份还原语义透明化 + 真正整库快照恢复）**：
  - `services/backup_restore.py` 与 `POST /api/backup/{filename}/restore` 显式区分 `mode="config_only"`（仅恢复 4 类声明式配置）与 `mode="full_database"`（完整还原包内 `database.sqlite3` 及 `secrets.json`，须 `confirm=true`、先 `PRAGMA integrity_check` + 自动创建 `pre-restore` 快照 + SQLite 在线 `backup()` 原子覆盖）；
  - 预检（`dry_run=true`）明确返回 `has_database_snapshot`、`available_modes` 中文范围说明与 SQLite 核心表行数摘要；前端运行日志「备份、配置与安全」页签同步展示「含整库快照 / 仅配置」徽标、预检对比卡片与「仅恢复配置 / 整库还原（二次确认）」操作。

### 搜源性能、稳定性、安全与数据质量修复（R2-84 ~ R2-89 / DQ-01）
- **R2-84（P2，任务级搜源并发预检提速 + 真实进度文案）**：
  - `services/drama_share_autoupdate.py` 将采集条数汇报后移至 `fetch_task_suggestions()` 返回后，彻底消除全程停在「已采集 0 条」的误导文案，并在预检阶段按 `preview:{done}/{total}` 实时更新心跳；
  - `services/share_preview_batch.py` `preview_share_batch()` 改为 `ThreadPoolExecutor(max_workers=4)` 并发预检（保持输入顺序与账号 adapter 安全预热），候选预检上限收敛至前 10 条，显著压缩单关键词耗时。
- **R2-87（P2，CloudSaver & fnv 补全显式超时）**：
  - `services/resource_search_providers.py` `CloudSaverClient.login()` 与 `search()` 统一显式设置 `timeout=(3.05, 8.0)`，超时归类 `error_class="timeout"` 并输出人话「请求超时」文案；`extensions/plugins/fnv.py` 请求同步补 `timeout=(5.0, 15.0)`。
- **R2-86（P3，回收站删除拦截路径穿越）**：
  - `services/drive_trash.py` 在 `normpath` 折叠前新增 `_validate_trash_path()`，传入含 `..` 或空字节的路径（如 `/媒体库/../../etc`）直接返回 `400 DRIVE_TRASH_INVALID_PATH`。
- **R2-85（P3，无参副作用写接口禁止空 body 误触）**：
  - `POST /api/backup/create` 与 `POST /api/tasks/{id}/auto-search` 强制要求显式传入 `{"confirm": true}`（空 body 或 `confirm=false` 返回 `400`），前端 `opsCenter.ts` 同步适配。
- **DQ-01（P3，任务分享链接剥离网页 SPA 片段）**：
  - `services/task_share_links.py` 新增 `sanitize_shareurl()` 并接入 `services/tasks.py` 创建/更新及多链接规范化路径，自动剥离 `#/list/share/...` 等网页路由片段，同时保留天翼 `#/t/...`、磁力链与纯提取码 `#abcd`。
- **R2-88（P3，`/api/metrics` 补齐权限鉴权）**：
  - `api/routes/metrics.py` `GET /api/metrics` 补齐 `require_permissions(TASK_READ)` 鉴权（与 `/api/metrics/prometheus` 对齐），匿名请求返回 `401`。
- **R2-89（P3，`/api/setup/admin` 防局域网初始化窗口抢注）**：
  - `api/routes/setup.py` 未配置 `SETUP_TOKEN` 时仅放行本机回环（或显式 `ALLOW_OPEN_SETUP=1`），远程初始化自动生成持久化至 `data/.setup_token`（`0600`）并在容器日志打印的一次性令牌，初始化完成后立即销毁；`GET /api/setup/status` 返回 `setup_token_required`，前端 `SetupPage.vue` 自动展示令牌输入框并透传 `X-Setup-Token`。

### 移动端与前端 UI 精细化修复（F-080 ~ F-083）
- **F-081（P2，全仓 30 张移动端表格响应式适配）**：`styles/globals.css` 新增 `.mp-table`（`min-width: 700px`）、`.mp-table-lg`（`min-width: 900px`）与表头 `white-space: nowrap`，覆盖媒体库目标、运行日志、302 设置、监控整理全套组件、刮削、缓存、同步、订阅中心与用户页全部 30 张数据表并确保外层 `overflow-x-auto`。
- **F-080（P2，手机端 FAB 层级、主视觉眉标与底栏浮层网格修复）**：首页 FAB 降为 `z-30 md:z-50`、`MobileNav.vue` 遮罩/浮层提升至 `z-40`/`z-50` 彻底杜绝 FAB 压住导航按钮；`HomePage.vue` 眉标中文段 `whitespace-nowrap` 不断行；`MobileNav.vue` 奇数子菜单末项自动 `col-span-2` 消除右下角空白格。
- **F-082（P3，手机端页签条统一换行防裁切）**：`SettingsPage.vue` 与 `OperationLogsPage.vue` 页签条统一改为 `flex-wrap`，不再横向裁切末项页签。
- **F-083（P3，插件运行状态徽标中文化）**：`PluginsSection.vue` 新增 `statusLabel()`，将 `active` / `inactive` / `error` / `disabled` 渲染为「运行中 / 未激活 / 异常 / 已停用」。

### 验证与交付
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` → `F823_STATIC_CHECK_OK (app)`；
- 定向后端回归：`tests/test_v2140_fixes.py` + `tests/test_v2130_fixes.py` 全部通过；
- 前端：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.14.0`。

---

## [v2.13.0] - 2026-11-28（R2-79~R2-83 五项修复 + F-079 手机端导航去重 + 首页右下角纯图标圆玻璃悬浮钮）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260903_ui_ack_state`（SQLite & MySQL 8.0 平滑升级）；OpenAPI 路径数保持 **290**。

### 缺陷修复与体验优化（R2-79 ~ R2-83）
- **R2-79（P2，TMDB 探针代理预算自适应）**：
  - `thirdparty/tmdb_client.py` `probe_connectivity()` 在检测到已启用出站代理时自动将探活预算由 4s 放宽至 **10s**（主用单次预算 `>= 6.5s`），`api/routes/health.py` 移除硬编码 `3.0s` 限制，解决经出站代理访问 TMDB 正常却在探针面板误报红的问题。
- **R2-80（P2，「立即搜源」接口改为后台异步 + 202）**：
  - `api/routes/tasks.py` `POST /api/tasks/{id}/auto-search` 改为调用 `trigger_async_auto_search_for_task()` 后台线程并立即返回 **HTTP 202**（附 `queued`/`already_running`/`task_id` 与防重入锁），避免同步深搜 >120s 导致请求/网关超时；前端 `TaskCard.vue` 适配异步提交即时提示。
- **R2-81（P3，自动搜源快速优先 + 分阶段心跳进度）**：
  - `services/drama_share_autoupdate.py` `_search_candidates()` 与 `resolve_drama_shareurl_update()` 接入 `on_progress` 回调，在 `prepare` / `preview_current` / `search:<keyword>` / `filter` / `preview_candidates` 逐阶段刷新 `hb.beat(stage, progress=...)`；默认先走 `deep=0` 快速通道（复用 300s 内存缓存），无候选再自动补一次 `deep=1` 深度搜源，显著缩短常规搜源耗时。
- **R2-82（P3，回收站还原核验真实还原条数，杜绝假成功）**：
  - `services/drive_trash.py` `restore_drive_trash()` 在还原前先拉取 `recycle_list` 校验 `record_id` 存在性、还原后复查回收站差集计算真实移出条数；传入不存在 ID 或未生效时如实返回 `ok=False, restored_count=0, not_found_ids=[...]` 并记 `failed`/`partial` 运行日志。
- **R2-83（P2，RSS 订阅与追剧任务保存即校验 ReDoS + 同步兜底）**：
  - `services/extended_subscriptions.py` `_validate_safe_regex()` 接入 `core.net_safety.validate_safe_regex()`，创建/编辑提交危险正则（如 `(a+)+$`）直接返回 400 `REGEX_UNSAFE`；`sync_rss_subscription()` 内将 `safe_compile_regex()` 纳入 `try/except` 兜底记录 `last_error` 与 `operation_logs`；`services/tasks.py` 同步对 `pattern` / `update_subdir` 保存入口增加 ReDoS 校验（豁免 `$TV$` 等魔法变量占位符）。

### 前端交互升级（F-079 + 首页悬浮图标预设 A）
- **F-079（P1，手机端主导航去重 · 方案 A）**：
  - `layouts/AppLayout.vue` 删除冗余移动端左侧抽屉（`Sheet`/`Sidebar`/`mobileDrawerOpen`），`components/layout/Header.vue` 删除左上角汉堡按钮与 `onMenuClick` prop，底栏 `MobileNav.vue` 成为手机端唯一主导航，顶栏再省 42px 空间；全仓零残留引用。
- **首页右下角自定义按钮升级为纯图标圆玻璃悬浮钮（预设 A）**：
  - `pages/HomePage.vue` 将右下角「自定义首页」长胶囊精简为 `44×44px` 正圆毛玻璃纯图标按钮（无常驻文字、悬停左侧轻气泡提示、展开面板时反色并切为关闭 `×`、可视化编辑模式下右上角亮起微光绿点）。

### 验证与交付
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` → `F823_STATIC_CHECK_OK (app)`；
- 定向后端回归：`tests/test_v2130_fixes.py` + `tests/test_v2120_r278_bug019_f078_f073_f064.py` 全部通过；
- 前端：`F079_LEFTOVER_COUNT: 0`，`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误；
- 交付包：`deploy/cloudautostrm-build-context.tar.gz` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新至 `v2.13.0`。

---

## [v2.12.0] - 2026-11-28（R2-78 长任务运行态可见 + BUG-019 正则防 ReDoS + F-078 按集判重与网盘回收站 + F-073 零链接建任务 + F-064 任务即订阅）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260903_ui_ack_state`（SQLite & MySQL 8.0 平滑升级）；OpenAPI 路径数由 286 增至 **290**（新增 `GET /api/drive-accounts/{id}/files`、`POST/GET /api/drive-accounts/{id}/trash`、`POST /api/drive-accounts/{id}/trash/restore`、`POST /api/tasks/{id}/auto-search`）。

### 缺陷修复与安全加固（R2-78 / BUG-019）
- **R2-78（P3，HTTP 同步长任务纳入运行中实时聚合）**：
  - `services/dl302_strm.py`（`run_strm_sync` 与 `rebuild_dl302_strm`）、`services/three_way_reconcile.py`（`repair_three_way_reconcile`）与 `services/library_repair/service.py`（`preview_library_repair` / `apply_library_repair`）全部接入 `task_heartbeat.start_task()`（并分阶段上报 `hb.beat(stage, progress=...)`），HTTP 同步长任务运行期间可在 `GET /api/operation-logs/running` 与运行日志页「运行中 N」胶囊实时查看阶段与进度；
  - `services/operation_logs.py` 补齐 `drive_trash`（「网盘回收站」）模块中文标签。
- **BUG-019（P2，全仓用户自定义正则 ReDoS 护栏）**：
  - `core/net_safety.py` 增强 `validate_safe_regex()`（新增拦截嵌套量词、高危重复分支、重复反向引用、连续通配与超长模式），新增 `safe_compile_regex()` 与 `safe_regex_search()`（限制单次匹配文本长度上限 `4096`）；
  - 全量接入 `services/extended_subscriptions.py`（RSS `include/exclude/title_template`）、`extensions/runtime/magic_rename.py`、`extensions/runtime/guessit_fallback.py` 与 `extensions/runtime/drama_executor.py` 的正则编译点。

### 新功能交付（F-078 / F-073 / F-064）
- **F-078（P2，订阅按集/期判重防重复转存 + 可审计网盘回收站）**：
  - 新增 `services/library_episode_dedup.py` 并接入 `task_executor.py` 与 `drama_executor.py`（根目录与子目录转存双路径生效）：从目标网盘 `drive_account_lsdir_cache` 与已应用 `monitor_file_records` 收集作品已入库的 `SxxExx` / 期号签名，转存前自动跳过目标媒体库已重命名入库的旧集（同时保留综艺多版本「沉浸版/加更版/抢鲜版/上/下」区分不误跳），并支持 `extra.only_after_episode` / `extra.dedup_library_episodes` 参数与前端表单配置；
  - 新增 `services/drive_trash.py`、`base_adapter.py` / `quark_adapter.py` / `uc_adapter.py` 回收站还原方法与 4 条接口：`GET /api/drive-accounts/{id}/files`、`POST /api/drive-accounts/{id}/trash`（默认 `dry_run=true`、真实删除强制 `confirm=true`、单批上限 50 项、禁止删除 `/` `/媒体库` `/转存目录` `/冗余` 等受保护根目录、成功后同步清 lsdir 缓存并落 `operation_logs(module="drive_trash")`）、`GET /api/drive-accounts/{id}/trash` 与 `POST /api/drive-accounts/{id}/trash/restore`；
  - 前端新增 `DriveFileTrashDialog.vue` 并在网盘账号卡片（`DriveAccountsSection.vue`）新增「文件/回收站」入口，支持目录浏览、单选/批量移入回收站（强制预览 + 二次勾选确认）及回收站列表一键还原。
- **F-073（P2，零链接建追剧任务）**：
  - `schemas/task.py` 与 `services/tasks.py` 放开追剧任务 `shareurl` 可选（允许空字符串），保存时自动开启 `extra.auto_search` 并在 `POST /api/tasks` 提交后启动后台异步初始搜源线程（带 `task_heartbeat` 登记）自动回填分享链接；执行零链接任务时自动即时搜源，暂未命中则优雅跳过而不标封禁；
  - 前端 `CreateTaskSheet.vue` 移除 `shareurl` 硬拦截，新增零链接提示条，支持「只填任务名 + 保存路径」直接创建追剧任务。
- **F-064（P1/P2，任务即订阅全网盘闭环）**：
  - `services/drama_share_autoupdate.py` 完善非 115 全网盘自动搜源解析（未指定账号时自动按优先级回落全部已启用账号驱动），支持 `when_outdated` 触发模式；新增 `POST /api/tasks/{id}/auto-search` 立即触发接口；
  - 前端 `TaskCard.vue` 为开启自动搜源或零链接任务展示「自动搜源」标签与一键「立即搜源」操作按钮，`CreateTaskSheet.vue` 补齐 `when_outdated` 触发选项。

### 验证基线
- 全仓 F823 静态检查：`scripts/check_static_f823.py app` 通过；
- 定向回归测试：`tests/test_v2120_r278_bug019_f078_f073_f064.py` + `tests/test_v2110_fixes_and_features.py` 全量通过；
- 前端构建：`corepack pnpm build`（`vue-tsc -b && vite build`）0 错误通过；
- 同步更新 `deploy/CHANGELOG.md`、`deploy/DEPLOYMENT.md`、`fork-full/README.md` 与 `deploy/build-image.sh` 默认 `IMAGE_TAG=v2.12.0`。

---

## [v2.11.0] - 2026-11-28（写锁五件套根治 + R2-77 TMDB 脱敏真探活 + F-076 运行中任务可见 + F-077 移动端顶栏适配 + 5 项体验修复）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260903_ui_ack_state`（SQLite & MySQL 8.0 平滑升级）；OpenAPI 路径数由 285 增至 **286**（新增 `GET /api/operation-logs/running`）。

### 写锁五件套与可观测加固（R2-74 / R2-69 / R2-70 / R2-76 / R2-71）
- **R2-74（P1，短事务与统一 `with_db_retry` 防撞锁毒化会话）**：
  - `db/session.py` 新增统一 `with_db_retry()` 封装（捕获 `OperationalError`/`PendingRollbackError`/锁错误自动 `db.rollback()` + 退避重试 3 次），同步扩展 `is_lock_error()` 穿透 `__cause__`/`__context__`/`orig`；
  - `services/dl302_cas.py` 与 `api/routes/dl302_settings.py` 在发起 gRPC 网络 I/O 前提前提交释放事务，CAS 提交审计与落库接入 `with_db_retry`，操作日志改用独立短会话（支持重试）并补写失败日志，撞锁统一映射为 `503 DB_BUSY`；
  - `services/tmdb_cache.py` 在获取行级刷新锁后立即提交释放 SQLite 写锁，彻底杜绝 TMDB 网络请求重试期间长占写锁；`services/operation_logs.py` 写入撞锁自动回滚并切换独立短会话重试。
- **R2-69（P1，工作流撞锁回滚与僵尸运行自动回收）**：
  - `services/workflows/engine.py` 步骤异常立即 `db.rollback()` 并保留原始根因（`数据库繁忙，已回滚重试`）；终态（`WorkflowRun`、`Workflow.last_run_at/last_status`、`operation_logs`）与锁释放统一改用全新独立 Session + `with_db_retry` 持久化，杜绝 run 永久卡 `running` 掩盖失败；
  - 新增 `recover_zombie_workflow_runs(max_run_seconds=600)` 并接入 `is_workflow_running()` 与周期巡检任务，超时僵尸 run 自动标 `stopped` 并释放锁，彻底消除定时工作流永久停摆隐患。
- **R2-70（P1，定时任务错峰与重任务串行）**：
  - `extensions/runtime/task_scheduler.py` 与 `workflows/engine.py` 全部 Cron 任务错开 `:00` 整点（`poll_offline_downloads` 改 `1-59/5`、`sync_execution_recovery` 改 `3-59/10`、`subscriptions_auto_sync` 改 `6,21,36,51`）并叠加 `20–30s` 随机 `jitter`；
  - `task_heartbeat.py` 新增进程内可重入重任务串行锁 `heavy_write_slot()`，串行化工作流步骤与 STRM 自动重建；慢调度任务接入心跳登记。
- **R2-76（P2，写锁持有者可见与 503 日志溯源）**：
  - `GET /api/system/overview` 的 `queue` 新增 `db.writer_holder` 与 `writer_holder`（暴露持锁 `module/action/rid/started_at/elapsed_seconds`），`running_tasks` 联动计入内存活跃心跳；
  - `core/exception_handlers.py` 的 `503 DB_BUSY` 告警日志补齐 `rid`、`method`、`path` 与当前 `writer_holder`。
- **R2-71（P3，访问日志状态码与真实响应一致）**：
  - `middlewares/timing.py` 在异常捕获分支识别数据库锁冲突并按 `status=503`（WARNING）记账，与外层 `http_error_handler` 返回的 `503` 完全一致；同步将 `rid` 注入 `scope["state"]`。

### 安全与探针升级（R2-77）
- **R2-77（P2，TMDB 日志脱敏与 3s 真实连通性探活）**：
  - `core/net_safety.py` 新增 `mask_secrets()` 对 `api_key/token/passcode/pwd/secret/key` 值统一打码为 `***`，`thirdparty/tmdb_client.py` 全部异常日志脱敏且自动挂载 `tmdb` 作用域出站代理；
  - `GET /api/health/probes` 的 TMDB 探针升级为解密 API Key + **3s 超时真实连通性探活**（按 Key 摘要 5 分钟内存缓存，支持 `?refresh=true` 强制复测与改 Key 即时失效），断网/失败明确提示「API Key 已配置但连接失败」。

### 新增功能与移动端适配（F-076 / F-077 / R2-73）
- **F-076（P2，运行日志「进行中」实时聚合视图，零写库）**：
  - 新增 `GET /api/operation-logs/running`，零写库实时聚合 5 个运行态来源（`task_heartbeat` 内存心跳 / `monitor_organize_runs` / `workflow_runs` / `library_repair` 活跃批次 / APScheduler 作业）；
  - `OperationLogsPage.vue` 新增页头「运行中 N」状态胶囊、状态下拉补齐「进行中」与「部分成功」（**R2-73**），选中「进行中」自动开启 5 秒轮询展示已运行时长/阶段/疑似卡滞标记，汇总第 4 卡口径对齐「部分/跳过/停止」。
- **F-077（P1，手机端顶栏响应式适配）**：
  - 修复 `Header.vue` 品牌文字 `md:hidden` 反向显示缺陷（改为 `hidden min-w-0 sm:block` + `truncate`）、`<=360px` 隐藏图标、右段 `min-w-0 shrink` 紧凑间距、手机隐藏 `ChevronDown` 与下拉菜单视口防溢出；`globals.css` 补齐 `<640px` `60px` 顶栏高度、`38px` 图标与 `env(safe-area-inset-*)` 安全区，390/360/320px 零横向溢出。

### 专项细节修复（R2-72 / R2-75 / R2-43 / R2-42）
- **R2-72（P3，sidecar 联动清理）**：`.strm` 孤儿删除联动清理同名 `<stem>-mediainfo.json` / `<stem>.nfo` 及仅剩 `tvshow.nfo`/`season.nfo` 的空目录；`library_repair` 清理搬空源目录启用 `clean_sidecar_only=True`，同步清理网盘残留元数据空目录。
- **R2-75（P3，`library-repair/preview` `scope` 归一化）**：统一兼容 `"/媒体库/电视剧/综艺"`、`"媒体库/电视剧/综艺"`、`"电视剧/综艺"` 三种 `scope` 写法，同时保留越界路径拦截。
- **R2-43（P3，后置 STRM 统计口径统一）**：`media_post/strm.py` 与 `library_repair` 统一返回实际写入统计 `added/updated/removed/unchanged` 及 `added_files/updated_files/removed_files/unchanged_files/total_files`。
- **R2-42（P3，缺 302 令牌 prewarm 节流与统计）**：`dl302_grpc_client.reload_dl302` 与 `drive_accounts._reload_dl302_if_needed` 按账号/错误类 1 小时节流降级 debug 日志；`overview.accounts` 新增 `token_missing_302` 计数。

### 验证基线
- 单一 Alembic head：`20260903_ui_ack_state`；实测 OpenAPI 路径数：**286**；全仓 `check_static_f823.py` 0 告警；定向后端回归测试（`test_v2110_fixes_and_features.py` + `test_v2101_r267_r268.py` + `test_v2100_r265_r266_f074.py`）全部通过；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.10.1] - 2026-11-28（R2-67 工作流运行 UnboundLocalError 修复 + F823 静态门禁 + R2-68 TMDB 系统探针解密修复）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260903_ui_ack_state`（SQLite & MySQL 8.0 平滑升级）。

### 缺陷修复（R2-67 / R2-68）
- **R2-67（P0，工作流运行必崩 `UnboundLocalError: operation_logs`）**：
  - 删除 `services/workflows/engine.py:517` 超时分支内多余的局部 `from app.services import operation_logs`（模块级 `:23` 已有），消除未走超时分支时在末尾写运行日志处触发 `UnboundLocalError` 的缺陷；同步清理 `api/routes/tasks.py:1346` 冗余局部 import；
  - 新增零依赖全仓 AST 静态检查脚本 `backend/scripts/check_static_f823.py`（等价于 `ruff F823`，全仓 `backend/app` 零告警），并接入 `deploy/build-image.sh` 源码构建门禁与自动化单测防回归。
- **R2-68（P2，系统探针把已配置 TMDB 误报为未配置）**：
  - `api/routes/health.py` 的 `GET /api/health/probes` 改为调用 `tmdb_settings.load_tmdb_config(tmdb_row).get("has_api_key")`（解密读取加密 `config_json`），与 `/api/media/search` 口径完全一致；已配置时提示「已配置 API Key（未做连通性验证）」，修改配置后无需重启立即生效。

### 验证基线
- 单一 Alembic head：`20260903_ui_ack_state`；实测 OpenAPI 路径数：**285**；全仓 `check_static_f823.py` 0 告警；定向后端回归测试（`test_v2101_r267_r268.py` + `test_v2100_r265_r266_f074.py`）**8/8 通过**；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.10.0] - 2026-11-28（R2-65 长任务写锁拆事务与 503 DB_BUSY + R2-66 卡死可观测与步骤超时自愈 + F-074 异常日志服务端已读水位）

### 数据库迁移（单 head，SQLite & MySQL 8.0 双库幂等）
- 新增迁移：`20260903_ui_ack_state`（`down_revision = "20260902_drive_account_priority"`），幂等创建 `ui_ack_state` 表（`id`, `key` `String(64)` 唯一, `until_id` `Integer` 默认 `0`, `until_at`, `updated_at`），已验证升降级幂等。

### 稳定性与可观测性修复（R2-65 / R2-66）
- **R2-65（P1，彻底根治长任务占 SQLite 写锁导致前台保存 30s 超时 500）**：
  - `drive_account_lsdir_scan.py`：拆离 `_post_scan_commit()` 事务，先在短事务内写入 `lsdir_cache` 运行日志并立即 `db.commit()`，随后在独立会话中触发 `maybe_auto_generate_dl302_strm()`，绝不再把 18–27s 的 STRM 全量重建塞进写事务；
  - `dl302_strm.py`：`rebuild_dl302_strm()` 在 `.strm` 落盘 I/O 前提交释放事务；`maybe_auto_generate_dl302_strm()` 新增单实例互斥锁并与手动同步互斥，防止后台自动重建堆叠放大写锁；
  - `library_repair/service.py`：`preview_library_repair()` 在初始化分类规则后及每条 `identify_file()` 写 TMDB 缓存后立即提交释放写锁，消除扫描识别期间长达 4–5s 的写锁占用；
  - `db/drivers/sqlite.py` & `core/exception_handlers.py`：SQLite 默认 `busy_timeout` 从 30s 降至 **8s**（支持 `SQLITE_BUSY_TIMEOUT_MS` 覆盖）；全局异常处理器识别 `is_lock_error` 后快速返回 **HTTP 503 `DB_BUSY`**（「系统正在整理/刷新，请稍后重试」，带 `Retry-After: 3`），前端 `api/http.ts` 对写请求明确弹出「未保存：…」失败提示，不再静默。
- **R2-66（P1，卡死请求与工作流步骤可观测及超时自愈）**：
  - `middlewares/timing.py`：所有 `/api/` 请求（除 `/api/health`）进入时立即输出 `rid=... start method=... path=...` 日志，超过 5 秒的慢请求自动追加 `WARNING slow` 日志；
  - 新增 `services/task_heartbeat.py` 轻量内存心跳注册表，`GET /api/system/overview` 的 `queue` 新增 `active_tasks` 与 `longest_unbeaten_task`；
  - `services/workflows/engine.py`：每个工作流步骤接入步骤级超时（`timeout_seconds`，默认 `120s`，支持步骤级覆盖）与独立子会话守护执行；超时自动标记步骤与运行 `failed`、写入 `operation_logs(module="workflow", action="timeout", status="failed")` 并立即释放工作流锁，避免卡死 5 分钟以上拖垮整站。

### 新增核心功能（F-074）
- **F-074（P2，异常运行日志「已读水位」机制，看完不再重复提醒）**：
  - 新增 `models/ui_ack_state.py`、`services/ui_ack.py` 及路由 `POST /api/operation-logs/ack`（`TASK_WRITE`）、`GET /api/operation-logs/ack-state`（`TASK_READ`）；水位只按 `status='failed'` 日志单调推进（`max()` 幂等），不受日志保留清理影响；
  - `GET /api/operation-logs/summary` 与 `GET /api/system/overview` 的 `oplogs` 扩展返回 `failed_new`、`acked_until_id`、`acked_at`（保留全部旧字段兼容）；
  - 前端 `HomePage.vue` 提醒条改为仅当 `failed_new > 0` 渲染（「24h 异常日志 N 条 · 新增 M」），新增「标记已读」勾按钮、X 按钮持久化至 `sessionStorage`；`HeaderLogButton.vue` 红点改用 `failed_new`；`OperationLogsPage.vue` 访问 `?ack=1` 时静默标记已读并清理 URL 参数，三处通过事件实时联动。

### 验证基线
- 单一 Alembic head：`20260903_ui_ack_state`（已实测 `downgrade -> upgrade` 幂等）；实测 OpenAPI 路径数：**285**；定向后端回归测试（`test_v2100_r265_r266_f074.py` + `test_v292_fixes.py` + `test_v291_fixes.py`）**12/12 通过**；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.9.2] - 2026-11-28（R2-64 库内重整综艺保护与双端重名冲突防护 + R2-61 内置聚合裸数组兼容 + R2-62 搜索异常脱敏控长）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260902_drive_account_priority`（SQLite & MySQL 8.0 平滑升级）。

### 缺陷修复（R2-64 / R2-61 / R2-62）
- **R2-64（P0，F-062 全库预览综艺多版本撞车与防丢数据双端护栏）**：
  - **双端重名冲突防护（`preview` + `apply`）**：`preview_library_repair` 新增全计划目标路径聚合校验，凡同一 `dst_path` 被 ≥2 个源文件占用，全部可执行项自动降级为 `conflict`（`selected=false`）并写明 `目标名冲突：N 个源文件指向同一目标`；`apply_library_repair` 执行前再次按批次预检重名与 `claimed_dst_paths` 去重，命中冲突一律拦截跳过（计入 `conflicts`/`failed`），结构性杜绝覆盖丢数据。
  - **默认排除综艺分类（`include_variety=false`）**：`POST /api/library-repair/preview` 新增 `include_variety: bool = False`（默认跳过综艺分类并返回 `skipped_variety` 统计），防止误重整含「沉浸版/加更版/抢鲜版/上下期」的综艺目录；
  - **显式放行综艺保留原文件名**：`include_variety=true` 时仅整理目录并保留原文件名（普通剧集/电影亦透传 `suffix_tags`），且仍受双端重名冲突护栏保护。
- **R2-61（P1，内置聚合 `net` 源兼容裸 JSON 数组与透明过滤计数）**：
  - `resource_search_providers.py` 新增 `extract_net_search_items()`，兼容上游真实返回形状：裸 JSON 数组 `[{taskname, shareurl, type, verify}, ...]`、顶层 `dict`（`data`/`items`/`result`/`list`）及嵌套 `code/data` 包装；同步将 `type` 归一化（如 `baidupan` → `baidu`、`yidong`/`mobile` → `cloud139`）用于高效预过滤；
  - `GET /api/resource-search/health` 同步复用该解析器，健康时返回 `ok: true`、`item_count` 与 `连接正常（N 条）`；
  - `fetch_task_suggestions` 对缺少对应网盘账号而被过滤的条目在 `message` 中明确输出 `已过滤 N 条（无对应网盘账号）`，不再静默消失。
- **R2-62（P2，搜索异常严禁泄露上游响应体 / URL / 提取码）**：
  - 新增 `_sanitize_provider_error()` 与 `ProviderResult.error_class` / `detail_debug`：用户可见 `error` / `message` 仅返回干净人话短句（剥离任何 URL、`?pwd=` 与 JSON 片段），原始响应片段与 `rid` 仅写入 `logger.debug`；多源失败按来源归并去重并控长。
- **构建脚本默认值同步**：`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.9.2`。

### 验证基线
- 单一 Alembic head：`20260902_drive_account_priority`；实测 OpenAPI 路径数：**283**；定向后端回归测试（`test_v292_fixes.py` + `test_v291_fixes.py` + `test_v290_features.py` + `test_v280_fixes_and_features.py`）**27/27 通过**；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.9.1] - 2026-11-28（R2-60 库内重整/回滚后 STRM 自动重建 + R2-59 残渣标题跳过语义 + R2-28 季目录清洗与乱序归并）

### 数据库迁移
- 本版本零 DDL、零迁移，沿用单一 Alembic head：`20260902_drive_account_priority`（SQLite & MySQL 8.0 平滑升级）。

### 缺陷修复（R2-60 / R2-59 / R2-28）
- **R2-60（P1，F-062 库内重整与回滚后 STRM 重建必失败）**：
  - 修复 `library_repair/service.py` 中 `apply_library_repair` 与 `rollback_library_repair` 按旧签名传入 `full=True, prune_orphans=True` 导致 `TypeError` 的问题，统一改为 `rebuild_dl302_strm(db, trigger="library_repair")` 与 `rebuild_dl302_strm(db, trigger="library_repair_rollback")`（内部 `_write_strm_files` 默认开启 `prune_orphans=True`）；
  - 事务提交后、调用 `rebuild_dl302_strm` 前，真实网盘账号自动先同步刷新目标 `root` 的 `lsdir` 缓存（`trigger_strm=False` + `db.expire_all()`），确保重整/回滚后 `.strm` 路径即时生效、无需手工补全量同步；
  - `rebuild_dl302_strm` 返回体补齐 `total_files` 字段（与 `generated_files` 一致）。
- **R2-59（P3，`needs_confirm` 残渣标题误报「TMDB 未配置」）**：
  - `monitor_organize/identify.py` 中 `_search_candidates()` 区分 `"skipped_invalid"`（标题无效/残渣，无可用检索词）与 `"unconfigured"`（TMDB API Key 未配置）；空 query 时不再误报「TMDB 未配置」，输出明确文案 `标题无效（残留 \`xxx\`），已跳过 TMDB 检索`，真实未配置 TMDB 时仍准确返回「TMDB 未配置」。
- **R2-28（带画质/音轨后缀季目录防残渣 + 库内重整两遍聚类乱序归并）**：
  - `identify.py` 扩展 `_TECH_TOKENS` / `_TECH_TOKEN_RE`（补齐 `dl`、`blu`、`ray`、`ma`、`hd`、`dovi`、`sdr`、`10bit` 等）并移除 `work_title_from_parent()` 含声道残渣的危险回退分支，先去装饰/声道/画质标签再判结构目录，彻底杜绝 `5 1`、`MA`、`Blu Ray` 等残渣；
  - `library_repair/service.py` 组级归一升级为两遍聚类（先聚正常作品组，再将残渣目录在同级唯一非残渣剧集组且无集号冲突时归并），彻底消除按目录名排序扫描时 `5 1` 排在 `夜曲 (2026)` 之前导致无法自动归并的顺序依赖缺陷。
- **构建脚本默认值同步**：`deploy/build-image.sh` 默认 `IMAGE_TAG` 同步更新为 `v2.9.1`。

### 验证基线
- 单一 Alembic head：`20260902_drive_account_priority`；实测 OpenAPI 路径数：**283**；定向后端回归测试（`test_v291_fixes.py` + `test_v290_features.py` + `test_v270_fixes_and_features.py` + `test_monitor_organize_grouping.py`）**32/32 通过**；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.9.0] - 2026-11-28（v2.8.0 实测缺陷 R2-56~R2-58 闭环 + 配置一键克隆 + 三方差集对账 + 115 磁力离线闭环 + F-071 通知重试去重）

### 数据库迁移
- 本版本无需新增数据库表或列，沿用单一 Alembic head：`20260902_drive_account_priority`（SQLite & MySQL 8.0 零变更平滑升级）。

### v2.8.0 实测缺陷全闭环（R2-56 / R2-57 / R2-58）
- **R2-56（P0，库内重整预览/执行 500）**：修复 `library_repair/service.py` 对 `operation_logs.write_operation_log()` 返回的 `int` 主键误读 `.id` 引发 `AttributeError`（同步修复 `preview_library_repair` 与 `apply_library_repair` 两处），彻底解锁 F-062 库内重整。
- **R2-57（P3，维护清理参数语义安全）**：`POST /api/system/maintenance/cleanup` 升级为同时兼容 Query 参数与 JSON Body（`MaintenanceCleanupIn`），任一处传入 `dry_run=true` 均安全走预览模式，杜绝传 JSON body `{"dry_run":true}` 被忽略导致误删。
- **R2-58（P2，天翼 302 令牌短信推进入口）**：
  - `Cloud189Adapter` 新增隔离会话 `start_open_token_auth()` 并在 `send_sms()`/`submit_sms()` 接入 `stage="open_token"` 独立短信二次校验 → `getSessionForPC.action` 换取 `refresh_token` 闭环（绝不破坏已登录 SSON，同时修复 `submit_captcha`/`submit_sms` 缩进缺陷）；
  - 新增 `POST /api/drive-accounts/{id}/auth/open-token/start` 接口与前端网盘账号卡「获取 302 令牌」一键入口（遇二次校验自动弹出短信验证码弹窗）。

### 新增核心功能
- **配置一键克隆（追剧任务 / 监控整理任务 / 工作流）**：
  - 后端新增 `POST /api/tasks/{id}/clone`、`POST /api/monitor-organize/tasks/{id}/clone` 与 `POST /api/workflows/{id}/clone`，自动附加「`- 副本`」后缀、默认 `enabled=false` 防止误跑（追剧克隆自动绕过 shareurl 防重守卫，工作流克隆自动生成新 `uid` 与独立 Webhook 密钥）；
  - 前端在 [TaskCard.vue](./frontend/src/components/business/drama/TaskCard.vue)、[OrganizeTasksSection.vue](./frontend/src/components/business/monitor/OrganizeTasksSection.vue) 与 [WorkflowsPage.vue](./frontend/src/pages/WorkflowsPage.vue) 均新增一键克隆入口。
- **「网盘目录缓存 ↔ 本地 STRM ↔ 外部媒体库」三方差集对账与一键修复**：
  - 新增 `services/three_way_reconcile.py` 与 `GET /api/dl302/reconcile/three-way`、`POST /api/dl302/reconcile/repair`，一次性对比网盘缓存应有 STRM（A）、磁盘实有 STRM（B）及已启用 Emby/Plex/飞牛刷新水位（C），精准定位「缺 STRM」「孤儿 STRM」「待刷新外部媒体库」三类差集；
  - 前端「302/STRM 运维」新增第 5 分栏 **「三方差集对账」**（`ThreeWayReconcileCard.vue`），支持一键增量补生成缺失 STRM、孤儿安全移入 `.trash/` 与触发全部外部媒体库刷新。
- **F-067 磁力离线下载完整闭环（115 实调对接 + 定时轮询 + 完成后自动唤醒整理）**：
  - 修复并升级 `Cloud115Adapter` 离线提交/查询/列表接口（统一改用 `self.auth_session` 与 `DEFAULT_HTTP_TIMEOUT`，自动获取 `uid`/`sign`/`time` 对接 `115.com/web/lixian/`）；
  - 新增 `services/offline_downloads.py` 与 `/api/offline-tasks`（列表、创建并提交、手动重试提交、手动轮询、删除），接入后台调度器每 5 分钟自动轮询进度（`poll_offline_downloads`），离线完成后自动匹配同账号/同目录离线监控源并唤醒关联整理任务，`operation_logs` 新增 `offline_download` 模块留痕；
  - 前端「追剧任务」页顶栏新增 **「追剧转存任务 | 磁力离线下载（115）」** 双模式切换与 `OfflineTasksSection.vue` 离线管理面板。
- **F-071 通知发送增强（失败渠道 3 次退避重试 + 120s 同事件去重 + 夜间静默窗口）**：`services/notifications/sender.py` 仅对失败渠道执行指数退避重试（不重复推送已成功渠道），自动过滤 120 秒内相同内容通知并遵守已配置的夜间免打扰时段。

### 验证基线
- 单一 Alembic head：`20260902_drive_account_priority`；实测 OpenAPI 路径数：**283**；定向回归测试 `tests/test_v290_features.py`（7 项全覆盖）全部通过；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.8.0] - 2026-11-28（R2-40~R2-55 全量缺陷修复 + A+C 融合①自定义首页大改版 + F-065/066/067/068/064c-2 新功能）

### 数据库迁移（单 head，SQLite & MySQL 8.0 双库幂等）
- 新增迁移 `20260902_drive_account_priority`（`down_revision = "20260901_keyword_rss_tmdb_subs"`）：
  - `drive_accounts` 新增 `priority` 列（`Integer NOT NULL DEFAULT 100`，1–999 越小越优先，用于 F-066 多网盘账号优先级与跨网盘搜源择优）；
  - 严守 MySQL 8.0 DDL 红线（`Text` 无 `server_default`、索引 `String <= 512`、空库升降级幂等通过）。

### 实测缺陷与隐患全量闭环（R2-40 ~ R2-55）
- **P0 / P1 核心功能与天翼认证彻底修复（R2-40 / R2-44 / R2-46 / R2-47 / R2-48 / R2-49）**：
  - **R2-40（P0）**：修复 `library_repair/service.py:_scan_remote_video_files` 调用 `scanner.is_video_name(name)` 漏传 `exts` 引发 `TypeError` 导致「库内重整」预览必败；
  - **R2-44 & R2-48（P1）**：`Cloud189Adapter` 拦截掩码占位 Cookie 避免阻断密码登录、加固 `_check_cookie_login_ok` 校验 `res_code` 与有效 `userId`、统一 `init()`/`submit_captcha()`/`submit_sms()` 返回布尔值；扫码有效 SSON 后先获取用户信息再用隔离会话补换 open token，杜绝二次校验失败清空已登录主会话；
  - **R2-46（P1）**：修复 `_normalize_account_payload` 局部更新丢失未提交键（如 `username`/`password`），未提交字段继承原值、显式空串清空、`****` 保留原密钥；
  - **R2-47（P1）**：打通天翼短信验证码透传至 `_open_token_login_submit`，新增 `token_pending` 状态提示与 `auth_sms_submit`/`auto_disable` 运行日志埋点；
  - **R2-49（P1）**：新增 `GET /api/drive-accounts/{id}/references` 引用统计；账号改名同事务级联更新监控源/追剧任务/豆瓣订阅/MoviePilot 订阅并返回 `refs_updated`；删除被引用账号默认返回 `409 DRIVE_ACCOUNT_IN_USE`，仅在前端二次确认 `force=true` 时安全停用关联配置并清理目录缓存（绝不误删业务任务与网盘文件）。
- **P2 / P3 稳定性、缓存熔断与数据治理（R2-41 ~ R2-43 / R2-50 ~ R2-55）**：
  - **R2-41**：`NetSearchProvider` 搜索与健康探测严格校验真实 JSON 与 `data` 列表并附 200 字符摘要，消除 HTTP 200 非 JSON 假绿；
  - **R2-42**：天翼缺 `refresh_token` 时跳过 `dl302` 重载并按小时节流调试日志，消除重复告警噪声；
  - **R2-43**：整理后刷新目录缓存改为 `trigger_strm=False` 交由 `generate_strm` 统一执行，消除二次生成将新增文件计为 `unchanged` 导致计数归零；
  - **R2-50**：创建任务新增 `(shareurl, task_type)` 防重复守卫（冲突返 `409 TASK_DUPLICATE_SHAREURL`，`force=true` 显式放行）；
  - **R2-51**：资源搜索新增 300 秒内存缓存（含优先级签名，`refresh=1`/`deep=1` 绕过）与源级熔断器（连续失败 3 次跳过 10 分钟）；
  - **R2-52**：新增 `POST /api/dl302/strm/reconcile` 与每日 `04:17` 自动孤儿 `.strm` 对账，将孤儿文件安全移入 `<strm_root>/.trash/<ts>/` 绝不硬删；
  - **R2-53**：新增 `GET /api/system/db-size`、`POST /api/system/maintenance/cleanup` 与每日 `04:30` 自动保留期清理（90 天 `operation_logs` / 180 天非 `planned` `monitor_file_records`）；
  - **R2-54 & R2-55**：新增 `backend/scripts/check_swallow.py` 静默异常静态巡检工具；新增 `app/core/http.py` 统一超时常量 `(3.05, 15.0)`，全仓 24 处缺失 `timeout` 的 `requests.*` 调用清零（AST 回归校验 = 0）。

### 核心新功能与首页交互大改版
- **A+C 融合① 自定义首页（`HomePage.vue` + `DramaCalendar.vue` + `DramaDashboard.vue` + `useHomeLayout.ts`）**：
  - 锁定 `1520px` 流体自适应画布（与悬浮顶栏同步）与紧致三卡影院 Hero + 实时 5 KPI 丝带、7 列正在热播海报墙、紧致 **7 列横排苹果周历**（`20×27` 迷你封套 + 底部进度条 + 点击 `+N 部更多` 原地展开 + 周/月分段切换 + **点击剧集卡弹出进度/网盘/最近执行速览与「立即执行一次 / 跳转任务配置」快捷操作**）、智能并排可拖拽分割线的「最近转存动态」时间轴与「存储空间分布」；
  - 接入 F-068 `/api/system/overview` **零占位条件式系统健康提醒条**（全健康时自动隐藏，仅在存在后台运行任务、启用网盘异常、STRM 前缀不匹配或 24h 失败日志时顶部浮现并一键直达处理页）；
  - 新增右下角悬浮「自定义首页」按钮与 99% 高清向上弹出面板：支持任意勾选显隐、**120fps GPU `translate3d` 长按丝滑拖拽重排**（弹窗行与首页卡片双向支持）、每块独立快捷 `S/M/L` 拉伸比例与左右分栏拖动，配置持久化至 `cloudautostrm_home_layout_v1`。
- **孤儿 STRM 对账与数据库维护可视化面板**：
  - 「302/STRM 运维 → 死链巡检与自愈」新增 **孤儿 STRM 对账与安全回收** 卡片（支持 Dry-Run 预览孤儿清单与一键安全移入 `.trash/` 回收区）；
  - 「系统设置 → 缓存管理 → 数据库维护」新增 **核心表体量观测与保留期清理** 面板（实时展示 6 张高频表行数、可调保留天数、Dry-Run 预览与一键清理并永久保护 `planned` 记录）。
- **F-065（网盘品牌图标与居中卡片式添加弹窗）**：新增全 10 大网盘 + 磁力专属渐变图标 `DriveIcon.vue`；`DriveAccountSheet.vue` 升级为居中 `900px` 弹窗，第一步提供可搜索网盘卡片网格与能力标签，第二步为账号凭据表单（含优先级与改名引用预警）。
- **F-066（多网盘账号优先级、跨网盘同内容聚合与跨网盘备用链接）**：全链按 `(priority, is_default, id)` 统一选号；新增 `services/resource_grouping.py` 自动剥离季集与画质噪声聚合跨网盘同内容资源并展示「同资源其他网盘」快捷切换；放开任务备用链接跨网盘限制。
- **F-067（磁力离线下载阶段二骨架）**：`BaseCloudDriveAdapter` 抽象离线原语并落地 115 骨架实现；`AdapterRegistry` 识别 `magnet:?xt=urn:btih:`；任务支持 `task_type="offline"`，搜源存在支持离线账号时保留磁力条目并标「需离线下载」。
- **F-068（首页聚合系统总览接口）**：新增 `GET /api/system/overview`（15 秒内存缓存、零重网络探活），一次聚合健康、账号、监控源、整理、工作流、24h 运行日志、STRM、搜索源快照、存储与运行队列。
- **F-064c-2（TMDB 影视发现多维筛选）**：`GET /api/media/tmdb/discover` 与 `MediaDiscover.vue` 新增年份区间、原产语言、多选类型片（OR/AND 切换）、最低评分筛选与 URL 持久化（即将上映自动标注不适用项）。

### 验证基线
- 单一 Alembic head：`20260902_drive_account_priority`；实测 OpenAPI 路径数：**273**；全量后端回归测试 **240 passed, 8 skipped, 0 failed**；发版前自审脚本 88 条无参 GET 冒烟 0 个 5xx、19/19 识别对抗矩阵通过、SSRF 静态扫描 0 风险、全仓无 `timeout` HTTP 请求 0 处；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.7.0] - 2026-11-28（全量缺陷 R2-24~R2-39 闭环 + F-057b/F-062/F-063/F-064 系列新功能 + 苹果液态玻璃 44px 暖金轻奢视觉终稿）

### 数据库迁移（单 head，SQLite & MySQL 8.0 双库幂等）
- 新增迁移 `20260901_keyword_rss_tmdb_subs`（`down_revision = "20260831_strm_sync_redundant_settle"`）：
  - 新建 `keyword_subscriptions`（F-064a 关键词定时搜源订阅）、`rss_subscriptions` 与 `rss_items`（F-064b RSS/Atom 片单发现订阅与去重明细）、`tmdb_subscriptions`（F-064c TMDB 榜单/公开片单/人物作品集订阅）；
  - 严守 MySQL 8.0 DDL 红线（`Text` 无 `server_default`、索引 `String <= 512`、空库升降级幂等通过）。

### 实测缺陷全量修复（R2-24 ~ R2-39）
- **整理、冗余区与网盘浏览（R2-24 ~ R2-29）**：
  - **R2-24 & R2-25**：`_move_to_redundant` 改为将 `.dup-<fid前8>` 置于扩展名之前（`stem.dup-xxxx.ext`）并返回真实文件 `dest_fid` 写入台账 `dst_fid`；冗余区还原/清理增加 `resolve_fid_by_lsdir` 兜底，清理仅在拿到有效 `fid` 且 `adapter.delete` 确认成功后才标 `purged=True`，根治假成功；
  - **R2-26**：`POST /api/sync-tasks/netdisk/browse` 对禁用/离线账号明确返回 `400` 并透出真实原因，对越出 `base_path` 的路径返回 `400 SYNC_NETDISK_OUTSIDE_BASE` 而非静默回退；
  - **R2-27 / R2-28 / R2-29**：季目录识别升级支持带画质/音轨后缀（如 `第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1`）自动上爬作品目录并屏蔽声道残渣（`5 1`/`7 1`），同时保护 `1917`/`2012` 纯数字片名；TMDB 检索支持双语标题拆分与年份 `±1` / `multi` 二次检索；`runner` 引入 `_normalize_prepared_groups` 组级标题/TMDB/分类归一，消除同剧同季分裂多目录。
- **网盘账号稳定性、安全与噪声治理（R2-30 ~ R2-36）**：
  - **R2-30 & R2-34**：`BaseCloudDriveAdapter.sanitize_cookie_header_pairs` 统一过滤非凭据路径键（`static_lsdir_cache_path`/`cas_root_dir` 等）并自动 URL 编码非 ASCII Cookie 值，消除 `latin-1` 崩溃，前端 Cookie 框同步实时中文告警；
  - **R2-31 & R2-35**：新增 `humanize_adapter_error` 将原始 `HTTPError` / 超时 / 编码异常转为中文指引并剥离内部接口路径，`Cloud189Adapter` 透传 `last_init_error`；
  - **R2-33**：`merge_preserved_secrets` 加固对任意含 `****` 脱敏占位符均保留原凭据，补齐 `ssoncookie`/`cookiejar`/`SSON`/`accessToken`/`refreshToken` 等密钥键；
  - **R2-36**：禁用账号不再触发 `dl302` 重载与预热噪声日志。
- **搜索源与订阅静默失败治理（R2-37 / R2-38 / R2-39）**：
  - `NetSearchProvider` 默认禁用并更名为「内置聚合」，全搜索源异常均通过 `ProviderResult.error` 与 `message` 显式透传；新增 `GET /api/resource-search/health` 健康检查接口与弹窗顶部实时状态条；`GET /api/tasks/suggestions` 异常诚实返回 `success=False`；`subscription_task_linker` 搜源失败显式记录 `search_error`。

### 新增核心功能（F-057b / F-062 / F-063 / F-064 / F-064a-c / F-064c-1）
- **F-057b（STRM 运维首屏整合与播放地址迁移向导）**：`Dl302Section.vue` 移至首屏「STRM 运维」四分栏（播放地址迁移 / 全量与增量同步 / STRM 生成与设置 / 死链巡检与自愈），清除界面内部编号，新增 3 步安全迁移向导（协议校验、禁子路径校验、`5226` 反代端口提醒、迁移后自动轻量巡检与一键回滚）。
- **F-062（库内重整）**：新增 `services/library_repair` 与 `/api/library-repair/{state,preview,apply,runs,runs/{id}/rollback}`，支持扫描已入库目录预览分裂合并、勾选应用移动（含可选空目录清理与增量 STRM 同步）及历史一键回滚；前端「监控整理 → 库内重整」Tab 已接入。
- **F-063（网盘账号可观测性与诊断日志）**：`operation_logs` 新增 `drive_account` 模块，自动记录账号增删改/探测/扫码异常（`scrub_sensitive_text` 零明文凭据泄露），网盘账号卡片新增「查看原因」诊断日志弹窗。
- **F-064（全网盘任务级自动搜源追更 + 显眼三选一来源入口）**：`drama_share_autoupdate` 泛化至全网盘（`extra.auto_search`）并接入定时调度与 `drama_auto_search` 运行日志；新建追剧抽屉顶部新增「从资源源搜索 / 粘贴分享链接 / 开启自动搜源」三选一快捷入口。
- **F-064a / F-064b / F-064c（关键词 / RSS / TMDB 三类扩展订阅）**：新增 `/api/subscriptions/{keyword,rss,tmdb}` 全套 CRUD、手动同步与 `*/15` 自动调度；RSS 订阅明确标注「仅用于影视发现并走网盘搜源转存，不支持 BT/PT 种子直下」；前端「订阅与播放中心」新增 3 个独立 Tab。
- **F-064c-1（影视发现页 TMDB 榜单直览）**：新增 `GET /api/media/tmdb/discover`，前端 `MediaDiscover.vue` 升级为「豆瓣榜单 / TMDB 榜单」双主 Tab（移除无搜索词禁用），内置「热门电影 / 热门剧集 / 高分榜 / 即将上映」快捷榜。

### 苹果液态玻璃 × 暖金轻奢视觉终稿（锁定 44px 宽大顶栏尺度，零新增外部依赖）
- **日间暖白丝缎（`#F5F3EE`）× 夜间暗房香槟金（`#09090B` / `#E6BF73`）**：重构 `styles/globals.css`，保留 `cas-x-theme` 本地存储键；
- **悬浮通透液态玻璃顶栏（`Header.vue` + `HeaderLogButton.vue`）**：`72px` 悬浮毛玻璃胶囊栏与 `1360px` 内容区像素级左右对齐，居中 44px 无边框悬浮导航胶囊（`15px` 字号），主功能下拉浮层升级为 **97% 高不透明度丝缎层** 彻底杜绝底层文字透出；
- **双栏平衡影院 Hero 与 Apple TV+ 无边框海报墙（`HomePage.vue`）**：左侧 Apple Spotlight 一体化搜索胶囊，右侧三张叠层真实海报舞台 + 液态玻璃实时运行状态胶囊；
- **Apple Health / macOS Bento 概览大盘（`DramaDashboard.vue`）**：5 张 KPI 卡片内置微图表（7 日节奏条、暖金面积曲线、环形存储进度表、14 段健康柱条、分布柱条），最近动态升级微缩剧集封套，存储容量升级 macOS 多段彩色占比条。

### 验证基线
- 单一 Alembic head：`20260901_keyword_rss_tmdb_subs`；实测 OpenAPI 路径数：**268**；全量后端回归测试 **227 passed, 8 skipped**，发版前自审脚本 86 条无参 GET 冒烟 0 个 5xx、19/19 识别对抗矩阵通过、SSRF 静态扫描 0 风险；前端 `vue-tsc -b && vite build` 零报错通过。

---

## [v2.6.0] - 2026-11-27（P0 锁冲突与天翼扫码止血 + 6 大已拍板功能 F-055/057/058/059/060/061 + 实用 P3 F-041/042/045）

### 数据库迁移（单 head，SQLite & MySQL 8.0 双库幂等）
- 新增迁移 `20260831_strm_sync_redundant_settle`（`down_revision = "20260830_ops_logs_sessions_backup"`）：
  - 新建 `strm_sync_state` 表（F-060 STRM 全量/增量同步状态与时间游标，含 `(account_id, root_dir)` 唯一约束）；
  - `monitor_sources` 新增 `settle_scans`（`Integer NOT NULL DEFAULT 0`，离线磁力源默认 `2`）；
  - `monitor_file_records` 新增 `stable_scans`（`Integer NOT NULL DEFAULT 0`，连续指纹停稳计数）；
  - `monitor_organize_tasks` 新增 `redundant_config`（`Text NULL`，无 `server_default`）；
  - 严守 MySQL 8.0 DDL 红线，空库升降级幂等通过。

### P0 止血修复（R2-21 / R2-22 / R2-23 + F-037 补埋点）
- **R2-21（彻底解决 SQLite 长事务写锁冲突 `database is locked`，同步闭环 R2-16 / R2-18 / BUG-033 / R2-17）**：
  - `monitor_organize/runner.py` 在执行 `run_post_actions` 前落库统计/日志并 `db.commit()` 释放 SQLite 写锁；
  - `media_post/strm.py:_refresh_target_lsdir_cache_if_needed()` 与 `workflows/modules.py`（`_run_refresh_cache`/`_run_strm_generate`）入口主动提交释放上层事务；
  - `workflows/engine.py` 在每个工作流步骤进入 handler 前与结束后均执行 `db.commit()`；
  - `drive_account_lsdir_scan.py` 为所有 `SessionLocal()` 缓存写入增加 `is_lock_error()` 退避重试，修复早期失败分支 `target_specs` 未初始化导致的 `UnboundLocalError`，并补齐 **F-037 附录 B.3** `module="lsdir_cache", status="failed"` 失败运行日志埋点。
- **R2-22（天翼云盘扫码必过期一行修复）**：`cloud189_adapter.py:start_qrcode_auth` 请求 `image.do` 时由误传 `encode_uuid` 改为传 `getUUID.do` 返回的完整 `qr_uuid`，不再返回「已失效」占位图。
- **R2-23（pnpm 9 构建零手工补丁）**：`frontend/pnpm-workspace.yaml` 补齐 `packages: ['.']`，国内源 Docker 构建一步通过。

### 6 大已拍板新功能（F-055 / F-057 / F-058 / F-059 / F-060 / F-061 阶段一）
- **F-055（L1 出站代理）**：新增 `core/outbound.py` 与 `/api/outbound/{proxy,proxy/test,egress}`，支持 `http/https/socks5/socks5h`、按作用域（`drive_api/tmdb/ai/notify/subreq`）生效、内网 CIDR/主机 `no_proxy` 自动直连放行、密码脱敏（`***`）与加密落库、SSRF 元数据/危险端口校验、出口公网 IP 与延迟实测；前端「系统设置 → 出站代理」已接入。
- **F-057（`.strm` 播放地址原地批量替换）**：新增 `dl302_strm.audit_strm_prefixes()` / `rewrite_strm_prefix()`、`GET /api/dl302/strm/prefix-audit`、`POST /api/dl302/strm/rewrite-prefix` 与 CLI 兜底脚本 `python -m app.scripts.rewrite_strm_prefix`；原地替换首行 `scheme://host[:port]`（保留中文与 `%20` 路径、不读缓存、不动 manifest、幂等、支持 dry-run 预览与 ZIP 自动备份）；前端 302 页 STRM 面板新增不匹配告警条与批量替换卡片。
- **F-058（首页顶栏右上角运行日志快捷按钮）**：抽出公共权限函数 `lib/permission.ts`，新增 `HeaderLogButton.vue`（24h 失败数红点徽标 `9+`、`document.hidden` 自动暂停轮询、`Alt+L` 快捷键、点击深链 `/logs?status=failed`），`OperationLogsPage.vue` 支持从 URL query 初始化筛选状态。
- **F-059（网盘冗余区 `/冗余`）**：`conflict_policy` 新增 `"redundant"`（默认同级 `/冗余` 目录，强制校验禁止与源/目标目录重叠嵌套）；同名同大小（±1%）重复文件自动移入 `/冗余/YYYY-MM/.../*.dup-<fid前8>`（绝不删除源文件），同名不同大小自动标 `needs_confirm` 防误移 4K/1080p；新增 `/api/monitor-organize/redundant/{stats,items,{id}/restore,purge}` 台账/还原/清理接口与前端「监控整理 → 冗余区」Tab。
- **F-060（STRM 显式全量/增量同步）**：新增 `run_strm_sync()`、`POST /api/dl302/strm/sync` 与 `GET /api/dl302/strm/sync/state`；全量同步默认 `prune_orphans=false`（不删旧文件，勾选才清理并先自动备份 manifest），增量同步前置刷新缓存（失败明确报 `cache_refresh_failed`）并合并 manifest 绝不删，支持并发互斥锁；前端 302 页 STRM 面板新增「全量同步」「增量同步」双按钮与上次同步时间展示。
- **F-061（离线磁力目录监控·阶段一）**：监控源新增 `"offline"` 类型（默认 `settle_scans=2` 与 `.td/.!qb/.part/...` 未完成后缀黑名单 + `sample/` 杂文件与 0 字节过滤）；扫描器按文件指纹递增/清零 `stable_scans`，整理引擎按 `stable_scans >= settle_scans` 做停稳判定并统计 `waiting_settle`；前端「监控源」弹窗支持离线磁力模式与常用目录快捷预设。

### 实用 P3 功能补齐（F-041 / F-042 / F-045）
- **F-041（整理看板与人工复核前端）**：监控整理页新增「整理看板」Tab（`OrganizeBoardSection.vue`），直连后端 `board` / `override` / `batch-override` 接口，按作品→季→分集可视化审阅、仅看人工复核队列、单条锁定改绑与批量跳过/恢复。
- **F-042（通知中心升级）**：新增 `GET /api/notifications/channels`（零密钥渠道状态摘要）与 `GET/PUT /api/notifications/templates`（事件开关矩阵、标题/正文模板变量、夜间免打扰与聚合窗口），前端「设置 → 通知配置」底部直接可配。
- **F-045（追剧进度视图）**：新增 `GET /api/tasks/progress-summary`，前端「追剧任务」页新增可一键展开的「追剧进度视图」（总任务/追更中/已完结/累计入库与单剧进度条）。

### 发版前自审额外修齐
- 发现并修复 `drive_account_lsdir_scan.py` 两处早期失败分支访问未初始化 `target_specs` 的 `UnboundLocalError`；
- 发现并修复 `dl302_strm.py` 备份路径属性 `settings.resolved_app_data_dir` 与 `tasks.py /progress-summary` 的 `TaskSavepathSnapshot.task_uid` 关联键；
- 同步修复 `OrganizeBoardSection.vue` 预检字段类型对齐（`precheck.total` / `precheck.override_count`）。

---

## [v2.5.0] - 2026-11-27（平台与可观测性大版本：F-037 运行日志中心 + F-038 调度配额 + F-005 跨进程锁 + F-047 探针指标 + F-043/F-050 备份配置 + F-048 会话安全 + F-053/F-054 播放会话与加速 + F-039 STRM 自愈）

### 数据库迁移（单 head，SQLite & MySQL 8.0 双库幂等）
- 新增迁移 `20260830_ops_logs_sessions_backup`（`down_revision = "20260829_monitor_locks_and_crypto"`）：
  - 新建 `operation_logs` 与 `operation_log_entries`（F-037 统一运行日志主表与明细表）；
  - 新建 `workflow_task_locks`（F-005 工作流跨进程数据库互斥与停止信号表）；
  - 为 `playback_records` 增量补齐 `session_id`、`method`、`bytes_sent`（`BigInteger`）、`resolve_ok`、`resolve_reason`（F-053 / L4 播放会话聚合字段）；
  - 严格遵守 MySQL 8.0 DDL 红线（`Text` 列无 `server_default`、索引 `String <= 512`、`BigInteger` 字节计数、升降级全幂等）。

### 第一波：可观测性与调度底座（F-037 / F-038 / F-005 / F-047）
- **F-037（统一运行日志中心）**：新增 `services/operation_logs.py` 与 `/api/operation-logs`（列表筛选、24h 汇总、明细与日志条、按保留期清理），接入工作流、STRM 生成、CAS 提交、NFO 刮削、目录缓存刷新、消息通知、MoviePilot 订阅同步、HDHive 签到、播放日志采集、备份恢复、STRM 死链巡检等核心模块；前端新增 `/logs`「运行日志与运维」独立页面（挂入系统分组，保持一级 6 组导航）。
- **F-038（全局调度与配额中心）**：新增 `services/quota_scheduler.py` 与 `/api/scheduler-quota/{status,config,pause,resume}`，提供全局调度一键暂停/恢复、全局并发闸门、单账号并发上限与 QPS 令牌桶限流，定时工作流自动感知全局暂停态。
- **F-005（工作流跨进程 DB 锁与启动回收）**：`workflows/engine.py` 升级为 `WorkflowTaskLock` 数据库跨进程互斥与停止标记，并在 `main.py` lifespan 启动阶段执行 `release_all_workflow_locks_on_startup()`，防止多 worker 或异常重启残留死锁。
- **F-047（Prometheus 指标与依赖连通性探针）**：`/api/metrics` 保留 JSON 默认返回，同时支持 `?format=prometheus`、`Accept: text/plain` 与独立 `/api/metrics/prometheus` 导出标准 Prometheus 文本指标（含 `cloudautostrm_up`、账号数、24h 日志、302 播放延迟/命中率、STRM 索引与配额状态）；新增 `GET /api/health/probes` 汇总数据库、内置 `dl302`（:9000/:9001）、网盘账号、TMDB、AI 识别与外部媒体库目标状态（零密钥泄露）。

### 第二波：运维备份、配置即代码与安全会话（F-043 / F-050 / F-048）
- **F-043（一键备份与恢复）**：新增 `services/backup_restore.py` 与 `/api/backup/{list,create,{filename}/download,{filename}/restore,{filename}}`，在线打包 SQLite 快照、`secrets.json`、脱敏配置快照与 `manifest.json`（SHA256 校验清单），恢复支持 `dry_run` 预检并强制在落盘前自动创建 `pre-restore` 安全快照；严格校验文件名防路径穿越。
- **F-050（配置即代码）**：新增 `GET /api/backup/config-export`（自动脱敏密钥）与 `POST /api/backup/config-import`（支持 `dry_run=true` 差异预览与幂等应用 `system_configs`、`quota_scheduler`、`monitor_sources`、`workflows`）。
- **F-048（安全状态与活跃会话管理）**：新增 `GET /api/backup/security-status`、`GET /api/auth/sessions`、`DELETE /api/auth/sessions/{token_id}` 与 `POST /api/auth/sessions/revoke-others`，展示 Fernet 加密与会话态势，支持踢下线指定设备或一键注销其他全部设备（严禁泄露 `token_hash`）。

### 第三波：播放日志会话化、播放加速配置与 STRM 自愈（F-053+L4 / F-054 路线 D / F-039）
- **F-053 + L4（STRM 播放申请日志会话化）**：`playback_collector.py` 与 `playback_records.py` 按 `(client_ip, file_path, 10 分钟窗口)` 生成 `session_id` 并落库 `method` / `bytes_sent` / `resolve_ok` / `resolve_reason`，新增 `GET /api/playback/sessions` 将播放器多段 Range/探针请求折叠为「1 次播放 = 1 行」；302 代理页新增「播放日志」Tab。
- **F-054 路线 D（片头首段 LRU 缓存与加速配置，无 Go `dl302` 源码边界）**：在 `v2.4.0` 路线 C（Nginx `/dl/` 零缓冲直通 + `upstream keepalive 32`）基础上新增 `services/playback_accel.py` 与 `/api/playback/{accel-config,stream-cache-stats,stream-cache/clear}`，提供片头首段磁盘 LRU 缓存引擎与参数可视化管理（明确不修改预编译 Go 二进制 `/app/dl302`）。
- **F-039（STRM 死链巡检与一键自愈）**：新增 `services/strm_health.py` 与 `POST /api/dl302/strm/health-check`，扫描空 `.strm`、非法 URL、lsdir 缓存缺失及可选 HTTP 探测（内置 SSRF 校验），支持 `auto_heal=true` 一键触发 `rebuild_dl302_strm` 重建修复；302 代理页 STRM 面板已接入扫描与一键自愈按钮。

### 发版前自审额外修齐
- 修复 `backup_restore.py` 中 `is_encrypted` 导入名与 `RefreshToken.revoked_at` 列名，补齐 `SystemConfig.config_key` / `config_json` 列名对齐；
- 修复 `strm_health.py` 调用 `rebuild_dl302_strm(trigger=...)` 参数名，并为 `probe_http=True` 补齐 `validate_outbound_url` SSRF 边界防护；
- 修复 `OperationLogsPage.vue` 备份下载改走带 JWT 鉴权的 Blob 下载，消除无 Token 直链 401 问题。

---

## [v2.4.0] - 2026-11-27（无人值守全链路 P0 闭环：R2-16~R2-20 + BUG-033 + L1/L2/L3 播放日志修复 + F-054 路线 C 代理加速）

### 无人值守核心链路 P0 闭环（R2-16 ~ R2-20 + BUG-033/F-013）
- **R2-19（子目录分享免配正则自动转存）**：`DramaTaskExecutor.execute()` 检测分享根目录无视频文件且包含子目录（主流夸克/115/阿里文件夹分享或仅夹带 `.txt`/`.jpg` 广告图）而未配置 `update_subdir` 时，自动启用默认递归子目录转存（不再静默转存 0 个文件却报 `success`）；若子目录转存全部失败（`transfer_count == 0` 且有失败计数）明确抛错落 `failed`。
- **R2-20（`task_type=generic` 真实转存与默认类型对齐）**：`TaskCreateIn`（`schemas/task.py`）默认 `task_type` 由 `"generic"` 改为 `"drama"`；`TaskExecutor` 对存量或 API 创建的 `generic` 任务同样走真实转存与后置钩子，不再落入仅 `get_detail()` 建树的空转分支；工作流 `_run_drama_tasks` 同步兼容 `drama`/`generic` 任务。
- **R2-17（工作流 `strm_generate` 修复）**：修复 `workflows/modules.py:_run_strm_generate` 调用不存在的 `run_strm_for_items` 导致 `AttributeError` 必失败问题，改调 `media_post.strm.generate_strm()` 并在 `media_post/strm.py` 提供 `run_strm_for_items` 向后兼容别名，真实透传 `ok`/`message`/`reason`/日志明细。
- **R2-16 + R2-18 + BUG-033/F-013（静态缓存子树定向刷新 + 0 目录拒假成功）**：
  - 修复 `drive_account_lsdir_scan.py:_build_requested_target_specs()`：当 `allow_static_path_rescan=True` 时精确扫描目标子路径（不再被 `continue` 丢弃，也不覆盖整个 `static_base_path` 的全扫状态标记）；
  - `media_post/strm.py` 在整理 `apply` 后前置刷新缓存必传 `allow_static_path_rescan=True`（并修复自审发现的 `task.action_type` 字段名），若 `scanned_dirs == 0` 明确记错误日志并触发 `reason: "cache_stale"`；
  - `workflows/modules.py:_run_refresh_cache` 改为同步执行 `refresh_drive_account_lsdir_paths(..., allow_static_path_rescan=True)` 并消费上游 `monitor_organize` 产出的 `organize_targets`，确保「整理 → 刷缓存 → 生成 STRM」3 步工作流顺序落盘且 `scanned_dirs == 0` 时步骤必报 `failed`。

### 播放遥测修复与流媒体直通加速（L1 / L2 / L3 + F-054 路线 C）
- **L1（补齐成对播放请求丢失的 User-Agent）**：`playback_collector.py` 归一化 `"-"` 为 `None`，并对同批次/15 秒窗口内同 `(client_ip, file_path)` 成对请求的空 UA 自动回填（如 Emby/Lavf 后续分片请求），消除一半记录归入 `unknown` 的失真。
- **L2（严格拆分换链首包耗时 `link_ms` 与流式传输耗时 `stream_ms`）**：Nginx `dl302_json` 新增 `$upstream_header_time`、`method`、`range` 字段；`playback_collector.py` 用 `upstream_header_time - upstream_connect_time` 计 `link_ms`、剩余媒体流发送时间计 `stream_ms`（并兼容旧日志大包回落），`playback_records.py` 热点/趋势平均耗时按首包换链口径统计，彻底消除 1 GB 传输拉歪 `avg_ms` 的问题。
- **L3（播放日志秒级可见）**：`task_scheduler.py` 采集频率由 60 秒提升至 **10 秒**（`IntervalTrigger(seconds=10)`），同时 `GET /api/playback/{records,stats,analytics}` 接入 2 秒节流按需触发采集，刚播完即可在界面/API 立即查到。
- **F-054 路线 C（Nginx `/dl/` 零缓冲直通 + 长连接复用）**：`fork-full/default` 新增 `upstream dl302_backend`（`keepalive 32`）并在 `location ^~ /dl/` 启用 `proxy_buffering off`、`proxy_request_buffering off`、`proxy_max_temp_file_size 0`、`sendfile on`、`tcp_nopush on`、`tcp_nodelay on`，消除 Nginx 缓冲层吞吐损耗。

---

## [v2.3.2] - 2026-11-27（BUG-037 二维码 v7+ 修复 + 第二轮全功能检测 16 项全闭环 + 发版前自审加固）

### P0 核心修复（BUG-037 二维码编码器与扫码体验）
- **BUG-037（二维码 Version ≥ 7 对齐图形漏画修复）**：修复 `backend/app/utils/qrcode_svg.py` `_place_function_patterns()` 用 `is_func[r][c]` 跳过对齐图形导致定时图形第 6 行/列上的对齐图形在 Version 7–15 漏画 40/82 格、手机扫码无反应的根因（改为仅跳过三个定位角 `{(6, 6), (6, size - 7), (size - 7, 6)}`）；新增 `tests/test_qrcode_svg.py` 逐版本校验 ISO/IEC 18004 容量与对齐图形矩阵（覆盖 Version 1–15 及 196 字节真实夸克登录 URL，并附带 `zxingcpp` 独立解码回读用例），同步惠及夸克 / 115 / 天翼 / 阿里云盘 4 套离线扫码。
- **二维码轮询口径统一与 300s 倒计时**：账号级 `POST /api/drive-accounts/auth/{session_id}/qrcode/poll` 与预建 `POST /api/drive-accounts/auth/qrcode/{session_id}/poll` 统一为「未确认 → `200 {confirmed:false, status:"WAITING"}`，确认 → `200 {confirmed:true}`，会话失效/过期 → `410`」；`QUARK_WEB_QR_TTL` 默认由 180 秒提升至 **300 秒**，前端 `DriveAccountAuthDialog.vue` 与 `DriveAccountSheet.vue` 同步新增实时 `MM:SS` 有效期倒计时与过期提示。

### 识别引擎全面升级（BUG-R2-01 ~ BUG-R2-09 + 自审补强）
- **BUG-R2-01 & BUG-R2-08（结构目录/挂载路径污染根治）**：`work_title_from_parent()` 遇到库/分类/挂载目录（如 `电影`/`外语电影`/`电视剧`/`转存目录`/`下载`/`data`）立即停止向上攀爬；`parse_media_name()` 与 `/identify/test` 统一走 `work_title_from_parent` 并在终态断言禁止 `/` 路径或目录继承结构词充当作品名。
- **BUG-R2-02 & BUG-R2-03（TMDB 误命中防护 + 纯数字片名支持）**：`1917.2019.1080p.mkv` / `2012.2009` / `1984.1984` / `Blade.Runner.2049.2017` 保留片名数字并交由 TMDB 校验（未过 TMDB 维持待确认）；`_search_candidates` 增加结构/泛词黑名单；`_apply_tmdb_stage` 启用分层阈值（`>= 0.75` 直接采用，`0.55–0.75` 仅年份精确匹配时采用，无年份非精确命中或多高分候选一律 `needs_confirm=True` 并保留候选列表）。
- **BUG-R2-04 ~ BUG-R2-07 & BUG-R2-09（格式覆盖与歧义保护）**：支持动画 `Title - 07 [1080p]` 横杠集号、日期命名综艺 `披荆斩棘 2024-08-15`（`period_no=20240815`）、剥离发布组尾缀 `-GROUP` 与分盘/分段标记 `CD1`/`上/中/下` 并标待确认、检测多集区间（`S01E02E03` / `S03E01-E08` / `第1-3集`）输出 `episode_range` 并标待确认（前端 `IdentifyTestSection.vue` 同步展示）、路径先验纠正类型冲突（如电影落入 `/电视剧`）强制 `needs_confirm=True`；自审同步修复 `_RE_MMDD` 误吞 `第1-3集` 问题。

### 安全面与接口一致性闭环（BUG-R2-10 ~ BUG-R2-15 + 自审补强）
- **BUG-R2-10 & 自审 SSRF 补强**：`media_targets`（建/改/测试/刷新/远端库列表）、`subscriptions`（MoviePilot `pull`）及 `hdhive`（建/改/签到/解锁）全部接入 `validate_outbound_url` 并禁 302 自动重定向，阻断 `127.0.0.1` 回环与 `ftp://` 等非 HTTP(S) 协议。
- **BUG-R2-11 ~ BUG-R2-15 & 自审接口加固**：新增 `GET /api/monitor-organize/sources/{id}`（返回 200/404，不再 405）；`GET /api/monitor-organize/tasks/{id}/runs` 与 `GET /api/infra/task-executions/{id}/files` 对不存在父资源统一返回 404；工作流 `steps` 强制 `min_length=1`（空步骤返回 422）；工作流 Webhook 区分无密钥 `401` 与错密钥 `403`；全站分页与聚合参数（`audit-logs`、`strm-scrape`、`subreq`、`playback/stats|analytics`、`media-targets/logs`、`monitor-organize/runs`、`workflows/runs`、`infra`、`sync-tasks`）统一加上下界校验（越界返回 422）；新增 `_NormalizeApiTrailingSlashMiddleware` 与 Nginx `Host $http_host` + `location = /api` 规则，彻底消除 `/api/xxx/` 尾斜杠返回 307 丢端口或 SPA HTML 问题。

---

## [v2.3.1] - 2026-11-27（恢复 MoviePilot V2 午夜紫蓝玻璃视觉风格与配色，保留 v2.3.0 全部功能与修复）

### 视觉风格回退与统一
- **恢复 MoviePilot V2 双主题视觉系统**：完整恢复 `globals.css`、`useTheme.ts`、基础 UI 原语（`Button` / `Card` / `Input` / `SettingCard`）、壳层组件（`AppLayout` / `Sidebar` / `Header` / `MobileNav`）、核心门面页面（`HomePage` / `DramaDashboard` / `LoginPage` / `SetupPage`）及引导卡片（`OnboardingTour.vue`）至 `v2.2.1` 的 **深邃午夜紫蓝玻璃（Midnight Violet Glass，默认深色）** 与 **柔雾浅紫瓷白玻璃（Porcelain Violet Glass，可一键切换）** 风格与配色方案。
- **保留全部 v2.3.0 与 v2.2.1 核心功能**：完整保留 **F-036（夸克网页扫码自动获取 Cookie）**、**BUG-034（探测失败透传真实原因）**、**BUG-035（登录能力清晰标注）**、**BUG-036（302 / CAS / STRM 严格过滤无 Cookie TV 账号）**、全新原创非云朵品牌图标及与新导航完全对齐的 `OnboardingTour.vue` 引导步骤。

---

## [v2.3.0] - 2026-11-27（苹果简约高级风全视觉大改版 + F-036 夸克网页扫码自动获取 Cookie + BUG-034/035/036 闭环）

### 全站视觉系统重构（苹果简约高级风 · Apple Minimalist Premium）
- **双主题苹果设计语言**：重构 `frontend/src/styles/globals.css` 与 `composables/useTheme.ts` —— 打造 **苹果瓷白浅色（默认：`#F5F5F7` 画布 + `#FFFFFF` 纯净卡片 + `#0071E3` Apple System Blue）** 与 **苹果深空黑（Space Black：`#0A0A0C` 画布 + `#1C1C1E` 石墨卡片 + `#0A84FF` Dark Blue）** 双主题；引入 SF Pro / PingFang SC 排版、克制的 1px 建筑级细边框与微投影、去除高饱和霓虹紫渐变与光晕噪声。
- **macOS / iOS 原生质感交互升级**：
  - **侧栏 & 顶栏**：升级为 macOS Finder / System Settings 风格半透明磨砂侧栏（`saturate(180%) blur(28px)` + 柔蓝选中态）、Apple Spotlight 胶囊全局搜索栏（`/` 快捷键聚焦）与极简工具栏；
  - **分段控制与筛选胶囊**：全站 `.mp-tabs` 升级为 iOS / macOS 分段控制器（白/石墨浮起滑块），`.filter-pill--active` 升级为 Apple Store 标志性黑白极简反色胶囊；
  - **页面与向导**：极简居中 iCloud 风格登录/初始化页、编辑画廊风首页 Hero 与 Apple TV+ 风格海报墙、Apple 系统色徽章 KPI 卡片、Apple Tips 风格磨砂引导卡片（`OnboardingTour.vue`）。

### 新功能与实测闭环（F-036 / BUG-034 / BUG-035 / BUG-036）
- **F-036（夸克网页扫码自动获取 Cookie，告别手动 F12）**：`QuarkAdapter` 新增 `start_qrcode_auth` / `poll_qrcode_auth`（接入 `uop.quark.cn/cas/ajax` 与 `su.quark.cn/4_eMHBJ`，全参数支持环境变量覆盖），扫码确认后服务端自动以 `service_ticket` 换取 `pan.quark.cn` + `drive-pc.quark.cn` 完整网页 Cookie（含 `__puus` / `__pus`）并脱敏写入账号，支持容量查询、目录浏览、监控整理与 302/STRM；同时保留「手动粘贴 Cookie」作为兜底。
- **BUG-034（探测失败透传具体原因）**：`QuarkAdapter`、`UCAdapter` 与 `services/drive_accounts.py` 将 Cookie 失效（401/31001）、TV 令牌换取失败、接口异常等具体错误写入 `last_error`，前端在「异常」与「离线」状态均展示真实原因，不再笼统提示「驱动初始化失败」。
- **BUG-035（夸克/UC 登录能力清晰区分与文档对齐）**：前端添加/编辑抽屉与账号卡片明确标注夸克「扫码登录（自动获取网页 Cookie，推荐）」与 UC「TV 扫码不含网页 Cookie，整理/302 需手动粘贴 Cookie」，并同步更新 `README.md` 网盘支持矩阵与能力边界注释。
- **BUG-036（302 / CAS / STRM 链严格过滤无网页 Cookie 账号）**：
  - 新增 `inspect_dl302_account_capability()` 与 `account_supports_strm_302()`，将缺失网页 Cookie 的夸克/UC TV 账号从 `list_strm_source_accounts` 排除，避免生成无法换出直链的无效 `.strm`；
  - `GET /api/dl302/drivers` 新增 `credential_mode`（`cookie` / `tv_only` / `missing`）、`supports_302`、`supports_cas`、`unsupported_reason`；
  - `strm_summary` 新增 `unsupported_account_count` 与 `cookie_missing_accounts`；`POST /api/dl302/strm/generate` 与 `media_post/strm.py` 明确返回 `reason: "tv_only_no_cookie"` 与跳过账号明细；`POST /api/dl302/cas/accounts/{id}/tasks` 拒绝无 Cookie TV 账号（`400 DRIVE_ACCOUNT_COOKIE_MISSING`）；
  - 前端 302 页（`Dl302Section.vue`）对 TV 账号显示琥珀色提示卡与一键「去补 Cookie」跳转，STRM 管理页新增跳过账号提醒横幅。

---

## [v2.2.1] - 2026-11-27（整理→STRM 自动刷新缓存 + 扁平 STRM 目录 + 全原创图标 + 使用引导对齐 WebUI + BUG-030~033 闭环）

### 新功能与体验升级
- **F-014（STRM 目录结构可配置 `strm_layout`）**：独立 STRM 模式新增 `strm_layout`（`account` 含账号目录 / `flat` 扁平目录），配置持久化于 `dl302_settings`（KV 键 `StrmLayout`）；`flat` 模式下直接落盘 `/strm/电影/…`，多账号同名相对路径冲突自动退回 `<账号名>/…` 避免覆盖并记录 `collisions`；切换布局沿用同一 manifest 自动清理旧路径 `.strm` 零孤儿残留；`PATCH /api/dl302/config` 修改 `strm_layout` 后立即自动重建；前端 `Dl302Section.vue` 同步提供「含账号目录 / 扁平目录」切换。
- **F-013 + BUG-033（整理后自动刷新定向 lsdir 缓存再生成 STRM）**：`media_post/strm.py` 在云盘整理 `apply` 成功后，先调用 `refresh_drive_account_lsdir_paths` 同步刷新本次落盘目标目录的 `lsdir` 缓存，再重建 `.strm`，打通「转存目录 → 云端归档 → 即时生成 `.strm`」全链路；返回结构新增 `cache_refreshed` / `cache_scanned_dirs`，若缓存刷新失败或新落盘后未产出文件则显式标注 `reason: "cache_stale"`（不再静默报 0）。
- **全新原创品牌图标（与上游 0% 相似）**：彻底摒弃蓝白云朵+播放键造型，重绘暗夜黑曜石底 + 电光紫蓝青光学折带流光环全套图标资产（`icon-512x512.png`、`icon-192x192.png`、`logo.png`、`favicon.ico`、`favicon.svg`、`img/icon.png`）。
- **使用引导对齐新 WebUI**：重构 `OnboardingTour.vue` 与 `Sidebar.vue` 联动 —— 引导步骤全面匹配当前 MoviePilot V2 界面（顶栏 `/` 全局搜索 + 6 大一级分组 + 监控整理 AI 兜底 + 302/STRM 扁平目录 + 工作流编排 + 网盘账号），高亮子菜单前自动展开对应折叠分组与侧栏，并升级为 MoviePilot 紫蓝毛玻璃聚光灯卡片。

### 缺陷修复（BUG-030 ~ BUG-033）
- **BUG-030（夸克 / UC 缺 Cookie 明确报错）**：`drive_browse.py`、`monitor_organize/runner.py` 与 `api/routes/monitor_organize.py` 检测到夸克/UC 账号仅有 TV 扫码凭据（`cookie` 为空）或接口返回 `31001/401` 时，立即返回 `400 DRIVE_ACCOUNT_COOKIE_MISSING` 明确提示补填网页 Cookie，不再误报空目录或「监控目录不存在」。
- **BUG-031（通知测试无渠道不再假成功）**：`POST /api/notifications/test` 无启用渠道时返回 `{"ok": false, "message": "没有启用的通知渠道…", "results": []}`。
- **BUG-032（STRM 未启用时手动生成不再假成功）**：`POST /api/dl302/strm/generate` 在 `strm_enabled=false` 时直接返回 `ok: false` 与提示文案，前端 `Dl302Section.vue` 同步改为错误提示。

---

## [v2.2.0] - 2026-11-27（MoviePilot V2 风格全站视觉大改版）

### 全站视觉系统重构（MoviePilot V2 风格）
- **双主题设计 Token 体系**：重构 `frontend/src/styles/globals.css` 与 `composables/useTheme.ts` —— 打造 MoviePilot V2 标志性的 **深邃午夜紫蓝玻璃（Midnight Violet Glass，默认深色）** 与 **柔雾浅紫瓷白玻璃（Porcelain Violet Glass，可一键切换）** 双主题；全站引入柔和环境光晕背景 `.mp-app-bg`、靛紫到电光蓝主渐变（`--mp-gradient`）、精细滚动条与玻璃折射高光边。
- **基础 UI 原语全量焕新**：升级 `Button`（主按钮紫蓝渐变微光投影与按压反馈）、`Card`（`rounded-2xl` 毛玻璃质感）、`Input`（圆角聚焦光晕）、`Badge`、`SettingCard`（图标渐变徽章抬头）、`ToggleSwitch`、`Sheet`、`Toast`、`AlertDialogContent`，并新增统一页面抬头组件 `components/ui/page-header/PageHeader.vue`。
- **应用壳层重塑**：
  - `Sidebar.vue`：半透明磨砂侧栏、发光品牌徽章 + `Media Hub` 字标、一级 6 分组 + 二级子菜单保留 `F-011` 与 `data-tour` 不变、当前激活项采用 MoviePilot 标志性 **靛紫渐变药丸按钮**、底部重构为紧凑工具栏与用户头像版本卡；
  - `Header.vue`：悬浮磨砂玻璃顶栏，新增 MoviePilot 招牌 **全局影视快速搜索框**（支持 `/` 快捷键一键聚焦、回车直达 `/discover?q=...`）及快捷追剧/发现/亮暗主题切换/设置按钮；
  - `MobileNav.vue`：移动端升级为悬浮毛玻璃圆角底栏 + 激活渐变图标徽章 + 毛玻璃二级抽屉。
- **核心门面与影院海报墙重设计**：
  - `LoginPage.vue` & `SetupPage.vue`：动态呼吸感极光光球背景 + 顶部紫蓝流光条玻璃卡片 + 右上角主题切换；
  - `HomePage.vue`：顶部影院氛围 Hero Banner（融合快捷入口与聚合搜索）+ 大尺寸 `2:3` 横向海报墙（左上角黑透毛玻璃评分星标、右上角已追剧翠绿勾标、悬停缩放与渐变一键追剧遮罩）；
  - `DramaDashboard.vue`：移除旧版 Emoji 堆砌，升级为 5 宫格彩色玻璃图标徽章 KPI 卡、最近转存动态与即将播出卡、渐变分段网盘存储容量进度条；
  - `DiscoverPage.vue` & `MediaDiscover.vue`：升级为 MoviePilot 风格影院海报墙与胶囊分段筛选；
  - 全站其余功能页（`TasksPage` / `SyncPage` / `MonitorOrganizePage` / `MediaTargetsPage` / `StrmScrapePage` / `SubscriptionsHubPage` / `WorkflowsPage` / `DrivesPage` / `Dl302Page` / `UsersPage` / `SettingsPage`）统一接入 `PageHeader` 与 `.mp-tabs` 胶囊分段条，全站风格零割裂。
- **版本与验证基线**：版本升级为 `v2.2.0`（保留 `localStorage` key 与零新增前端依赖，离线 `pnpm` 构建无障碍）；数据库无新增迁移（维持单一 head `20260829_monitor_locks_and_crypto`），OpenAPI 维持 **210** 条路径。

### 实测问题闭环（BUG-027 / BUG-028 / BUG-029）
- **BUG-027（安全：`/api/docs` / `/api/redoc` 默认关闭 + `/api/openapi.json` 需鉴权）**：`settings.expose_api_docs` 默认改为 `False`，未登录访问 `/api/docs` 与 `/api/redoc` 返回 `404`；保留受 `user:read` 鉴权保护的 `GET /api/openapi.json`（未登录 `401`、管理员令牌 `200`），需要公开 Swagger UI 时可通过 `EXPOSE_API_DOCS=1` 显式开启。
- **BUG-028（识别口径：补齐中文容器目录跳过表）**：`identify._LIBRARY_DIR_NAMES` 补充 `下载 / 临时 / 待整理 / 新文件 / 转存 / 保存 / 默认 / 网盘 / 云盘 / 资源 / 合集` 等中英文容器目录别名，修复 `parent_dir="/下载"` 下 `影片A.2020.1080p.mkv` 被误判为 `下载 (2020)`。
- **BUG-029（夸克 / UC TV 扫码账号探测不再静默成功）**：`QuarkAdapter` 与 `UCAdapter` 在仅有 TV 凭据（无网页 Cookie）时明确返回 `capacity_supported=False`、`capacity_reason` 与 `raw.tv_only=True`；前端账号卡片改为展示琥珀色「TV 扫码模式：不支持查询容量」提示与一键「补填 Cookie」入口，点击「探测」给出明确原因 Toast，并在添加抽屉中补充浏览器 F12 获取 Cookie 的简明指引。

---

## [v2.1.0] - 2026-11-27（安全审计全量加固 + 前后端契约闭环 + 导航二级分组 + Dockerfile 内置国内源）

### 安全审计加固（覆盖 `AUDIT-security.md` H1–H5 & M1–M12 核心风险）
- **H1 / BUG-013（网盘凭据出参脱敏）**：`GET /api/drive-accounts` 及详情接口不再明文回显 cookie / refresh_token / 密码 / client_secret（统一通过 `mask_drive_account_config` 脱敏）；编辑更新提交脱敏占位符时自动保留库中原凭据，不破坏现有编辑表单。
- **H2 / BUG-016（阻断 RBAC 提权链）**：`POST /api/users/{id}/roles` 与批量分配角色改为同时校验 `USER_WRITE` + `ROLE_WRITE` 且校验目标角色权限集 `⊆` 操作者自身权限集；内置 `admin` 角色禁止修改/删除/改权；禁止非管理员修改管理员账号；保护最后一个启用管理员不可停用、降权或删除。
- **H3 / BUG-015（AI 配置 SSRF 与密钥外送阻断）**：新增公共网络边界模块 `app/core/net_safety.py`，`validate_outbound_url` 阻断云元数据（`169.254.169.254` 等）、本机回环（`127.0.0.1`/`localhost`，可按需 `OUTBOUND_ALLOW_LOOPBACK=1` 放行）与高危管理端口（`2375`/`6379`/`3306` 等），默认保留局域网 NAS 网段（`OUTBOUND_ALLOW_PRIVATE_NETWORKS=1`）；所有 AI/通知/媒体库请求关闭自动 302 重定向；`GET /api/monitor-organize/ai-models` 禁止通过 query `base_url` 覆盖目标主机；`POST /ai-config/test` 与 `POST /ai-config/models` 更换 host 时拒绝外送已保存 API Key 且不再回显任意远端错误响应体。
- **H4 / BUG-017（本地整理目录白名单与越权防护）**：新增 `MONITOR_LOCAL_ALLOWED_ROOTS`（默认 `/media,/downloads,/strm`），永久拦截 `/etc`、`/proc`、`/sys`、`/app/backend/data` 等系统与应用密钥目录；`LocalAdapter` 所有读写原语执行 `Path.resolve()` 边界校验且 `ls_dir` 跳过符号链接；`applier._path_inside` 升级为 `realpath` 校验（L10）；`POST /api/monitor-organize/tasks/{id}/apply` 提权至 `TASK_WRITE`。
- **H5 / BUG-025（通知与插件配置加密落库 + 出参脱敏）**：`PluginConfig.config_json` 与 `SyncPluginConfig.config_json` 升级为 `EncryptedText`（Fernet 加密落库，向下兼容旧明文，无需新增迁移）；通知与插件出参统一脱敏，PATCH 提交脱敏占位符自动保留原密钥；同时校验插件配置中的 URL 与 `strm_save_dir` 路径边界（M5）。
- **M1–M12 / L6–L9 纵深防御**：
  - **M3 / BUG-019**：`naming.py` 与 `magic_regex.py` 静态拦截超长（>200 字符）及含嵌套量词的 ReDoS 正则表达式（如 `(a+)+$`）；
  - **M4 / L9**：登录接口新增滑动窗口限流（10 次/5 分钟/账号+IP → 429），Nginx 对 `/api/auth/login` 增加 `limit_req`；恢复 `auth.refresh` 审计日志；
  - **M6**：`dl302_strm.py` 彻底剥离 `..`/`.` 路径段并在写入前校验 `is_path_within` 防路径穿越；
  - **M7**：新增 `TRUSTED_PROXIES`（默认 `127.0.0.1/32,::1/128`）可信代理判断，修复审计 IP 恒为 `127.0.0.1` 与 XFF 伪造问题；`TimingMiddleware` 对 access log 中 `token/secret/key/password` 等 query 参数统一打码；
  - **M9 / M10 / M11 / M12 / L6 / L8 / BUG-026**：支持可选 `SETUP_TOKEN` 首启令牌；修复 `/api/media/proxy-image` 域名校验（拒绝 `evildouban.com`）；批量播放记录接口增加 `max_length=1000` 与 `page_size <= 200` 上限；422 参数校验错误不再回显原始输入值（防密码/密钥外泄）；`GET /api/dl302/config` 改为纯只读不写库；Uvicorn 在容器内仅监听 `127.0.0.1:8000`（消除绕过 Nginx 直连 8000 端口）；Nginx 补充 `Permissions-Policy` 安全头。

### 正确性与前后端契约修复（覆盖 `AUDIT-contract.md` R1–R5 & `BUG-011`–`BUG-026`）
- **BUG-011（Dockerfile 内置国内镜像源，支持构建参数覆盖）**：`fork-full/Dockerfile` 默认启用清华 `APK_MIRROR`、`PIP_INDEX_URL` 与淘宝 `NPM_REGISTRY`（`npm install -g pnpm@9.15.9` 替代 `corepack` 联网拉取 `registry.npmjs.org`），断外网环境构建一次成功。
- **BUG-012（P0 修复 plan 在 apply 任务上真落盘自锁）**：`runner._run_in_thread()` 显式透传 `mode=run.mode` 且 `run_task()` 优先遵循 `run.mode`，确保 `POST /plan` 在 `mode=apply` 任务上严格以 `dry_run` 执行并正确解锁后续 `apply`；同步修正工作流模块 `_run_monitor_organize` 传 `"dry_run"` 而非 `"plan"`。
- **BUG-014（P0 修复 TMDB 短词模糊误命中）**：重设计 `identify._score_candidate()`，取消包含关系盲给 `0.85`，按长度比例缩放并识别序号/字母后缀差异（如 `影片A.2020.mkv` 不再误命中 `影片 (2021)`），非精确标题遇到年份差异扣分。
- **BUG-018 / R1（补齐「执行全部」追剧任务后端接口）**：新增 `POST /api/tasks/run-all` 与 `POST /api/tasks/run-all/stream`（SSE 逐任务输出阶段与日志），彻底修复任务页「执行全部」按钮 404 问题。
- **BUG-020（修复工作流通知「假成功」）**：`_run_notify` 检查 `send_runtime` 实际渠道结果，未配置任何启用渠道时返回 `skipped: true` 与清晰提示，不再误报发送成功。
- **BUG-021（RBAC 写接口拒绝未知字段）**：`schemas/user.py` 与 `schemas/role.py` 全部输入模型开启 `extra="forbid"`，传入非法字段立即返回 422。
- **BUG-022（支持删除用户）**：新增 `DELETE /api/users/{user_id}`（防自删、防删最后管理员、清理 RefreshToken 并记审计）及前端 `UsersPage.vue` 删除操作按钮。
- **BUG-023 / R2**：`DL302CASTaskItemOut` 补齐 `error_class: str = ""`，CAS 失败分类徽标恢复正常显示。
- **BUG-024 / R5 & R3 & R4**：`GET /api/tasks` 新增可选 `page`/`page_size`/`q`/`enabled`/`executions_limit`（上限 20）参数；清理 `frontend/src/api/tasks.ts` 重复的缺参 `fetchTaskSuggestions`；播放遥测页补齐分页控件与「清理 30 天前」按钮（对接 `DELETE /api/playback/records/purge`）。

### 新功能与架构演进（F-011 + F-012 B-1）
- **F-011（左侧导航与移动端一级 6 项 + 二级分组）**：重构 `constants/navigation.ts`、`Sidebar.vue` 与 `MobileNav.vue`，14 个功能页收纳进 6 大一级目录（首页 / 追剧 / 整理 / 播放与 302 / 自动化 / 系统），保留全部原路由 `path` 与 `data-tour` 零破坏；桌面端支持折叠展开与 `localStorage("nav.expanded")` 记忆、当前路由自动展开高亮；移动端底部固定 6 格无横向滚动，点击分组弹出二级底部抽屉。
- **F-012 B-1（OpenAPI 契约正式对外暴露）**：`app/main.py` 将 OpenAPI 移至 `GET /api/openapi.json`（及 `/api/docs`、`/api/redoc`，可通过 `EXPOSE_API_DOCS=0` 关闭），经 Nginx 5115 直接可读，为后续前端客户端代码生成与解耦重构铺平道路。

### 验证基线（v2.1.0）
- **后端全量测试**：`pytest tests -q` **166 passed, 0 failed**（含新增 `test_v210_security_and_contract.py`）。
- **数据库与迁移**：保持单一 Alembic head（`20260829_monitor_locks_and_crypto`，无新增迁移，支持旧库原地平滑升级），实测 OpenAPI 路径数 **210**。
- **前端构建**：`corepack pnpm build`（`vue-tsc -b && vite build`）**0 报错通过**。

---

## [v2.0.2] - 2026-11-27（AI 兜底识别 Web 配置管理 + 扫码凭据保存修复 + 专属品牌图标与独立版本定义）

### 新增功能：AI 兜底识别 Web 配置管理（DB > env > 默认）
- **后端持久化与 API**：
  - `app/models/system_config.py`：`SystemConfig.config_json` 升级为 `EncryptedText`（Fernet 透明加密落库，向下兼容存量明文 `save_rules`）；
  - `app/services/monitor_organize/ai_provider.py` 与 `identify.py`：配置读取优先级反转为 **`DB (system_configs["ai_provider"]) > env > 默认值`**，保存后立即生效无需重启容器；`base_url` 强校验 `http(s)://` 并自动容错尾随 `/chat/completions`，`api_key` 传空串或 `"***"` 保持原值；
  - `app/api/routes/monitor_organize.py` 新增接口：`GET /api/monitor-organize/ai-config`、`PUT /api/monitor-organize/ai-config`（及 `PATCH` 兼容）、`POST /api/monitor-organize/ai-config/test`（`{"ping":1}` 轻量探活，失败仍返回 HTTP 200 + `ok:false` + 可读 `error`）、`GET /api/monitor-organize/ai-models`（代理 `{base_url}/models`）与 `POST /api/monitor-organize/ai-config/models`；审计日志 `monitor_organize.ai_config.update` 仅记变更字段名，严禁写入明文 Key；
  - `deploy/cloudautostrm.compose.yaml` 与 `deploy/cloudautostrm-mysql.compose.yaml` 将 `MONITOR_AI_*` 改为默认空值，避免容器环境变量遮蔽网页配置。
- **前端可视化配置与测试界面**：
  - 新增 `AiConfigSection.vue`，同时接入 **「监控整理 → AI 兜底」Tab**（`/tasks/monitor-organize?tab=ai`）与 **「设置 → AI 识别配置」分区**（`/settings?section=ai`），并在「识别测试」与「整理任务」表单提供状态提示与一键跳转入口；
  - 内置 9 套 OpenAI 兼容服务商预设，支持手动填写地址/Key/模型、拉取模型列表、清空已保存 Key、配置超时/最低置信度（`0~1`）/最大候选数/附加提示词，以及保存前一键测试连通性。

### 实测缺陷修复（v3 需求单 & 缺陷报表 BUG-001 ~ BUG-010 全量闭环）
- **修复扫码登录凭据保存失败（BUG-003）**：`base_adapter.py` 与 `adapter_registry.py` 在 `CONFIG_FORMAT = "raw"` 模式下，当主字段（`cookie`）为空但存在其它有效凭据（如夸克/UC TV 扫码回写的 `refresh_token`/`device_id`/`query_token`）时自动回退为 kv 序列化并支持反序列化回环，彻底解决「请填写驱动账号登录参数」400 报错；空表单/仅路径表单仍严格返回 400；`QuarkAdapter.init()` 与 `UCAdapter.init()` 同步支持 TV `refresh_token` 探活并返回 `active`。
- **完善 8 位日期期号后缀（BUG-001 补充）**：`identify.py` 对显式 `第YYYYMMDD期`（如 `披荆斩棘 第20240815期.mp4`）同步写入 `period_no = 20240815`，开启 `period_tag` 时同时保留 `E20240815` 与「第20240815期」后缀。
- **P2 项全量收敛（BUG-006 ~ BUG-010 + F-007）**：
  - `BUG-006`：`runner.py` 后处理结果改以结构化 dict 存入 `stats_json["post_actions"]`，运行日志仅输出可读摘要行（不再打印原始 Python dict 字面量）；
  - `BUG-007`：`GET /api/infra/task-executions/{execution_id}/files` 新增 `limit`（默认 50，上限 500）、`offset` 分页与 `X-Total-Count` 响应头；
  - `BUG-008`：清除 `backend/app/` 全部 3 处裸 `except:`（`aliyun_adapter.py`），改为捕获 `Exception` 并记录日志；
  - `BUG-009`：`scripts/migrate_sqlite_to_mysql.py` 统计每表跳过明细，存在跳过行或行数不一致时打印 `[FAILED]` 并以非 0 退出码终止（可选 `--allow-skips` 放行），`--dry-run` 同步展示源/目标表行数；
  - `BUG-010` + `F-007`：新增统一导航源 `frontend/src/constants/navigation.ts`，桌面端 `Sidebar.vue` 与移动端 `MobileNav.vue` 同源渲染，移动端同步补齐 `/docs`「说明文档」入口。

### 品牌图标重塑与独立版本定义
- **全新原创 `cloudautostrm` 品牌图标**：设计并替换全部应用图标（`favicon.svg`、多分辨率 `favicon.ico`、`icon-192x192.png`、`icon-512x512.png`、`logo.png` 与 `img/icon.png`），同步覆盖浏览器标签页、桌面侧栏、移动端顶栏/抽屉、登录页与初始化向导。
- **自定义版本号体系并移除首页/侧栏 GitHub 跳转**：
  - 新增 `app/core/version.py` 统一定义 `APP_BRAND = "cloudautostrm"` 与 `APP_VERSION = "v2.0.2"`，`/api/health`、`Dockerfile` 与 `deploy/build-image.sh` 默认输出自定义版本号；
  - `Sidebar.vue` 彻底移除对上游 GitHub Releases 的版本轮询请求与外链跳转，改为纯静态本地版本展示。

---

## [v2.0.1] - 2026-11-27（监控整理跨进程锁与启动回收 + 业务凭据透明落库加密）

### 可靠性与并发加固
- **监控整理升级为数据库级跨进程锁（`monitor_organize_task_locks`）**：`services/monitor_organize/runner.py` 的占锁、状态探测与协同停止全面接入数据库锁表（保留进程内 `threading.Event` 作为快速镜像），支持多进程/多 worker 互斥、锁超时接管与跨进程 `stop_requested` 停止信号。
- **服务重启自动回收残留 `running` 态**：`app/main.py` 启动生命周期新增调用 `recover_running_monitor_organize_runs_on_startup`、`release_all_monitor_organize_locks_on_startup` 与 `recover_running_workflow_runs_on_startup`，容器崩溃或重启后自动将遗留在 `running` 的监控整理运行记录与工作流运行/步骤记录回收为 `stopped` 并清空残留锁。
- **修复工作流调用监控整理时的锁参数 bug**：修正 `services/workflows/modules.py` 中误调用单参 `acquire_task_lock(task.id)` 的问题，改为由 `run_task` 内部统一管理数据库锁。
- **修复监控整理显式集号/日期期号被组内序号覆盖**：`identify.py` 新增 `has_explicit_episode` 标记，在 `runner.py` 中严格保留显式 `SxxExx` / `第N集` / `EPxx` / `第N期` / `第YYYYMMDD期`（如 `S04E05`、`第20240815期`），仅当文件完全无显式集号与期号（如 `11.26上.mp4` 纯日期碎片）时才回落至组内稳定序号 `episode_seq`。
- **修复散落文件标题被 `scan_root` 目录名劫持**：仅当文件位于 `scan_root` 内的真实作品子目录时才以目录名作为强作品名；散落文件（直接位于 `scan_root` 或 `电影/`、`电视剧/` 等分类目录下）优先取文件名去噪标题并按作品独立分组，仅在文件名无标题时才回落到 `scan_root` 末级目录名（并补充跳过 `in`/`downloads`/`_selftest` 等暂存目录名）。

### 业务凭据透明落库加密（Fernet AES-128-CBC + HMAC-SHA256）
- 新增 `app/core/crypto.py`（`EncryptedText` SQLAlchemy `TypeDecorator`）与主密钥管理（自动生成 `credential_encryption_key` 存于 `0600` 权限的 `backend/data/secrets.json`，支持通过 `CREDENTIAL_ENCRYPTION_KEY` 环境变量覆盖）。
- **默认全量落库加密（`enc:v1:` 前缀，读时透明解密并向下兼容存量明文）**：
  - `external_media_targets`（`token` / `password` / `secret` / `api_key`）
  - `hdhive_accounts`（`app_secret` / `access_token` / `refresh_token`）
  - `subreq_channel_states`（`config_json`）
  - `workflows`（`webhook_token`，同步扩宽为 `Text` 以容纳密文）
  - `tmdb_settings`（`config_json`）、`notification_settings`（`config_json`）、`openlist_settings`（`token`）
  - `drive_accounts`（`cookie` / `config_json`）：**非 `dl302` 网盘（`aliyun` / `baidu` / `123pan` / `xunlei`）默认加密落库**。
- **架构边界说明**：容器内置闭源 Go 二进制 `/app/dl302` 会直接读取数据库中 6 种 302 驱动（`115` / `cloud189` / `cloud139` / `quark` / `uc` / `guangya`）的 `drive_accounts` 凭据；为避免破坏 302/CAS/STRM/秒传，这 6 类驱动默认保持明文兼容，如不使用 `dl302` 或需强制全网盘加密，可设置环境变量 `DRIVE_CREDENTIALS_ENCRYPT_ALL=1`。

### 新增数据库迁移
- `20260829_monitor_locks_and_crypto`（单一 Head）：新增 `monitor_organize_task_locks` 表，并将 `workflows.webhook_token` 调整为 `Text`（SQLite / MySQL 8.0 双兼容）。

---

## [v2.0.0] - 2026-11-27（`cloudautostrm` 全功能正式版）

### 品牌与工程更名
- 项目统一更名为 **`cloudautostrm`**（前端包名、网页标题、侧栏/顶栏/登录页/初始化向导/引导页、后端 OpenAPI 标题 `cloudautostrm-api`、`README.md` 及 Docker Compose 配置）。
- 保留上游归属说明 `ORIGIN.md` / `LICENSE`、默认数据库名与浏览器 `localStorage` 键名不变，确保老用户平滑升级不丢失本地状态。

---

### 新增功能与核心升级

#### 1. 云盘二维码扫码登录全面扩展 & 离线二维码渲染
- **新增 115 网盘扫码登录**：接入 `qrcodeapi.115.com`，支持选择 **8 种登录端型**（Web / Android / iOS / TV / 支付宝小程序 / 微信小程序 / 115 管理 / 鸿蒙，避免互踢下线），扫码确认后自动获取并写入完整 Cookie。
- **新增天翼云盘扫码登录**：接入 `open.e.189.cn` 官方 App 扫码协议，免输入账密/图形验证码，确认后自动写入 `ssoncookie` 与完整 `cookiejar`。
- **离线纯 Python 二维码编码器**：新增 `app/utils/qrcode_svg.py`（ISO/IEC 18004 Byte 模式，离线生成 `data:image/svg+xml;base64,...`），移除阿里云盘对外部 `api.qrserver.com` 的依赖。
- **「添加/编辑账号」抽屉一步扫码**：新增免预建账号预扫码接口（`POST /api/drive-accounts/auth/qrcode/start` & `/poll`），在添加或编辑账号面板内即可直接生成二维码、扫码自动回填凭据（覆盖 `115` / `天翼` / `阿里云盘` / `夸克 TV` / `UC TV`）。

#### 2. 云盘 / 本地监控整理闭环补强（`monitor_organize`）
- **交互式人工校对看板**：执行详情抽屉支持 **作品 → 季 → 分集** 三级视图，可对单条识别结果执行手动重绑 TMDB、修正季集号、跳过与锁定覆盖（`monitor_organize_overrides`），后续重新 `plan` 时自动保留人工覆盖。
- **质量预检门禁**：新增 `mismatch` / `ambiguous` / `unmatched` 质量标记与前置校验，`apply` 前强校验需先完成一次成功的 `dry_run`。
- **伴随字幕联动（Sidecar）**：整理移动/重命名视频时自动同步移动并按目标视频名重命名同目录 `.srt` / `.ass` / `.ssa` / `.sub` / `.vtt` 等外挂字幕。
- **并发安全与协同停止**：新增按整理任务粒度的并发互斥锁与协同停止信号；修复 Windows 本地路径整理兼容性。

#### 3. 外部媒体库目标与独立 STRM NFO 刮削器（`media_targets` & `strm_scrape`）
- **飞牛影视完整协议（`fnv_refresh_v2`）**：支持账密自动登录签名、远端媒体库列表拉取、多库/整库/局部路径刷新。
- **Emby / Plex 增强**：支持 Emby 远端库列表拉取与多库刷新；定时自动清理过期 `media_refresh_logs`。
- **完整 NFO 与图片落盘**：NFO 补全演员、导演、制片商、简介与评级字段，支持下载海报（`poster.jpg`）、背景图（`fanart.jpg`）及分集缩略图，并与 STRM 账号目录结构对齐。
- **独立 STRM NFO 刮削器（`/tools/strm-scrape`）**：支持扫盘建索引（`strm_scrape_items`）、按目录/仅补缺失/全量覆盖三种刮削模式、手动重匹配并锁定、以及基于元数据白名单的孤立文件安全清理。

#### 4. 302 / CAS / STRM 播放遥测与趋势热点分析（`playback_records`）
- **Nginx `/dl/` 零侵入采集**：`default` Nginx 配置对 `/dl/` 启用 `dl302_json` 日志格式写入 `/app/backend/data/dl302_access.log`，后台定时任务 `playback_collector` 增量解析入库 `playback_records`（无须修改 Go 二进制）。
- **趋势、热点与分布分析**：`/api/playback/stats` 与 `/api/playback/analytics` 提供 24h（按小时）/ 7d·30d（按天补齐空桶）**播放趋势图**、**热点影片 Top 10 排行榜**、播放器客户端分布、网盘分布与阶段延迟统计，并在前端「订阅与播放中心」可视化展示。

#### 5. 多源订阅、HDHive 与求片审批通道（`/tools/subscriptions-hub`）
- **豆瓣多源订阅**：除原有豆瓣分类榜单外，新增 **豆瓣用户想看 / 在看 / 看过**（优先官方 `interests` RSS，自动降级 Rexxar 接口）与 **豆瓣公开片单 / 豆列**（优先 Rexxar 接口，自动降级豆列 HTML 解析，支持直接粘贴链接），支持 TMDB 补全与自动派生追剧任务。
- **MoviePilot 订阅对接**：支持主动拉取与 Webhook 同步 `moviepilot_subscriptions`，一键或自动转为追剧任务。
- **HDHive 账号管理**：支持多账号积分/解锁上限配置、每日自动签到与状态留痕（`hdhive_accounts`）。
- **求片审批与 Bot Webhook**：支持人工/自动审批、通道开关管理，以及 Telegram / 企业微信 / 通用入站 Webhook（`POST /api/subreq/webhook/{channel}`，恒定时间密钥校验）。

#### 6. 可视化工作流编排引擎（`/workflows`）
- **9 大可执行模块**：`drama_tasks`、`sync_tasks`、`monitor_organize`（监控整理）、`refresh_cache`、`cas_generate`、`strm_generate`、`strm_scrape`（STRM 刮削）、`media_refresh`、`notify`，上下游自动透传 `changed_dirs`。
- **4 种触发方式**：`cron`（定时）、`drama_hook`（追剧完成后触发，支持仅新增文件时触发）、`webhook`（一次性轮换密钥 + 列表脱敏）、`manual`（手动），并已接入 `TaskSchedulerManager`。
- **可视化流水线编辑器**：提供流程图画布与 **9 大模块专属结构化配置表单**（无需手写 JSON，保留可选「高级 JSON」切换）及一键推荐流水线模板。
- **6 层静态 + 运行时循环防呆**：拦截 `drama_hook` 包含 `drama_tasks`、连续重复步骤、含网盘步骤 `< 5 分钟` 高频 Cron、非法模块参数、通知回调自身 Webhook，以及运行时重入循环与嵌套深度熔断（`depth <= 3`）。

#### 7. 基础设施增强（Logs v2 / 缓存 / 跨进程锁 / RBAC）
- **执行日志拆表 v2**：`task_execution_files`、`task_execution_log_entries`、`sync_execution_log_entries` 接入 `TaskExecutor`、`SyncExecutor`、`Dl302SyncExecutor` 实时双写，并提供 `/api/infra/*` 查询接口。
- **TMDB 搜索持久缓存**：`tmdb_search_cache` 接入 `media_discovery` 链路减少重复 API 请求。
- **跨进程网盘令牌锁**：`drive_account_token_locks` 接入 `adapter_credential_store`，高并发刷新网盘 Token 时串行落库避免相互覆盖。
- **多角色 RBAC 权限补全**：核对并补齐新模块对应的 `role_permissions` / `user_roles` 权限种子，启动时自动幂等同步。

#### 8. 容器化部署与运维交付
- 加固 `Dockerfile`（默认 `TARGETARCH=amd64`、OCI 标签、`/api/health` 健康检查）与 `.dockerignore`（剔除 `.venv`/测试/历史产物）。
- 提供两套生产编排：`deploy/cloudautostrm.compose.yaml`（SQLite 单容器）、`deploy/cloudautostrm-mysql.compose.yaml`（MySQL 8.0 高并发版）、`deploy/.env.example`、`deploy/build-image.sh` 与精简构建包 `deploy/cloudautostrm-build-context.tar.gz`。

---

### 数据库迁移与新增表清单（SQLite & MySQL 8.0 双兼容）

单一 Alembic Head：**`20260828_workflows`**（容器启动默认 `RUN_MIGRATIONS=1` 自动升级，无需手工执行 SQL）：

| 迁移版本 | 主要变更表 |
|---|---|
| `20260824_organize_loop` | 新增 `monitor_organize_overrides`；整理明细新增 `is_override`、`quality_flag` 与伴随字幕字段 |
| `20260825_media_post_and_scrape` | 新增 `strm_scrape_items`；`external_media_targets` 扩展飞牛账密凭据字段 |
| `20260826_playback_subs_subreq` | 新增 `playback_records`、`douban_subscriptions`、`douban_subscription_items`、`moviepilot_subscriptions`、`hdhive_accounts`、`subreq_requests`、`subreq_channel_states` |
| `20260827_logs_v2_cache_locks` | 新增 `task_execution_files`、`task_execution_log_entries`、`sync_execution_log_entries`、`tmdb_search_cache`、`drive_account_token_locks` |
| `20260828_workflows` | 新增 `workflows`、`workflow_runs`、`workflow_run_steps` |

---

### 安全与稳定性审计修复
1. **阻断任意本地路径读取**：`POST /api/playback/ingest` 禁止通过请求体覆盖 `log_path`（返回 `403 PLAYBACK_LOG_PATH_FORBIDDEN`），仅允许服务端环境变量 `DL302_PLAYBACK_LOG_PATH`。
2. **MySQL 8.0 DDL 全量兼容修复**：移除 `TEXT` 字段默认值、索引列 `VARCHAR` 长度统一 `<= 512`（适配 `utf8mb4` 3072 字节上限）、文件大小列改为 `BigInteger`、移除重复唯一索引。
3. **Webhook 密钥脱敏与恒定时间验签**：`GET /api/subreq/channels` 与工作流列表脱敏展示 `***`，更新时保留原密钥；入站验签统一使用 `hmac.compare_digest`。
4. **孤立元数据白名单防误删**：`strm_scrape.clean_orphans` 仅允许清理 `movie.nfo` / `tvshow.nfo` / `poster.jpg` / `fanart.jpg` / `*.nfo` / `*-thumb.jpg` 且拒绝符号链接，绝不触碰 `.strm` 与视频文件。
5. **并发与事务健壮性**：`strm_scrape` 增加原子运行锁；`drive_token_lock` 改用 `begin_nested()` 保存点避免误回滚外层事务；`adapter_credential_store` 获取令牌锁超时时 fail-closed 不覆盖凭证；同步日志回填补齐 404 检查与事务提交。

---

### 升级与架构说明
- **零手工迁移升级**：替换镜像重启容器即可自动执行 `alembic upgrade head` 与 RBAC 权限种子同步；升级前建议先备份 `./data/app.db`、`./data/dl302.db`、`./data/secrets.json`（或执行 `mysqldump`）。
- **秒传能力边界说明**：多网盘跨盘秒传、CAS 与 302 反代由容器内置的 Go 二进制 `/app/dl302`（镜像内按架构自动选入 `amd64` / `arm64`）提供。
- **验证基线（已更新至 `v2.28.0`）**：当前后端全量 `pytest -q` **573 passed, 8 skipped, 0 failed（581 collected；`v2.0.0` 初版归档基线为 147 passed）**；三道静态门禁（`check_static_f823` / `check_swallow --baseline` 351/351 / `check_error_catalog` 285/298）全绿；Alembic 单一 Head `20260910_task_variety_mode` 双库幂等；前端 `gen-types && vue-tsc -b && vite build` 零报错。
