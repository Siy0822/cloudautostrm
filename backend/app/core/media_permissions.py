"""媒体库落盘权限公共工具（STRM / NFO / 封面 / 侧车文件）。

背景
----
`docker-entrypoint.sh` 自 v2.19.0 起以 `umask 077` 启动整棵进程树（凭据硬化第 22 条），
该掩码对 `data/`（含 `app.db` / `secrets.json`）是必要的，但会一并作用于 `/strm` 媒体卷：
`os.open(..., 0o644)` / `Path.write_bytes()` / `os.makedirs()` 实际落盘变成 `0600` 文件与 `0700` 目录。

结果：Emby / Jellyfin 容器内以非 root 用户（官方镜像 `bin`，uid 2）运行的扫描器读不到
`.strm` / `.nfo` / `poster.jpg`，日志刷 `Permission denied`，媒体库扫描「0 秒完成」但条目不再增加。

本模块提供**逐个媒体文件/目录**的权限修正（O(Δ)，绝不递归 chmod 大体积 STRM 卷）：
1. 文件统一 `0644`、目录统一 `0755`（其它用户可读；组写权限一律不加宽）；
2. 幂等：权限已经正确时不做任何系统调用；
3. 安全：拒绝符号链接与非普通文件，绝不跟随链接改到卷外；
4. 失败只告警不抛出——权限修正失败不得让媒体落盘整体失败。

用法
----
- 原子写入：`os.open()` 后紧接 `fchmod_media_fd(fd)`，`os.replace()` 会保留该模式；
- 直接写入：`write_media_bytes()` / `write_media_text()`，写完自动修正；
- 目录创建：`ensure_media_dir(path, root=...)`，`mkdir(parents=True)` 会连祖先一起落 `0700`，
  该函数会自 `root` 向下补齐刚创建的祖先目录。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import stat

logger = logging.getLogger(__name__)

MEDIA_FILE_MODE = 0o644
MEDIA_DIR_MODE = 0o755


def _mode_of(st_mode: int) -> int:
    return stat.S_IMODE(st_mode)


def fchmod_media_fd(fd: int) -> None:
    """把刚由 `os.open()` 创建（受 `umask 077` 影响）的媒体文件描述符修正为 `0644`。"""
    try:
        if _mode_of(os.fstat(fd).st_mode) == MEDIA_FILE_MODE:
            return
        os.fchmod(fd, MEDIA_FILE_MODE)
    except OSError as exc:
        logger.warning("媒体文件 fd 权限修正失败 fd=%s err=%s", fd, exc)


def chmod_media_file(path: str | Path) -> None:
    """把已落盘的媒体文件权限修正为 `0644`（幂等；跳过符号链接与非普通文件）。"""
    target = os.fspath(path)
    try:
        st = os.lstat(target)
    except OSError as exc:
        logger.debug("媒体文件权限读取失败 path=%s err=%s", target, exc)
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return
    if _mode_of(st.st_mode) == MEDIA_FILE_MODE:
        return
    try:
        os.chmod(target, MEDIA_FILE_MODE)
    except OSError as exc:
        logger.warning("媒体文件权限修正失败 path=%s err=%s", target, exc)


def chmod_media_dir(path: str | Path) -> None:
    """把媒体目录权限修正为 `0755`（幂等；跳过符号链接）。"""
    target = os.fspath(path)
    try:
        st = os.lstat(target)
    except OSError as exc:
        logger.debug("媒体目录权限读取失败 path=%s err=%s", target, exc)
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    if _mode_of(st.st_mode) == MEDIA_DIR_MODE:
        return
    try:
        os.chmod(target, MEDIA_DIR_MODE)
    except OSError as exc:
        logger.warning("媒体目录权限修正失败 path=%s err=%s", target, exc)


def ensure_media_dir(path: Path, *, root: Path | None = None) -> Path:
    """`mkdir -p` 并修正权限；`umask 077` 会让每一级新建目录都是 `0700`，故自 `root` 向下逐级补齐。

    `root` 为空时只修正叶子目录（调用方自行保证祖先目录权限）。
    """
    path.mkdir(parents=True, exist_ok=True)
    chmod_media_dir(path)
    if root is None:
        return path
    root_raw = Path(root)
    cur = path.parent
    while cur != root_raw and root_raw in cur.parents:
        chmod_media_dir(cur)
        cur = cur.parent
    # `mkdir -p` 可能连 root 本身一起新建（首次部署），故一并修正
    chmod_media_dir(root_raw)
    return path


def write_media_bytes(path: Path, data: bytes) -> None:
    """写入媒体字节内容并修正权限（用于 NFO / 封面等非原子场景；父目录一并修正）。"""
    ensure_media_dir(path.parent)
    path.write_bytes(data)
    chmod_media_file(path)


def write_media_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """写入媒体文本内容并修正权限（用于原地重写既有 `.strm` 等非原子场景）。"""
    ensure_media_dir(path.parent)
    path.write_text(text, encoding=encoding)
    chmod_media_file(path)


__all__ = [
    "MEDIA_DIR_MODE",
    "MEDIA_FILE_MODE",
    "chmod_media_dir",
    "chmod_media_file",
    "ensure_media_dir",
    "fchmod_media_fd",
    "write_media_bytes",
    "write_media_text",
]
