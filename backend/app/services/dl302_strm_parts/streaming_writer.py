"""v2.52.0: 百万级 PB 车库流式分批 + 有界并发 `.strm` 落盘引擎。

核心能力：
1. **流式游标直通（零全树常驻内存）**：
   `iter_strm_entries` 直接消费 `DriveAccountLsdirCache` 5000 行主键游标分批迭代器，
   边拉取、边规整路径与渲染 URL、边按 `chunk_size`（默认 2000）流式送入并发写盘池；
   彻底消除百万文件下 `tree` / `acc_cached_paths` / `all_urls` / `changed_urls` 四重内存放大。
2. **微批有界并发落盘（Micro-Batched ThreadPoolExecutor）**：
   - 小批次（`< 32` 项）原地零开销直写，不拉起线程池；
   - 大批次按 `STRM_WRITE_WORKERS`（默认 `min(8, max(2, cpu_count))`，支持 `1..32`）拆分为微批
     提交到复用的有界线程池，显著降低 Future 调度开销并榨干 NAS/SSD/SMB 磁盘 IOPS；
   - 分块内对 `safe_rel` 去重，确保任意两个并发线程绝不竞写同一目标文件。
3. **目录级安全解析缓存（`_SafeDirCache`）+ 单次 `lstat` 快路径**：
   - 每个唯一父目录仅执行一次 `Path.resolve()` + `is_path_within(..., strict_child=True)` 校验
     （且严守“先验逃逸、后 `mkdir`”，彻底封堵符号链接目录穿越）；
   - 单文件仅一次 `os.lstat()` 同时完成存在性校验、符号链接逃逸拦截与哈希差量跳过。
4. **可安全中断 + 原子 Manifest/Hashes 持久化**：
   - 写盘阶段支持 `cancel_event` 分块间安全暂停：自动强制禁删孤儿并合并保留已写入清单，
     下次运行直接命中哈希快路径断点续写；
   - Manifest 与 Hashes 均使用紧凑 JSON + 临时文件 `os.replace` 原子替换，崩盘零损坏。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import stat
import threading
import time
from typing import Any
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.media_permissions import chmod_media_dir, fchmod_media_fd
from app.core.net_safety import is_path_within, validate_strm_root_path
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

logger = logging.getLogger(__name__)

_DEFAULT_WRITE_CHUNK_SIZE = 2000
_CONCURRENT_THRESHOLD = 32
_MAX_COLLECTED_PREWARM_URLS = 2048
_MIN_WRITE_WORKERS = 1
_MAX_WRITE_WORKERS = 32


def _facade():
    from app.services import dl302_strm

    return dl302_strm


def resolve_strm_write_workers(explicit: int | None = None) -> int:
    """解析 STRM 落盘并发线程数（默认 `min(8, max(2, cpu_count))`，支持 `STRM_WRITE_WORKERS` 覆写）。"""
    if explicit is not None:
        try:
            return max(_MIN_WRITE_WORKERS, min(_MAX_WRITE_WORKERS, int(explicit)))
        except (TypeError, ValueError) as exc:
            logger.debug("invalid explicit strm write workers=%r err=%s", explicit, exc)
    env_raw = str(os.getenv("STRM_WRITE_WORKERS", "") or "").strip()
    if env_raw:
        try:
            return max(_MIN_WRITE_WORKERS, min(_MAX_WRITE_WORKERS, int(env_raw)))
        except ValueError as exc:
            logger.debug("invalid STRM_WRITE_WORKERS=%r err=%s", env_raw, exc)
    cpu = os.cpu_count() or 4
    return max(2, min(8, int(cpu)))


def _has_symlink_component(root: Path, target: Path) -> bool:
    """P1-R3 (M-15): 逐级检测 root 内到 target 的任意路径段（含父目录与叶节点）是否为符号链接。"""
    resolved_root = root.resolve()
    try:
        rel_parts = target.relative_to(resolved_root).parts
    except ValueError:
        try:
            rel_parts = target.relative_to(root).parts
        except ValueError:
            return target.is_symlink()
    cur = resolved_root
    for seg in rel_parts:
        cur = cur / seg
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def _atomic_write_text(path: Path, text: str) -> None:
    """P1-R3 (M-15): 短隐藏随机临时文件 + O_NOFOLLOW/O_EXCL + `os.replace` 原子写入，杜绝 Linux 255B ENAMETOOLONG。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".strmtmp.{uuid.uuid4().hex[:12]}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(tmp), flags, 0o644)
        # v3.0.1: entrypoint 的凭据硬化 umask 会削成 0600，Emby/Jellyfin 非 root 扫描器读不到，显式复位
        fchmod_media_fd(fd)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError as close_exc:
                logger.debug("streaming_writer close fd on fdopen error skipped path=%s err=%s", tmp, close_exc)
            raise
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup atomic tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise


def _digest8(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8", errors="replace"), digest_size=8).digest()


def _digest16(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8", errors="replace"), digest_size=16).digest()


@dataclass(slots=True)
class _StrmAccountPlan:
    """流式遍历前对账号与扫描源的纯值快照，避免流式期间反复访问 ORM 属性。"""

    account_id: int
    name: str
    drive_type: str
    scan_base_paths: list[str]
    output_subdir: str
    account_dir: str
    drive_route: str | None
    sources: list[Any]


def _snapshot_account_plans(
    accounts: Iterable[DriveAccount],
    config: dict[str, Any],
    *,
    mode: str,
    include_staging: bool,
) -> list[_StrmAccountPlan]:
    strm = _facade()
    dl2_drives = config.get("dl2_strm_drives")
    plans: list[_StrmAccountPlan] = []
    for account in accounts:
        drive_type = str(account.drive_type or "")
        name = str(account.name or "")
        plans.append(
            _StrmAccountPlan(
                account_id=int(account.id),
                name=name,
                drive_type=drive_type,
                scan_base_paths=strm.extract_account_media_base_paths(account),
                output_subdir=strm.extract_dl302_strm_output_subdir(account),
                account_dir=strm._sanitize_path_segment(name.strip() or f"account-{int(account.id)}"),
                drive_route=strm._drive_route_for(drive_type, dl2_drives=dl2_drives) if mode == "independent" else None,
                sources=strm.list_account_strm_sources(config, account, include_staging=include_staging),
            )
        )
    return plans


def estimate_strm_candidate_count(
    db: Session,
    accounts: Iterable[DriveAccount],
    *,
    since: datetime | None = None,
) -> int:
    """轻量级 SQL `COUNT(*)` 预估待处理文件总数，用于流式落盘进度条分母（通常 <5ms）。"""
    acc_ids = [int(a.id) for a in accounts]
    if not acc_ids:
        return 0
    try:
        stmt = select(func.count(DriveAccountLsdirCache.id)).where(
            DriveAccountLsdirCache.account_id.in_(acc_ids),
            DriveAccountLsdirCache.is_dir.is_(False),
        )
        if since is not None:
            from datetime import timezone as _tz

            since_naive = since.astimezone(_tz.utc).replace(tzinfo=None) if since.tzinfo else since
            stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
        return max(0, int(db.execute(stmt).scalar() or 0))
    except Exception as exc:
        logger.debug("estimate_strm_candidate_count failed err=%s", exc)
        return 0


def iter_strm_entries(
    db: Session,
    accounts: list[DriveAccount],
    prefix_url: str,
    config: dict[str, Any],
    *,
    mode: str = "independent",
    since: datetime | None = None,
    include_staging: bool = False,
    stats_out: dict[str, Any] | None = None,
) -> Iterator[tuple[str, str]]:
    """流式生成 `(output_key, strm_url)`，不将完整树常驻内存。

    完整复刻 `build_auto_strm_tree` 与 `build_independent_strm_tree` 的全部业务契约：
    路径归一化、staging/legacy `.casx`/未纳管 `.cas` 过滤、`strm_output_subdir` 拼接、
    `flat` 优先级去重碰撞计数、`?token=` 与 `?fid=&pc=` HMAC 锚点签名，以及
    `account_breakdown` / `empty_cache_accounts` / `skipped_unmanaged_cas_count` 统计。
    """
    strm = _facade()
    eff_mode = "independent" if str(mode or "").strip().lower() == "independent" else "auto"
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    dl2_drives = config.get("dl2_strm_drives")
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    url_token = str(config.get("dl2_url_token") or "").strip()
    embed_fid_anchor = bool(config.get("strm_embed_fid_anchor", True))

    plans = _snapshot_account_plans(accounts, config, mode=eff_mode, include_staging=include_staging)
    # 仅在跨账号可能产生同名输出键（auto 模式或 independent+flat 布局）时维护紧凑 16B 哈希去重集
    need_global_dedup = (eff_mode == "auto") or (layout == "flat")
    seen_global_digests: set[bytes] | None = set() if need_global_dedup else None

    skipped_accounts = 0
    collisions = 0
    skipped_unmanaged_cas = 0
    candidate_count = 0
    breakdown: list[dict[str, Any]] = []
    empty_cache_accounts: list[dict[str, Any]] = []

    for plan in plans:
        if not plan.sources:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": plan.account_id,
                    "name": plan.name,
                    "drive_type": plan.drive_type,
                    "scan_base_paths": plan.scan_base_paths,
                    "strm_output_subdir": plan.output_subdir,
                    "cached_items": 0,
                    "generated": 0,
                    "warning": "未配置 STRM 扫描路径或缓存路径",
                }
            )
            continue

        if eff_mode == "independent" and not plan.drive_route:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": plan.account_id,
                    "name": plan.name,
                    "drive_type": plan.drive_type,
                    "scan_base_paths": plan.scan_base_paths,
                    "strm_output_subdir": plan.output_subdir,
                    "cached_items": 0,
                    "generated": 0,
                    "warning": f"驱动 {plan.drive_type} 未配置直链路由",
                }
            )
            continue

        multi_sources = len(plan.sources) > 1
        acc_seen_digests: set[bytes] | None = set() if multi_sources else None
        acc_cached_count = 0
        acc_generated = 0
        acc_skipped_cas = 0

        for source in plan.sources:
            if eff_mode == "independent":
                row_iter = strm.iter_cached_media_entries_with_size_batched(
                    db,
                    plan.account_id,
                    source.scan_base_path,
                    allowed_exts=source.allowed_exts,
                    since=since,
                )
            else:
                row_iter = (
                    (raw_fp, None, None, 0)
                    for raw_fp in strm.iter_cached_media_items_batched(
                        db,
                        plan.account_id,
                        source.scan_base_path,
                        allowed_exts=source.allowed_exts,
                        since=since,
                    )
                )

            def _emit_source_item(
                full_path: str,
                relative_path: str,
                output_relative_path: str,
                raw_fid: str | None,
                raw_pick_code: str | None,
                raw_size: int,
                *,
                is_cas: bool,
            ) -> tuple[str, str] | None:
                nonlocal acc_cached_count, collisions, acc_generated, candidate_count
                if acc_seen_digests is not None:
                    fp_dig = _digest8(full_path)
                    if fp_dig not in acc_seen_digests:
                        acc_seen_digests.add(fp_dig)
                        acc_cached_count += 1
                else:
                    acc_cached_count += 1

                strm_rel = strm._media_path_to_strm_relative_path(output_relative_path)
                scoped_rel = strm._join_relative_output(plan.output_subdir, strm_rel) if plan.output_subdir else strm_rel

                if eff_mode == "auto":
                    output_key = scoped_rel
                    if seen_global_digests is not None:
                        k_dig = _digest16(output_key)
                        if k_dig in seen_global_digests:
                            return None
                        seen_global_digests.add(k_dig)
                    url_path = full_path if source.use_full_path_for_url else relative_path
                    strm_url = strm._append_dl2_url_token(strm.render_auto_strm_url(prefix_url, url_path), url_token)
                else:
                    if layout == "flat":
                        output_key = scoped_rel
                        if seen_global_digests is not None:
                            k_dig = _digest16(output_key)
                            if k_dig in seen_global_digests:
                                collisions += 1
                                logger.debug(
                                    "STRM flat 布局去重跳过低优先级重复项: account=%s drive=%s path=%s",
                                    plan.name,
                                    plan.drive_type,
                                    scoped_rel,
                                )
                                return None
                            seen_global_digests.add(k_dig)
                    else:
                        output_key = strm._join_relative_output(plan.account_dir, scoped_rel)
                    url_path = full_path if source.use_full_path_for_url else relative_path
                    strm_url = strm._append_dl2_url_token(
                        strm.render_account_strm_url(
                            prefix_url,
                            plan.drive_type,
                            plan.name,
                            url_path,
                            dl2_drives=dl2_drives,
                        ),
                        url_token,
                    )
                    if embed_fid_anchor and not is_cas:
                        strm_url = strm._append_strm_anchor_params(
                            strm_url,
                            drive_type=plan.drive_type,
                            fid=raw_fid,
                            pick_code=raw_pick_code,
                            account_id=plan.account_id,
                            file_size=int(raw_size or 0),
                            url_token=url_token,
                        )

                acc_generated += 1
                candidate_count += 1
                return output_key, strm_url

            cas_pending: list[tuple[str, str, str, str | None, str | None, int]] = []

            def _flush_cas_pending():
                nonlocal skipped_unmanaged_cas, acc_skipped_cas
                if not cas_pending:
                    return
                playable_map = strm._are_cas_files_playable_locally_batch(
                    [(it[0], it[1]) for it in cas_pending],
                    cas_root_dir=cas_root_dir,
                )
                batch_items = list(cas_pending)
                cas_pending.clear()
                for c_fp, c_rel, c_out_rel, c_fid, c_pc, c_sz in batch_items:
                    if not playable_map.get((c_fp, c_rel), False):
                        skipped_unmanaged_cas += 1
                        acc_skipped_cas += 1
                        continue
                    emitted = _emit_source_item(c_fp, c_rel, c_out_rel, c_fid, c_pc, c_sz, is_cas=True)
                    if emitted is not None:
                        yield emitted

            for raw_full_path, raw_fid, raw_pick_code, raw_size in row_iter:
                if strm._is_internal_legacy_casx_path(raw_full_path):
                    continue
                if not include_staging and strm.is_staging_path(raw_full_path):
                    continue
                full_path = strm._normalize_relative_media_path(raw_full_path)
                relative_path = strm._to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = strm._normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                is_cas = full_path.lower().endswith(".cas")
                if is_cas:
                    cas_pending.append(
                        (full_path, relative_path, output_relative_path, raw_fid, raw_pick_code, raw_size)
                    )
                    if len(cas_pending) >= 250:
                        yield from _flush_cas_pending()
                    continue
                if cas_pending:
                    yield from _flush_cas_pending()
                emitted = _emit_source_item(
                    full_path,
                    relative_path,
                    output_relative_path,
                    raw_fid,
                    raw_pick_code,
                    raw_size,
                    is_cas=False,
                )
                if emitted is not None:
                    yield emitted
            if cas_pending:
                yield from _flush_cas_pending()

        warn: str | None = None
        if acc_cached_count == 0 and since is None:
            if acc_skipped_cas > 0:
                warn = f"扫描路径下有 {acc_skipped_cas} 个未转换的旧版 .cas（本地 cas_store 暂无播放清单），已跳过避免生成 404"
            else:
                warn = f"扫描路径 {', '.join(plan.scan_base_paths)} 下缓存为 0，未参与本次 STRM 生成（请先刷新目录缓存）"
        entry = {
            "account_id": plan.account_id,
            "name": plan.name,
            "drive_type": plan.drive_type,
            "scan_base_paths": plan.scan_base_paths,
            "strm_output_subdir": plan.output_subdir,
            "cached_items": acc_cached_count,
            "generated": acc_generated,
            "warning": warn,
        }
        breakdown.append(entry)
        if acc_cached_count == 0 and acc_skipped_cas == 0 and since is None:
            empty_cache_accounts.append(entry)

    if stats_out is not None:
        stats_out["account_breakdown"] = breakdown
        stats_out["empty_cache_accounts"] = empty_cache_accounts
        stats_out["skipped_unmanaged_cas_count"] = skipped_unmanaged_cas
        stats_out["skipped_accounts"] = skipped_accounts
        stats_out["collisions"] = collisions
        stats_out["candidate_count"] = candidate_count


def collect_strm_safe_keys(
    db: Session,
    accounts: list[DriveAccount],
    config: dict[str, Any],
    *,
    mode: str = "independent",
    include_staging: bool = False,
) -> set[str]:
    """仅流式收集输出相对路径集合（跳过 URL 编码与 HMAC 签名），供按账号子集保护孤儿时使用。"""
    strm = _facade()
    eff_mode = "independent" if str(mode or "").strip().lower() == "independent" else "auto"
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()

    plans = _snapshot_account_plans(accounts, config, mode=eff_mode, include_staging=include_staging)
    keys: set[str] = set()
    for plan in plans:
        if not plan.sources:
            continue
        if eff_mode == "independent" and not plan.drive_route:
            continue
        for source in plan.sources:
            cas_pending: list[tuple[str, str, str]] = []

            def _record_safe_key(output_rel: str) -> None:
                strm_rel = strm._media_path_to_strm_relative_path(output_rel)
                scoped_rel = strm._join_relative_output(plan.output_subdir, strm_rel) if plan.output_subdir else strm_rel
                if eff_mode == "independent" and layout != "flat":
                    output_key = strm._join_relative_output(plan.account_dir, scoped_rel)
                else:
                    output_key = scoped_rel
                raw_parts = PurePosixPath(str(output_key).replace("\\", "/")).parts
                if ".." in raw_parts:
                    return
                clean_parts = [p for p in raw_parts if p not in ("", "/", ".", "..")]
                if not clean_parts:
                    return
                safe_parts = strm._safe_strm_path_parts(clean_parts)
                keys.add("/".join(safe_parts))

            def _flush_safe_cas_pending() -> None:
                if not cas_pending:
                    return
                playable_map = strm._are_cas_files_playable_locally_batch(
                    [(it[0], it[1]) for it in cas_pending],
                    cas_root_dir=cas_root_dir,
                )
                batch_items = list(cas_pending)
                cas_pending.clear()
                for c_fp, c_rel, c_out_rel in batch_items:
                    if playable_map.get((c_fp, c_rel), False):
                        _record_safe_key(c_out_rel)

            for raw_full_path in strm.iter_cached_media_items_batched(
                db,
                plan.account_id,
                source.scan_base_path,
                allowed_exts=source.allowed_exts,
                since=None,
            ):
                if strm._is_internal_legacy_casx_path(raw_full_path):
                    continue
                if not include_staging and strm.is_staging_path(raw_full_path):
                    continue
                full_path = strm._normalize_relative_media_path(raw_full_path)
                relative_path = strm._to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = strm._normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                if full_path.lower().endswith(".cas"):
                    cas_pending.append((full_path, relative_path, output_relative_path))
                    if len(cas_pending) >= 250:
                        _flush_safe_cas_pending()
                    continue
                if cas_pending:
                    _flush_safe_cas_pending()
                _record_safe_key(output_relative_path)
            if cas_pending:
                _flush_safe_cas_pending()
    return keys


class _SafeDirCache:
    """线程安全的父目录解析与创建缓存：先校验 `Path.resolve()` + `is_path_within()` 再 `mkdir`。"""

    def __init__(self, root_resolved: Path) -> None:
        self.root = root_resolved
        self._lock = threading.Lock()
        self._verified: dict[str, Path] = {"": root_resolved}
        self._created: set[str] = {""}

    def resolve_parent(self, parent_parts: tuple[str, ...], *, ensure_exists: bool) -> Path | None:
        if not parent_parts:
            return self.root
        parent_rel = "/".join(parent_parts)
        cached = self._verified.get(parent_rel)
        if cached is not None and (not ensure_exists or parent_rel in self._created):
            return cached

        with self._lock:
            cached = self._verified.get(parent_rel)
            if cached is not None and (not ensure_exists or parent_rel in self._created):
                return cached

            # M-15: 逐段拦截父路径中任意符号链接（含根内软链），杜绝通过软链改写/越界落盘
            cur_seg_path = self.root
            for seg in parent_parts:
                if not seg or seg in (".", "..") or "\x00" in seg or "/" in seg or "\\" in seg:
                    return None
                cur_seg_path = cur_seg_path / seg
                try:
                    if cur_seg_path.is_symlink():
                        logger.warning("拦截含符号链接的 STRM 父目录 dir=%s", parent_rel[:180])
                        return None
                except OSError as exc:
                    logger.warning("检查 STRM 父目录软链失败 dir=%s err=%s", parent_rel[:180], exc)
                    raise

            parent_raw = self.root.joinpath(*parent_parts)
            try:
                parent_resolved = parent_raw.resolve()
            except OSError as exc:
                logger.warning("解析 STRM 父目录失败 dir=%s err=%s", parent_rel[:180], exc)
                raise

            if not is_path_within(parent_resolved, self.root, strict_child=True):
                logger.warning("拦截越界 STRM 父目录（符号链接或路径穿越）dir=%s", parent_rel[:180])
                return None

            if ensure_exists and parent_rel not in self._created:
                parent_resolved.mkdir(parents=True, exist_ok=True)
                # v3.0.1: umask 077 会把新建作品/季目录落成 0700，媒体库非 root 扫描器无法进入
                chmod_media_dir(parent_resolved)
                # 建目录后再次复查末段与解析边界，防止并发软链替换
                if parent_raw.is_symlink():
                    logger.warning("拦截建目录后出现软链的 STRM 父目录 dir=%s", parent_rel[:180])
                    return None
                final_resolved = parent_resolved.resolve()
                if not is_path_within(final_resolved, self.root, strict_child=True):
                    logger.warning("拦截建目录后越界 STRM 父目录 dir=%s", parent_rel[:180])
                    return None
                parent_resolved = final_resolved
                self._created.add(parent_rel)

            self._verified[parent_rel] = parent_resolved
            return parent_resolved


@dataclass(slots=True)
class _WriteWorkItem:
    safe_rel: str
    parent_parts: tuple[str, ...]
    filename: str
    desired: str
    desired_hash: str
    prev_hash: str | None


@dataclass(slots=True)
class _ItemOutcome:
    safe_rel: str
    parent_rel: str
    desired: str
    desired_hash: str
    status: str  # "unchanged" | "added" | "updated" | "skip_unsafe" | "os_error"


def _execute_write_microbatch(
    items: list[_WriteWorkItem],
    *,
    dir_cache: _SafeDirCache,
    root: Path,
    dry_run: bool,
) -> list[_ItemOutcome]:
    """在工作线程（或内联主线程）上执行一批路径互不重叠的 `.strm` 差量校验与写入。"""
    outcomes: list[_ItemOutcome] = []
    for item in items:
        parent_rel = "/".join(item.parent_parts)
        # v3.3.0 WP-4: prev_hash is None 且非 dry_run 时省去第 1 次前置 lstat，保留单次安全 lstat + .strmtmp 原子写
        if item.prev_hash is None and not dry_run:
            try:
                ensured_parent = dir_cache.resolve_parent(item.parent_parts, ensure_exists=True)
                if ensured_parent is None:
                    outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
                    continue
                final_target = ensured_parent / item.filename
                st_after = None
                try:
                    st_after = os.lstat(final_target)
                except FileNotFoundError:
                    st_after = None
                if st_after is not None:
                    if stat.S_ISLNK(st_after.st_mode):
                        logger.warning("跳过符号链接 STRM 目标路径：%s", item.safe_rel[:180])
                        outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
                        continue
                    if not stat.S_ISREG(st_after.st_mode):
                        logger.warning("目标 STRM 路径非普通文件已跳过 path=%s", item.safe_rel[:180])
                        outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
                        continue
                    try:
                        if final_target.read_text(encoding="utf-8", errors="replace") == item.desired:
                            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "unchanged"))
                            continue
                    except OSError as read_exc:
                        logger.debug("读取存量 STRM 文件失败将尝试覆写 path=%s err=%s", item.safe_rel[:180], read_exc)
                _atomic_write_text(final_target, item.desired)
                outcomes.append(
                    _ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "updated" if st_after is not None else "added")
                )
            except OSError as write_exc:
                logger.warning("写入单个 STRM 文件失败已跳过（不影响整轮重建）path=%s err=%s", item.safe_rel[:180], write_exc)
                outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
            continue

        try:
            parent_dir = dir_cache.resolve_parent(item.parent_parts, ensure_exists=False)
        except OSError as exc:
            logger.warning("解析 STRM 目录异常 path=%s err=%s", item.safe_rel[:180], exc)
            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
            continue

        if parent_dir is None:
            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
            continue

        target = parent_dir / item.filename
        exists_regular = False
        try:
            st = os.lstat(target)
            mode_bits = st.st_mode
            if stat.S_ISLNK(mode_bits):
                # M-15: 无论软链指向根内还是根外，一律拒绝写入符号链接目标，防止覆盖任意文件或绕过路径审计
                logger.warning("跳过符号链接 STRM 目标路径：%s", item.safe_rel[:180])
                outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
                continue
            if stat.S_ISREG(mode_bits):
                exists_regular = True
            else:
                logger.warning("目标 STRM 路径非普通文件已跳过 path=%s", item.safe_rel[:180])
                outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
                continue
        except FileNotFoundError:
            exists_regular = False
        except OSError as st_exc:
            logger.warning("检查 STRM 文件状态失败 path=%s err=%s", item.safe_rel[:180], st_exc)
            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
            continue

        # 快路径：哈希匹配且目标普通文件已存在 -> 1 次 lstat 直接判 unchanged
        if exists_regular and item.prev_hash is not None and item.prev_hash == item.desired_hash:
            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "unchanged"))
            continue

        existing_text: str | None = None
        if exists_regular:
            try:
                existing_text = target.read_text(encoding="utf-8", errors="replace")
            except OSError as read_exc:
                logger.debug("读取存量 STRM 文件失败将尝试覆写 path=%s err=%s", item.safe_rel[:180], read_exc)
                existing_text = None

        if existing_text is not None and existing_text == item.desired:
            outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "unchanged"))
            continue

        if not dry_run:
            try:
                ensured_parent = dir_cache.resolve_parent(item.parent_parts, ensure_exists=True)
                if ensured_parent is None:
                    outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
                    continue
                final_target = ensured_parent / item.filename
                st_after = None
                try:
                    st_after = os.lstat(final_target)
                except FileNotFoundError:
                    st_after = None
                if st_after is not None and stat.S_ISLNK(st_after.st_mode):
                    logger.warning("写盘前二次复查拦截符号链接 STRM 路径：%s", item.safe_rel[:180])
                    outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "skip_unsafe"))
                    continue
                # M-15: 临时文件 + os.replace 原子落盘，既防写盘撕裂，又天然不跟随目标符号链接
                _atomic_write_text(final_target, item.desired)
            except OSError as write_exc:
                logger.warning(
                    "写入单个 STRM 文件失败已跳过（不影响整轮重建）path=%s err=%s",
                    item.safe_rel[:180],
                    write_exc,
                )
                outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, "os_error"))
                continue

        status = "added" if existing_text is None and not exists_regular else "updated"
        outcomes.append(_ItemOutcome(item.safe_rel, parent_rel, item.desired, item.desired_hash, status))
    return outcomes


def _normalize_work_item(
    raw_rel: str,
    raw_url: str,
    previous_hashes: dict[str, str],
) -> _WriteWorkItem | None:
    strm = _facade()
    norm_raw = str(raw_rel or "").replace("\\", "/")
    raw_parts = PurePosixPath(norm_raw).parts
    if ".." in raw_parts:
        logger.warning("跳过包含路径穿越段的 STRM 路径：%s", norm_raw[:180])
        return None
    clean_parts = [p for p in raw_parts if p not in ("", "/", ".", "..")]
    if not clean_parts:
        return None
    safe_parts = strm._safe_strm_path_parts(clean_parts)
    if not safe_parts:
        return None
    filename = safe_parts[-1]
    if not filename or filename in (".", "..") or "\x00" in filename or "/" in filename or "\\" in filename:
        return None
    safe_rel = "/".join(safe_parts)
    desired = str(raw_url)
    desired_hash = strm._hash_strm_url(desired)
    return _WriteWorkItem(
        safe_rel=safe_rel,
        parent_parts=tuple(safe_parts[:-1]),
        filename=filename,
        desired=desired,
        desired_hash=desired_hash,
        prev_hash=previous_hashes.get(safe_rel),
    )


def write_strm_files_streaming(
    *,
    root_dir: str,
    mode: str,
    entries: Iterable[tuple[str, str]],
    prune_orphans: bool = True,
    merge_manifest: bool = False,
    dry_run: bool = False,
    protected_keys: set[str] | None = None,
    prune_predicate: Any = None,
    prefix_url: str = "",
    progress_cb: Callable[[int, int, str], None] | None = None,
    heartbeat_cb: Callable[[int], None] | None = None,
    post_stream_safety_cb: Callable[[], tuple[bool, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    total_hint: int | None = None,
    max_workers: int | None = None,
    chunk_size: int = _DEFAULT_WRITE_CHUNK_SIZE,
    streaming_mode: bool = True,
    scan_disk_orphans: bool | None = None,
) -> dict[str, Any]:
    """流式分批 + 有界并发 `.strm` 差量落盘、孤儿安全清理与原子清单持久化。"""
    strm = _facade()
    started_mono = time.monotonic()
    validate_strm_root_path(root_dir)
    root = Path(root_dir).resolve()
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        chmod_media_dir(root)
    norm_mode = strm._normalize_strm_mode(mode)
    manifest_path = root / f"{strm._MANIFEST_PREFIX}{norm_mode}.json"
    hashes_path = root / f"{strm._HASHES_PREFIX}{norm_mode}.json"
    eff_workers = resolve_strm_write_workers(max_workers)
    eff_chunk_size = max(64, min(10000, int(chunk_size or _DEFAULT_WRITE_CHUNK_SIZE)))

    from app.services.dl302_strm_parts import manifest_store as mstore, seen_index as sidx

    use_db_stream, db_has_valid, prev_db_count = sidx.probe_db_manifest_streaming(
        root=root, norm_mode=norm_mode, manifest_path=manifest_path
    )
    if use_db_stream:
        return sidx.write_strm_files_db_streaming(
            root=root, norm_mode=norm_mode, entries=entries, has_valid_manifest=db_has_valid,
            prev_db_count=prev_db_count, prune_orphans=prune_orphans, merge_manifest=merge_manifest,
            dry_run=dry_run, protected_keys=protected_keys, prune_predicate=prune_predicate,
            prefix_url=prefix_url, progress_cb=progress_cb, heartbeat_cb=heartbeat_cb,
            post_stream_safety_cb=post_stream_safety_cb, cancel_event=cancel_event, total_hint=total_hint,
            eff_workers=eff_workers, eff_chunk_size=eff_chunk_size, streaming_mode=streaming_mode,
            scan_disk_orphans=scan_disk_orphans, started_mono=started_mono,
        )

    has_valid_manifest, previous_files, previous_hashes = mstore.load_manifest_for_writer(
        root=root, norm_mode=norm_mode, manifest_path=manifest_path, hashes_path=hashes_path
    )
    dir_cache = _SafeDirCache(root)

    current_hashes: dict[str, str] = {}
    generated_dirs: set[str] = set()
    changed_dirs: set[str] = set()
    removed_dirs: set[str] = set()
    changed_urls: list[str] = []
    changed_strm_paths: list[str] = []
    all_urls: list[str] = []

    added_files = 0
    updated_files = 0
    unchanged_files = 0
    skipped_os_errors = 0
    processed_items = 0
    chunks_processed = 0
    cancelled = False
    last_rel_seen = ""

    pool: ThreadPoolExecutor | None = None
    try:
        def _flush_chunk(batch_map: dict[str, _WriteWorkItem]) -> None:
            nonlocal added_files, updated_files, unchanged_files, skipped_os_errors
            nonlocal processed_items, chunks_processed, last_rel_seen, pool
            if not batch_map:
                return
            items = list(batch_map.values())
            chunks_processed += 1

            if eff_workers > 1 and len(items) >= _CONCURRENT_THRESHOLD:
                if pool is None:
                    pool = ThreadPoolExecutor(max_workers=eff_workers, thread_name_prefix="strm-write")
                # 按微批切分，避免每文件一个 Future 带来调度抖动
                slice_len = max(16, (len(items) + (eff_workers * 2) - 1) // (eff_workers * 2))
                futures = [
                    pool.submit(
                        _execute_write_microbatch,
                        items[idx : idx + slice_len],
                        dir_cache=dir_cache,
                        root=root,
                        dry_run=dry_run,
                    )
                    for idx in range(0, len(items), slice_len)
                ]
                chunk_outcomes: list[_ItemOutcome] = []
                for fut in futures:
                    chunk_outcomes.extend(fut.result())
            else:
                chunk_outcomes = _execute_write_microbatch(
                    items,
                    dir_cache=dir_cache,
                    root=root,
                    dry_run=dry_run,
                )

            for out in chunk_outcomes:
                processed_items += 1
                last_rel_seen = out.safe_rel
                if out.status == "skip_unsafe":
                    continue
                if out.status == "os_error":
                    skipped_os_errors += 1
                    continue
                current_hashes[out.safe_rel] = out.desired_hash
                if len(all_urls) < _MAX_COLLECTED_PREWARM_URLS:
                    all_urls.append(out.desired)
                if out.parent_rel:
                    generated_dirs.add(out.parent_rel)
                if out.status == "unchanged":
                    unchanged_files += 1
                elif out.status == "added":
                    added_files += 1
                    if len(changed_urls) < _MAX_COLLECTED_PREWARM_URLS:
                        changed_urls.append(out.desired)
                    if len(changed_strm_paths) < 64:
                        changed_strm_paths.append(out.safe_rel)
                    changed_dirs.add(out.parent_rel or ".")
                elif out.status == "updated":
                    updated_files += 1
                    if len(changed_urls) < _MAX_COLLECTED_PREWARM_URLS:
                        changed_urls.append(out.desired)
                    if len(changed_strm_paths) < 64:
                        changed_strm_paths.append(out.safe_rel)
                    changed_dirs.add(out.parent_rel or ".")

            if heartbeat_cb is not None:
                try:
                    heartbeat_cb(processed_items)
                except Exception as hb_exc:
                    logger.debug("strm write heartbeat_cb error: %s", hb_exc)
            if progress_cb is not None:
                denom = max(processed_items, int(total_hint or 0))
                try:
                    progress_cb(processed_items, denom, last_rel_seen)
                except Exception as cb_exc:
                    logger.debug("strm write progress_cb error: %s", cb_exc)

        pending_chunk: dict[str, _WriteWorkItem] = {}
        for raw_rel, raw_url in entries:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            work_item = _normalize_work_item(raw_rel, raw_url, previous_hashes)
            if work_item is None:
                continue
            # 同批内按 safe_rel 去重（保留首次/最新一致），彻底杜绝多线程并发写同一目标路径
            if work_item.safe_rel in current_hashes or work_item.safe_rel in pending_chunk:
                continue
            pending_chunk[work_item.safe_rel] = work_item
            if len(pending_chunk) >= eff_chunk_size:
                _flush_chunk(pending_chunk)
                pending_chunk.clear()
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

        if pending_chunk:
            _flush_chunk(pending_chunk)
            pending_chunk.clear()
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    # 取消中断保护：强制禁删孤儿并合并保留已写清单，支持下次无损断点续写
    eff_prune = bool(prune_orphans)
    eff_merge = bool(merge_manifest)
    eff_predicate = prune_predicate
    if cancelled:
        eff_prune = False
        eff_merge = True
    elif callable(post_stream_safety_cb):
        eff_prune, eff_predicate = post_stream_safety_cb()
        eff_prune = bool(eff_prune)

    # Phase B: 孤儿检测与安全清理（STAGING-B1 & STAGING-B2 写盘引擎纵深防误删不变量）
    writer_prune_downgraded_reason: str | None = None
    if eff_prune and not has_valid_manifest:
        eff_prune = False
        writer_prune_downgraded_reason = "first_sync_no_manifest"
        logger.warning("STRM 写盘纵深守卫触发：首次运行尚无有效历史 manifest（generated=%d），已禁用孤儿清理 root=%s", len(current_hashes), root)
    elif eff_prune and len(current_hashes) == 0 and len(previous_files) == 0:
        eff_prune = False
        writer_prune_downgraded_reason = "empty_output_no_previous_manifest"
        logger.warning("STRM 写盘纵深守卫触发：本轮生成 0 条且历史 manifest 为空，已禁用孤儿清理 root=%s", root)
    disk_strm_files: set[str] = set()
    disk_orphan_scan_skipped = False
    if eff_prune and not eff_merge and root.exists():
        if scan_disk_orphans is False or (scan_disk_orphans is None and len(previous_files) >= sidx.STRM_DISK_SCAN_MAX_ENTRIES):
            disk_orphan_scan_skipped = True
        else:
            disk_strm_files = strm._iter_disk_strm_rel_paths(root)

    protected_set = set(protected_keys or ())
    current_keys_view = current_hashes.keys()
    raw_orphans = sorted((previous_files | disk_strm_files) - current_keys_view - protected_set)
    orphan_candidates: list[str] = []
    protected_skipped = 0
    skipped_unmanaged_external = 0
    for rel_candidate in raw_orphans:
        # STAGING-B2 规则 2：未纳入历史 manifest 的磁盘 .strm 必须读取首行并校验本系统 /dl2/ 归属，
        # 外部第三方（OpenList/CD2/CMS/外部 HTTP/本地挂载）生成的 .strm 一律保护跳过、绝不误删。
        if rel_candidate not in previous_files:
            if not strm._is_owned_unmanaged_strm_file(root, rel_candidate, prefix_url=prefix_url):
                skipped_unmanaged_external += 1
                continue
        if callable(eff_predicate):
            cand_target = (root / Path(rel_candidate)).resolve()
            if not eff_predicate(rel_candidate, cand_target):
                protected_skipped += 1
                continue
        orphan_candidates.append(rel_candidate)
    if skipped_unmanaged_external > 0:
        logger.info("STRM 孤儿清理已保护跳过 %d 个外部未纳管 .strm root=%s", skipped_unmanaged_external, root)

    removed_files = 0
    removed_sidecars = 0
    pruned_paths: list[str] = []
    if eff_prune and orphan_candidates:
        if not dry_run and manifest_path.exists():
            try:
                ts = datetime.now().strftime("%Y%m%d%H%M%S")
                (root / f"{manifest_path.name}.bak-{ts}").write_text(manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                logger.warning("清理孤儿前备份 manifest 失败", exc_info=True)
        for relative_strm_path in orphan_candidates:
            if dry_run:
                removed_files += 1
                pruned_paths.append(relative_strm_path)
            else:
                del_ok, sidecar_cnt = strm._delete_managed_file_with_stats(root, relative_strm_path)
                if del_ok:
                    removed_files += 1
                    removed_sidecars += sidecar_cnt
                    pruned_paths.append(relative_strm_path)
                    removed_dirs.add(posixpath.dirname(str(relative_strm_path or "").replace("\\", "/")).strip("/") or ".")

    # Phase C: 合并最终 Manifest & Hashes 并原子落盘
    if eff_merge or not eff_prune:
        final_hashes = previous_hashes
        final_hashes.update(current_hashes)
        final_manifest_keys = previous_files | current_keys_view
    elif protected_set or callable(eff_predicate):
        pruned_set = set(pruned_paths)
        final_hashes = {k: v for k, v in previous_hashes.items() if k not in pruned_set}
        final_hashes.update(current_hashes)
        final_manifest_keys = (previous_files - pruned_set) | current_keys_view | protected_set
    else:
        final_hashes = current_hashes
        final_manifest_keys = set(current_keys_view)

    final_manifest = sorted(final_manifest_keys)
    if not dry_run and (bool(final_manifest) or has_valid_manifest):
        mstore.persist_full_write_manifest(
            root=root, norm_mode=norm_mode, manifest_path=manifest_path, hashes_path=hashes_path,
            final_manifest=final_manifest, final_hashes=final_hashes, pruned_paths=pruned_paths,
            replace_all=bool(eff_prune and not eff_merge and not protected_set and not callable(eff_predicate)),
        )

    elapsed_sec = max(0.0001, time.monotonic() - started_mono)
    if progress_cb is not None and processed_items > 0:
        try:
            progress_cb(processed_items, processed_items, last_rel_seen)
        except Exception as final_cb_exc:
            logger.debug("strm write final progress_cb error: %s", final_cb_exc)

    return {
        "generated_files": len(final_manifest), "generated_dirs": len(generated_dirs),
        "added_files": added_files, "updated_files": updated_files,
        "removed_files": removed_files, "removed_sidecars": removed_sidecars,
        "unchanged_files": unchanged_files, "skipped_os_errors": skipped_os_errors,
        "skipped_orphans": (0 if eff_prune else len(orphan_candidates)) + protected_skipped,
        "skipped_unmanaged_external": skipped_unmanaged_external,
        "prune_downgraded_reason": writer_prune_downgraded_reason, "pruned_paths": pruned_paths[:50],
        "changed_urls": changed_urls, "changed_strm_paths": changed_strm_paths, "all_urls": all_urls,
        "changed_dirs": sorted(changed_dirs), "removed_dirs": sorted(removed_dirs),
        "candidates": processed_items, "write_workers": eff_workers,
        "write_duration_ms": int(round(elapsed_sec * 1000)),
        "write_rate_per_sec": round(processed_items / elapsed_sec, 1) if processed_items > 0 else 0.0,
        "streaming_mode": bool(streaming_mode), "chunks_processed": chunks_processed, "cancelled": cancelled,
        "disk_orphan_scan_skipped": disk_orphan_scan_skipped,
    }
