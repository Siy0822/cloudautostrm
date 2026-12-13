"""v2.49.0: 增量事件 O(1) 直写 / 迁移 / 删除 `.strm` 引擎（旁路 PB 级全库重扫）。

设计要点：
1. 100% 复用 `dl302_strm.py` 的路径规范化、UTF-8 <=240B 安全截断、布局 (`account`/`flat`)、
   `strm_output_subdir`、`?token=` 与 `?fid=&pc=` 锚点渲染规则，产出与全量重建字节一致；
2. 收到 115 生活事件（新增/移动/改名/删除）时，直接 O(Δ) 更新对应 `.strm` 与 Manifest/Hashes 快照，
   无需全表重扫 `DriveAccountLsdirCache`（百万文件大库从数十秒降至 <50ms）；
3. 严守路径安全护栏：全部磁盘读写/删除前必须校验 `Path.resolve()` + `is_path_within(..., strict_child=True)`；
   目录移动/改名时重写新路径 URL（绝不遗留旧路径死链）；
4. 若尚未配置 `independent` 模式或发生不支持的边界情况，Fail-Closed 返回 `needs_full_rebuild=True` 交回异步全量 Diff。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import threading
from typing import Any, Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.media_permissions import chmod_media_dir, fchmod_media_fd
from app.core.net_safety import is_path_within, validate_strm_root_path
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import _escape_like, _normalize_parent_path

logger = logging.getLogger(__name__)

_INCREMENTAL_MANIFEST_LOCK = threading.Lock()


@dataclass(slots=True)
class IncrementalStrmOp:
    """单条增量 STRM 变更操作。"""

    op: str  # "upsert" | "delete" | "move"
    full_path: str
    old_path: str = ""
    is_dir: bool = False
    fid: str = ""
    pick_code: str = ""
    file_size: int = 0


def _atomic_write_text(path: Path, text: str) -> None:
    """P1-R3 (M-15): 短隐藏随机临时文件 + O_NOFOLLOW/O_EXCL + os.replace 原子写入，杜绝 Linux ENAMETOOLONG。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".strmtmp.{uuid.uuid4().hex[:12]}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(tmp), flags, 0o644)
        # v3.0.1: umask 077 会削成 0600，媒体库非 root 扫描器读不到，显式复位
        fchmod_media_fd(fd)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError as close_exc:
                logger.debug("incremental_ops close fd on fdopen error skipped path=%s err=%s", tmp, close_exc)
            raise
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("incremental_ops cleanup atomic tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise


def _prune_empty_parents(start_dir: Path, stop_root: Path) -> None:
    cur = start_dir
    while cur != stop_root and is_path_within(cur, stop_root, strict_child=True):
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
        except OSError as exc:
            logger.debug("prune empty parent skipped dir=%s err=%s", cur, exc)
            break
        cur = cur.parent


def _ext_allowed(full_path: str, allowed_exts: set[str] | None) -> bool:
    if not allowed_exts:
        return True
    ext = posixpath.splitext(str(full_path or "").strip().lower())[1].lstrip(".")
    norm_allowed = {str(e or "").strip().lower().lstrip(".") for e in allowed_exts if str(e or "").strip()}
    return bool(ext and ext in norm_allowed)


def apply_incremental_strm_ops(
    db: Session,
    *,
    account: DriveAccount,
    ops: Sequence[IncrementalStrmOp],
    allow_delete: bool = True,
    trigger: str = "115_life_delta",
) -> dict[str, Any]:
    """对单账号的增量变更执行 O(Δ) 直写/改名/删除 `.strm` 并原子更新 Manifest + 局部刷新 Emby。"""
    from app.services import dl302_strm as strm

    base_res: dict[str, Any] = {
        "ok": True,
        "applied": False,
        "needs_full_rebuild": False,
        "added": 0,
        "updated": 0,
        "removed": 0,
        "unchanged": 0,
        "skipped": 0,
        "changed_dirs": [],
        "removed_dirs": [],
        "media_refresh_triggered": False,
        "reason": "",
    }
    if not ops:
        base_res["reason"] = "no_ops"
        return base_res

    config = strm.load_effective_strm_config(db)
    if not bool(config.get("strm_enabled", True)):
        base_res["reason"] = "strm_disabled"
        return base_res

    mode = strm._normalize_strm_mode(config.get("strm_mode"))
    if mode != "independent":
        base_res["needs_full_rebuild"] = True
        base_res["reason"] = "auto_mode_uses_rebuild"
        return base_res

    root_dir = str(config.get("strm_root_dir") or "").strip()
    prefix_url = str(config.get("strm_prefix_url") or "").strip()
    if not root_dir or not prefix_url:
        base_res["reason"] = "strm_unconfigured"
        return base_res

    try:
        validate_strm_root_path(root_dir)
    except Exception as exc:
        base_res["ok"] = False
        base_res["reason"] = f"invalid_strm_root: {exc}"
        return base_res

    dl2_drives = config.get("dl2_strm_drives")
    drive_route = strm._drive_route_for(str(account.drive_type or ""), dl2_drives=dl2_drives)
    if not drive_route:
        base_res["reason"] = "drive_route_unconfigured"
        return base_res

    sources = strm.list_account_strm_sources(config, account, include_staging=False)
    if not sources:
        base_res["reason"] = "account_has_no_strm_sources"
        return base_res

    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    url_token = str(config.get("dl2_url_token") or "").strip() or None
    embed_fid_anchor = bool(config.get("strm_embed_fid_anchor", True))
    output_subdir = strm.extract_dl302_strm_output_subdir(account)
    account_dir = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
    root = Path(root_dir).resolve()
    # M-3 / P1-R4: 双向互斥——若同 STRM 根目录正在执行全量同步/重建/对账/清理则 Fail-Closed，否则登记增量占位阻止全量竞写
    root_lock_key = strm._strm_root_lock_key(str(root))
    if not strm._try_enter_incremental_strm_root(root_lock_key):
        base_res["needs_full_rebuild"] = True
        base_res["reason"] = "full_sync_in_progress"
        return base_res
    try:
        return _apply_incremental_strm_ops_body(
            db,
            account=account,
            ops=ops,
            allow_delete=allow_delete,
            trigger=trigger,
            base_res=base_res,
            config=config,
            mode=mode,
            root=root,
            prefix_url=prefix_url,
            dl2_drives=dl2_drives,
            drive_route=drive_route,
            sources=sources,
            layout=layout,
            url_token=url_token,
            embed_fid_anchor=embed_fid_anchor,
            output_subdir=output_subdir,
            account_dir=account_dir,
        )
    finally:
        strm._exit_incremental_strm_root(root_lock_key)


def _apply_incremental_strm_ops_body(
    db: Session,
    *,
    account: DriveAccount,
    ops: Sequence[IncrementalStrmOp],
    allow_delete: bool,
    trigger: str,
    base_res: dict[str, Any],
    config: dict[str, Any],
    mode: str,
    root: Path,
    prefix_url: str,
    dl2_drives: Any,
    drive_route: str,
    sources: list[Any],
    layout: str,
    url_token: str | None,
    embed_fid_anchor: bool,
    output_subdir: str,
    account_dir: str,
) -> dict[str, Any]:
    from app.services import dl302_strm as strm

    root.mkdir(parents=True, exist_ok=True)
    # v3.0.1: umask 077 会把新建目录落成 0700，媒体库非 root 扫描器无法进入
    chmod_media_dir(root)
    manifest_path = root / f"{strm._MANIFEST_PREFIX}{mode}.json"
    hashes_path = root / f"{strm._HASHES_PREFIX}{mode}.json"
    from app.services.dl302_strm_parts import manifest_store as mstore

    legacy_pending = mstore.is_legacy_manifest_pending_migration(root, mode)

    # 解析当前账号自定义排除/软删隔离路径（除显式配置为 STRM 扫描根的路径外）
    explicit_scan_bases = {str(s.scan_base_path or "").strip() for s in sources}
    extra_excluded: list[str] = ["/_回收"]
    try:
        raw_cfg = json.loads(account.config_json) if account.config_json else {}
        if isinstance(raw_cfg, dict):
            for k in ("default_transfer_dir", "transfer_dir", "offline_dir"):
                val = str(raw_cfg.get(k) or "").strip()
                if val and val != "/" and _normalize_parent_path(val) not in explicit_scan_bases:
                    extra_excluded.append(_normalize_parent_path(val))
    except (ValueError, TypeError) as exc:
        logger.debug("incremental_ops ignore invalid account config_json acc=%s err=%s", account.id, exc)

    def _is_excluded_media(raw_p: str) -> bool:
        norm_p = _normalize_parent_path(raw_p)
        for ex in extra_excluded:
            if norm_p == ex or norm_p.startswith(ex + "/"):
                return True
        return False

    def _safe_rel_key(raw_key: str) -> str | None:
        clean_parts = [p for p in PurePosixPath(str(raw_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            return None
        return str(PurePosixPath(*strm._safe_strm_path_parts(clean_parts)))

    def _resolve_file_entry(
        raw_full_path: str,
        *,
        fid: str = "",
        pick_code: str = "",
        file_size: int = 0,
    ) -> tuple[str, str] | None:
        if (
            not raw_full_path
            or strm._is_internal_legacy_casx_path(raw_full_path)
            or strm.is_staging_path(raw_full_path)
            or _is_excluded_media(raw_full_path)
        ):
            return None
        norm_full = strm._normalize_relative_media_path(raw_full_path)
        for src in sources:
            if not _ext_allowed(norm_full, src.allowed_exts):
                continue
            rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
            out_rel = strm._normalize_strm_output_relative_path(rel_media)
            if not rel_media or not out_rel:
                continue
            if norm_full.lower().endswith(".cas"):
                continue
            strm_rel = strm._media_path_to_strm_relative_path(out_rel)
            scoped_rel = strm._join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
            output_key = scoped_rel if layout == "flat" else strm._join_relative_output(account_dir, scoped_rel)
            safe_rel = _safe_rel_key(output_key)
            if not safe_rel:
                continue
            url_path = norm_full if src.use_full_path_for_url else rel_media
            strm_url = strm._append_dl2_url_token(
                strm.render_account_strm_url(
                    prefix_url,
                    str(account.drive_type),
                    str(account.name),
                    url_path,
                    dl2_drives=dl2_drives,
                ),
                url_token,
            )
            if embed_fid_anchor:
                strm_url = strm._append_strm_anchor_params(
                    strm_url,
                    drive_type=str(account.drive_type),
                    fid=fid or None,
                    pick_code=pick_code or None,
                    account_id=int(account.id),
                    file_size=int(file_size or 0),
                    url_token=url_token,
                )
            return safe_rel, strm_url
        return None

    def _resolve_sidecar_rel_path(raw_full_path: str) -> str | None:
        """v2.57.4 (M-01): 映射非视频伴随字幕/NFO/海报在本地 STRM 根下的安全相对路径。"""
        from app.services.dl302_strm_parts.sidecar_mirror import _has_sidecar_candidate_ext

        if (
            not raw_full_path
            or strm._is_internal_legacy_casx_path(raw_full_path)
            or strm.is_staging_path(raw_full_path)
            or _is_excluded_media(raw_full_path)
        ):
            return None
        fname = posixpath.basename(str(raw_full_path).replace("\\", "/"))
        if not _has_sidecar_candidate_ext(fname):
            return None
        norm_full = strm._normalize_relative_media_path(raw_full_path)
        for src in sources:
            rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
            out_rel = strm._normalize_strm_output_relative_path(rel_media)
            if not rel_media or not out_rel:
                continue
            scoped_rel = strm._join_relative_output(output_subdir, out_rel) if output_subdir else out_rel
            output_key = scoped_rel if layout == "flat" else strm._join_relative_output(account_dir, scoped_rel)
            safe_rel = _safe_rel_key(output_key)
            if safe_rel:
                return safe_rel
        return None

    def _resolve_sidecar_parent_dir(raw_full_path: str) -> str | None:
        """v2.50.0 (M-07): 识别非视频但属于伴随字幕/NFO/海报的增量文件变动，映射出其本地 STRM 相对目录以触发伴随镜像。"""
        safe_rel = _resolve_sidecar_rel_path(raw_full_path)
        if not safe_rel:
            return None
        return posixpath.dirname(safe_rel).strip("/") or "."

    def _resolve_dir_prefix(raw_dir_path: str) -> str | None:
        if not raw_dir_path or strm.is_staging_path(raw_dir_path):
            return None
        norm_dir = strm._normalize_relative_media_path(raw_dir_path)
        for src in sources:
            rel_dir = strm._to_relative_media_path(norm_dir, src.scan_base_path)
            if not rel_dir:
                continue
            scoped = strm._join_relative_output(output_subdir, rel_dir) if output_subdir else rel_dir
            output_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
            safe_dir = _safe_rel_key(output_key)
            if safe_dir:
                return safe_dir
        return None

    def _iter_cached_files_under_dir(dir_path: str) -> list[tuple[str, str, str, int]]:
        norm_d = _normalize_parent_path(dir_path)
        like_prefix = f"{_escape_like(norm_d)}/%" if norm_d != "/" else "/%"
        rows = db.execute(
            select(
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.pick_code,
                DriveAccountLsdirCache.size,
            ).where(
                DriveAccountLsdirCache.account_id == int(account.id),
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
            )
        ).all()
        return [
            (str(fp or ""), str(fid or ""), str(pc or ""), max(0, int(sz or 0)))
            for fp, fid, pc, sz in rows
            if str(fp or "").strip()
        ]

    changed_dirs: set[str] = set()
    removed_dirs: set[str] = set()
    sidecar_dirty_dirs: set[str] = set()
    changed_strm_paths: list[str] = []
    prewarm_urls: list[str] = []
    added = 0
    updated = 0
    removed = 0
    removed_sidecars = 0
    removed_rels: list[str] = []
    unchanged = 0
    skipped = 0

    with _INCREMENTAL_MANIFEST_LOCK:
        # v2.66.0: 废除 60-150MB 全文件 JSON 重写，增量事件按 O(Δ) 读写 `strm_manifest_entries`；
        # 若 Wave 2 旧清单迁移尚未完成（GAP-09），仅只读回退旧 JSON 哈希做去重参考，绝不重刷全文件 JSON。
        legacy_hashes_ro: dict[str, str] = strm._load_hashes_manifest(hashes_path) if legacy_pending else {}
        legacy_manifest_ro: set[str] = set(strm._load_manifest(manifest_path)) if legacy_pending else set()
        pending_db_upserts: list[tuple[str, str, int | None]] = []
        pending_db_deletes: list[str] = []

        def _write_one(safe_rel: str, strm_url: str) -> None:
            nonlocal added, updated, unchanged, skipped
            target = (root / Path(*PurePosixPath(safe_rel).parts)).resolve()
            if not is_path_within(target, root, strict_child=True):
                return
            if layout == "flat" and target.is_file():
                from app.services.dl302_strm_parts.flat_guard import should_skip_flat_overwrite_by_priority

                if should_skip_flat_overwrite_by_priority(
                    db,
                    account=account,
                    target=target,
                    root=root,
                    mode=mode,
                    safe_rel=safe_rel,
                    config=config,
                    output_subdir=output_subdir,
                    ext_allowed_fn=_ext_allowed,
                ):
                    skipped += 1
                    return
            desired_hash = strm._hash_strm_url(strm_url)
            db_hashes = mstore.get_manifest_url_hashes(db, root_dir=root, mode=mode, rel_paths=[safe_rel])
            prev_hash = db_hashes.get(safe_rel) if safe_rel in db_hashes else legacy_hashes_ro.get(safe_rel)
            if prev_hash == desired_hash and target.is_file():
                unchanged += 1
                if safe_rel not in db_hashes:
                    pending_db_upserts.append((safe_rel, desired_hash, int(account.id)))
                return
            existed = target.is_file()
            try:
                _atomic_write_text(target, strm_url)
            except OSError as exc:
                logger.warning("O(1) 增量写入 STRM 失败 path=%s err=%s", safe_rel[:180], exc)
                return
            pending_db_upserts.append((safe_rel, desired_hash, int(account.id)))
            if existed:
                updated += 1
            else:
                added += 1
            if len(changed_strm_paths) < 64:
                changed_strm_paths.append(safe_rel)
            if len(prewarm_urls) < 2048:
                prewarm_urls.append(strm_url)
            pdir = posixpath.dirname(safe_rel).strip("/")
            changed_dirs.add(pdir or ".")

        def _delete_one(safe_rel: str) -> None:
            nonlocal removed, removed_sidecars
            # v2.50.0 (M-06) / v2.55.0: 复用 _delete_managed_file_with_stats 联动清理同名外挂字幕/NFO/海报与单版本空作品文件夹
            deleted, rem_sc = strm._delete_managed_file_with_stats(root, safe_rel)
            pending_db_deletes.append(safe_rel)
            if deleted:
                removed += 1
                removed_sidecars += int(rem_sc or 0)
                removed_rels.append(safe_rel)
                pdir = posixpath.dirname(safe_rel).strip("/")
                removed_dirs.add(pdir or ".")

        def _delete_dir_prefix(dir_prefix: str) -> None:
            pref = f"{dir_prefix.strip('/')}/"
            db_matched = mstore.pop_manifest_entries_by_prefix(db, root_dir=root, mode=mode, dir_prefix=dir_prefix)
            legacy_matched = [k for k in legacy_manifest_ro if k.startswith(pref)] if legacy_manifest_ro else []
            for rel_key in dict.fromkeys([*db_matched, *legacy_matched]):
                _delete_one(rel_key)
            # 也兼容磁盘上尚未进 manifest 但位于受控子树下的 .strm
            dir_target = (root / Path(*PurePosixPath(dir_prefix).parts)).resolve()
            if dir_target.is_dir() and is_path_within(dir_target, root, strict_child=True):
                for fp in list(dir_target.rglob("*.strm")):
                    if is_path_within(fp.resolve(), root, strict_child=True):
                        rel_disk = fp.resolve().relative_to(root).as_posix()
                        _delete_one(rel_disk)

        def _flat_other_replica_exists(rel_strm_path: str) -> bool:
            """v3.2.1: flat 跨网盘融合副本保护（委托 flat_guard.py，不限 drive_type）。"""
            if layout != "flat":
                return False
            from app.services.dl302_strm_parts.flat_guard import flat_other_replica_exists

            return flat_other_replica_exists(
                db,
                account=account,
                config=config,
                output_subdir=output_subdir,
                rel_strm_path=rel_strm_path,
                ext_allowed_fn=_ext_allowed,
            )

        def _flat_file_owned_by_account(target: Path, expected_url: str, rel_strm_path: str = "") -> tuple[bool, bool]:
            """B-1 / v2.54.0 / M-22: 返回 (can_delete, has_other_replica)，有其他副本时标记 needs_full_rebuild 刷新锚点。"""
            if not target.is_file():
                return False, False
            try:
                disk_url = target.read_text(encoding="utf-8", errors="replace").strip()
            except OSError as exc:
                logger.debug("flat ownership check read failed path=%s err=%s", target, exc)
                return False, False
            expected_base = expected_url.split("?", 1)[0].strip()
            disk_base = disk_url.split("?", 1)[0].strip()
            if not (expected_base and disk_base == expected_base):
                return False, False
            if rel_strm_path and _flat_other_replica_exists(rel_strm_path):
                return False, True
            return True, False

        def _safe_non_symlink_path(rel_posix: str) -> Path | None:
            rel_parts = [p for p in PurePosixPath(rel_posix).parts if p not in ("", "/", ".")]
            if not rel_parts or ".." in rel_parts:
                return None
            cur = root
            for seg in rel_parts[:-1]:
                cur = cur / seg
                try:
                    if cur.is_symlink():
                        return None
                except OSError as exc:
                    logger.debug("O(1) 伴随父目录软链检查失败 path=%s err=%s", cur, exc)
                    return None
            raw_p = root.joinpath(*rel_parts)
            try:
                if raw_p.is_symlink():
                    return None
            except OSError as exc:
                logger.debug("O(1) 伴随文件软链检查失败 path=%s err=%s", raw_p, exc)
                return None
            resolved_p = raw_p.resolve()
            if not is_path_within(resolved_p, root, strict_child=True):
                return None
            return resolved_p

        def _relocate_local_sidecar(old_sc_rel: str | None, new_sc_rel: str | None) -> None:
            """M-01: 伴随字幕/.nfo 云端移动后，若本地已有镜像则原地搬迁至新目录（零流量），否则依赖 sidecar_dirty_dirs 异步补齐。"""
            import shutil

            old_p = _safe_non_symlink_path(old_sc_rel) if old_sc_rel else None
            new_p = _safe_non_symlink_path(new_sc_rel) if new_sc_rel else None
            if old_p is not None and old_p.is_file():
                try:
                    if new_p is not None and new_p != old_p:
                        new_p.parent.mkdir(parents=True, exist_ok=True)
                        chmod_media_dir(new_p.parent)
                        if not new_p.exists():
                            if layout == "flat":
                                shutil.copy2(str(old_p), str(new_p))
                            else:
                                shutil.move(str(old_p), str(new_p))
                        elif layout != "flat":
                            old_p.unlink()
                        new_dir_rel = posixpath.dirname(str(new_sc_rel or "")).strip("/") or "."
                        changed_dirs.add(new_dir_rel)
                    elif new_p is None and layout != "flat":
                        old_p.unlink()
                except OSError as exc:
                    logger.warning("O(1) 增量搬迁本地伴随文件失败 old=%s new=%s err=%s", old_sc_rel, new_sc_rel, exc)

        needs_full_rebuild = False

        for item in ops:
            op_kind = str(item.op or "").strip().lower()
            if op_kind == "upsert":
                if item.is_dir:
                    sub_files = _iter_cached_files_under_dir(item.full_path)
                    if not sub_files:
                        skipped += 1
                    for fp, cfid, cpc, csz in sub_files:
                        entry = _resolve_file_entry(fp, fid=cfid, pick_code=cpc, file_size=csz)
                        if entry:
                            _write_one(*entry)
                        else:
                            sc_dir = _resolve_sidecar_parent_dir(fp)
                            if sc_dir:
                                sidecar_dirty_dirs.add(sc_dir)
                else:
                    row_sz = int(getattr(item, "file_size", 0) or 0)
                    entry = _resolve_file_entry(item.full_path, fid=item.fid, pick_code=item.pick_code, file_size=row_sz)
                    if entry:
                        _write_one(*entry)
                    else:
                        sc_dir = _resolve_sidecar_parent_dir(item.full_path)
                        if sc_dir:
                            sidecar_dirty_dirs.add(sc_dir)
                        else:
                            skipped += 1
            elif op_kind == "delete":
                if not allow_delete:
                    skipped += 1
                    continue
                if item.is_dir:
                    # B-1: flat 融合布局禁止按公共目录前缀整棵清删（可能混有夸克/天翼等其他网盘 .strm），交全量 Diff 安全对账
                    if layout == "flat":
                        needs_full_rebuild = True
                        skipped += 1
                        continue
                    dpref = _resolve_dir_prefix(item.full_path)
                    if dpref:
                        _delete_dir_prefix(dpref)
                    else:
                        skipped += 1
                else:
                    entry = _resolve_file_entry(item.full_path)
                    if entry:
                        if layout == "flat":
                            target_f = (root / Path(*PurePosixPath(entry[0]).parts)).resolve()
                            can_del, has_replica = _flat_file_owned_by_account(target_f, entry[1], entry[0])
                            if not can_del:
                                # M-22 (4): 若仍有其他账号副本，需标记 needs_full_rebuild 刷新 .strm 内嵌 ?fid=&aid= 锚点指向存活副本
                                if has_replica:
                                    needs_full_rebuild = True
                                skipped += 1
                                continue
                        _delete_one(entry[0])
                    else:
                        skipped += 1
            elif op_kind == "move":
                # M-01: 单文件非视频伴随（外挂字幕/.nfo 等）移动时，同步本地镜像并标脏目标目录触发补齐
                old_entry_video = None
                new_entry_video = None
                if not item.is_dir:
                    if item.old_path:
                        old_entry_video = _resolve_file_entry(item.old_path)
                    if item.full_path:
                        row_sz = int(getattr(item, "file_size", 0) or 0)
                        new_entry_video = _resolve_file_entry(
                            item.full_path,
                            fid=item.fid,
                            pick_code=item.pick_code,
                            file_size=row_sz,
                        )
                    if old_entry_video is None and new_entry_video is None:
                        old_sc_rel = _resolve_sidecar_rel_path(item.old_path) if item.old_path else None
                        new_sc_rel = _resolve_sidecar_rel_path(item.full_path) if item.full_path else None
                        if old_sc_rel or new_sc_rel:
                            _relocate_local_sidecar(old_sc_rel, new_sc_rel)
                            if new_sc_rel:
                                sc_dir = posixpath.dirname(new_sc_rel).strip("/") or "."
                                sidecar_dirty_dirs.add(sc_dir)
                                changed_dirs.add(sc_dir)
                        else:
                            skipped += 1
                        continue
                # 先清理旧位置（无论 allow_delete，移动/改名必须移除旧路径防止重复双份）
                if item.old_path:
                    if item.is_dir:
                        if layout == "flat":
                            needs_full_rebuild = True
                        else:
                            old_pref = _resolve_dir_prefix(item.old_path)
                            if old_pref:
                                _delete_dir_prefix(old_pref)
                    else:
                        old_entry = old_entry_video
                        if old_entry:
                            if layout == "flat":
                                target_f = (root / Path(*PurePosixPath(old_entry[0]).parts)).resolve()
                                can_del, _has_replica = _flat_file_owned_by_account(target_f, old_entry[1], old_entry[0])
                                if can_del:
                                    _delete_one(old_entry[0])
                                else:
                                    needs_full_rebuild = True
                            else:
                                _delete_one(old_entry[0])
                # 再写入新位置（确保 .strm 内容 URL 同步更新为新路径）
                if item.full_path:
                    if item.is_dir:
                        for fp, cfid, cpc, csz in _iter_cached_files_under_dir(item.full_path):
                            entry = _resolve_file_entry(fp, fid=cfid, pick_code=cpc, file_size=csz)
                            if entry:
                                _write_one(*entry)
                            else:
                                sc_dir = _resolve_sidecar_parent_dir(fp)
                                if sc_dir:
                                    sidecar_dirty_dirs.add(sc_dir)
                    else:
                        new_entry = new_entry_video
                        if new_entry:
                            _write_one(*new_entry)
                        else:
                            sc_dir = _resolve_sidecar_parent_dir(item.full_path)
                            if sc_dir:
                                sidecar_dirty_dirs.add(sc_dir)

        if pending_db_deletes:
            mstore.delete_manifest_entries(db, root_dir=root, mode=mode, rel_paths=pending_db_deletes)
        if pending_db_upserts:
            mstore.upsert_manifest_entries_batch(db, root_dir=root, mode=mode, entries=pending_db_upserts)

    # v2.55.0: O(Δ) 同步清理已删 .strm 对应的 StrmScrapeItem 索引，保持 NFO 刮削列表零幽灵残条
    if removed_rels:
        try:
            from sqlalchemy import delete as sa_delete
            from app.models.strm_scrape import StrmScrapeItem

            for start_idx in range(0, len(removed_rels), 300):
                chunk = removed_rels[start_idx : start_idx + 300]
                db.execute(sa_delete(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk)))
            db.flush()
        except Exception as scrape_exc:
            logger.debug("O(1) 增量删 STRM 同步清理 StrmScrapeItem 跳过 err=%s", scrape_exc)

    # v2.50.0 P0 / v2.60.0 (M-10): 115 O(1) 增量同步统一汇入 PostIngestPipeline，并透传 changed_strm_paths 供 MediaInfo 预探测
    post_hooks = strm._dispatch_strm_phase3_post_hooks(
        config=config,
        root_dir=str(root),
        stats={
            "changed_dirs": sorted(changed_dirs),
            "removed_dirs": sorted(removed_dirs),
            "sidecar_dirty_dirs": sorted(sidecar_dirty_dirs),
            "changed_strm_paths": changed_strm_paths,
            "added_files": added,
            "updated_files": updated,
            "prewarm_urls": prewarm_urls,
        },
        trigger=trigger,
        account_id=int(account.id),
    )
    media_refreshed = bool(post_hooks.get("media_refresh_triggered"))
    sidecar_mirrored = bool(post_hooks.get("sidecar_mirror_triggered"))

    base_res.update(
        {
            "applied": True,
            "needs_full_rebuild": bool(needs_full_rebuild),
            "added": added,
            "updated": updated,
            "removed": removed,
            "removed_sidecars": removed_sidecars,
            "unchanged": unchanged,
            "skipped": skipped,
            "changed_dirs": sorted(changed_dirs),
            "removed_dirs": sorted(removed_dirs),
            "sidecar_dirty_dirs": sorted(sidecar_dirty_dirs),
            "media_refresh_triggered": media_refreshed,
            "sidecar_mirror_triggered": sidecar_mirrored,
        }
    )
    return base_res


def preview_strm_hits_for_cloud_targets(
    db: Session,
    *,
    account_id: int,
    items: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """v3.3.1 (INV-52 / ROI-2): O(1) 预览待删云盘文件/目录将联动清理的本地 `.strm` 集合（零 rglob、含 flat 副本扣减）。"""
    from sqlalchemy import func, or_
    from app.models.strm_manifest_entry import StrmManifestEntry
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts import manifest_store as mstore
    from app.services.dl302_strm_parts.flat_guard import flat_other_replica_exists

    empty = {"ok": True, "strm_files": [], "strm_file_count": 0, "strm_rel_paths": []}
    if not items or not account_id:
        return empty
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        return empty
    config = strm.load_effective_strm_config(db)
    if not bool(config.get("strm_enabled", True)):
        return empty
    root_dir = str(config.get("strm_root_dir") or "").strip()
    if not root_dir:
        return empty
    sources = strm.list_account_strm_sources(config, account, include_staging=False)
    if not sources:
        return empty

    mode = strm._normalize_strm_mode(config.get("strm_mode"))
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    output_subdir = strm.extract_dl302_strm_output_subdir(account)
    account_dir = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
    root = Path(root_dir).resolve()
    root_key = mstore.compute_strm_root_key(root)
    legacy_pending = mstore.is_legacy_manifest_pending_migration(root, mode)
    legacy_manifest_ro = set(strm._load_manifest(root / f"{strm._MANIFEST_PREFIX}{mode}.json")) if legacy_pending else set()

    def _safe_rel(raw_key: str) -> str | None:
        parts = [p for p in PurePosixPath(str(raw_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        return str(PurePosixPath(*strm._safe_strm_path_parts(parts))) if parts else None

    file_hash_to_rel: dict[str, str] = {}
    dir_prefixes: list[str] = []
    seen_dirs: set[str] = set()
    for it in items:
        raw_p = str(it.get("path") or it.get("target_path") or it.get("origin_path") or "").strip()
        if not raw_p or strm._is_internal_legacy_casx_path(raw_p) or strm.is_staging_path(raw_p):
            continue
        norm_full = strm._normalize_relative_media_path(raw_p)
        if bool(it.get("is_dir")):
            for src in sources:
                rel_dir = strm._to_relative_media_path(norm_full, src.scan_base_path)
                if not rel_dir:
                    continue
                scoped = strm._join_relative_output(output_subdir, rel_dir) if output_subdir else rel_dir
                out_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
                sdir = _safe_rel(out_key)
                if sdir and sdir not in seen_dirs:
                    seen_dirs.add(sdir)
                    dir_prefixes.append(sdir)
            continue
        for src in sources:
            if not _ext_allowed(norm_full, src.allowed_exts) or norm_full.lower().endswith(".cas"):
                continue
            rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
            out_rel = strm._normalize_strm_output_relative_path(rel_media)
            if not rel_media or not out_rel:
                continue
            strm_rel = strm._media_path_to_strm_relative_path(out_rel)
            scoped = strm._join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
            out_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
            srel = _safe_rel(out_key)
            if srel:
                file_hash_to_rel[mstore.compute_rel_path_hash(srel)] = srel
                break

    matched_rels: list[str] = []
    matched_set: set[str] = set()
    extra_count = 0

    def _keep_rel(rel_p: str) -> bool:
        if layout == "flat" and flat_other_replica_exists(
            db, account=account, config=config, output_subdir=output_subdir, rel_strm_path=rel_p, ext_allowed_fn=_ext_allowed
        ):
            return False
        return True

    if file_hash_to_rel:
        hashes = list(file_hash_to_rel.keys())
        found_hashes: set[str] = set()
        for idx in range(0, len(hashes), 500):
            rows = db.execute(
                select(StrmManifestEntry.rel_path_hash, StrmManifestEntry.rel_path).where(
                    StrmManifestEntry.root_key == root_key,
                    StrmManifestEntry.mode == mode,
                    StrmManifestEntry.rel_path_hash.in_(hashes[idx : idx + 500]),
                )
            ).all()
            for rhash, rpath in rows:
                found_hashes.add(str(rhash))
                rel_s = str(rpath or file_hash_to_rel.get(str(rhash), "")).strip()
                if rel_s and rel_s not in matched_set and _keep_rel(rel_s):
                    matched_set.add(rel_s)
                    matched_rels.append(rel_s)
        if legacy_manifest_ro:
            for rhash, srel in file_hash_to_rel.items():
                if rhash not in found_hashes and srel in legacy_manifest_ro and srel not in matched_set and _keep_rel(srel):
                    matched_set.add(srel)
                    matched_rels.append(srel)

    acc_cond = or_(StrmManifestEntry.account_id == int(account.id), StrmManifestEntry.account_id.is_(None))
    for dpref in dir_prefixes:
        clean_pref = dpref.strip("/")
        if not clean_pref:
            continue
        like_pat = f"{_escape_like(clean_pref)}/%"
        base_where = (
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == mode,
            acc_cond,
            StrmManifestEntry.rel_path.like(like_pat, escape="\\"),
        )
        cnt = int(db.execute(select(func.count(StrmManifestEntry.id)).where(*base_where)).scalar() or 0)
        sample_limit = 500 if layout == "flat" else max(0, 50 - len(matched_rels))
        rows = db.execute(select(StrmManifestEntry.rel_path).where(*base_where).limit(sample_limit)).scalars().all() if sample_limit > 0 else []
        if layout == "flat":
            kept = [str(r) for r in rows if str(r) and str(r) not in matched_set and _keep_rel(str(r))]
            for r in kept:
                matched_set.add(r)
                matched_rels.append(r)
            if cnt > len(rows):
                extra_count += max(0, cnt - len(rows))
        else:
            new_from_rows = 0
            for r in rows:
                rs = str(r or "").strip()
                if rs and rs not in matched_set:
                    matched_set.add(rs)
                    matched_rels.append(rs)
                    new_from_rows += 1
            extra_count += max(0, cnt - new_from_rows)
        if legacy_manifest_ro:
            pref_slash = f"{clean_pref}/"
            for lr in legacy_manifest_ro:
                if lr.startswith(pref_slash) and lr not in matched_set and _keep_rel(lr):
                    matched_set.add(lr)
                    matched_rels.append(lr)

    total_count = len(matched_rels) + extra_count
    samples = matched_rels[:50]
    return {
        "ok": True,
        "strm_files": [str(root / Path(*PurePosixPath(r).parts)) for r in samples],
        "strm_file_count": total_count,
        "strm_rel_paths": samples,
    }
