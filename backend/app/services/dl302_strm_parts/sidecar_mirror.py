"""v2.52.1: STRM 伴随元数据（外挂字幕 / NFO / 海报）限速去重镜像引擎。

安全与工程加固要点：
1. 默认关闭（由 `DL302Setting.StrmMirrorSidecars` 控制），零额外网盘风控；
2. 严格三段式短会话（选候选即关库 → 无长事务流式下载 → 短会话记审计），绝不持长 SQLite/MySQL 会话跨 20m 下载；
3. 下载默认直连（与 10 家网盘适配器取直链出口 IP 保持一致，避免国内 CDN 误走 SOCKS5 代理导致 IP 失配/SSLEOFError），强制 `allow_redirects=False` 手动最多 5 跳重定向 + 每跳 `validate_outbound_url` + 跨 origin 自动剥离敏感头（Cookie/Authorization/Referer），批内复用 `requests.Session`（`trust_env=False`）并对瞬时 TLS/断连/5xx 退避重试 2 次；
4. 独立单飞后台执行器（不与 `_STRM_SYNC_EXECUTOR` 争抢线程），唯一 `.{name}.{pid}.{tid}.{rand}.part` 原子落盘，支持实时进度/ETA 查询、手动安全停止与优雅停机；
5. 成败均严格限速（115 默认 1.2s，其余网盘 0.6s），单账号连续失败 5 次自动批内熔断早停（保护账号不误撞风控），错误文案脱敏签名参数并转人话诊断；
6. 默认保护本地已有同名非空文件不被覆盖（支持显式开启覆盖字节不一致文件），支持外挂字幕/NFO/海报三类独立筛选。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.media_permissions import chmod_media_dir, chmod_media_file
from app.core.net_safety import is_path_within, is_same_origin, validate_outbound_url, validate_strm_root_path
from app.core.path_utils import escape_like as _escape_like
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.core.playback_contract import DL2_DRIVE_TYPE_TO_KEY
from app.services.dl302_settings import (
    extract_dl302_strm_output_subdir,
    get_or_create_dl302_setting,
    load_dl302_config,
)

logger = logging.getLogger(__name__)

SUBTITLE_EXTS: frozenset[str] = frozenset({".ass", ".ssa", ".srt", ".vtt", ".sub", ".idx", ".sup", ".lrc"})
NFO_EXTS: frozenset[str] = frozenset({".nfo"})
ARTWORK_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})
ALL_SIDECAR_EXTS: frozenset[str] = SUBTITLE_EXTS | NFO_EXTS | ARTWORK_EXTS

SIDECAR_CATEGORY_SUBTITLE = "subtitle"
SIDECAR_CATEGORY_NFO = "nfo"
SIDECAR_CATEGORY_ARTWORK = "artwork"
VALID_SIDECAR_CATEGORIES: tuple[str, ...] = (
    SIDECAR_CATEGORY_SUBTITLE,
    SIDECAR_CATEGORY_NFO,
    SIDECAR_CATEGORY_ARTWORK,
)

_STANDARD_ARTWORK_STEMS: frozenset[str] = frozenset(
    {
        "poster",
        "fanart",
        "backdrop",
        "folder",
        "banner",
        "clearlogo",
        "clearart",
        "landscape",
        "thumb",
        "disc",
        "logo",
        "cover",
        "movie",
        "show",
    }
)
_STANDARD_ARTWORK_SUFFIX_RE = re.compile(
    r"(?:^season\d{1,2}[-_.a-z0-9]*$|[._-](?:poster|fanart|backdrop|banner|clearlogo|clearart|landscape|thumb|disc|logo|cover)$)",
    re.IGNORECASE,
)

DEFAULT_MAX_SIDECAR_BYTES = 20 * 1024 * 1024  # 20 MiB 硬上限，绝不拉取视频文件
DEFAULT_MAX_FILES_PER_RUN = 200
DEFAULT_PACE_SECONDS = 0.6
DEFAULT_PACE_SECONDS_115 = 1.2
_MAX_REDIRECT_HOPS = 5
_BATCH_SIZE = 2000
_DOWNLOAD_RETRY_COUNT = 2
_DOWNLOAD_RETRY_BACKOFFS: tuple[float, ...] = (1.0, 2.0)
_MAX_CONSECUTIVE_FAILURES_PER_ACCOUNT = 5
_SENSITIVE_CROSS_ORIGIN_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization", "referer"})
_URL_QUERY_RE = re.compile(r"(https?://[^/\s'\")]+(?:/[^\s?'\"\)]*)?)\?[^\s'\")\]]*", re.IGNORECASE)
_URLLIB3_REL_URL_QUERY_RE = re.compile(r"(url:\s*/[^\s?'\"\)]*)\?[^\s'\")\]]*", re.IGNORECASE)
_URL_CRED_RE = re.compile(r"(https?://)[^/\s@'\"]+@")
_POOL_HOST_RE = re.compile(r"host=['\"]([^'\"]+)['\"]")

_MIRROR_LOCK = threading.Lock()
_MIRROR_RUNNING = False
_MIRROR_PENDING = False
_MIRROR_PENDING_DIRS: set[str] | None = set()  # None 表示挂起全库扫描；set 表示局部目录合并集
_MIRROR_PENDING_REFRESH_DIRS: set[str] = set()
_MIRROR_PENDING_REFRESH_MEDIA = False
_MIRROR_PENDING_TRIGGER_NFO = False
_MIRROR_PENDING_ACCOUNT_ID: int | None = None
_MIRROR_PENDING_MAX_FILES: int = DEFAULT_MAX_FILES_PER_RUN
_MIRROR_PENDING_CATEGORIES: tuple[str, ...] = VALID_SIDECAR_CATEGORIES
_MIRROR_PENDING_OVERWRITE_EXISTING = False
_MIRROR_LAST_RESULT: dict[str, Any] | None = None
_MIRROR_PROGRESS: dict[str, Any] = {}
_MIRROR_SHUTDOWN_EVENT = threading.Event()
_MIRROR_CANCEL_EVENT = threading.Event()


class _TransientHttpStatusError(RuntimeError):
    """上游 CDN 返回 5xx 等瞬时错误，允许对同一签名直链做有限退避重试。"""


class _MirrorStoppedError(RuntimeError):
    """用户手动安全停止或服务退出中断流式下载。"""


@dataclass(slots=True)
class _SidecarCandidate:
    account_id: int
    account_name: str
    drive_type: str
    drive_key: str
    url_path: str
    fid: str
    pick_code: str
    safe_rel: str
    parent_rel: str
    target_path: Path
    remote_size: int


def shutdown_sidecar_mirror_executor(*, wait: bool = False) -> None:
    _ = wait; _MIRROR_SHUTDOWN_EVENT.set(); _MIRROR_CANCEL_EVENT.set()
def reset_sidecar_mirror_shutdown() -> None:
    _MIRROR_SHUTDOWN_EVENT.clear(); _MIRROR_CANCEL_EVENT.clear()
def _is_stop_requested() -> bool:
    return _MIRROR_SHUTDOWN_EVENT.is_set() or _MIRROR_CANCEL_EVENT.is_set()


def _wait_interruptible(seconds: float) -> bool:
    """可被手动停止或进程退出打断的等待；被打断返回 True，正常到期返回 False。"""
    delay = max(0.0, float(seconds or 0.0))
    if delay <= 0.0:
        return _is_stop_requested()
    deadline = time.monotonic() + delay
    while True:
        if _is_stop_requested():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        if _MIRROR_CANCEL_EVENT.wait(min(0.1, remaining)):
            return True


def stop_sidecar_mirror() -> dict[str, Any]:
    """协作式安全停止正在执行的伴随元数据镜像（不损坏已写文件，并清空挂起队列）。"""
    global _MIRROR_PENDING, _MIRROR_PENDING_DIRS, _MIRROR_PENDING_REFRESH_DIRS
    global _MIRROR_PENDING_REFRESH_MEDIA, _MIRROR_PENDING_TRIGGER_NFO
    global _MIRROR_PENDING_ACCOUNT_ID, _MIRROR_PENDING_MAX_FILES
    global _MIRROR_PENDING_CATEGORIES, _MIRROR_PENDING_OVERWRITE_EXISTING

    with _MIRROR_LOCK:
        was_running = bool(_MIRROR_RUNNING)
        _MIRROR_PENDING = False
        _MIRROR_PENDING_DIRS = set()
        _MIRROR_PENDING_REFRESH_DIRS = set()
        _MIRROR_PENDING_REFRESH_MEDIA = False
        _MIRROR_PENDING_TRIGGER_NFO = False
        _MIRROR_PENDING_ACCOUNT_ID = None
        _MIRROR_PENDING_MAX_FILES = DEFAULT_MAX_FILES_PER_RUN
        _MIRROR_PENDING_CATEGORIES = VALID_SIDECAR_CATEGORIES
        _MIRROR_PENDING_OVERWRITE_EXISTING = False
        if was_running:
            _MIRROR_CANCEL_EVENT.set()
            _MIRROR_PROGRESS["stop_requested"] = True
    return {
        "ok": True,
        "running": was_running,
        "stop_requested": was_running,
        "message": "已发送安全停止信号，当前文件落盘完成后将立即收尾" if was_running else "当前没有正在运行的伴随元数据镜像任务",
    }


def normalize_sidecar_categories(
    categories: list[str] | tuple[str, ...] | set[str] | None,
) -> tuple[str, ...]:
    """校验并规范化伴随文件类别筛选（subtitle / nfo / artwork）。"""
    if categories is None:
        return VALID_SIDECAR_CATEGORIES
    cleaned = {str(item or "").strip().lower() for item in categories if str(item or "").strip()}
    ordered = tuple(cat for cat in VALID_SIDECAR_CATEGORIES if cat in cleaned)
    if not ordered:
        raise ValueError("请至少勾选一种伴随文件类型（外挂字幕 / NFO / 海报封面）")
    return ordered


def _resolve_drive_pace_seconds(drive_type: str, pace_override: float | None, *, testing_fast: bool) -> float:
    if pace_override is not None:
        return max(0.0, float(pace_override))
    if testing_fast:
        return 0.0
    if str(drive_type or "").strip().lower() == "115":
        return DEFAULT_PACE_SECONDS_115
    return DEFAULT_PACE_SECONDS


def _sanitize_error_urls(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _URL_CRED_RE.sub(r"\1***@", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1", cleaned)
    cleaned = _URLLIB3_REL_URL_QUERY_RE.sub(r"\1", cleaned)
    return cleaned


def _format_sidecar_error(exc: Exception) -> str:
    """将底层 urllib3/requests 异常脱敏（剥离签名 query 参数）并转为人话诊断文案。"""
    raw = str(exc or "").strip()
    sanitized = _sanitize_error_urls(raw)
    low = sanitized.lower()
    host_match = _POOL_HOST_RE.search(sanitized)
    host_hint = f"（{host_match.group(1)}）" if host_match else ""

    if "socks" in low:
        return f"代理链路连接异常{host_hint}（伴随下载已默认直连，如仍命中代理请检查容器代理环境变量）"
    if "ssleoferror" in low or "unexpected_eof_while_reading" in low or "sslerror" in low or "ssl:" in low:
        return f"CDN TLS 握手/传输异常中断{host_hint}（已直连重试仍失败，请检查网络出口或稍后重试）"
    if "connectionreseterror" in low or "connection reset by peer" in low or "connection aborted" in low or "remotedisconnected" in low:
        return f"远端 CDN 主动断开连接{host_hint}（已重试仍失败，可能网络抖动或触发频控）"
    if "readtimeout" in low or "connecttimeout" in low or "timed out" in low or isinstance(exc, requests.exceptions.Timeout):
        return f"CDN 连接或读取超时{host_hint}（已重试仍失败）"
    if "nameresolutionerror" in low or "getaddrinfo failed" in low or "temporary failure in name resolution" in low:
        return f"CDN 域名 DNS 解析失败{host_hint}"
    if "http 403" in low:
        return f"CDN 拒绝访问（HTTP 403，可能直链签名过期、出口 IP 变化或触发网盘风控）"
    if "http 404" in low:
        return "网盘源文件不存在或已被移动（HTTP 404）"
    if "http 429" in low:
        return "网盘接口或 CDN 触发限流（HTTP 429）"
    if len(sanitized) > 220:
        return sanitized[:217] + "..."
    return sanitized or exc.__class__.__name__


def _is_retryable_download_exception(exc: Exception) -> bool:
    if isinstance(exc, (_TransientHttpStatusError, requests.exceptions.SSLError, requests.exceptions.ConnectionError, requests.exceptions.Timeout, ConnectionResetError, TimeoutError)):
        return True
    return False


def is_allowed_sidecar_filename(
    filename: str,
    *,
    dir_strm_stems: frozenset[str] | set[str] | None = None,
    allowed_categories: tuple[str, ...] | set[str] | frozenset[str] | None = None,
) -> bool:
    """判断文件名是否为受支持的伴随元数据（字幕 / NFO / 标准影视海报 / 同目录 .strm 同主干名封面）。"""
    name = str(filename or "").strip()
    if not name or name.startswith("."):
        return False
    cats = set(allowed_categories) if allowed_categories is not None else set(VALID_SIDECAR_CATEGORIES)
    lower = name.lower()
    stem, ext = posixpath.splitext(lower)
    if ext in SUBTITLE_EXTS:
        return SIDECAR_CATEGORY_SUBTITLE in cats
    if ext in NFO_EXTS:
        return SIDECAR_CATEGORY_NFO in cats
    if ext in ARTWORK_EXTS:
        if SIDECAR_CATEGORY_ARTWORK not in cats:
            return False
        if stem in _STANDARD_ARTWORK_STEMS:
            return True
        if _STANDARD_ARTWORK_SUFFIX_RE.search(stem):
            return True
        if dir_strm_stems and stem in dir_strm_stems:
            return True
    return False


def _has_sidecar_candidate_ext(
    filename: str,
    *,
    allowed_categories: tuple[str, ...] | set[str] | frozenset[str] | None = None,
) -> bool:
    name = str(filename or "").strip()
    if not name or name.startswith("."):
        return False
    _stem, ext = posixpath.splitext(name.lower())
    if allowed_categories is None:
        return ext in ALL_SIDECAR_EXTS
    cats = set(allowed_categories)
    if ext in SUBTITLE_EXTS:
        return SIDECAR_CATEGORY_SUBTITLE in cats
    if ext in NFO_EXTS:
        return SIDECAR_CATEGORY_NFO in cats
    if ext in ARTWORK_EXTS:
        return SIDECAR_CATEGORY_ARTWORK in cats
    return False


def _get_dir_strm_stems(dir_path: Path, cache: dict[Path, frozenset[str]]) -> frozenset[str]:
    cached = cache.get(dir_path)
    if cached is not None:
        return cached
    stems: set[str] = set()
    try:
        for entry in dir_path.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".strm":
                stems.add(entry.stem.lower())
    except OSError as exc:
        logger.debug("列举本地 STRM 主干名失败 dir=%s err=%s", dir_path, exc)
    result = frozenset(stems)
    cache[dir_path] = result
    return result


def _is_excluded_sidecar_path(raw_path: str) -> bool:
    norm = "/" + str(raw_path or "").replace("\\", "/").strip("/")
    return norm == "/_回收" or norm.startswith("/_回收/")


def _iter_cached_sidecar_entries(
    db: Session,
    account_id: int,
    scan_base_path: str,
    *,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
    allowed_categories: tuple[str, ...] = VALID_SIDECAR_CATEGORIES,
):
    from app.services.dl302_strm import _normalize_posix_dir

    base = _normalize_posix_dir(scan_base_path)
    last_id = 0
    while True:
        stmt = select(
            DriveAccountLsdirCache.id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.name,
            DriveAccountLsdirCache.fid,
            DriveAccountLsdirCache.pick_code,
            DriveAccountLsdirCache.size,
        ).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.id > last_id,
        )
        if base != "/":
            esc = _escape_like(base)
            stmt = stmt.where(
                (DriveAccountLsdirCache.full_path == base)
                | (DriveAccountLsdirCache.full_path.like(f"{esc}/%", escape="\\"))
            )
        stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(_BATCH_SIZE)
        rows = db.execute(stmt).all()
        if not rows:
            break
        for row_id, full_path, name, fid, pick_code, size in rows:
            last_id = int(row_id or 0)
            fp = str(full_path or "").strip()
            fname = str(name or posixpath.basename(fp)).strip()
            if (
                not fp
                or not _has_sidecar_candidate_ext(fname, allowed_categories=allowed_categories)
                or _is_excluded_sidecar_path(fp)
            ):
                continue
            sz = int(size or 0)
            if sz > max_bytes:
                continue
            yield (
                fp,
                fname,
                str(fid or "").strip(),
                str(pick_code or "").strip(),
                sz,
            )
        if len(rows) < _BATCH_SIZE:
            break


def _compute_local_sidecar_rel_path(
    *,
    mode: str,
    layout: str,
    account_dir: str,
    output_subdir: str,
    output_relative_path: str,
) -> str:
    from app.services.dl302_strm import _join_relative_output, _safe_strm_path_parts

    rel_norm = str(output_relative_path or "").strip().lstrip("/")
    if not rel_norm:
        return ""
    scoped_rel = _join_relative_output(output_subdir, rel_norm) if output_subdir else rel_norm
    if mode == "independent" and layout != "flat":
        combined = _join_relative_output(account_dir, scoped_rel)
    else:
        combined = scoped_rel
    clean_parts = [p for p in PurePosixPath(combined.replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
    if not clean_parts:
        return ""
    safe_parts = _safe_strm_path_parts(clean_parts)
    return str(PurePosixPath(*safe_parts))


def _stream_download_once(
    initial_url: str,
    *,
    headers: dict[str, str],
    tmp_path: Path,
    max_bytes: int,
    session: requests.Session | None = None,
    use_proxy: bool = False,
) -> int:
    """单次安全流式下载：禁用 allow_redirects，逐跳 SSRF 校验，跨源剥离敏感头，默认直连不走代理。"""
    from app.core.outbound import build_proxies

    cur_url = str(initial_url or "").strip()
    cur_headers = dict(headers)
    getter = session.get if session is not None else requests.get
    for hop in range(_MAX_REDIRECT_HOPS + 1):
        validate_outbound_url(cur_url, allow_private_networks=False, allow_loopback=False)
        proxies = build_proxies("drive_api", target_url=cur_url) if use_proxy else None
        with getter(
            cur_url,
            headers=cur_headers,
            stream=True,
            timeout=(10, 30),
            allow_redirects=False,
            proxies=proxies,
        ) as resp:
            status = int(getattr(resp, "status_code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or resp.headers.get("location") or "").strip()
                if not loc:
                    raise RuntimeError(f"上游重定向响应（HTTP {status}）缺少 Location")
                if hop >= _MAX_REDIRECT_HOPS:
                    raise RuntimeError(f"伴随文件下载重定向超过 {_MAX_REDIRECT_HOPS} 跳上限")
                next_url = urljoin(cur_url, loc)
                validate_outbound_url(next_url, allow_private_networks=False, allow_loopback=False)
                if not is_same_origin(cur_url, next_url):
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if str(k).strip().lower() not in _SENSITIVE_CROSS_ORIGIN_HEADERS
                    }
                cur_url = next_url
                continue

            if status in (500, 502, 503, 504):
                raise _TransientHttpStatusError(f"上游返回 HTTP {status}")
            if status >= 400:
                raise RuntimeError(f"上游返回 HTTP {status}")
            cl = resp.headers.get("Content-Length")
            if cl and str(cl).isdigit() and int(cl) > max_bytes:
                raise RuntimeError(f"文件体积超上限（{int(cl)} > {max_bytes}）")
            written = 0
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=32768):
                    if _is_stop_requested():
                        raise _MirrorStoppedError("伴随镜像已收到安全停止信号")
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise RuntimeError(f"流式下载超过体积上限（>{max_bytes} bytes）")
                    fh.write(chunk)
            return written
    raise RuntimeError("伴随文件下载超过最大重定向次数")


def _stream_download_with_safe_redirects(
    initial_url: str,
    *,
    headers: dict[str, str],
    tmp_path: Path,
    max_bytes: int,
    session: requests.Session | None = None,
    use_proxy: bool = False,
    retry_count: int = _DOWNLOAD_RETRY_COUNT,
) -> int:
    """v2.52.1: 伴随文件默认直连流式下载，对瞬时 TLS/断连/超时/5xx 在同直链上退避重试，避免浪费取链配额。"""
    max_retries = max(0, int(retry_count))
    testing_fast = os.getenv("XXM_TESTING") == "1"
    for attempt in range(max_retries + 1):
        try:
            return _stream_download_once(
                initial_url,
                headers=headers,
                tmp_path=tmp_path,
                max_bytes=max_bytes,
                session=session,
                use_proxy=use_proxy,
            )
        except Exception as exc:
            if isinstance(exc, _MirrorStoppedError):
                raise
            if attempt >= max_retries or not _is_retryable_download_exception(exc) or _is_stop_requested():
                raise
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as rm_exc:
                logger.debug("重试前清理伴随临时文件失败 path=%s err=%s", tmp_path, rm_exc)
            backoff = 0.0 if testing_fast else _DOWNLOAD_RETRY_BACKOFFS[min(attempt, len(_DOWNLOAD_RETRY_BACKOFFS) - 1)]
            host = (urlparse(str(initial_url or "")).hostname or "").strip()
            logger.info(
                "伴随文件下载遇瞬时异常，将在 %.1fs 后重试（第 %d/%d 次）host=%s err=%s",
                backoff,
                attempt + 1,
                max_retries,
                host or "-",
                _format_sidecar_error(exc),
            )
            if backoff > 0.0 and _wait_interruptible(backoff):
                raise _MirrorStoppedError("伴随镜像已收到安全停止信号")
    raise RuntimeError("伴随文件下载重试失败")


def _default_download_sidecar(
    db: Session | None,
    *,
    drive_key: str,
    url_path: str,
    fid: str,
    pick_code: str,
    target_path: Path,
    max_bytes: int,
    account_id: int | None = None,
    session: requests.Session | None = None,
    use_proxy: bool = False,
) -> int:
    """通过 core_client 统一引擎解析直链（强制后台低优先级 + 精准锁账号）并默认直连安全流式下载后原子落盘。"""
    from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND
    from app.services import core_client

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

    target_path.parent.mkdir(parents=True, exist_ok=True)
    chmod_media_dir(target_path.parent)
    tmp_path = target_path.with_name(f".strmtmp.{secrets.token_hex(6)}")
    for link_attempt in range(2):
        force_fresh = link_attempt > 0
        resolved = core_client.resolve_direct_link(
            drive_key,
            url_path.lstrip("/"),
            db=db,
            user_agent=ua,
            nocache=force_fresh,
            is_head=False,
            already_decoded=True,
            hint_fid=fid or None,
            hint_pick_code=pick_code or "",
            hint_account_id=account_id,
            hint_trusted=bool(fid),
            strict_account_id=account_id,
            priority_override=PRIORITY_BACKGROUND,
        )
        url = str(resolved.get("url") or "").strip()
        cache_state = str(resolved.get("cache_state") or "")
        if not url:
            raise RuntimeError("未解析到有效伴随文件直链")

        req_headers: dict[str, str] = {"User-Agent": ua}
        for k, v in resolved.get("upstream_headers") or ():
            if str(k).strip() and str(v).strip():
                req_headers[str(k)] = str(v)

        try:
            written = _stream_download_with_safe_redirects(
                url,
                headers=req_headers,
                tmp_path=tmp_path,
                max_bytes=max_bytes,
                session=session,
                use_proxy=use_proxy,
            )
            os.replace(tmp_path, target_path)
            chmod_media_file(target_path)
            return written
        except Exception as dl_exc:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as rm_exc:
                logger.debug("清理伴随文件临时文件失败 path=%s err=%s", tmp_path, rm_exc)
            # v2.55.0 + m-14: 若命中旧直链缓存并遭 CDN HTTP 403（如 115 t= 临近过期），按风控节奏退避后强刷重取直链重试 1 次
            if (
                link_attempt == 0
                and str(cache_state or "").lower() == "hit"
                and "http 403" in str(dl_exc or "").lower()
            ):
                logger.info(
                    "伴随文件命中缓存直链返回 HTTP 403，强制刷新直链重试 1 次 drive=%s path=%s",
                    drive_key,
                    url_path[:120],
                )
                if _is_stop_requested():
                    raise _MirrorStoppedError("伴随文件镜像已手动停止")
                retry_wait = 0.0 if os.getenv("XXM_TESTING") == "1" else (1.2 if drive_key == "115" else 0.5)
                if retry_wait > 0 and _MIRROR_CANCEL_EVENT.wait(timeout=retry_wait):
                    raise _MirrorStoppedError("伴随文件镜像已手动停止")
                continue
            raise
    raise RuntimeError("伴随文件下载失败")


def _collect_sidecar_candidates(
    db: Session,
    *,
    account_id: int | None,
    only_rel_dirs: set[str] | None,
    max_files: int,
    max_bytes: int,
    require_existing_dir: bool,
    allowed_categories: tuple[str, ...] = VALID_SIDECAR_CATEGORIES,
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    """阶段 1（短会话）：仅查询本地 lsdir_cache 与本地磁盘元数据，收集待下载候选列表，零网络 I/O。"""
    from app.services.dl302_strm import (
        _is_internal_legacy_casx_path,
        _normalize_relative_media_path,
        _normalize_strm_output_relative_path,
        _sanitize_path_segment,
        _to_relative_media_path,
        extract_account_media_base_paths,
        is_staging_path,
        list_strm_source_accounts,
    )

    config = load_dl302_config(get_or_create_dl302_setting(db))
    root_dir = str(config.get("strm_root_dir") or "/strm")
    mode = str(config.get("strm_mode") or "auto").strip().lower()
    layout = str(config.get("strm_layout") or "account").strip().lower()
    validate_strm_root_path(root_dir)
    root = Path(root_dir).resolve()

    accounts = list_strm_source_accounts(db)
    if account_id is not None:
        if int(account_id) <= 0:
            return {
                "error": f"无效的账号 ID：{account_id}",
                "root_dir": root_dir,
                "candidates": [],
                "candidates_found": 0,
                "skipped_existing": 0,
                "skipped_no_strm_dir": 0,
                "budget_reached": False,
            }
        accounts = [a for a in accounts if int(a.id) == int(account_id)]
        if not accounts:
            return {
                "error": f"未找到已启用且支持 STRM 的网盘账号（id={account_id}）",
                "root_dir": root_dir,
                "candidates": [],
                "candidates_found": 0,
                "skipped_existing": 0,
                "skipped_no_strm_dir": 0,
                "budget_reached": False,
            }

    normalized_filter_dirs: set[str] | None = None
    if only_rel_dirs is not None:
        normalized_filter_dirs = set()
        for d in only_rel_dirs:
            cleaned = str(d or "").replace("\\", "/").strip("/")
            if cleaned == ".":
                cleaned = ""
            if cleaned or str(d or "").strip() in {".", "/"}:
                normalized_filter_dirs.add(cleaned)
        if not normalized_filter_dirs:
            normalized_filter_dirs = None

    candidates_found = 0
    skipped_existing = 0
    skipped_no_strm_dir = 0
    budget_reached = False
    to_download: list[_SidecarCandidate] = []
    seen_local_targets: set[str] = set()
    dir_strm_stems_cache: dict[Path, frozenset[str]] = {}

    for account in accounts:
        if budget_reached:
            break
        drive_type = str(account.drive_type or "").strip()
        drive_key = DL2_DRIVE_TYPE_TO_KEY.get(drive_type)
        if not drive_key:
            continue
        scan_bases = extract_account_media_base_paths(account)
        if not scan_bases:
            continue
        output_subdir = extract_dl302_strm_output_subdir(account)
        acc_name = str(account.name or "").strip() or f"account-{account.id}"
        account_dir = _sanitize_path_segment(acc_name)
        use_full_path_for_url = len(scan_bases) > 1

        for scan_base in scan_bases:
            if budget_reached:
                break
            if is_staging_path(scan_base) or _is_excluded_sidecar_path(scan_base):
                continue
            for raw_full_path, fname, fid, pick_code, remote_size in _iter_cached_sidecar_entries(
                db,
                int(account.id),
                scan_base,
                max_bytes=max_bytes,
                allowed_categories=allowed_categories,
            ):
                if _is_internal_legacy_casx_path(raw_full_path) or is_staging_path(raw_full_path):
                    continue
                full_path = _normalize_relative_media_path(raw_full_path)
                rel_path = _to_relative_media_path(full_path, scan_base)
                out_rel = _normalize_strm_output_relative_path(rel_path)
                if not rel_path or not out_rel:
                    continue
                safe_rel = _compute_local_sidecar_rel_path(
                    mode=mode,
                    layout=layout,
                    account_dir=account_dir,
                    output_subdir=output_subdir,
                    output_relative_path=out_rel,
                )
                if not safe_rel or safe_rel in seen_local_targets:
                    continue
                parent_rel = posixpath.dirname(safe_rel).strip("/")
                if normalized_filter_dirs is not None and parent_rel not in normalized_filter_dirs:
                    continue

                raw_target = root / Path(*PurePosixPath(safe_rel).parts)
                # m-14: 严禁跟随指向 strm_root 内部的符号链接（包括父目录与目标文件），防止借软链覆写清单或其它目录元数据
                if raw_target.is_symlink():
                    continue
                has_parent_symlink = False
                cur_parent = raw_target.parent
                while cur_parent != root and cur_parent != cur_parent.parent:
                    if cur_parent.is_symlink():
                        has_parent_symlink = True
                        break
                    cur_parent = cur_parent.parent
                if has_parent_symlink:
                    continue
                target = raw_target.resolve()
                if not is_path_within(target, root, strict_child=True):
                    continue

                if require_existing_dir and not target.parent.is_dir():
                    if is_allowed_sidecar_filename(fname, allowed_categories=allowed_categories):
                        skipped_no_strm_dir += 1
                    continue

                dir_stems = _get_dir_strm_stems(target.parent, dir_strm_stems_cache) if target.parent.is_dir() else frozenset()
                if not is_allowed_sidecar_filename(
                    fname,
                    dir_strm_stems=dir_stems,
                    allowed_categories=allowed_categories,
                ):
                    continue

                seen_local_targets.add(safe_rel)
                candidates_found += 1

                # 去重与保护：
                # - 默认 overwrite_existing=False：本地已有同名非空文件一律跳过，防止覆盖用户已迁移/已刮削的本地 NFO/海报；
                # - 显式 overwrite_existing=True：仅同名同大小（或远端 0 字节且本地已存在）跳过，大小不一致则用网盘版本更新。
                if target.is_file():
                    try:
                        local_size = int(target.stat().st_size)
                    except OSError:
                        local_size = -1
                    if not overwrite_existing:
                        if local_size > 0 or (remote_size <= 0 and local_size >= 0):
                            skipped_existing += 1
                            continue
                    else:
                        if (remote_size > 0 and local_size == remote_size) or (remote_size <= 0 and local_size >= 0):
                            skipped_existing += 1
                            continue

                if len(to_download) >= max_files:
                    budget_reached = True
                    break

                url_path = full_path if use_full_path_for_url else rel_path
                to_download.append(
                    _SidecarCandidate(
                        account_id=int(account.id),
                        account_name=acc_name,
                        drive_type=drive_type,
                        drive_key=drive_key,
                        url_path=url_path,
                        fid=fid,
                        pick_code=pick_code,
                        safe_rel=safe_rel,
                        parent_rel=parent_rel,
                        target_path=target,
                        remote_size=remote_size,
                    )
                )

    return {
        "error": "",
        "root_dir": root_dir,
        "candidates": to_download,
        "candidates_found": candidates_found,
        "skipped_existing": skipped_existing,
        "skipped_no_strm_dir": skipped_no_strm_dir,
        "budget_reached": budget_reached,
    }


def _execute_sidecar_downloads(
    candidates: list[_SidecarCandidate],
    *,
    db_for_downloader: Session | None,
    dry_run: bool,
    max_bytes: int,
    pace_seconds: float | None,
    downloader: Callable[..., int] | None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    max_consecutive_failures: int = _MAX_CONSECUTIVE_FAILURES_PER_ACCOUNT,
) -> dict[str, Any]:
    """阶段 2（无长会话网络下载）：复用 Session 连接池，成败均限速，单账号连续失败自动批内熔断，支持安全停止。"""
    from app.extensions.runtime.drive_op import DriveErrorKind, account_health_gatekeeper, classify_drive_error

    dl_fn = downloader or _default_download_sidecar
    use_custom_dl = downloader is not None
    testing_fast = os.getenv("XXM_TESTING") == "1"
    mirrored_files = 0
    failed_files = 0
    skipped_cooldown = 0
    skipped_circuit_break = 0
    attempted_files = 0
    total_bytes = 0
    stopped = False
    mirrored_dirs: set[str] = set()
    samples: list[dict[str, Any]] = []
    errors: list[str] = []
    aborted_accounts: set[int] = set()
    circuit_broken_accounts: set[int] = set()
    consecutive_failures: dict[int, int] = {}
    total_planned = len(candidates)
    fail_limit = max(1, int(max_consecutive_failures or _MAX_CONSECUTIVE_FAILURES_PER_ACCOUNT))

    http_session: requests.Session | None = None
    if not dry_run and not use_custom_dl:
        http_session = requests.Session()
        http_session.trust_env = False

    def _emit_progress(done: int, current_file: str) -> None:
        if progress_cb is not None:
            progress_cb(
                {
                    "processed": done,
                    "planned": total_planned,
                    "mirrored_files": mirrored_files,
                    "failed_files": failed_files,
                    "skipped_cooldown": skipped_cooldown,
                    "skipped_circuit_break": skipped_circuit_break,
                    "current_file": current_file,
                }
            )

    try:
        for idx, cand in enumerate(candidates):
            if _is_stop_requested() and not dry_run:
                stopped = True
                break
            if dry_run:
                mirrored_files += 1
                total_bytes += max(0, cand.remote_size)
                mirrored_dirs.add(cand.parent_rel or ".")
                if len(samples) < 20:
                    samples.append(
                        {"rel_path": cand.safe_rel, "drive": cand.drive_key, "size": cand.remote_size, "action": "would_mirror"}
                    )
                continue

            if cand.account_id in aborted_accounts:
                skipped_cooldown += 1
                _emit_progress(idx + 1, cand.safe_rel)
                continue
            if cand.account_id in circuit_broken_accounts:
                skipped_circuit_break += 1
                _emit_progress(idx + 1, cand.safe_rel)
                continue
            health_key = f"{cand.drive_type}:{cand.account_name}"
            rem_cd = account_health_gatekeeper.get_cooldown_remaining(health_key)
            if rem_cd > 0:
                aborted_accounts.add(cand.account_id)
                skipped_cooldown += 1
                if len(errors) < 10:
                    errors.append(f"{cand.account_name}: 账号风控冷却中（剩余 {int(rem_cd)}s），已自动跳过本批")
                _emit_progress(idx + 1, cand.safe_rel)
                continue

            _emit_progress(idx, cand.safe_rel)

            # v2.52.1: 成败均严格限速（修复 0 成功时跳过限速导致 0ms 连撞网盘 API 的故障）
            cur_pace = _resolve_drive_pace_seconds(cand.drive_type, pace_seconds, testing_fast=testing_fast)
            if attempted_files > 0 and cur_pace > 0:
                if _wait_interruptible(cur_pace):
                    stopped = True
                    break

            attempted_files += 1
            try:
                if use_custom_dl:
                    nbytes = dl_fn(
                        db_for_downloader,
                        drive_key=cand.drive_key,
                        url_path=cand.url_path,
                        fid=cand.fid,
                        pick_code=cand.pick_code,
                        target_path=cand.target_path,
                        max_bytes=max_bytes,
                    )
                else:
                    nbytes = _default_download_sidecar(
                        db_for_downloader,
                        drive_key=cand.drive_key,
                        url_path=cand.url_path,
                        fid=cand.fid,
                        pick_code=cand.pick_code,
                        target_path=cand.target_path,
                        max_bytes=max_bytes,
                        account_id=cand.account_id,
                        session=http_session,
                    )
                consecutive_failures[cand.account_id] = 0
                mirrored_files += 1
                total_bytes += int(nbytes or 0)
                mirrored_dirs.add(cand.parent_rel or ".")
                if len(samples) < 20:
                    samples.append(
                        {"rel_path": cand.safe_rel, "drive": cand.drive_key, "size": int(nbytes or 0), "action": "mirrored"}
                    )
            except _MirrorStoppedError:
                stopped = True
                break
            except Exception as exc:
                failed_files += 1
                streak = consecutive_failures.get(cand.account_id, 0) + 1
                consecutive_failures[cand.account_id] = streak
                human_err = _format_sidecar_error(exc)
                if len(errors) < 10:
                    errors.append(f"{cand.safe_rel}: {human_err}")
                logger.warning("STRM 伴随元数据镜像失败 path=%s drive=%s err=%s", cand.safe_rel[:160], cand.drive_key, human_err)
                classified = classify_drive_error(exc, drive_type=cand.drive_type)
                if classified.kind in (DriveErrorKind.RATE_LIMIT, DriveErrorKind.RISK_CONTROL, DriveErrorKind.AUTH):
                    aborted_accounts.add(cand.account_id)
                    if classified.kind == DriveErrorKind.RISK_CONTROL:
                        account_health_gatekeeper.record_risk_control(
                            health_key,
                            cooldown_sec=classified.retry_after or 180.0,
                            reason=human_err[:120],
                        )
                    elif classified.kind == DriveErrorKind.RATE_LIMIT:
                        account_health_gatekeeper.record_rate_limit(
                            health_key,
                            cooldown_sec=classified.retry_after or 30.0,
                            reason=human_err[:120],
                        )
                elif streak >= fail_limit:
                    circuit_broken_accounts.add(cand.account_id)
                    if len(errors) < 10:
                        errors.append(
                            f"{cand.account_name}: 连续失败 {streak} 次，已自动熔断跳过本批剩余文件（保护账号免受风控）"
                        )
            _emit_progress(idx + 1, cand.safe_rel)
    finally:
        if http_session is not None:
            try:
                http_session.close()
            except Exception as close_exc:
                logger.debug("关闭伴随下载 Session 失败: %s", close_exc)

    return {
        "mirrored_files": mirrored_files,
        "failed_files": failed_files,
        "skipped_cooldown": skipped_cooldown,
        "skipped_circuit_break": skipped_circuit_break,
        "stopped": stopped,
        "total_bytes": total_bytes,
        "mirrored_dirs": sorted(mirrored_dirs),
        "samples": samples,
        "errors": errors,
    }


def _build_mirror_result(
    *,
    dry_run: bool,
    trigger: str,
    started_mono: float,
    eff_max_files: int,
    collected: dict[str, Any],
    exec_res: dict[str, Any],
    allowed_categories: tuple[str, ...] = VALID_SIDECAR_CATEGORIES,
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    duration_ms = int((time.monotonic() - started_mono) * 1000)
    mirrored_files = int(exec_res.get("mirrored_files") or 0)
    failed_files = int(exec_res.get("failed_files") or 0)
    skipped_existing = int(collected.get("skipped_existing") or 0)
    skipped_no_strm_dir = int(collected.get("skipped_no_strm_dir") or 0)
    skipped_cooldown = int(exec_res.get("skipped_cooldown") or 0)
    skipped_circuit_break = int(exec_res.get("skipped_circuit_break") or 0)
    stopped = bool(exec_res.get("stopped"))
    budget_reached = bool(collected.get("budget_reached"))
    verb = "预演发现" if dry_run else "已镜像"
    header = "伴随元数据镜像已手动安全停止" if stopped else "伴随元数据镜像完成"
    msg = (
        f"{header}（{trigger}）：{verb} {mirrored_files} 个"
        f"（跳过已存在 {skipped_existing}、无 STRM 目录 {skipped_no_strm_dir}"
    )
    if skipped_cooldown:
        msg += f"、风控冷却跳过 {skipped_cooldown}"
    if skipped_circuit_break:
        msg += f"、连续失败熔断跳过 {skipped_circuit_break}"
    msg += f"、失败 {failed_files}）"
    if budget_reached and not stopped:
        msg += f"，已达单批上限 {eff_max_files} 个（可一键继续补齐下一批）"

    result = {
        "ok": failed_files == 0 and skipped_cooldown == 0 and skipped_circuit_break == 0,
        "partial_failed": (failed_files > 0 or skipped_circuit_break > 0) and mirrored_files > 0,
        "stopped": stopped,
        "dry_run": bool(dry_run),
        "trigger": trigger,
        "categories": list(allowed_categories),
        "overwrite_existing": bool(overwrite_existing),
        "candidates": int(collected.get("candidates_found") or 0),
        "mirrored_files": mirrored_files,
        "skipped_existing": skipped_existing,
        "skipped_no_strm_dir": skipped_no_strm_dir,
        "skipped_cooldown": skipped_cooldown,
        "skipped_circuit_break": skipped_circuit_break,
        "failed_files": failed_files,
        "total_bytes": int(exec_res.get("total_bytes") or 0),
        "budget_reached": budget_reached,
        "mirrored_dirs": list(exec_res.get("mirrored_dirs") or []),
        "samples": list(exec_res.get("samples") or []),
        "errors": list(exec_res.get("errors") or []),
        "duration_ms": duration_ms,
        "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "message": msg,
    }
    global _MIRROR_LAST_RESULT
    if not dry_run:
        with _MIRROR_LOCK:
            _MIRROR_LAST_RESULT = dict(result)
    return result


def mirror_strm_sidecars(
    db: Session,
    *,
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
    pace_seconds: float | None = None,
    require_existing_dir: bool = True,
    trigger: str = "manual",
    downloader: Callable[..., int] | None = None,
    categories: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_existing: bool = False,
    max_consecutive_failures: int = _MAX_CONSECUTIVE_FAILURES_PER_ACCOUNT,
) -> dict[str, Any]:
    """扫描已缓存网盘伴随元数据并按限速去重策略镜像至本地 STRM 目录（兼容直接传入 db 会话的单测/同步调用）。"""
    started = time.monotonic()
    eff_max_files = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    eff_max_bytes = max(65536, min(50 * 1024 * 1024, int(max_bytes or DEFAULT_MAX_SIDECAR_BYTES)))
    try:
        eff_categories = normalize_sidecar_categories(categories)
    except ValueError as cat_exc:
        return {
            "ok": False,
            "partial_failed": False,
            "stopped": False,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "categories": [],
            "overwrite_existing": bool(overwrite_existing),
            "candidates": 0,
            "mirrored_files": 0,
            "skipped_existing": 0,
            "skipped_no_strm_dir": 0,
            "skipped_cooldown": 0,
            "skipped_circuit_break": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "budget_reached": False,
            "mirrored_dirs": [],
            "samples": [],
            "errors": [str(cat_exc)],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": str(cat_exc),
        }

    collected = _collect_sidecar_candidates(
        db,
        account_id=account_id,
        only_rel_dirs=only_rel_dirs,
        max_files=eff_max_files,
        max_bytes=eff_max_bytes,
        require_existing_dir=require_existing_dir,
        allowed_categories=eff_categories,
        overwrite_existing=bool(overwrite_existing),
    )
    if collected.get("error"):
        err_res = {
            "ok": False,
            "partial_failed": False,
            "stopped": False,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "categories": list(eff_categories),
            "overwrite_existing": bool(overwrite_existing),
            "candidates": 0,
            "mirrored_files": 0,
            "skipped_existing": 0,
            "skipped_no_strm_dir": 0,
            "skipped_cooldown": 0,
            "skipped_circuit_break": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "budget_reached": False,
            "mirrored_dirs": [],
            "samples": [],
            "errors": [str(collected["error"])],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": str(collected["error"]),
        }
        return err_res

    exec_res = _execute_sidecar_downloads(
        collected["candidates"],
        db_for_downloader=db,
        dry_run=dry_run,
        max_bytes=eff_max_bytes,
        pace_seconds=pace_seconds,
        downloader=downloader,
        max_consecutive_failures=max_consecutive_failures,
    )
    return _build_mirror_result(
        dry_run=dry_run,
        trigger=trigger,
        started_mono=started,
        eff_max_files=eff_max_files,
        collected=collected,
        exec_res=exec_res,
        allowed_categories=eff_categories,
        overwrite_existing=bool(overwrite_existing),
    )


def _run_mirror_short_sessions(
    *,
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
    pace_seconds: float | None = None,
    trigger: str = "manual",
    categories: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_existing: bool = False,
) -> tuple[dict[str, Any], str]:
    """v2.52.1: 生产级三段式短会话执行（选候选即关库 → 无长事务直连限速下载 → 返回结果与 root_dir）。"""
    from app.db.session import SessionLocal

    started = time.monotonic()
    eff_max_files = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    eff_max_bytes = max(65536, min(50 * 1024 * 1024, int(max_bytes or DEFAULT_MAX_SIDECAR_BYTES)))
    eff_categories = normalize_sidecar_categories(categories)

    # 阶段 1：极短会话收集候选并立即归还连接池
    with SessionLocal() as read_db:
        collected = _collect_sidecar_candidates(
            read_db,
            account_id=account_id,
            only_rel_dirs=only_rel_dirs,
            max_files=eff_max_files,
            max_bytes=eff_max_bytes,
            require_existing_dir=True,
            allowed_categories=eff_categories,
            overwrite_existing=bool(overwrite_existing),
        )
    root_dir = str(collected.get("root_dir") or "/strm")
    if collected.get("error"):
        err_res = {
            "ok": False,
            "partial_failed": False,
            "stopped": False,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "categories": list(eff_categories),
            "overwrite_existing": bool(overwrite_existing),
            "candidates": 0,
            "mirrored_files": 0,
            "skipped_existing": 0,
            "skipped_no_strm_dir": 0,
            "skipped_cooldown": 0,
            "skipped_circuit_break": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "budget_reached": False,
            "mirrored_dirs": [],
            "samples": [],
            "errors": [str(collected["error"])],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": str(collected["error"]),
        }
        return err_res, root_dir

    def _on_progress(snap: dict[str, Any]) -> None:
        if dry_run:
            return
        with _MIRROR_LOCK:
            _MIRROR_PROGRESS.update(snap)

    if not dry_run:
        with _MIRROR_LOCK:
            _MIRROR_PROGRESS.clear()
            _MIRROR_PROGRESS.update(
                {
                    "trigger": trigger,
                    "account_id": account_id,
                    "max_files": eff_max_files,
                    "categories": list(eff_categories),
                    "overwrite_existing": bool(overwrite_existing),
                    "planned": len(collected["candidates"]),
                    "processed": 0,
                    "mirrored_files": 0,
                    "failed_files": 0,
                    "skipped_cooldown": 0,
                    "skipped_circuit_break": 0,
                    "current_file": "",
                    "stop_requested": bool(_MIRROR_CANCEL_EVENT.is_set()),
                    "started_mono": started,
                    "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }
            )

    # 阶段 2：无长 DB 会话执行限速流式下载
    exec_res = _execute_sidecar_downloads(
        collected["candidates"],
        db_for_downloader=None,
        dry_run=dry_run,
        max_bytes=eff_max_bytes,
        pace_seconds=pace_seconds,
        downloader=None,
        progress_cb=_on_progress,
    )
    res = _build_mirror_result(
        dry_run=dry_run,
        trigger=trigger,
        started_mono=started,
        eff_max_files=eff_max_files,
        collected=collected,
        exec_res=exec_res,
        allowed_categories=eff_categories,
        overwrite_existing=bool(overwrite_existing),
    )
    return res, root_dir


def get_last_sidecar_mirror_result() -> dict[str, Any] | None:
    with _MIRROR_LOCK:
        return dict(_MIRROR_LAST_RESULT) if isinstance(_MIRROR_LAST_RESULT, dict) else None


def get_sidecar_mirror_status() -> dict[str, Any]:
    """供 `GET /api/dl302/strm/mirror-sidecars/status` 与 `/api/diagnostics/status` 输出实时状态与进度/ETA。"""
    with _MIRROR_LOCK:
        running = bool(_MIRROR_RUNNING)
        pending = bool(_MIRROR_PENDING)
        pending_dirs = len(_MIRROR_PENDING_DIRS) if isinstance(_MIRROR_PENDING_DIRS, set) else 0
        stop_requested = bool(_MIRROR_CANCEL_EVENT.is_set()) if running else False
        progress: dict[str, Any] | None = None
        if running and _MIRROR_PROGRESS:
            progress = {k: v for k, v in _MIRROR_PROGRESS.items() if k != "started_mono"}
            planned = int(progress.get("planned") or 0)
            processed = int(progress.get("processed") or 0)
            started_mono = float(_MIRROR_PROGRESS.get("started_mono") or 0.0)
            elapsed_sec = max(0.0, time.monotonic() - started_mono) if started_mono > 0 else 0.0
            percent = int(min(100, round((processed / planned) * 100))) if planned > 0 else 0
            eta_seconds: int | None = None
            if planned > processed > 0 and elapsed_sec >= 0.5:
                rate = processed / elapsed_sec
                if rate > 0:
                    eta_seconds = max(1, int(round((planned - processed) / rate)))
            progress["percent"] = percent
            progress["elapsed_ms"] = int(elapsed_sec * 1000)
            progress["eta_seconds"] = eta_seconds
            progress["stop_requested"] = stop_requested
        return {
            "running": running,
            "pending": pending,
            "pending_dirs": pending_dirs,
            "stop_requested": stop_requested,
            "progress": progress,
            "last_result": dict(_MIRROR_LAST_RESULT) if isinstance(_MIRROR_LAST_RESULT, dict) else None,
        }


def run_sidecar_mirror_once(
    *,
    root_dir: str | None = None,
    dirty_dirs: set[str] | list[str] | None = None,
    account_id: int | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    trigger: str = "post_ingest",
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    db: Session | None = None,
    categories: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    """显式同步单次伴随元数据镜像入口（供 PostIngestPipeline Stage 2 及兼容调用使用）。"""
    global _MIRROR_RUNNING, _MIRROR_LAST_RESULT
    from app.db.session import SessionLocal
    from app.services import audit

    _ = root_dir
    if _MIRROR_SHUTDOWN_EVENT.is_set() and not dry_run:
        return {
            "ok": False,
            "skipped": True,
            "reason": "shutting_down",
            "mirrored_files": 0,
            "mirrored_dirs": [],
            "errors": ["shutting_down"],
        }

    norm_dirs = {str(d).replace("\\", "/").strip("/") for d in (dirty_dirs or ()) if str(d or "").strip()}
    if dirty_dirs is not None and not norm_dirs:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_dirty_dirs",
            "mirrored_files": 0,
            "mirrored_dirs": [],
            "errors": [],
        }

    only_dirs: set[str] | None = norm_dirs if dirty_dirs is not None else None
    eff_max = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))

    with _MIRROR_LOCK:
        # m-14: 同步/异步共用单飞运行锁，防止后台异步镜像在途时被同步入口并发覆写状态
        if _MIRROR_RUNNING and not dry_run:
            return {
                "ok": True,
                "skipped": True,
                "reason": "already_running",
                "mirrored_files": 0,
                "mirrored_dirs": [],
                "errors": [],
                "message": "当前已有伴随元数据镜像任务正在执行，本次同步调用已安全跳过",
            }
        if not dry_run:
            _MIRROR_RUNNING = True
            _MIRROR_CANCEL_EVENT.clear()
    try:
        if db is not None:
            res = mirror_strm_sidecars(
                db,
                account_id=account_id,
                only_rel_dirs=only_dirs,
                dry_run=bool(dry_run),
                max_files=eff_max,
                pace_seconds=0.0 if os.getenv("XXM_TESTING") == "1" else None,
                trigger=trigger,
                categories=categories,
                overwrite_existing=bool(overwrite_existing),
            )
            eff_root = str(root_dir or "/strm")
        else:
            res, eff_root = _run_mirror_short_sessions(
                account_id=account_id,
                only_rel_dirs=only_dirs,
                dry_run=bool(dry_run),
                max_files=eff_max,
                trigger=trigger,
                categories=categories,
                overwrite_existing=bool(overwrite_existing),
            )
        with _MIRROR_LOCK:
            if not dry_run:
                _MIRROR_LAST_RESULT = dict(res)
        if actor_user_id is not None:
            try:
                with SessionLocal() as audit_db:
                    audit.write_audit_log(
                        audit_db,
                        actor_user_id=int(actor_user_id),
                        action="dl302.strm.mirror_sidecars",
                        target_type="dl302_setting",
                        target_id=str(account_id) if account_id else "all",
                        ip=ip,
                        user_agent=user_agent,
                        success=bool(res.get("ok")),
                        detail=str(res.get("message") or "")[:200],
                    )
                    audit_db.commit()
            except Exception as audit_exc:
                logger.debug("write sidecar mirror audit log failed: %s", audit_exc)
        out = dict(res)
        out.setdefault("root_dir", eff_root)
        return out
    finally:
        if not dry_run:
            with _MIRROR_LOCK:
                _MIRROR_RUNNING = False
                _MIRROR_CANCEL_EVENT.clear()


def schedule_async_sidecar_mirror(
    *,
    trigger: str = "strm_sync",
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    refresh_media_after: bool = False,
    refresh_dirs: set[str] | None = None,
    trigger_nfo_after: bool = False,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    categories: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_existing: bool = False,
) -> bool:
    """单飞独立后台执行器异步镜像伴随元数据，合并挂起目录范围，支持镜像→NFO→单次刷库串联与手动安全停止。"""
    global _MIRROR_RUNNING, _MIRROR_PENDING, _MIRROR_PENDING_DIRS
    global _MIRROR_PENDING_REFRESH_DIRS, _MIRROR_PENDING_REFRESH_MEDIA, _MIRROR_PENDING_TRIGGER_NFO
    global _MIRROR_PENDING_ACCOUNT_ID, _MIRROR_PENDING_MAX_FILES
    global _MIRROR_PENDING_CATEGORIES, _MIRROR_PENDING_OVERWRITE_EXISTING

    if _MIRROR_SHUTDOWN_EVENT.is_set():
        return False

    eff_categories = normalize_sidecar_categories(categories)
    eff_overwrite = bool(overwrite_existing)
    norm_dirs = set(only_rel_dirs) if only_rel_dirs is not None else None
    norm_refresh_dirs = set(refresh_dirs or only_rel_dirs or ())

    with _MIRROR_LOCK:
        if _MIRROR_RUNNING:
            _MIRROR_PENDING = True
            if norm_dirs is None or _MIRROR_PENDING_DIRS is None:
                _MIRROR_PENDING_DIRS = None
            else:
                _MIRROR_PENDING_DIRS.update(norm_dirs)
            if refresh_media_after:
                _MIRROR_PENDING_REFRESH_MEDIA = True
                _MIRROR_PENDING_REFRESH_DIRS.update(norm_refresh_dirs)
            if trigger_nfo_after:
                _MIRROR_PENDING_TRIGGER_NFO = True
            if account_id is None:
                _MIRROR_PENDING_ACCOUNT_ID = None
            elif _MIRROR_PENDING_ACCOUNT_ID is None:
                _MIRROR_PENDING_ACCOUNT_ID = account_id
            _MIRROR_PENDING_MAX_FILES = max(_MIRROR_PENDING_MAX_FILES, int(max_files or DEFAULT_MAX_FILES_PER_RUN))
            merged_cats = set(_MIRROR_PENDING_CATEGORIES) | set(eff_categories)
            _MIRROR_PENDING_CATEGORIES = tuple(c for c in VALID_SIDECAR_CATEGORIES if c in merged_cats)
            _MIRROR_PENDING_OVERWRITE_EXISTING = bool(_MIRROR_PENDING_OVERWRITE_EXISTING or eff_overwrite)
            return False
        _MIRROR_RUNNING = True
        _MIRROR_CANCEL_EVENT.clear()
        _MIRROR_PENDING = False
        _MIRROR_PENDING_DIRS = set()
        _MIRROR_PENDING_REFRESH_DIRS = set()
        _MIRROR_PENDING_REFRESH_MEDIA = False
        _MIRROR_PENDING_TRIGGER_NFO = False
        _MIRROR_PENDING_ACCOUNT_ID = None
        _MIRROR_PENDING_MAX_FILES = DEFAULT_MAX_FILES_PER_RUN
        _MIRROR_PENDING_CATEGORIES = VALID_SIDECAR_CATEGORIES
        _MIRROR_PENDING_OVERWRITE_EXISTING = False

    def _worker() -> None:
        global _MIRROR_RUNNING, _MIRROR_PENDING, _MIRROR_PENDING_DIRS, _MIRROR_LAST_RESULT
        global _MIRROR_PENDING_REFRESH_DIRS, _MIRROR_PENDING_REFRESH_MEDIA, _MIRROR_PENDING_TRIGGER_NFO
        global _MIRROR_PENDING_ACCOUNT_ID, _MIRROR_PENDING_MAX_FILES
        global _MIRROR_PENDING_CATEGORIES, _MIRROR_PENDING_OVERWRITE_EXISTING
        from app.db.session import SessionLocal
        from app.services import audit
        from app.services.dl302_strm_parts.media_refresh import refresh_media_for_strm_dirty_dirs

        cur_dirs = norm_dirs
        cur_refresh_dirs = set(norm_refresh_dirs)
        cur_refresh_media = bool(refresh_media_after)
        cur_trigger_nfo = bool(trigger_nfo_after)
        cur_account_id = account_id
        cur_max_files = int(max_files or DEFAULT_MAX_FILES_PER_RUN)
        cur_categories = eff_categories
        cur_overwrite = eff_overwrite
        cur_actor = actor_user_id

        while True:
            try:
                res, root_dir = _run_mirror_short_sessions(
                    account_id=cur_account_id,
                    only_rel_dirs=cur_dirs,
                    dry_run=False,
                    max_files=cur_max_files,
                    trigger=trigger,
                    categories=cur_categories,
                    overwrite_existing=cur_overwrite,
                )
                with _MIRROR_LOCK:
                    _MIRROR_LAST_RESULT = dict(res)
                logger.info("async sidecar mirror finished: %s", res.get("message"))
                if cur_actor is not None:
                    try:
                        with SessionLocal() as audit_db:
                            audit.write_audit_log(
                                audit_db,
                                actor_user_id=int(cur_actor),
                                action="dl302.strm.mirror_sidecars",
                                target_type="dl302_setting",
                                target_id=str(cur_account_id) if cur_account_id else "all",
                                ip=ip,
                                user_agent=user_agent,
                                success=bool(res.get("ok")),
                                detail=str(res.get("message") or "")[:200],
                            )
                            audit_db.commit()
                    except Exception as audit_exc:
                        logger.debug("write sidecar mirror audit log failed: %s", audit_exc)
                # M-07: 先镜像伴随文件 -> 再按需同步执行 NFO 补全 -> 最后单次通知 Emby/Jellyfin 局部刷新
                if cur_trigger_nfo and not res.get("stopped"):
                    try:
                        from app.services.media_post.nfo import run_strm_nfo_backfill_sync

                        run_strm_nfo_backfill_sync(trigger=f"sidecar_mirror:{trigger}")
                    except Exception as nfo_exc:
                        logger.debug("post-mirror nfo backfill skipped: %s", nfo_exc)
                final_refresh_dirs = set(cur_refresh_dirs) | set(res.get("mirrored_dirs") or ())
                if cur_refresh_media and final_refresh_dirs:
                    with SessionLocal() as ref_db:
                        refresh_media_for_strm_dirty_dirs(
                            ref_db,
                            root_dir=root_dir,
                            changed_dirs=sorted(final_refresh_dirs),
                            trigger=f"sidecar_mirror:{trigger}",
                        )
                        ref_db.commit()
            except Exception:
                logger.exception("async sidecar mirror failed trigger=%s", trigger)

            with _MIRROR_LOCK:
                if _MIRROR_PENDING and not _is_stop_requested():
                    _MIRROR_PENDING = False
                    cur_dirs = None if _MIRROR_PENDING_DIRS is None else set(_MIRROR_PENDING_DIRS)
                    cur_refresh_dirs = set(_MIRROR_PENDING_REFRESH_DIRS)
                    cur_refresh_media = bool(_MIRROR_PENDING_REFRESH_MEDIA)
                    cur_trigger_nfo = bool(_MIRROR_PENDING_TRIGGER_NFO)
                    cur_account_id = _MIRROR_PENDING_ACCOUNT_ID
                    cur_max_files = int(_MIRROR_PENDING_MAX_FILES or DEFAULT_MAX_FILES_PER_RUN)
                    cur_categories = _MIRROR_PENDING_CATEGORIES or VALID_SIDECAR_CATEGORIES
                    cur_overwrite = bool(_MIRROR_PENDING_OVERWRITE_EXISTING)
                    cur_actor = None
                    _MIRROR_PENDING_DIRS = set()
                    _MIRROR_PENDING_REFRESH_DIRS = set()
                    _MIRROR_PENDING_REFRESH_MEDIA = False
                    _MIRROR_PENDING_TRIGGER_NFO = False
                    _MIRROR_PENDING_ACCOUNT_ID = None
                    _MIRROR_PENDING_MAX_FILES = DEFAULT_MAX_FILES_PER_RUN
                    _MIRROR_PENDING_CATEGORIES = VALID_SIDECAR_CATEGORIES
                    _MIRROR_PENDING_OVERWRITE_EXISTING = False
                    continue
                _MIRROR_RUNNING = False
                _MIRROR_CANCEL_EVENT.clear()
                return

    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit(
            "sidecar_mirror",
            lambda _ctx: _worker(),
            name=f"伴随元数据镜像:{trigger}",
            max_concurrency=1,
            stoppable=False,
        )
    except Exception as exc:
        with _MIRROR_LOCK:
            _MIRROR_RUNNING = False
            _MIRROR_CANCEL_EVENT.clear()
        logger.warning("submit async sidecar mirror failed: %s", exc)
        return False
    return True


def run_sidecar_mirror_for_api(
    *,
    account_id: int | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    sync: bool = False,
    categories: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_existing: bool = False,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """供路由层调用的入口（B-08 / v2.52.1）：
    - `dry_run=True`：短会话快速预演（零下载、零锁库）立即返回完整候选统计；
    - `dry_run=False` 且 `sync=False`（默认）：投递后台单飞执行器毫秒返回（支持实时进度/安全停止）；
    - `sync=True`：三段式短会话同步执行（供脚本/单测）。
    """
    global _MIRROR_RUNNING
    from app.db.session import SessionLocal
    from app.services import audit

    try:
        eff_categories = normalize_sidecar_categories(categories)
    except ValueError as cat_exc:
        return {
            "ok": False,
            "queued": False,
            "running": False,
            "dry_run": bool(dry_run),
            "categories": [],
            "overwrite_existing": bool(overwrite_existing),
            "message": str(cat_exc),
            "errors": [str(cat_exc)],
        }

    eff_max = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    if not dry_run and not sync:
        # 先做轻量参数校验（如非法/不存在的 account_id 直接 200 返回错误，不误报已排队）
        if account_id is not None:
            with SessionLocal() as check_db:
                from app.services.dl302_strm import list_strm_source_accounts

                valid_ids = {int(a.id) for a in list_strm_source_accounts(check_db)}
                if int(account_id) <= 0 or int(account_id) not in valid_ids:
                    return {
                        "ok": False,
                        "queued": False,
                        "running": False,
                        "dry_run": False,
                        "categories": list(eff_categories),
                        "overwrite_existing": bool(overwrite_existing),
                        "message": f"未找到已启用且支持 STRM 的网盘账号（id={account_id}）",
                        "errors": [f"invalid account_id={account_id}"],
                    }
        started_new = schedule_async_sidecar_mirror(
            trigger="manual",
            account_id=account_id,
            max_files=eff_max,
            refresh_media_after=False,
            categories=eff_categories,
            overwrite_existing=bool(overwrite_existing),
            actor_user_id=actor_user_id,
            ip=ip,
            user_agent=user_agent,
        )
        with _MIRROR_LOCK:
            still_running = bool(_MIRROR_RUNNING)
        if not started_new and not still_running:
            reason = "shutting_down" if _MIRROR_SHUTDOWN_EVENT.is_set() else "submit_failed"
            return {
                "ok": False,
                "queued": False,
                "started": False,
                "running": False,
                "dry_run": False,
                "max_files": eff_max,
                "account_id": account_id,
                "categories": list(eff_categories),
                "overwrite_existing": bool(overwrite_existing),
                "message": "服务正在停机或后台伴随镜像执行器不可用，投递失败",
                "errors": [reason],
            }
        return {
            "ok": True,
            "queued": True,
            "started": bool(started_new),
            "running": True,
            "dry_run": False,
            "max_files": eff_max,
            "account_id": account_id,
            "categories": list(eff_categories),
            "overwrite_existing": bool(overwrite_existing),
            "message": (
                f"已启动后台伴随元数据镜像（单批上限 {eff_max} 个，默认直连限速），请通过下方进度条查看实时状态"
                if started_new
                else "当前已有伴随元数据镜像在后台执行，本次请求已自动合并排队"
            ),
        }

    acquired_sync_lock = False
    if not dry_run:
        with _MIRROR_LOCK:
            if _MIRROR_RUNNING:
                return {
                    "ok": False,
                    "running": True,
                    "dry_run": False,
                    "message": "当前已有伴随元数据镜像在运行中，请等待完成或先停止后再同步执行",
                }
            _MIRROR_RUNNING = True
            _MIRROR_CANCEL_EVENT.clear()
            acquired_sync_lock = True
    try:
        res, _root_dir = _run_mirror_short_sessions(
            account_id=account_id,
            dry_run=bool(dry_run),
            max_files=eff_max,
            trigger="manual",
            categories=eff_categories,
            overwrite_existing=bool(overwrite_existing),
        )
    finally:
        if acquired_sync_lock:
            with _MIRROR_LOCK:
                _MIRROR_RUNNING = False
                _MIRROR_PROGRESS.clear()
    if actor_user_id is not None:
        with SessionLocal() as audit_db:
            audit.write_audit_log(
                audit_db,
                actor_user_id=int(actor_user_id),
                action="dl302.strm.mirror_sidecars",
                target_type="dl302_setting",
                target_id=str(account_id) if account_id else "all",
                ip=ip,
                user_agent=user_agent,
                success=bool(res.get("ok")),
                detail=str(res.get("message") or "")[:200],
            )
            audit_db.commit()
    return res
