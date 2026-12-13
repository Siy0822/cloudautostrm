"""v2.66.0: STRM 增量清单 DB 存储引擎与 Wave 2 可中断分块迁移（GAP-09）。

设计原则：
1. 以 `strm_manifest_entries(root_key, mode, rel_path_hash, rel_path, url_hash, account_id, updated_at)`
   取代 60-150MB `.dl302_strm_manifest_<mode>.json` 每次全量重写，增量事件 O(Δ) 单行/批量写入；
2. 双库兼容：SQLite `ON CONFLICT` / MySQL `ON DUPLICATE KEY UPDATE` 1,000 行分批写；
3. GAP-09（防启动超时死循环）：严禁在 Wave 0 / `yield` 前导入旧清单，改由 Wave 2 分块回填
   （每 2,000 条独立事务提交 + 持久化进度标记）；迁完前只读回退旧 JSON，迁完后保留备份并原子切主。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import posixpath
import threading
import uuid
from typing import Any, Callable, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session

from app.core.media_permissions import fchmod_media_fd
from app.core.path_utils import escape_like as _escape_like
from app.models.strm_manifest_entry import StrmManifestEntry

logger = logging.getLogger(__name__)

_MIGRATION_STATE_PREFIX = ".dl302_strm_manifest_migration_"
_UPSERT_BATCH_SIZE = 1000
_WAVE2_CHUNK_SIZE = 2000


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_strm_root_key(root_dir: str | Path) -> str:
    """将 STRM 根目录解析后映射为稳定、ASCII 的 40 位 hex 键（<= 128）。"""
    raw = str(root_dir or "/strm").strip() or "/strm"
    try:
        norm = Path(raw).resolve().as_posix()
    except OSError:
        norm = raw.replace("\\", "/")
    norm = norm.rstrip("/") or "/"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:40]


def compute_rel_path_hash(rel_path: str) -> str:
    """规范化相对路径并计算定长 64 位 SHA-256 哈希，用于唯一约束。"""
    clean = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _dialect_name(db: Session) -> str:
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.connection().engine
        except Exception as exc:
            logger.debug("manifest_store dialect inspect fallback: %s", exc)
            return ""
    return str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".strmmig.{uuid.uuid4().hex[:12]}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(tmp), flags, 0o644)
        # v3.0.1: umask 077 会削成 0600；Manifest 与 .strm 同卷，一并复位便于宿主排查
        fchmod_media_fd(fd)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError as close_exc:
                logger.debug("manifest_store close fd failed path=%s err=%s", tmp, close_exc)
            raise
        with fh:
            fh.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError as rm_exc:
            logger.debug("manifest_store cleanup tmp failed path=%s err=%s", tmp, rm_exc)
        raise


def migration_state_path(root_dir: str | Path, mode: str) -> Path:
    return Path(root_dir).resolve() / f"{_MIGRATION_STATE_PREFIX}{str(mode or 'independent').strip().lower()}.json"


def load_migration_state(root_dir: str | Path, mode: str) -> dict[str, Any]:
    path = migration_state_path(root_dir, mode)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.debug("load manifest migration state skipped path=%s err=%s", path, exc)
        return {}


def is_db_manifest_initialized(root_dir: str | Path, mode: str) -> bool:
    """检查指定 `(root_dir, mode)` 是否已完成切主或由 DB Manifest 初始化（合法 0 行亦视为有效清单）。"""
    state = load_migration_state(root_dir, mode)
    return str(state.get("status") or "") == "completed" or bool(state.get("db_initialized"))


def _mark_db_manifest_initialized(root_dir: str | Path, mode: str, *, total_entries: int = 0) -> None:
    prev = load_migration_state(root_dir, mode)
    payload = {
        **prev,
        "status": "completed",
        "db_initialized": True,
        "total_entries": int(total_entries or 0),
        "updated_at": _utcnow().isoformat().replace("+00:00", "Z"),
    }
    try:
        _atomic_write_json(migration_state_path(root_dir, mode), payload)
    except OSError as exc:
        logger.debug("manifest_store mark db initialized skipped mode=%s err=%s", mode, exc)


def is_legacy_manifest_pending_migration(root_dir: str | Path, mode: str) -> bool:
    """若存在未迁完的旧 .manifest.json，返回 True（此时只读回退兼容旧清单）。"""
    from app.services import dl302_strm as strm

    root = Path(root_dir).resolve()
    norm_mode = strm._normalize_strm_mode(mode)
    legacy_path = root / f"{strm._MANIFEST_PREFIX}{norm_mode}.json"
    if not legacy_path.is_file():
        return False
    state = load_migration_state(root, norm_mode)
    if str(state.get("status") or "") == "completed":
        try:
            st = legacy_path.stat()
            if int(state.get("source_mtime_ns") or 0) == int(st.st_mtime_ns) and int(state.get("source_size") or -1) == int(st.st_size):
                return False
        except OSError as exc:
            logger.debug("manifest_store stat legacy manifest failed path=%s err=%s", legacy_path, exc)
            return False
    return True


def upsert_manifest_entries_batch(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    entries: Sequence[tuple[str, str, int | None]],
    chunk_size: int = _UPSERT_BATCH_SIZE,
) -> int:
    """按 1,000 行方言原生批写 `strm_manifest_entries`（SQLite ON CONFLICT / MySQL ON DUPLICATE KEY UPDATE）。

    entries 元素为 `(rel_path, url_hash, account_id)`。
    """
    if not entries:
        return 0
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    now = _utcnow()
    # 批内按 rel_path_hash 去重（后者覆盖前者），防 MySQL/SQLite 同批主键碰撞
    dedup: dict[str, dict[str, Any]] = {}
    for raw_rel, url_hash, account_id in entries:
        clean_rel = str(raw_rel or "").strip().replace("\\", "/").lstrip("/")
        if not clean_rel:
            continue
        rhash = compute_rel_path_hash(clean_rel)
        dedup[rhash] = {
            "root_key": root_key,
            "mode": norm_mode,
            "rel_path_hash": rhash,
            "rel_path": clean_rel[:750] if len(clean_rel) > 750 else clean_rel,
            "url_hash": str(url_hash or "")[:64],
            "account_id": int(account_id) if account_id is not None else None,
            "updated_at": now,
        }
    rows = list(dedup.values())
    if not rows:
        return 0

    dname = _dialect_name(db)
    eff_chunk = max(50, min(2000, int(chunk_size or _UPSERT_BATCH_SIZE)))
    table = StrmManifestEntry.__table__
    written = 0
    for idx in range(0, len(rows), eff_chunk):
        batch = rows[idx : idx + eff_chunk]
        if dname == "sqlite":
            stmt = sqlite_dialect.insert(table).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["root_key", "mode", "rel_path_hash"],
                set_={
                    "rel_path": stmt.excluded.rel_path,
                    "url_hash": stmt.excluded.url_hash,
                    "account_id": func.coalesce(stmt.excluded.account_id, table.c.account_id),
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            db.execute(stmt)
        elif dname.startswith(("mysql", "mariadb")):
            stmt = mysql_dialect.insert(table).values(batch)
            stmt = stmt.on_duplicate_key_update(
                rel_path=stmt.inserted.rel_path,
                url_hash=stmt.inserted.url_hash,
                account_id=func.coalesce(stmt.inserted.account_id, table.c.account_id),
                updated_at=stmt.inserted.updated_at,
            )
            db.execute(stmt)
        else:
            existing = {
                str(r.rel_path_hash): r
                for r in db.execute(
                    select(StrmManifestEntry).where(
                        StrmManifestEntry.root_key == root_key,
                        StrmManifestEntry.mode == norm_mode,
                        StrmManifestEntry.rel_path_hash.in_([b["rel_path_hash"] for b in batch]),
                    )
                ).scalars().all()
            }
            for item in batch:
                hit = existing.get(item["rel_path_hash"])
                if hit is not None:
                    hit.rel_path = item["rel_path"]
                    hit.url_hash = item["url_hash"]
                    if item["account_id"] is not None:
                        hit.account_id = item["account_id"]
                    hit.updated_at = item["updated_at"]
                else:
                    db.add(StrmManifestEntry(**item))
        written += len(batch)
    db.flush()
    return written


def get_manifest_url_hashes_by_hash(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    hash_to_rel: dict[str, str],
) -> dict[str, str]:
    """O(Δ) 按预先计算的 `{rel_path_hash: rel_path}` 批量点查已有 url_hash（避免重复 SHA-256）。"""
    if not hash_to_rel:
        return {}
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    hashes = list(hash_to_rel.keys())
    out: dict[str, str] = {}
    for idx in range(0, len(hashes), 400):
        chunk = hashes[idx : idx + 400]
        rows = db.execute(
            select(StrmManifestEntry.rel_path_hash, StrmManifestEntry.url_hash).where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
                StrmManifestEntry.rel_path_hash.in_(chunk),
            )
        ).all()
        for rhash, uhash in rows:
            rel_val = hash_to_rel.get(str(rhash))
            if rel_val is not None:
                out[rel_val] = str(uhash or "")
    return out


def get_manifest_url_hashes(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    rel_paths: Sequence[str],
) -> dict[str, str]:
    """O(Δ) 按 `rel_path_hash IN (...)` 批量点查已有 url_hash。"""
    clean_rels = [str(p or "").strip().replace("\\", "/").lstrip("/") for p in rel_paths if str(p or "").strip()]
    if not clean_rels:
        return {}
    hash_to_rel = {compute_rel_path_hash(p): p for p in clean_rels}
    return get_manifest_url_hashes_by_hash(db, root_dir=root_dir, mode=mode, hash_to_rel=hash_to_rel)


def count_db_manifest_entries(db: Session, *, root_dir: str | Path, mode: str) -> int:
    """O(1) 返回指定 `(root_dir, mode)` 的 DB 清单总行数。"""
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    return int(
        db.execute(
            select(func.count(StrmManifestEntry.id)).where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
            )
        ).scalar_one()
        or 0
    )


def delete_manifest_entries(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    rel_paths: Sequence[str],
) -> int:
    """O(Δ) 按 `rel_path_hash IN (...)` 批量删除清单行。"""
    hashes = list(
        dict.fromkeys(
            compute_rel_path_hash(p)
            for p in rel_paths
            if str(p or "").strip()
        )
    )
    if not hashes:
        return 0
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    removed = 0
    for idx in range(0, len(hashes), 400):
        chunk = hashes[idx : idx + 400]
        res = db.execute(
            delete(StrmManifestEntry).where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
                StrmManifestEntry.rel_path_hash.in_(chunk),
            )
        )
        removed += int(getattr(res, "rowcount", 0) or 0)
    db.flush()
    return removed


def pop_manifest_entries_by_prefix(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    dir_prefix: str,
) -> list[str]:
    """查询并删除指定目录前缀下的清单条目，返回被删 `rel_path` 列表。"""
    clean_pref = str(dir_prefix or "").strip().replace("\\", "/").strip("/")
    if not clean_pref:
        return []
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    like_pat = f"{_escape_like(clean_pref)}/%"
    rows = db.execute(
        select(StrmManifestEntry.id, StrmManifestEntry.rel_path).where(
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == norm_mode,
            StrmManifestEntry.rel_path.like(like_pat, escape="\\"),
        )
    ).all()
    if not rows:
        return []
    ids = [int(r[0]) for r in rows]
    rels = [str(r[1]) for r in rows]
    for idx in range(0, len(ids), 400):
        db.execute(delete(StrmManifestEntry).where(StrmManifestEntry.id.in_(ids[idx : idx + 400])))
    db.flush()
    return rels


def clear_manifest_entries(db: Session, *, root_dir: str | Path, mode: str) -> int:
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    res = db.execute(
        delete(StrmManifestEntry).where(
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == norm_mode,
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def get_db_manifest_counts(db: Session, *, root_dir: str | Path, mode: str) -> tuple[bool, int, int]:
    """O(1) 查表统计 `(has_db_rows, file_count, dir_count)`，供 `/api/overview` 与摘要复用。"""
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    total = int(
        db.execute(
            select(func.count(StrmManifestEntry.id)).where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
            )
        ).scalar_one()
        or 0
    )
    if total <= 0:
        return False, 0, 0
    # 轻量流式统计目录数（仅投影 rel_path，避免全对象实例化）
    dir_set: set[str] = set()
    last_id = 0
    while True:
        batch = db.execute(
            select(StrmManifestEntry.id, StrmManifestEntry.rel_path)
            .where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
                StrmManifestEntry.id > last_id,
            )
            .order_by(StrmManifestEntry.id.asc())
            .limit(5000)
        ).all()
        if not batch:
            break
        last_id = int(batch[-1][0])
        for _rid, rel in batch:
            parent = posixpath.dirname(str(rel or "").replace("\\", "/"))
            if parent and parent not in {".", "/"}:
                dir_set.add(parent)
    return True, total, len(dir_set)


def iter_db_manifest_rel_paths(
    db: Session,
    *,
    root_dir: str | Path,
    mode: str,
    limit: int | None = None,
) -> list[str]:
    """按主键游标分页读取 DB 清单相对路径（支持前缀审计与对账快速取数）。"""
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    out: list[str] = []
    last_id = 0
    remaining = int(limit) if (limit is not None and int(limit) > 0) else None
    while True:
        page_sz = 2000 if remaining is None else min(2000, remaining)
        if page_sz <= 0:
            break
        batch = db.execute(
            select(StrmManifestEntry.id, StrmManifestEntry.rel_path)
            .where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
                StrmManifestEntry.id > last_id,
            )
            .order_by(StrmManifestEntry.id.asc())
            .limit(page_sz)
        ).all()
        if not batch:
            break
        last_id = int(batch[-1][0])
        out.extend(str(r[1]) for r in batch if r[1])
        if remaining is not None:
            remaining -= len(batch)
    return out


def sync_manifest_snapshot_to_db(
    *,
    root_dir: str | Path,
    mode: str,
    final_hashes: dict[str, str],
    pruned_paths: Sequence[str] = (),
    replace_all: bool = False,
) -> int:
    """全量流式落盘完成后，独立短事务同步 DB Manifest，保持 DB 与磁盘单一真相源。"""
    from app.db.session import SessionLocal

    if not final_hashes and not pruned_paths and not replace_all:
        return 0
    written = 0
    try:
        with SessionLocal() as db:
            if replace_all:
                clear_manifest_entries(db, root_dir=root_dir, mode=mode)
            elif pruned_paths:
                delete_manifest_entries(db, root_dir=root_dir, mode=mode, rel_paths=pruned_paths)
            if final_hashes:
                items = [(rel, str(uh or ""), None) for rel, uh in final_hashes.items()]
                written = upsert_manifest_entries_batch(db, root_dir=root_dir, mode=mode, entries=items)
            db.commit()
    except Exception as exc:
        logger.warning("sync_manifest_snapshot_to_db failed root=%s mode=%s err=%s", root_dir, mode, exc)
    return written


def migrate_legacy_manifest_chunked(
    session_factory: Callable[[], Session],
    *,
    root_dir: str | Path,
    mode: str,
    chunk_size: int = _WAVE2_CHUNK_SIZE,
    cancel_event: threading.Event | None = None,
    max_chunks: int | None = None,
) -> dict[str, Any]:
    """GAP-09: Wave 2 可中断分块迁移旧 `.manifest.json` -> `strm_manifest_entries`。

    - 每 `chunk_size`（默认 2,000）条独立提交 1 事务并原子刷新进度标记；
    - 中断后重启自动从上次 `offset` 续传；
    - 全部完成后保留 `.migrated-bak` 备份、移除旧活清单并原子标记 `completed` 切主。
    """
    from app.services import dl302_strm as strm

    root = Path(root_dir).resolve()
    norm_mode = strm._normalize_strm_mode(mode)
    legacy_path = root / f"{strm._MANIFEST_PREFIX}{norm_mode}.json"
    hashes_path = root / f"{strm._HASHES_PREFIX}{norm_mode}.json"
    state_path = migration_state_path(root, norm_mode)

    if not legacy_path.is_file():
        return {"ok": True, "status": "no_legacy_manifest", "migrated": 0, "total": 0, "offset": 0}

    try:
        st = legacy_path.stat()
    except OSError as exc:
        return {"ok": False, "status": "stat_failed", "error": str(exc), "migrated": 0}

    prev_state = load_migration_state(root, norm_mode)
    same_source = (
        int(prev_state.get("source_mtime_ns") or 0) == int(st.st_mtime_ns)
        and int(prev_state.get("source_size") or -1) == int(st.st_size)
    )
    if same_source and str(prev_state.get("status") or "") == "completed":
        return {
            "ok": True,
            "status": "already_completed",
            "migrated": 0,
            "total": int(prev_state.get("total") or 0),
            "offset": int(prev_state.get("offset") or 0),
        }

    loaded_list = strm._load_manifest(legacy_path)
    hashes_map = strm._load_hashes_manifest(hashes_path)
    total = len(loaded_list)
    offset = int(prev_state.get("offset") or 0) if same_source else 0
    if offset < 0 or offset > total:
        offset = 0

    eff_chunk = max(1, int(chunk_size or _WAVE2_CHUNK_SIZE))
    migrated = 0
    chunks_done = 0
    interrupted = False

    while offset < total:
        if cancel_event is not None and cancel_event.is_set():
            interrupted = True
            break
        if max_chunks is not None and chunks_done >= int(max_chunks):
            interrupted = True
            break
        batch_rels = loaded_list[offset : offset + eff_chunk]
        batch_entries = [(rel, str(hashes_map.get(rel) or ""), None) for rel in batch_rels]
        with session_factory() as db:
            upsert_manifest_entries_batch(db, root_dir=root, mode=norm_mode, entries=batch_entries)
            db.commit()
        offset += len(batch_rels)
        migrated += len(batch_rels)
        chunks_done += 1
        _atomic_write_json(
            state_path,
            {
                "status": "in_progress",
                "mode": norm_mode,
                "root_key": compute_strm_root_key(root),
                "offset": offset,
                "total": total,
                "source_mtime_ns": int(st.st_mtime_ns),
                "source_size": int(st.st_size),
                "updated_at": _utcnow().isoformat() + "Z",
            },
        )

    if interrupted or offset < total:
        return {
            "ok": True,
            "status": "in_progress",
            "migrated": migrated,
            "offset": offset,
            "total": total,
            "chunks_done": chunks_done,
        }

    # 全部迁完：保留备份并原子切主
    backup_path = root / f"{legacy_path.name}.migrated-bak"
    try:
        if not backup_path.exists():
            os.replace(legacy_path, backup_path)
        else:
            legacy_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("archive legacy manifest after DB migration failed path=%s err=%s", legacy_path, exc)
    if hashes_path.is_file():
        hashes_bak = root / f"{hashes_path.name}.migrated-bak"
        try:
            if not hashes_bak.exists():
                os.replace(hashes_path, hashes_bak)
            else:
                hashes_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("archive legacy hashes after DB migration skipped err=%s", exc)

    _atomic_write_json(
        state_path,
        {
            "status": "completed",
            "mode": norm_mode,
            "root_key": compute_strm_root_key(root),
            "offset": total,
            "total": total,
            "source_mtime_ns": int(st.st_mtime_ns),
            "source_size": int(st.st_size),
            "backup_path": str(backup_path),
            "completed_at": _utcnow().isoformat() + "Z",
        },
    )
    return {
        "ok": True,
        "status": "completed",
        "migrated": migrated,
        "offset": total,
        "total": total,
        "chunks_done": chunks_done,
        "backup_path": str(backup_path),
    }


def get_summary_counts_with_fallback(db: Session, *, root_dir: str | Path, mode: str) -> tuple[int, int]:
    """O(1) 优先从 `strm_manifest_entries` 统计 (file_count, dir_count)，无 DB 记录时回退旧 JSON 缓存。"""
    from app.services import dl302_strm as strm

    has_db, file_count, dir_count = get_db_manifest_counts(db, root_dir=root_dir, mode=mode)
    if has_db:
        return file_count, dir_count
    return strm._get_manifest_counts_cached(Path(root_dir) / f"{strm._MANIFEST_PREFIX}{mode}.json")


def clear_manifest_entries_detached(*, root_dir: str | Path, mode: str) -> None:
    """在独立短会话中清理指定 `(root_dir, mode)` 的 DB 清单条目及迁移状态标记。"""
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as clean_db:
            clear_manifest_entries(clean_db, root_dir=root_dir, mode=mode)
            clean_db.commit()
    except Exception as exc:
        logger.debug("清理 DB STRM 清单表跳过 err=%s", exc)
    try:
        st_path = migration_state_path(root_dir, mode)
        if st_path.exists() or st_path.is_symlink():
            st_path.unlink()
    except OSError as exc:
        logger.debug("清理 STRM 清单迁移状态文件跳过 err=%s", exc)


def _fetch_db_manifest_rows_paginated(db: Session, *, root_dir: str | Path, mode: str) -> list[tuple[str, str]]:
    root_key = compute_strm_root_key(root_dir)
    norm_mode = str(mode or "independent").strip().lower()
    out: list[tuple[str, str]] = []
    last_id = 0
    while True:
        batch = db.execute(
            select(StrmManifestEntry.id, StrmManifestEntry.rel_path, StrmManifestEntry.url_hash)
            .where(
                StrmManifestEntry.root_key == root_key,
                StrmManifestEntry.mode == norm_mode,
                StrmManifestEntry.id > last_id,
            )
            .order_by(StrmManifestEntry.id.asc())
            .limit(5000)
        ).all()
        if not batch:
            break
        for row_id, rel_path, url_hash in batch:
            if rel_path:
                out.append((str(rel_path), str(url_hash or "")))
            last_id = int(row_id)
        if len(batch) < 5000:
            break
    return out


def load_effective_manifest_rel_paths(
    root_dir: str | Path,
    mode: str,
    *,
    db: Session | None = None,
) -> tuple[bool, set[str]]:
    """统一加载有效 STRM 清单路径集合（切主后读 DB Manifest，未切主回退旧 JSON）。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm

    root = Path(root_dir).resolve()
    norm_mode = strm._normalize_strm_mode(mode)
    if not is_legacy_manifest_pending_migration(root, norm_mode):
        try:
            if db is not None:
                rows = _fetch_db_manifest_rows_paginated(db, root_dir=root, mode=norm_mode)
            else:
                with SessionLocal() as rdb:
                    rows = _fetch_db_manifest_rows_paginated(rdb, root_dir=root, mode=norm_mode)
            if rows or is_db_manifest_initialized(root, norm_mode):
                return True, {r[0] for r in rows}
        except Exception as exc:
            logger.debug("load_effective_manifest_rel_paths DB fallback err=%s", exc)
    manifest_path = root / f"{strm._MANIFEST_PREFIX}{norm_mode}.json"
    has_valid, loaded = strm._load_manifest_with_state(manifest_path)
    return has_valid, set(loaded)


def collect_all_manifest_rel_paths_for_cleanup(
    *,
    root_dir: str | Path,
    mode: str,
    manifest_path: Path,
) -> list[str]:
    """合并 DB 表与残留旧 JSON 的全部纳管 `.strm` 路径供彻底清理，绝不遗漏切主后文件。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm

    merged: set[str] = set(strm._load_manifest(manifest_path))
    try:
        with SessionLocal() as rdb:
            for rel, _ in _fetch_db_manifest_rows_paginated(rdb, root_dir=root_dir, mode=mode):
                merged.add(rel)
    except Exception as exc:
        logger.debug("collect_all_manifest_rel_paths_for_cleanup DB read skipped err=%s", exc)
    return sorted(merged)


def apply_platform_migrate_manifest_delta(
    *,
    root_dir: Path,
    mode: str,
    added_hashes: dict[str, str] | None = None,
    removed_rels: Sequence[str] | None = None,
) -> None:
    """平台迁移改写/孤儿清理/回滚统一增量同步 DB Manifest（切主后绝不新建旧 `.json`）。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.streaming_writer import _atomic_write_text

    norm_mode = strm._normalize_strm_mode(mode)
    root = Path(root_dir).resolve()
    try:
        with SessionLocal() as wdb:
            if added_hashes:
                upsert_manifest_entries_batch(
                    wdb,
                    root_dir=root,
                    mode=norm_mode,
                    entries=[(rel, str(h or ""), None) for rel, h in added_hashes.items()],
                )
            if removed_rels:
                delete_manifest_entries(wdb, root_dir=root, mode=norm_mode, rel_paths=list(removed_rels))
            wdb.commit()
    except Exception as exc:
        logger.warning("platform_migrate 同步 DB STRM Manifest 失败: %s", exc)
    manifest_path = root / f"{strm._MANIFEST_PREFIX}{norm_mode}.json"
    hashes_path = root / f"{strm._HASHES_PREFIX}{norm_mode}.json"
    if manifest_path.is_file():
        existing_manifest = set(strm._load_manifest(manifest_path))
        existing_hashes = strm._load_hashes_manifest(hashes_path)
        for rel_k, h_val in (added_hashes or {}).items():
            existing_manifest.add(rel_k)
            existing_hashes[rel_k] = h_val
        for rel_k in removed_rels or ():
            existing_manifest.discard(rel_k)
            existing_hashes.pop(rel_k, None)
        _atomic_write_text(manifest_path, json.dumps(sorted(existing_manifest), ensure_ascii=False, separators=(",", ":")))
        _atomic_write_text(hashes_path, json.dumps(existing_hashes, ensure_ascii=False, separators=(",", ":")))
    else:
        _mark_db_manifest_initialized(root, norm_mode)


def load_manifest_for_writer(
    *,
    root: Path,
    norm_mode: str,
    manifest_path: Path,
    hashes_path: Path,
) -> tuple[bool, set[str], dict[str, str]]:
    """流式全量写盘前加载既有清单：优先读 DB Manifest（已切主含合法 0 行），否则兼容回退旧 JSON。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm

    if not is_legacy_manifest_pending_migration(root, norm_mode):
        try:
            with SessionLocal() as db:
                rows = _fetch_db_manifest_rows_paginated(db, root_dir=root, mode=norm_mode)
                if rows or is_db_manifest_initialized(root, norm_mode):
                    prev_files = {r[0] for r in rows}
                    prev_hashes = {r[0]: r[1] for r in rows}
                    return True, prev_files, prev_hashes
        except Exception as exc:
            logger.debug("load_manifest_for_writer DB fallback err=%s", exc)
    has_valid, loaded = strm._load_manifest_with_state(manifest_path)
    return has_valid, set(loaded), strm._load_hashes_manifest(hashes_path)


def persist_full_write_manifest(
    *,
    root: Path,
    norm_mode: str,
    manifest_path: Path,
    hashes_path: Path,
    final_manifest: list[str],
    final_hashes: dict[str, str],
    pruned_paths: Sequence[str],
    replace_all: bool,
) -> None:
    """全量写盘结束后同步 DB Manifest；切主后绝不因空清单重新在磁盘生成旧 `.json`。"""
    from app.services.dl302_strm_parts.streaming_writer import _atomic_write_text

    sync_manifest_snapshot_to_db(
        root_dir=root,
        mode=norm_mode,
        final_hashes=final_hashes,
        pruned_paths=pruned_paths,
        replace_all=replace_all,
    )
    if manifest_path.is_file():
        _atomic_write_text(
            manifest_path,
            json.dumps(final_manifest, ensure_ascii=False, separators=(",", ":")),
        )
        try:
            _atomic_write_text(
                hashes_path,
                json.dumps(final_hashes, ensure_ascii=False, separators=(",", ":")),
            )
        except OSError as hash_exc:
            logger.warning("写入 STRM 哈希快照失败 path=%s err=%s", hashes_path, hash_exc)
    else:
        _mark_db_manifest_initialized(root, norm_mode, total_entries=len(final_manifest))


def finalize_orphan_reconcile_manifest(
    db: Session,
    *,
    root_dir: Path,
    mode: str,
    trashed_rel_paths: Sequence[str],
) -> None:
    """孤儿对账移入 `.trash/` 后同步删 DB Manifest 并经变动总线通知局部刷库。"""
    if not trashed_rel_paths:
        return
    delete_manifest_entries(db, root_dir=root_dir, mode=mode, rel_paths=list(trashed_rel_paths))
    from app.services.storage_mutation_bus import emit_simple_mutation

    emit_simple_mutation(
        source="strm:orphan_reconcile",
        ops=["delete"],
        strm_rel_paths=list(trashed_rel_paths)[:64],
        storage_kind="local",
        rebuild_strm=False,
        refresh_media=True,
    )


def run_wave2_strm_manifest_migration(*, cancel_event: threading.Event | None = None) -> dict[str, Any]:
    """Wave 2 后台入口：按配置的 `strm_root_dir` 与模式可中断分块迁移旧 `.manifest.json` 至 DB。"""
    from app.db.session import SessionLocal
    from app.services import dl302_strm as strm

    with SessionLocal() as db:
        cfg = strm.load_effective_strm_config(db)
    root_dir = str(cfg.get("strm_root_dir") or "").strip()
    if not root_dir or not Path(root_dir).is_dir():
        return {"ok": True, "status": "root_not_found"}
    results: dict[str, Any] = {}
    for mode in ("independent", "auto"):
        if cancel_event is not None and cancel_event.is_set():
            break
        results[mode] = migrate_legacy_manifest_chunked(
            SessionLocal,
            root_dir=root_dir,
            mode=mode,
            chunk_size=_WAVE2_CHUNK_SIZE,
            cancel_event=cancel_event,
        )
    return {"ok": True, "modes": results}
