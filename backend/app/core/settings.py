from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import secrets
import threading
from urllib.parse import quote_plus

from pydantic import AnyUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_logger = logging.getLogger(__name__)
_SECRETS_THREAD_LOCK = threading.Lock()
_REQUIRED_SECRET_KEYS = (
    "jwt_secret_key",
    "refresh_token_pepper",
    "internal_runtime_notify_token",
    "credential_encryption_key",
)


def secrets_file_path() -> Path:
    backend_dir = Path(__file__).resolve().parents[2]
    raw_dir = str(os.environ.get("APP_DATA_DIR") or "").strip()
    if raw_dir:
        data_dir = Path(raw_dir) if os.path.isabs(raw_dir) else (backend_dir / raw_dir).resolve()
    else:
        data_dir = backend_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "secrets.json"


_secrets_file_path = secrets_file_path


def _read_secrets_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str):
                    data[k] = v
    except Exception as exc:
        _logger.debug("read secrets.json failed path=%s err=%s", path, exc)
        return {}
    return data


@contextmanager
def secrets_file_lock(path: Path):
    """跨进程 + 进程内互斥锁，保护 secrets.json 初始化与轮换免受 :8000 / :8001 双进程冷启竞态。"""
    lock_path = path.parent / ".secrets.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SECRETS_THREAD_LOCK:
        fp = None
        locked_posix = False
        locked_win = False
        try:
            fp = open(lock_path, "a+b")
            try:
                os.chmod(lock_path, 0o600)
            except OSError as chmod_exc:
                _logger.debug("chmod secrets lock file skipped: %s", chmod_exc)
            if os.name == "posix":
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                locked_posix = True
            else:
                import msvcrt

                # Windows msvcrt 强制锁会阻塞其他进程读字节 0，因此直接对偏移 0 加字节范围锁（无需先 read/write）
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
                locked_win = True
            yield
        finally:
            if fp is not None:
                try:
                    if locked_posix:
                        import fcntl

                        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                    elif locked_win:
                        import msvcrt

                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as unlock_exc:
                    _logger.debug("unlock secrets lock file skipped: %s", unlock_exc)
                try:
                    fp.close()
                except OSError as close_exc:
                    _logger.debug("close secrets lock file skipped: %s", close_exc)


def write_secrets_atomic(path: Path, data: dict[str, str]) -> None:
    """独立随机临时名（防共享 secrets.json.tmp 竞态）+ 0600 权限 + os.replace 原子写入 secrets.json。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = path.parent / f".secrets.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError as fsync_exc:
                _logger.debug("fsync secrets tmp skipped: %s", fsync_exc)
        try:
            os.chmod(tmp, 0o600)
        except OSError as chmod_exc:
            _logger.debug("chmod secrets tmp file skipped: %s", chmod_exc)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as rm_exc:
            _logger.debug("cleanup secrets tmp failed path=%s err=%s", tmp, rm_exc)
        raise


def _load_or_init_secrets(overrides: dict[str, str] | None = None) -> dict[str, str]:
    path = secrets_file_path()
    clean_overrides = {
        k: str(v).strip()
        for k, v in (overrides or {}).items()
        if k in _REQUIRED_SECRET_KEYS and str(v or "").strip()
    }

    # 热启动快路径：文件已存在、4 键齐全且与显式环境变量覆盖一致时 0 写盘、0 建锁文件
    if path.exists():
        fast_data = _read_secrets_file(path)
        if all(fast_data.get(k) for k in _REQUIRED_SECRET_KEYS) and all(
            fast_data.get(k) == v for k, v in clean_overrides.items()
        ):
            return fast_data

    # 慢路径（首启/补键/覆盖）：跨进程文件锁内双检再原子写，确保双进程共享同一组密钥且零竞态
    with secrets_file_lock(path):
        data = _read_secrets_file(path)
        changed = not path.exists()

        for k, v in clean_overrides.items():
            if data.get(k) != v:
                data[k] = v
                changed = True

        if not data.get("jwt_secret_key"):
            data["jwt_secret_key"] = secrets.token_urlsafe(48)
            changed = True

        if not data.get("refresh_token_pepper"):
            data["refresh_token_pepper"] = secrets.token_urlsafe(48)
            changed = True

        if not data.get("internal_runtime_notify_token"):
            data["internal_runtime_notify_token"] = secrets.token_urlsafe(48)
            changed = True

        if not data.get("credential_encryption_key"):
            from cryptography.fernet import Fernet

            data["credential_encryption_key"] = Fernet.generate_key().decode("ascii")
            changed = True

        if changed:
            write_secrets_atomic(path, data)

        return data


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "cloudautostrm-api"
    environment: str = "dev"

    scheduler_enabled: bool = True

    api_prefix: str = "/api"

    cors_origins: list[AnyUrl] = []

    media_proxy_image_cache_enabled: bool = True
    media_proxy_image_cache_ttl_seconds: int = 86400
    media_proxy_image_cache_max_file_bytes: int = 10 * 1024 * 1024
    media_proxy_image_cache_max_total_bytes: int = 512 * 1024 * 1024
    media_proxy_image_cache_dir: str | None = None

    app_data_dir: str = "./data"

    # 同步任务执行日志行数上限：超出后保留头部+尾部，中间截断，避免长任务 run_log 撞爆数据库
    sync_run_log_db_max_lines: int = 2000
    sync_run_log_db_head_lines: int = 200

    db_driver: str = "sqlite3"
    database_url_override: str | None = Field(default=None, validation_alias="DATABASE_URL")
    db_echo: bool = False

    sqlite_path: str = "./data/app.db"

    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_name: str = "casx"
    db_user: str = "root"
    db_password: str = ""
    db_charset: str = "utf8mb4"

    db_connect_timeout_seconds: int = 10
    db_read_timeout_seconds: int = 30
    db_write_timeout_seconds: int = 30
    db_pool_size: int = 10
    db_pool_max_overflow: int = 20
    db_pool_recycle_seconds: int = 1800

    tasks_share_preview_batch_cache_ttl_seconds: int = 300
    tasks_share_preview_batch_cache_max_entries: int = 2000
    tasks_share_preview_batch_db_cache_ttl_seconds: int = 6 * 60 * 60
    tasks_share_preview_batch_db_cache_retention_seconds: int = 7 * 24 * 60 * 60

    drive_account_lsdir_scan_rate_limit_per_second: float = Field(
        default=1.0,
        validation_alias="DRIVE_ACCOUNT_LSDIR_SCAN_RATE_LIMIT_PER_SECOND",
    )
    drive_account_lsdir_scan_max_concurrency: int = Field(
        default=2,
        validation_alias="DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY",
    )
    app_role: str = Field(
        default="all",
        validation_alias="APP_ROLE",
    )
    dual_process_playback: bool = Field(
        default=True,
        validation_alias="DUAL_PROCESS_PLAYBACK",
    )
    playback_internal_url: str = Field(
        default="http://127.0.0.1:8001",
        validation_alias="PLAYBACK_INTERNAL_URL",
    )

    drama_runtime_retry_max_attempts: int = 3
    drama_runtime_retry_backoff_seconds: float = 1.0
    drama_runtime_retry_max_backoff_seconds: float = 8.0
    drama_runtime_retry_jitter_ratio: float = 0.2

    drama_schedule_random_delay_max_seconds: int = 300
    drama_schedule_task_interval_max_seconds: int = 30

    jwt_secret_key: str | None = None
    jwt_algorithm: str = "HS256"
    access_token_expires_seconds: int = 2 * 60 * 60

    refresh_token_expires_seconds: int = 14 * 24 * 60 * 60
    refresh_token_cookie_name: str = "refresh_token"
    refresh_token_cookie_secure: bool = False
    refresh_token_cookie_samesite: str = "lax"
    refresh_token_cookie_domain: str | None = None

    refresh_token_pepper: str | None = None
    internal_runtime_notify_token: str | None = None
    credential_encryption_key: str | None = None

    # 安全与网络边界配置
    trusted_proxies: str = Field(default="127.0.0.1/32,::1/128", validation_alias="TRUSTED_PROXIES")
    setup_token: str | None = Field(default=None, validation_alias="SETUP_TOKEN")
    expose_api_docs: bool = Field(default=False, validation_alias="EXPOSE_API_DOCS")
    monitor_local_allowed_roots: str = Field(
        default="/media,/downloads,/strm",
        validation_alias="MONITOR_LOCAL_ALLOWED_ROOTS",
    )
    monitor_max_walk_dirs: int = Field(
        default=2000,
        validation_alias="MONITOR_MAX_WALK_DIRS",
    )
    notify_dedup_ttl_s: int = Field(
        default=120,
        validation_alias="NOTIFY_DEDUP_TTL_S",
    )
    # 需求 032 S1：旁路 302 通道开关、长 TTL 缓存与预热配置（v2.21 R2-136 默认 TTL 1800s）
    dl2_enabled: bool = Field(default=True, validation_alias="DL2_ENABLED")
    dl2_cache_ttl: int = Field(default=1800, validation_alias="DL2_CACHE_TTL")
    dl2_timeout: int = Field(default=15, validation_alias="DL2_TIMEOUT")
    dl2_prewarm_enabled: bool = Field(default=True, validation_alias="DL2_PREWARM_ENABLED")
    dl2_prewarm_limit: int = Field(default=50, validation_alias="DL2_PREWARM_LIMIT")
    # v3.0.2：光鸭云盘传输策略（proxy=服务端 Range 流式反代｜redirect=真 302 直连 CDN），默认保持历史行为
    dl2_guangya_transport: str = Field(default="proxy", validation_alias="DL2_GUANGYA_TRANSPORT")
    # v2.20 Q4: 夸克 HTTP 超时配置（普通请求默认 15s，ls_dir / query_task 默认 30s）
    quark_http_timeout: float = Field(default=15.0, validation_alias="QUARK_HTTP_TIMEOUT")
    quark_http_timeout_ls: float = Field(default=30.0, validation_alias="QUARK_HTTP_TIMEOUT_LS")
    # v2.22 R2-121: 零链接首次自动搜源绝对质量下限（文件数 >=10 或体积 >=5 GiB，低于转人工确认）
    drama_initial_search_min_files: int = Field(default=10, validation_alias="DRAMA_INITIAL_SEARCH_MIN_FILES")
    # v2.24 R2-144: 工作流刷新 lsdir 缓存遇并发扫描时的等待上限覆盖（秒；未设则动态 180~600s）
    workflow_lsdir_wait_max_seconds: float | None = Field(
        default=None,
        validation_alias="WORKFLOW_LSDIR_WAIT_MAX_SECONDS",
    )
    # v2.25 R2-152: 永久删除类驱动软删除保留天数（默认 30 天，到期定时真删）
    soft_delete_keep_days: int = Field(default=30, validation_alias="SOFT_DELETE_KEEP_DAYS")
    drama_initial_search_min_bytes: int = Field(
        default=5 * 1024 * 1024 * 1024,
        validation_alias="DRAMA_INITIAL_SEARCH_MIN_BYTES",
    )
    # v2.22 F-046: AI/TMDB 识别缓存有效期（天，0 关闭）
    identify_cache_days: int = Field(default=90, validation_alias="IDENTIFY_CACHE_DAYS")
    # T20: 内置定时备份配置（默认每日 04:50，错开 04:17 孤儿对账与 04:30 保留清理）
    backup_schedule_enabled: bool = Field(default=True, validation_alias="BACKUP_SCHEDULE_ENABLED")
    backup_cron_hour: int = Field(default=4, validation_alias="BACKUP_CRON_HOUR")
    backup_cron_minute: int = Field(default=50, validation_alias="BACKUP_CRON_MINUTE")
    backup_keep: int = Field(default=7, validation_alias="BACKUP_KEEP")
    backup_include_secrets: bool = Field(default=False, validation_alias="BACKUP_INCLUDE_SECRETS")
    # T21: 数据保留期配置（天）
    operation_logs_retention_days: int = Field(default=90, validation_alias="OPERATION_LOGS_RETENTION_DAYS")
    monitor_file_records_retention_days: int = Field(default=180, validation_alias="MONITOR_FILE_RECORDS_RETENTION_DAYS")
    # F-149：综艺/多版本资源集号策略 per_period（每期一集，历史行为）| per_file（每文件一集）
    # 网页端可通过 PUT /api/monitor-organize/episode-mode 覆盖（存在 DB 里，优先于本环境变量）
    monitor_variety_episode_mode: str = Field(default="per_period", validation_alias="MONITOR_VARIETY_EPISODE_MODE")
    playback_records_retention_days: int = Field(default=90, validation_alias="PLAYBACK_RECORDS_RETENTION_DAYS")
    # v2.27 F-152: 入库搬迁单次上限（字节/文件数），超限要求分批
    migrate_max_bytes: int = Field(default=50 * 1024**3, validation_alias="MIGRATE_MAX_BYTES")
    migrate_max_files: int = Field(default=200, validation_alias="MIGRATE_MAX_FILES")
    # v2.33.0: Go dl302 已彻底移除，native 自研搬运直接读取本机 Python FastAPI /dl/ 与 /dl2/（端口 8000）
    migrate_dl_base_url: str = Field(default="http://127.0.0.1:8000", validation_alias="MIGRATE_DL_BASE_URL")
    migrate_default_backend: str = Field(default="native", validation_alias="MIGRATE_DEFAULT_BACKEND")
    # v2.28.2: 天翼 .strm 默认走自研旁路 /dl2/189（设为 0/false 可回退 /dl/189）
    strm_cloud189_via_dl2: bool = Field(default=True, validation_alias="STRM_CLOUD189_VIA_DL2")
    # v2.28: dl302 SQLite 任务库路径覆盖（留空则自动定位 <app_data_dir>/dl302.db）
    dl302_db_path: str = Field(default="", validation_alias="DL302_DB_PATH")
    # v2.37.6 D-12（方案 B）：媒体库健康巡检分档码率阈值（Mbps）与两级忽略清单（零迁移）
    library_health_movie_min_mbps: float = Field(default=8.0, validation_alias="LIBRARY_HEALTH_MOVIE_MIN_MBPS")
    library_health_tv_min_mbps: float = Field(default=4.0, validation_alias="LIBRARY_HEALTH_TV_MIN_MBPS")
    library_health_movie_sd_min_mbps: float = Field(default=3.0, validation_alias="LIBRARY_HEALTH_MOVIE_SD_MIN_MBPS")
    library_health_tv_sd_min_mbps: float = Field(default=2.0, validation_alias="LIBRARY_HEALTH_TV_SD_MIN_MBPS")
    library_health_ignore_globs: str = Field(
        default="**/综艺/**,**/预告/**,**/花絮/**",
        validation_alias="LIBRARY_HEALTH_IGNORE_GLOBS",
    )
    outbound_allow_private_networks: bool = Field(
        default=True,
        validation_alias="OUTBOUND_ALLOW_PRIVATE_NETWORKS",
    )
    outbound_allow_loopback: bool = Field(
        default=False,
        validation_alias="OUTBOUND_ALLOW_LOOPBACK",
    )

    @property
    def database_url(self) -> str:
        override = str(self.database_url_override or "").strip()
        if override:
            return override

        driver = self.normalized_db_driver
        if driver == "mysql":
            user = quote_plus(str(self.db_user or "").strip())
            password = quote_plus(str(self.db_password or ""))
            auth = user if not password else f"{user}:{password}"
            host = str(self.db_host or "127.0.0.1").strip() or "127.0.0.1"
            name = str(self.db_name or "casx").strip() or "casx"
            charset = str(self.db_charset or "utf8mb4").strip() or "utf8mb4"
            return f"mysql+pymysql://{auth}@{host}:{int(self.db_port or 3306)}/{name}?charset={charset}"

        sqlite_path = self.resolved_sqlite_path
        return f"sqlite:///{sqlite_path}"

    @property
    def normalized_db_driver(self) -> str:
        raw = str(self.db_driver or "").strip().lower()
        if raw in {"mysql", "mysql+pymysql"}:
            return "mysql"
        return "sqlite3"

    @property
    def resolved_app_data_dir(self) -> str:
        raw = str(self.app_data_dir or "").strip() or "./data"
        return str((Path(__file__).resolve().parents[2] / raw).resolve()) if not os.path.isabs(raw) else raw

    @property
    def resolved_sqlite_path(self) -> str:
        raw = str(self.sqlite_path or "./data/app.db").strip() or "./data/app.db"
        if raw == "./data/app.db" and "SQLITE_PATH" not in os.environ and str(os.environ.get("APP_DATA_DIR") or "").strip():
            return str((Path(self.resolved_app_data_dir) / "app.db").resolve())
        if os.path.isabs(raw):
            return raw
        return str((Path(__file__).resolve().parents[2] / raw).resolve())

    def model_post_init(self, __context) -> None:
        overrides = {
            "jwt_secret_key": (self.jwt_secret_key or "").strip(),
            "refresh_token_pepper": (self.refresh_token_pepper or "").strip(),
            "internal_runtime_notify_token": (self.internal_runtime_notify_token or "").strip(),
            "credential_encryption_key": (self.credential_encryption_key or "").strip(),
        }
        secrets_data = _load_or_init_secrets(overrides=overrides)
        self.jwt_secret_key = secrets_data["jwt_secret_key"]
        self.refresh_token_pepper = secrets_data["refresh_token_pepper"]
        self.internal_runtime_notify_token = secrets_data["internal_runtime_notify_token"]
        self.credential_encryption_key = secrets_data["credential_encryption_key"]


settings = Settings()


def get_settings() -> Settings:
    return settings
