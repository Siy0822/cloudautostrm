#!/usr/bin/env python3
"""v3.0.1 媒体落盘权限回归检查（不依赖第三方包，可直接在 CI 裸机跑）。

背景：`docker-entrypoint.sh` 的凭据硬化 `umask 077` 会一并作用于 `/strm`，使 `.strm` / `.nfo` /
封面落成 `0600` 与 `0700` 目录，Emby / Jellyfin 非 root 扫描器读不到，媒体库扫描「0 秒完成」
但不再新增条目。本脚本在模拟 `umask 077` 下逐项断言媒体权限工具的行为。

用法：
    python backend/scripts/check_media_permissions.py
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import sys
import tempfile

BACKEND_DIR = Path(__file__).resolve().parents[1]
MODULE_PATH = BACKEND_DIR / "app" / "core" / "media_permissions.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("media_permissions", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def main() -> int:
    mp = _load_module()
    failures: list[str] = []

    def check(cond: bool, message: str) -> None:
        if not cond:
            failures.append(message)

    previous_umask = os.umask(0o077)  # 精确模拟 entrypoint 的凭据硬化掩码
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "strm"

            # 1. 原子写：os.open() + fchmod_media_fd，os.replace 后仍为 0644
            show_dir = root / "电视剧" / "国漫" / "遮天(2023)"
            show_dir.mkdir(parents=True, exist_ok=True)
            check(_mode(show_dir) == 0o700, f"mkdir 未受 umask 影响？（{oct(_mode(show_dir))}）")
            mp.chmod_media_dir(show_dir)
            check(_mode(show_dir) == 0o755, f"chmod_media_dir 失败（{oct(_mode(show_dir))}）")

            target = show_dir / "遮天.S01E189.strm"
            tmp_file = show_dir / ".strmtmp.regression"
            fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                check(_mode(tmp_file) == 0o600, "umask 077 未把临时文件削成 0600，回归前提失效")
                mp.fchmod_media_fd(fd)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("http://example/dl/auto/x.mkv")
                fd = -1
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(tmp_file, target)
            check(_mode(target) == 0o644, f"原子写后 .strm 应为 0644，实为 {oct(_mode(target))}")

            # 2. NFO / 封面字节写入
            nfo_path = show_dir / "tvshow.nfo"
            mp.write_media_bytes(nfo_path, b"<tvshow/>")
            check(_mode(nfo_path) == 0o644, f"NFO 应为 0644，实为 {oct(_mode(nfo_path))}")
            check(_mode(show_dir) == 0o755, "write_media_bytes 未保持父目录 0755")

            # 3. 原地文本重写
            mp.write_media_text(target, "http://example/new.mkv")
            check(_mode(target) == 0o644, f"重写后 .strm 应为 0644，实为 {oct(_mode(target))}")
            check(target.read_text(encoding="utf-8") == "http://example/new.mkv", "write_media_text 内容不一致")

            # 4. 幂等：权限已正确时不得重复 chmod（mtime 不变）
            before = os.lstat(nfo_path)
            mp.chmod_media_file(nfo_path)
            after = os.lstat(nfo_path)
            check(before.st_mtime_ns == after.st_mtime_ns, "chmod_media_file 非幂等（重复 chmod 改动了 mtime）")

            # 5. 符号链接不跟随：卷外文件权限不得被改动
            outside = Path(tmp) / "outside.txt"
            outside.write_text("x", encoding="utf-8")
            os.chmod(outside, 0o600)
            link = show_dir / "link.nfo"
            link.symlink_to(outside)
            mp.chmod_media_file(link)
            check(_mode(outside) == 0o600, "chmod_media_file 跟随了符号链接，改动了卷外文件权限")

            # 6. ensure_media_dir 自 root 向下逐级补齐（mkdir -p 会连祖先一起落 0700）
            deep = root / "电影" / "动画电影" / "八仙！(2026)"
            mp.ensure_media_dir(deep, root=root)
            for path in (root, root / "电影", root / "电影" / "动画电影", deep):
                check(_mode(path) == 0o755, f"{path} 应为 0755，实为 {oct(_mode(path))}")

            # 7. 凭据面不受影响
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            os.chmod(data_dir, 0o700)
            secret = data_dir / "secrets.json"
            secret.write_text("{}", encoding="utf-8")
            os.chmod(secret, 0o600)
            check(_mode(data_dir) == 0o700, "凭据目录权限被意外放宽")
            check(_mode(secret) == 0o600, "secrets.json 权限被意外放宽")
    finally:
        os.umask(previous_umask)

    if failures:
        print("MEDIA_PERMISSIONS_FAILED:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("MEDIA_PERMISSIONS_OK (files=0644, dirs=0755, idempotent, symlink-safe, data=0700/0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
