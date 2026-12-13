"""v2.52.0: 作品目录聚合 + 平滑限速 + 429 自适应退避的 STRM NFO 批量刮削加速引擎。

设计要点：
1. 按「作品目录（Work Group）」聚合：同剧 50/100 集只做 1 次 TMDB 识别、1 次详情加载、1 次 tvshow.nfo 与 poster/fanart 下载，
   单集 .nfo 纯内存渲染直写磁盘，请求量相比逐集刮削下降 90%+；
2. 平滑令牌桶 + 429 自适应降速冷却（_AdaptiveTmdbPacer）：仅在真实触发远程 TMDB 请求时消耗配额，本地缓存命中零等待；
   冷却与等待全程响应 stop_event，点击「安全暂停」1 秒内优雅落盘退出；
3. 零 SQLite 并发写锁竞争：工作线程仅负责只读缓存探测、TMDB/图片网络 I/O 与本地 .nfo 落盘，
   数据库行回写由协调主线程按作品组批量提交（单写者模式），兼容 SQLite 与 MySQL 8.0。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.media_permissions import write_media_bytes
from app.models.tmdb_media_cache import TMDBMediaCache
from app.services.media_post import nfo as nfo_service
from app.services.monitor_organize import identify
from app.services.outbound_probe_coordinator import CircuitOpenError
from app.services.tmdb_cache import classify_tmdb_detail_result
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.tmdb_client import TmdbUpstreamError

logger = logging.getLogger(__name__)

_SEASON_DIR_RE = re.compile(
    r"^(?:season[\s._-]*\d+(?:\s*\(\d{4}\))?|s\d{1,2}(?:\s*\(\d{4}\))?|specials?|sp|ova|oad|extras?|番外|特典|特别篇|第\s*[0-9一二三四五六七八九十百]+\s*季)$",
    re.IGNORECASE,
)

_MAX_MEM_DETAIL_CACHE = 2000


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_season_dir_name(name: str) -> bool:
    return bool(_SEASON_DIR_RE.match(str(name or "").strip()))


def derive_show_dir_rel(dir_rel: str) -> str:
    """将 `Show/Season 01` 归一到剧集根目录 `Show`；若无季目录则原样返回。"""
    norm = str(dir_rel or "").strip().replace("\\", "/").strip("/")
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 2 and is_season_dir_name(parts[-1]):
        return "/".join(parts[:-1])
    return norm


@dataclass(slots=True)
class ScrapeItemSnap:
    id: int
    rel_path: str
    file_name: str
    dir_rel: str
    media_type: str | None
    title: str | None
    year: int | None
    season: int | None
    episode: int | None
    tmdb_id: int | None
    poster_path: str | None
    status: str
    locked: bool
    has_nfo: bool
    has_poster: bool


@dataclass(slots=True)
class ScrapeItemOutcome:
    item_id: int
    rel_path: str
    outcome: str  # scraped | skipped | failed
    status: str | None = None
    media_type: str | None = None
    tmdb_id: int | None = None
    title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    poster_path: str | None = None
    has_nfo: bool | None = None
    has_poster: bool | None = None
    error: str | None = None
    clear_error: bool = False
    clear_tmdb_id: bool = False
    metadata_json: str | None = None
    scraped_at: datetime | None = None
    mutate_db: bool = True


@dataclass(slots=True)
class WorkGroup:
    key: str
    kind: str  # "tv" | "movie"
    show_dir_rel: str
    items: list[ScrapeItemSnap] = field(default_factory=list)


class AdaptiveTmdbPacer:
    """平滑令牌桶 + 429 自适应降速退避协调器（支持 stop_event 瞬时唤醒）。"""

    def __init__(
        self,
        *,
        qps: float = 5.0,
        min_qps: float = 1.0,
        on_cooldown: Callable[[float, float, int], None] | None = None,
    ) -> None:
        self.configured_qps = max(0.5, min(12.0, float(qps or 5.0)))
        self.min_qps = max(0.5, min(self.configured_qps, float(min_qps or 1.0)))
        self.effective_qps = self.configured_qps
        self._lock = threading.Lock()
        self._next_slot_mono = 0.0
        self._cooldown_until_mono = 0.0
        self._clean_streak = 0
        self.rate_limited_events = 0
        self._on_cooldown = on_cooldown

    def wait_slot(self, stop_event: threading.Event | None = None) -> bool:
        """等待可用令牌槽位；若等待期间 stop_event 置位则返回 False 立即退出。"""
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            now = time.monotonic()
            with self._lock:
                if now < self._cooldown_until_mono:
                    wait_s = self._cooldown_until_mono - now
                else:
                    interval = 1.0 / max(0.5, self.effective_qps)
                    if now >= self._next_slot_mono:
                        self._next_slot_mono = now + interval
                        return True
                    wait_s = self._next_slot_mono - now
            sleep_step = min(0.15, max(0.01, wait_s))
            if stop_event is not None:
                if stop_event.wait(sleep_step):
                    return False
            else:
                time.sleep(sleep_step)

    def notify_rate_limited(self, retry_after_sec: float | None = None) -> float:
        """收到 TMDB 429 或熔断器打开信号：自适应降半速并进入共享冷却窗口。"""
        cooldown = max(3.0, min(120.0, float(retry_after_sec or 15.0)))
        now = time.monotonic()
        with self._lock:
            self.rate_limited_events += 1
            self._clean_streak = 0
            self.effective_qps = max(self.min_qps, round(self.effective_qps * 0.5, 2))
            new_until = now + cooldown
            if new_until > self._cooldown_until_mono:
                self._cooldown_until_mono = new_until
            eff = self.effective_qps
            cnt = self.rate_limited_events
        if self._on_cooldown is not None:
            try:
                self._on_cooldown(cooldown, eff, cnt)
            except Exception as exc:
                logger.debug("pacer on_cooldown callback skipped: %s", exc)
        return cooldown

    def notify_success(self) -> None:
        with self._lock:
            if self.effective_qps >= self.configured_qps:
                return
            self._clean_streak += 1
            if self._clean_streak >= 20:
                self._clean_streak = 0
                self.effective_qps = min(self.configured_qps, round(self.effective_qps * 1.25, 2))


def _dir_has_multiple_strms(parent_dir: Path) -> bool:
    try:
        cnt = 0
        with os.scandir(parent_dir) as it:
            for ent in it:
                if ent.name.lower().endswith(".strm"):
                    cnt += 1
                    if cnt >= 2:
                        return True
    except OSError as exc:
        logger.debug("batch_engine scandir flat check skipped dir=%s err=%s", parent_dir, exc)
        return False
    return False


def group_scrape_items_by_work(
    items: Sequence[ScrapeItemSnap],
    *,
    dir_movie_totals: dict[str, int] | None = None,
) -> list[WorkGroup]:
    """按作品目录将待刮削条目聚合成 WorkGroup，保证同剧多集共享 1 次识别/详情/封面，同时绝不混淆扁平电影目录。"""
    non_tv_dir_counts: dict[str, int] = {}
    item_is_tv: dict[int, bool] = {}

    for it in items:
        last_dir = str(it.dir_rel or "").strip().replace("\\", "/").strip("/").rsplit("/", 1)[-1] if it.dir_rel else ""
        is_tv = (
            it.media_type == "tv"
            or it.season is not None
            or it.episode is not None
            or is_season_dir_name(last_dir)
        )
        item_is_tv[it.id] = is_tv
        if not is_tv:
            dkey = str(it.dir_rel or "").strip().replace("\\", "/").strip("/")
            non_tv_dir_counts[dkey] = non_tv_dir_counts.get(dkey, 0) + 1

    groups_map: dict[str, WorkGroup] = {}
    ordered_keys: list[str] = []

    for it in items:
        is_tv = item_is_tv[it.id]
        if is_tv:
            show_dir = derive_show_dir_rel(it.dir_rel)
            if show_dir:
                gkey = f"tv:{show_dir}"
            else:
                # 根目录散落剧集按标题分组，避免混为一部剧
                norm_title = str(it.title or Path(it.file_name).stem).strip().lower()
                gkey = f"tv_root:{norm_title or it.rel_path}"
            kind = "tv"
        else:
            dkey = str(it.dir_rel or "").strip().replace("\\", "/").strip("/")
            dir_total = (
                dir_movie_totals.get(dkey, non_tv_dir_counts.get(dkey, 0))
                if dir_movie_totals is not None
                else non_tv_dir_counts.get(dkey, 0)
            )
            if dkey and dir_total == 1:
                gkey = f"movie_dir:{dkey}"
                show_dir = dkey
            else:
                gkey = f"movie_file:{it.rel_path}"
                show_dir = dkey
            kind = "movie"

        grp = groups_map.get(gkey)
        if grp is None:
            grp = WorkGroup(key=gkey, kind=kind, show_dir_rel=show_dir, items=[])
            groups_map[gkey] = grp
            ordered_keys.append(gkey)
        grp.items.append(it)

    return [groups_map[k] for k in ordered_keys]


def _extract_rate_limit_wait(exc: BaseException) -> float | None:
    if isinstance(exc, CircuitOpenError):
        return max(3.0, float(exc.remaining_seconds or 15.0))
    if isinstance(exc, TmdbUpstreamError) and exc.status_code == 429:
        return max(3.0, float(exc.retry_after_seconds or 15.0))
    msg = str(exc)
    if "429" in msg and "too many" in msg.lower():
        return 15.0
    return None


def _extract_rate_limit_wait_from_text(err_text: str | None) -> float | None:
    msg = str(err_text or "")
    if not msg:
        return None
    low = msg.lower()
    if ("429" in low and ("too many" in low or "rate" in low or "limit" in low or "http 429" in low)) or "熔断冷却" in msg:
        return 15.0
    return None


def _resolve_stale_tmdb_fallback(
    *,
    it: ScrapeItemSnap,
    eff_mtype: str,
    eff_tid: int,
    stale_fallback_cache: dict[tuple[str, int], tuple[str | None, int | None, str | None, int | None]],
    global_words: list[dict[str, Any]] | None,
    pacer: AdaptiveTmdbPacer,
    stop_event: threading.Event,
    with_db: Callable[[Callable[[Session], Any]], Any],
) -> tuple[tuple[str | None, int | None, str | None, int | None], int, bool]:
    """针对已确认 404 的失效 TMDB ID，按作品组共享执行 1 次片名+年份重搜（禁用 local_nfo_dir）。

    返回 `((fb_mt, fb_tid, fb_title, fb_year), added_api_calls, stopped)`。
    """
    stale_key = (eff_mtype, int(eff_tid))
    if stale_key in stale_fallback_cache:
        return stale_fallback_cache[stale_key], 0, False

    if stop_event.is_set() or not pacer.wait_slot(stop_event):
        return (None, None, None, None), 0, True

    fb_res: Any = None
    fb_work_title = identify.work_title_from_parent(it.dir_rel)
    for attempt in range(2):
        try:
            fb_res = with_db(
                lambda sdb: identify.identify_file(
                    sdb,
                    file_name=it.file_name,
                    parent_dir=it.dir_rel,
                    directory_title=fb_work_title,
                    media_type_hint=eff_mtype,
                    use_tmdb=True,
                    ai_enabled=False,
                    global_words=global_words,
                    local_nfo_dir="",
                )
            )
            pacer.notify_success()
            break
        except Exception as exc:
            wait_s = _extract_rate_limit_wait(exc)
            if wait_s is not None and attempt == 0 and not stop_event.is_set():
                pacer.notify_rate_limited(wait_s)
                if not pacer.wait_slot(stop_event):
                    return (None, None, None, None), 1, True
                continue
            logger.debug("stale tmdb fallback identify failed key=%s err=%s", stale_key, exc)
            break

    fb_mt: str | None = None
    fb_tid: int | None = None
    fb_title: str | None = None
    fb_year: int | None = None
    if fb_res is not None and getattr(fb_res, "tmdb_id", None):
        cand_mt = fb_res.media_type if fb_res.media_type in ("movie", "tv") else eff_mtype
        try:
            cand_tid = int(fb_res.tmdb_id)
        except (TypeError, ValueError) as exc:
            logger.debug("stale tmdb fallback invalid id=%r err=%s", fb_res.tmdb_id, exc)
            cand_tid = 0
        if cand_tid > 0 and (cand_mt, cand_tid) != stale_key:
            fb_mt = cand_mt
            fb_tid = cand_tid
            fb_title = str(getattr(fb_res, "title", "") or "").strip() or None
            fb_year = getattr(fb_res, "year", None)
    resolved = (fb_mt, fb_tid, fb_title, fb_year)
    stale_fallback_cache[stale_key] = resolved
    return resolved, 1, False


def _is_tmdb_detail_cached_fresh(db: Session, *, media_type: str, tmdb_id: int) -> bool:
    """只读检查 TMDBMediaCache 是否已有可用 payload（有缓存时免走远程令牌桶延迟）。"""
    try:
        setting = get_or_create_tmdb_setting(db)
        cfg = get_tmdb_runtime_config(setting)
        lang = str(cfg.get("language") or "zh-CN")
        poster_lang = str(cfg.get("poster_language") or "zh")
        row = (
            db.execute(
                select(TMDBMediaCache.id, TMDBMediaCache.payload_json).where(
                    TMDBMediaCache.media_type == media_type,
                    TMDBMediaCache.tmdb_id == int(tmdb_id),
                    TMDBMediaCache.language == lang,
                    TMDBMediaCache.poster_language == poster_lang,
                )
            ).first()
        )
        return bool(row is not None and row[1])
    except Exception as exc:
        logger.debug("check tmdb cache fresh skipped: %s", exc)
        return False


def _resolve_local_nfo_dir(root: Path, dir_rel: str, show_dir_rel: str) -> str:
    root_resolved = root.resolve()
    for rel in (show_dir_rel, dir_rel):
        if not rel:
            continue
        try:
            cand = (root / rel).resolve()
            if (cand == root_resolved or root_resolved in cand.parents) and cand.is_dir():
                return str(cand)
        except OSError as exc:
            logger.debug("resolve local nfo dir skipped rel=%s: %s", rel, exc)
            continue
    return ""


def process_work_group(
    group: WorkGroup,
    *,
    root: Path,
    mode: str,
    download_images: bool,
    download_episode_thumbs: bool,
    pacer: AdaptiveTmdbPacer,
    shared_lock: threading.Lock,
    detail_mem_cache: dict[tuple[str, int], tuple[bool, dict[str, Any] | None]],
    artwork_done_dirs: set[str],
    tvshow_written_dirs: set[str],
    sibling_tmdb_by_dir: dict[str, tuple[str, int]],
    global_words: list[dict[str, Any]] | None,
    stop_event: threading.Event,
    session_factory: Callable[[], Session],
    caller_db: Session | None,
    get_detail_fn: Callable[..., tuple[bool, dict[str, Any] | None, Any, Any, Any]],
    check_nfo_poster_fn: Callable[[Path, str, str | None], tuple[bool, bool]],
) -> dict[str, Any]:
    """处理单个作品目录组，返回 outcomes 与统计计数（tmdb_cache_hits / tmdb_api_calls）。"""
    outcomes: list[ScrapeItemOutcome] = []
    cache_hits = 0
    api_calls = 0
    root_resolved = root.resolve()
    overwrite = mode == "overwrite"

    # 若使用线程独立会话，仅在需要查库/写 TMDB 缓存时打开短会话，避免并发持锁
    def _with_db(fn: Callable[[Session], Any]) -> Any:
        if caller_db is not None:
            return fn(caller_db)
        with session_factory() as sdb:
            res = fn(sdb)
            try:
                sdb.commit()
            except Exception as exc:
                logger.debug("worker short session commit skipped: %s", exc)
                sdb.rollback()
            return res

    def _fetch_detail_shared(mtype: str, tid: int) -> tuple[bool, dict[str, Any] | None, str | None]:
        nonlocal cache_hits, api_calls
        ckey = (mtype, int(tid))
        with shared_lock:
            if ckey in detail_mem_cache:
                cache_hits += 1
                cfg_ok, det = detail_mem_cache[ckey]
                return cfg_ok, det, None

        # 检查 DB 缓存是否已有 payload；命中则免等待直接读取
        has_db_cache = bool(_with_db(lambda sdb: _is_tmdb_detail_cached_fresh(sdb, media_type=mtype, tmdb_id=int(tid))))
        if has_db_cache:
            cache_hits += 1
        else:
            if not pacer.wait_slot(stop_event):
                return False, None, "stopped"
            api_calls += 1

        last_err: str | None = None
        for attempt in range(2):
            try:
                configured, details, _uw, _ew, cache_row = _with_db(
                    lambda sdb: get_detail_fn(sdb, media_type=mtype, tmdb_id=int(tid))
                )
                detail_status, detail_err, detail_exc = classify_tmdb_detail_result(bool(configured), details, cache_row)
                if detail_status == "ok" and isinstance(details, dict):
                    if not has_db_cache:
                        pacer.notify_success()
                    with shared_lock:
                        if len(detail_mem_cache) >= _MAX_MEM_DETAIL_CACHE:
                            detail_mem_cache.clear()
                        detail_mem_cache[ckey] = (True, details)
                    return True, details, None
                if detail_status == "not_found":
                    if not has_db_cache:
                        pacer.notify_success()
                    # v2.58.1: 仅确认 404 不存在的失效 TMDB ID 才写入本批内存缓存，避免同剧多集重复发 404 请求
                    with shared_lock:
                        if len(detail_mem_cache) >= _MAX_MEM_DETAIL_CACHE:
                            detail_mem_cache.clear()
                        detail_mem_cache[ckey] = (True, None)
                    return True, None, None
                if detail_status == "unconfigured":
                    return False, None, None
                # upstream_error / busy：严禁调 notify_success()，严禁缓存伪 404，严禁放行 404 回退
                wait_s = (
                    _extract_rate_limit_wait(detail_exc)
                    if detail_exc is not None
                    else _extract_rate_limit_wait_from_text(detail_err)
                )
                if wait_s is not None:
                    pacer.notify_rate_limited(wait_s)
                    if (
                        attempt == 0
                        and not stop_event.is_set()
                        and not isinstance(detail_exc, CircuitOpenError)
                        and wait_s <= 5.0
                    ):
                        if not pacer.wait_slot(stop_event):
                            return False, None, "stopped"
                        continue
                last_err = f"获取 TMDB 详情失败：{detail_err or '上游异常或刷新忙'}"
                break
            except Exception as exc:
                wait_s = _extract_rate_limit_wait(exc)
                if wait_s is not None and attempt == 0 and not stop_event.is_set():
                    pacer.notify_rate_limited(wait_s)
                    if not isinstance(exc, CircuitOpenError) and wait_s <= 5.0:
                        if not pacer.wait_slot(stop_event):
                            return False, None, "stopped"
                        continue
                last_err = f"获取 TMDB 详情失败：{exc}"
                break
        return False, None, last_err

    # 第一步：为同作品组一次性解析公共 (media_type, tmdb_id)
    group_mtype: str | None = None
    group_tmdb_id: int | None = None
    group_resolved_title: str | None = None
    group_resolved_year: int | None = None

    # 1) 优先复用组内已锁定或已有 tmdb_id 的条目
    for it in group.items:
        if it.locked and it.tmdb_id and it.media_type in ("movie", "tv"):
            group_mtype = it.media_type
            group_tmdb_id = int(it.tmdb_id)
            break
    if group_tmdb_id is None:
        for it in group.items:
            if it.tmdb_id and it.media_type in ("movie", "tv"):
                group_mtype = it.media_type
                group_tmdb_id = int(it.tmdb_id)
                break
    # 2) 复用同目录已刮削兄弟条目的 tmdb_id（0 API）
    if group_tmdb_id is None and group.kind == "tv" and group.show_dir_rel:
        sib = sibling_tmdb_by_dir.get(group.show_dir_rel)
        if sib is not None:
            group_mtype, group_tmdb_id = sib[0], int(sib[1])
            cache_hits += 1

    # 3) 若仍未知，尝试本地现成 tvshow.nfo / movie.nfo 里的 <tmdbid>（0 API）
    #    注意：扁平多电影目录（movie_file:）禁止误读同目录共享 movie.nfo，仅当存在同名 <stem>.nfo 时才复用
    rep = group.items[0]
    local_nfo_dir = _resolve_local_nfo_dir(root, rep.dir_rel, group.show_dir_rel)
    stem_name = Path(rep.file_name).stem
    allow_local_nfo_reuse = bool(local_nfo_dir) and (
        not group.key.startswith("movie_file:") or (Path(local_nfo_dir) / f"{stem_name}.nfo").is_file()
    )
    if group_tmdb_id is None and allow_local_nfo_reuse and local_nfo_dir:
        try:
            from app.services.monitor_organize.identify_normalizers import read_tmdbid_from_local_nfo

            disk_tid = read_tmdbid_from_local_nfo(local_nfo_dir, stem=stem_name)
            if disk_tid:
                group_tmdb_id = int(disk_tid)
                group_mtype = group.kind if group.kind in ("movie", "tv") else (rep.media_type or "tv")
                cache_hits += 1
        except Exception as exc:
            logger.debug("read local nfo tmdbid skipped dir=%s: %s", local_nfo_dir, exc)

    # 4) 仅做 1 次代表条目 TMDB 识别（整部剧 50/100 集共享结果！）
    rep_identify_res: Any = None
    if group_tmdb_id is None:
        if stop_event.is_set():
            return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
        if not pacer.wait_slot(stop_event):
            return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
        api_calls += 1
        hint_mtype = rep.media_type if rep.media_type in ("movie", "tv") else ("tv" if group.kind == "tv" else "auto")
        work_title = identify.work_title_from_parent(rep.dir_rel)
        for attempt in range(2):
            try:
                rep_identify_res = _with_db(
                    lambda sdb: identify.identify_file(
                        sdb,
                        file_name=rep.file_name,
                        parent_dir=rep.dir_rel,
                        directory_title=work_title,
                        media_type_hint=hint_mtype,
                        use_tmdb=True,
                        ai_enabled=False,
                        global_words=global_words,
                        local_nfo_dir=local_nfo_dir,
                    )
                )
                pacer.notify_success()
                break
            except Exception as exc:
                wait_s = _extract_rate_limit_wait(exc)
                if wait_s is not None and attempt == 0 and not stop_event.is_set():
                    pacer.notify_rate_limited(wait_s)
                    if not pacer.wait_slot(stop_event):
                        return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
                    continue
                logger.debug("work group identify_file failed key=%s err=%s", group.key, exc)
                break

        if rep_identify_res is not None:
            cand_mt = rep_identify_res.media_type if rep_identify_res.media_type in ("movie", "tv") else None
            group_mtype = group_mtype or cand_mt
            if rep_identify_res.tmdb_id:
                try:
                    group_tmdb_id = int(rep_identify_res.tmdb_id)
                except (TypeError, ValueError):
                    group_tmdb_id = None
            group_resolved_title = getattr(rep_identify_res, "title", None) or None
            group_resolved_year = getattr(rep_identify_res, "year", None) or None

    # 第二步：逐条落盘 NFO（同剧共享内存 details，零重复查库/解析/下海报）
    # v2.58.1: 作品组级失效 TMDB ID 404 回退结果缓存（同剧多集仅按片名重搜 1 次）
    stale_fallback_cache: dict[tuple[str, int], tuple[str | None, int | None, str | None, int | None]] = {}
    for idx, it in enumerate(group.items):
        if stop_event.is_set():
            return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}

        if mode == "missing_only" and it.has_nfo and it.status == "scraped":
            outcomes.append(ScrapeItemOutcome(item_id=it.id, rel_path=it.rel_path, outcome="skipped", mutate_db=False))
            continue

        # 单条已锁定优先走自己锁定的 tmdb_id，否则共享作品组解析结果
        eff_mtype = it.media_type if (it.locked and it.media_type in ("movie", "tv")) else (it.media_type or group_mtype)
        if eff_mtype not in ("movie", "tv"):
            eff_mtype = group_mtype if group_mtype in ("movie", "tv") else None
        eff_tid = int(it.tmdb_id) if (it.locked and it.tmdb_id) else (int(it.tmdb_id) if it.tmdb_id else group_tmdb_id)

        eff_title = it.title
        eff_year = it.year
        eff_season = it.season
        eff_episode = it.episode

        if not it.locked:
            if idx == 0 and rep_identify_res is not None:
                if rep_identify_res.title:
                    eff_title = str(rep_identify_res.title)[:500]
                if rep_identify_res.year:
                    eff_year = rep_identify_res.year
                if rep_identify_res.season is not None:
                    eff_season = rep_identify_res.season
                if rep_identify_res.episode is not None:
                    eff_episode = rep_identify_res.episode
            else:
                if group_resolved_title and not eff_title:
                    eff_title = str(group_resolved_title)[:500]
                if group_resolved_year and not eff_year:
                    eff_year = group_resolved_year
                # 剧集缺季/集号时纯本地规则补齐（0 网络调用）
                if eff_mtype == "tv" and (eff_season is None or eff_episode is None):
                    parsed = identify.parse_media_name(it.file_name, parent_dir=it.dir_rel)
                    if eff_season is None and parsed.season is not None:
                        eff_season = parsed.season
                    if eff_episode is None and parsed.episode is not None:
                        eff_episode = parsed.episode

        if eff_mtype not in ("movie", "tv") or not eff_tid:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="doubt",
                    media_type=eff_mtype,
                    tmdb_id=eff_tid,
                    title=eff_title,
                    year=eff_year,
                    season=eff_season,
                    episode=eff_episode,
                    error="未能匹配到 TMDB ID 或媒体类型，请手动重匹配",
                )
            )
            continue

        stale_recovered = False
        stale_orig_tid: int | None = None
        if not it.locked and (eff_mtype, int(eff_tid)) in stale_fallback_cache:
            fb_mt, fb_tid, fb_title, fb_year = stale_fallback_cache[(eff_mtype, int(eff_tid))]
            stale_orig_tid = int(eff_tid)
            cache_hits += 1
            if fb_mt in ("movie", "tv") and fb_tid:
                eff_mtype = fb_mt
                eff_tid = int(fb_tid)
                if fb_title:
                    eff_title = fb_title[:500]
                if fb_year:
                    eff_year = fb_year
                stale_recovered = True
            else:
                outcomes.append(
                    ScrapeItemOutcome(
                        item_id=it.id,
                        rel_path=it.rel_path,
                        outcome="failed",
                        status="doubt",
                        media_type=eff_mtype,
                        clear_tmdb_id=True,
                        title=eff_title,
                        year=eff_year,
                        season=eff_season,
                        episode=eff_episode,
                        error=f"原 TMDB ID #{stale_orig_tid} 在 TMDB 无效或已删除，按片名重搜仍未命中，请手动重匹配",
                    )
                )
                continue

        configured, details, detail_err = _fetch_detail_shared(eff_mtype, int(eff_tid))
        if detail_err == "stopped":
            return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
        if detail_err:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="failed",
                    media_type=eff_mtype,
                    tmdb_id=int(eff_tid),
                    error=detail_err,
                )
            )
            continue

        # v2.58.1: 当 TMDB 已配置但该 ID 明确返回 404（已删除/无效旧 ID）：
        # - 已锁定条目严禁覆盖用户锁定的 ID，直接给出明确报错；
        # - 未锁定条目按片名+年份重搜 1 次（作品组内共享结果，禁用 local_nfo_dir 避免读回旧 NFO 失效 ID）。
        if configured and not isinstance(details, dict):
            if it.locked:
                outcomes.append(
                    ScrapeItemOutcome(
                        item_id=it.id,
                        rel_path=it.rel_path,
                        outcome="failed",
                        status="failed",
                        media_type=eff_mtype,
                        tmdb_id=int(eff_tid),
                        error=f"已锁定的 TMDB ID #{int(eff_tid)} 在 TMDB 无效或已被删除，请手动重匹配",
                    )
                )
                continue
            if not stale_recovered:
                stale_orig_tid = int(eff_tid)
                (fb_mt, fb_tid, fb_title, fb_year), added_calls, fb_stopped = _resolve_stale_tmdb_fallback(
                    it=it,
                    eff_mtype=eff_mtype,
                    eff_tid=stale_orig_tid,
                    stale_fallback_cache=stale_fallback_cache,
                    global_words=global_words,
                    pacer=pacer,
                    stop_event=stop_event,
                    with_db=_with_db,
                )
                api_calls += added_calls
                if fb_stopped:
                    return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
                if fb_mt in ("movie", "tv") and fb_tid:
                    eff_mtype = fb_mt
                    eff_tid = int(fb_tid)
                    if fb_title:
                        eff_title = fb_title[:500]
                    if fb_year:
                        eff_year = fb_year
                    stale_recovered = True
                    configured, details, detail_err = _fetch_detail_shared(eff_mtype, int(eff_tid))
                    if detail_err == "stopped":
                        return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": True}
                    if detail_err:
                        outcomes.append(
                            ScrapeItemOutcome(
                                item_id=it.id,
                                rel_path=it.rel_path,
                                outcome="failed",
                                status="failed",
                                media_type=eff_mtype,
                                tmdb_id=int(eff_tid),
                                error=detail_err,
                            )
                        )
                        continue

        if not configured:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="failed",
                    media_type=eff_mtype,
                    tmdb_id=int(eff_tid),
                    error="TMDB 未配置，请前往「系统设置 → TMDB 设置」填写 API Key",
                )
            )
            continue

        if not isinstance(details, dict):
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="doubt",
                    media_type=eff_mtype,
                    clear_tmdb_id=True,
                    title=eff_title,
                    year=eff_year,
                    season=eff_season,
                    episode=eff_episode,
                    error=f"原 TMDB ID #{stale_orig_tid or int(eff_tid)} 在 TMDB 无效或已删除，按片名重搜仍未命中，请手动重匹配",
                )
            )
            continue

        if not it.locked:
            det_title = str(details.get("title") or details.get("name") or eff_title or "").strip()
            if det_title:
                eff_title = det_title[:500]
            dstr = str(details.get("release_date") or details.get("first_air_date") or "")
            if len(dstr) >= 4 and dstr[:4].isdigit():
                eff_year = int(dstr[:4])
        eff_poster = str(details.get("poster_path") or "")[:500] or it.poster_path

        try:
            full_strm = (root / it.rel_path).resolve()
        except OSError as exc:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="failed",
                    error=f"路径解析失败：{exc}",
                )
            )
            continue
        if root_resolved not in full_strm.parents:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="failed",
                    error="路径越界，已拒绝写入",
                )
            )
            continue

        parent_dir = full_strm.parent
        stem = full_strm.stem
        vtags = identify.parse_variety_tags(it.file_name)
        tmdb_ep = vtags["period_no"] if (isinstance(vtags.get("period_no"), int) and vtags["period_no"] > 0) else eff_episode
        proxy_item = SimpleNamespace(
            title=eff_title,
            year=eff_year,
            season=eff_season,
            episode=eff_episode,
            tmdb_id=int(eff_tid),
            file_name=it.file_name,
            target_name=it.file_name,
            origin_name=it.file_name,
        )

        eff_overwrite = overwrite or stale_recovered
        try:
            if eff_mtype == "movie":
                # M-24 / P1-R11: 扁平多电影目录（movie_file:* 或磁盘同目录 >=2 个 .strm）写独立 <stem>.nfo，避免覆盖 movie.nfo
                is_flat_multi = group.key.startswith("movie_file:") or _dir_has_multiple_strms(parent_dir)
                nfo_path = (parent_dir / f"{stem}.nfo") if is_flat_multi else (parent_dir / "movie.nfo")
                if eff_overwrite or not nfo_path.exists():
                    nfo_path.parent.mkdir(parents=True, exist_ok=True)
                    write_media_bytes(nfo_path, nfo_service.render_movie_nfo(proxy_item, details))
                if download_images:
                    art_key = f"movie_file:{parent_dir}/{stem}" if is_flat_multi else f"movie:{parent_dir}"
                    need_art = False
                    with shared_lock:
                        if art_key not in artwork_done_dirs:
                            artwork_done_dirs.add(art_key)
                            need_art = True
                    if need_art:
                        nfo_service.download_artwork_for_dir(
                            parent_dir,
                            details,
                            overwrite=eff_overwrite,
                            stem_prefix=stem if is_flat_multi else None,
                        )
            else:
                show_dir = (
                    parent_dir.parent
                    if is_season_dir_name(parent_dir.name) and parent_dir.parent != root_resolved
                    else parent_dir
                )
                show_key = str(show_dir)
                need_tvshow = False
                with shared_lock:
                    if show_key not in tvshow_written_dirs:
                        tvshow_written_dirs.add(show_key)
                        need_tvshow = True
                if need_tvshow:
                    tvshow_nfo = show_dir / "tvshow.nfo"
                    if eff_overwrite or not tvshow_nfo.exists():
                        tvshow_nfo.parent.mkdir(parents=True, exist_ok=True)
                        write_media_bytes(tvshow_nfo, nfo_service.render_tvshow_nfo(proxy_item, details))
                ep_nfo = parent_dir / f"{stem}.nfo"
                if eff_overwrite or not ep_nfo.exists():
                    ep_nfo.parent.mkdir(parents=True, exist_ok=True)
                    write_media_bytes(ep_nfo, nfo_service.render_episode_nfo(proxy_item, details))
                if download_images:
                    art_key = f"tv:{show_key}"
                    need_art = False
                    with shared_lock:
                        if art_key not in artwork_done_dirs:
                            artwork_done_dirs.add(art_key)
                            need_art = True
                    if need_art:
                        nfo_service.download_artwork_for_dir(show_dir, details, overwrite=eff_overwrite)
                    if download_episode_thumbs:
                        nfo_service.download_artwork_for_dir(
                            parent_dir,
                            details,
                            overwrite=eff_overwrite,
                            download_episode_thumb=True,
                            season=eff_season,
                            episode=eff_episode,
                            tmdb_episode=tmdb_ep,
                            episode_stem=stem,
                        )
        except OSError as exc:
            outcomes.append(
                ScrapeItemOutcome(
                    item_id=it.id,
                    rel_path=it.rel_path,
                    outcome="failed",
                    status="failed",
                    media_type=eff_mtype,
                    tmdb_id=int(eff_tid),
                    error=f"写入本地 NFO 失败：{exc}",
                )
            )
            continue

        has_nfo, has_poster = check_nfo_poster_fn(root, it.rel_path, eff_mtype)
        meta_json = json.dumps(
            {
                "overview": str(details.get("overview") or "")[:500],
                "vote_average": details.get("vote_average"),
                "genres": [g.get("name") for g in (details.get("genres") or []) if isinstance(g, dict)][:6],
            },
            ensure_ascii=False,
        )
        outcomes.append(
            ScrapeItemOutcome(
                item_id=it.id,
                rel_path=it.rel_path,
                outcome="scraped",
                status="scraped",
                media_type=eff_mtype,
                tmdb_id=int(eff_tid),
                title=eff_title,
                year=eff_year,
                season=eff_season,
                episode=eff_episode,
                poster_path=eff_poster,
                has_nfo=has_nfo,
                has_poster=has_poster,
                clear_error=True,
                metadata_json=meta_json,
                scraped_at=_utc_now(),
            )
        )

    return {"outcomes": outcomes, "cache_hits": cache_hits, "api_calls": api_calls, "stopped": False}
