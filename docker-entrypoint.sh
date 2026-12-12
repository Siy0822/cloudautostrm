#!/bin/sh
set -e

# v2.19.0 / v3.0.0 / v3.2.0 凭据与 UDS 套接字目录权限硬化（600/700）+ 可选非 root PUID/PGID 降权
#
# v3.0.1 修复：`umask 077` 曾被无条件施加于整棵进程树，导致 `/strm` 媒体卷落盘的
# `.strm` / `.nfo` / `poster.jpg` 全部变成 `0600 root:root`，Emby / Jellyfin 以非 root
# 用户扫描时读不到任何文件（日志刷 `Permission denied`，媒体库扫描「0 秒完成」且不再新增条目）。
# 现在仅对凭据面（data / secrets / 备份）保持 077，媒体面向 `STRM_UMASK`（默认 022）回归。
# 应用层另有 `app/core/media_permissions.py` 显式 `fchmod 0644`，即使宿主机收紧 umask 也不会退化为 600。
umask 077
STRM_UMASK="${STRM_UMASK:-022}"
case "$STRM_UMASK" in
  ''|*[!0-7]*) echo "[entrypoint][WARN] 非法 STRM_UMASK=$STRM_UMASK（必须为八进制数字），回退 022" >&2; STRM_UMASK=022 ;;
esac

PUID="${PUID:-0}"
PGID="${PGID:-0}"

# 严格校验 PUID/PGID 为非负整数，杜绝非法注入
case "$PUID" in
  ''|*[!0-9]*) echo "[entrypoint][FATAL] 非法 PUID=$PUID（必须为非负整数）" >&2; exit 1 ;;
esac
case "$PGID" in
  ''|*[!0-9]*) echo "[entrypoint][FATAL] 非法 PGID=$PGID（必须为非负整数）" >&2; exit 1 ;;
esac

mkdir -p /run/cloudautostrm /var/log/supervisor /app/backend/data /app/backend/data/backups /app/backend/data/head_cache
chmod 700 /run/cloudautostrm /app/backend/data /app/backend/data/backups /app/backend/data/head_cache 2>/dev/null || true

for f in \
  /app/backend/data/app.db \
  /app/backend/data/app.db-wal \
  /app/backend/data/app.db-shm \
  /app/backend/data/dl302.db \
  /app/backend/data/dl302.db-wal \
  /app/backend/data/dl302.db-shm \
  /app/backend/data/secrets.json
do
  if [ -f "$f" ]; then
    chmod 600 "$f" 2>/dev/null || true
  fi
done

if [ -d /app/backend/data/backups ]; then
  chmod 600 /app/backend/data/backups/*.zip 2>/dev/null || true
fi

if [ -z "${CORE_INTERNAL_TOKEN:-}" ]; then
  CORE_INTERNAL_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
  export CORE_INTERNAL_TOKEN
fi

# v3.0.0: 官方镜像内置 Go 单二进制原生数据面（零 Nginx、零 :8001）；OSS 纯开源壳保留 Nginx :5115 + 单 Python 控制面
if [ -x /usr/local/bin/cloudautostrm-dataplane ]; then
  export CONTROL_UDS_ADDR="${CONTROL_UDS_ADDR:-unix:///run/cloudautostrm/control.sock}"
  rm -f /run/cloudautostrm/control.sock /run/cloudautostrm/dataplane.sock 2>/dev/null || true
  echo "[entrypoint] 检测到 Go 原生数据面，启动单 Python UDS 控制面 + cloudautostrm-dataplane (:5115 / :8097 / WebDAV)"
else
  echo "[entrypoint] 纯开源壳模式（Dockerfile.oss），启动单 Python 控制面 + Nginx (:5115)"
fi

# v3.0.1：媒体面在此回归 STRM_UMASK（凭据面已由上方 chmod 600/700 显式落实，不依赖 umask 继承），
# 非 root 降权分支与 root 分支共用同一有效掩码
umask "$STRM_UMASK"

# v3.2.0 (WP-4 · INV-43): 向下 100% 兼容的可选非 root 降权
# - 默认 PUID=0 / PGID=0：保持 root 运行，存量 chmod 700/600 老数据卷零破坏无感平滑升级
# - 非零 PUID/PGID：仅对容器自身运行目录与 /app/backend/data 调整属主，严禁对大体积 /strm 挂载卷做递归 chown
if [ "$PUID" -ne 0 ] || [ "$PGID" -ne 0 ]; then
  if ! command -v su-exec >/dev/null 2>&1; then
    echo "[entrypoint][FATAL] 已配置非 root (PUID=$PUID PGID=$PGID) 但镜像缺少 su-exec" >&2
    exit 1
  fi
  echo "[entrypoint] 启用可选非 root 降权模式 (PUID=$PUID PGID=$PGID，仅调整容器私有目录与 data 属主，绝不递归 chown /strm)"
  chown -R "${PUID}:${PGID}" /app/backend/data /var/log/supervisor /run/cloudautostrm 2>/dev/null || true
  if [ -d /var/lib/nginx ] || [ -d /var/log/nginx ] || [ -d /run/nginx ]; then
    mkdir -p /var/lib/nginx/tmp /var/log/nginx /run/nginx
    chown -R "${PUID}:${PGID}" /var/lib/nginx /var/log/nginx /run/nginx 2>/dev/null || true
  fi
  # 仅做非递归只读/可写探测提示，严禁对 /strm 执行递归属主变更
  if [ -d /strm ] && ! su-exec "${PUID}:${PGID}" test -w /strm 2>/dev/null; then
    echo "[entrypoint][WARN] /strm 当前对 ${PUID}:${PGID} 不可写（已跳过递归 chown），如需写入 STRM 请在宿主机调整挂载目录权限" >&2
  fi
  if [ -f /etc/supervisord.conf ]; then
    sed -i 's|/run/supervisor.sock|/run/cloudautostrm/supervisor.sock|g' /etc/supervisord.conf 2>/dev/null || true
  fi
  exec su-exec "${PUID}:${PGID}" /usr/bin/supervisord -c /etc/supervisord.conf
fi

exec /usr/bin/supervisord -c /etc/supervisord.conf
