#!/usr/bin/env sh
# =============================================================================
# cloudautostrm 发布前门禁脚本（与 GitHub Actions CI 口径对齐）
# 串行执行：
#   0) 换行符 LF 与 Shell 语法卫生检查 + 独立临时数据目录 + Alembic 单头校验与建表
#   1) 后端全量 pytest
#   2) 6 道后端静态/棘轮门禁（F823/F821 + error_catalog + cross_module_calls + architecture_bounds + silent except + structure_ratchet）
#   3) 前端类型检查与构建（pnpm build）
# =============================================================================
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PY_BIN="${PYTHON:-python3}"

export APP_DATA_DIR="${APP_DATA_DIR:-$(mktemp -d)}"
export SQLITE_PATH="${SQLITE_PATH:-$APP_DATA_DIR/app.db}"
export XXM_TESTING=1
mkdir -p "$APP_DATA_DIR"

echo "==> [0/4] LF line endings, shell syntax & isolated Alembic single-head bootstrap (APP_DATA_DIR=$APP_DATA_DIR)"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_line_endings.py" "$ROOT_DIR"
sh -n \
  "$ROOT_DIR/docker-entrypoint.sh" \
  "$ROOT_DIR/migrate-to-mysql.sh" \
  "$ROOT_DIR/scripts/run_tests.sh" \
  "$ROOT_DIR/scripts/deploy.sh"

HEADS="$(cd "$ROOT_DIR/backend" && "$PY_BIN" -m alembic heads | sed '/^[[:space:]]*$/d')"
HEAD_COUNT="$(printf '%s\n' "$HEADS" | wc -l | tr -d ' ')"
if [ "$HEAD_COUNT" -ne 1 ]; then
  echo "[FATAL] Expected exactly 1 Alembic head, got $HEAD_COUNT:" >&2
  printf '%s\n' "$HEADS" >&2
  exit 1
fi
echo "    Alembic single head: $HEADS"
(cd "$ROOT_DIR/backend" && "$PY_BIN" -m alembic upgrade head)

echo "==> [1/4] Backend pytest"
(cd "$ROOT_DIR/backend" && "$PY_BIN" -m pytest -q)

echo "==> [2/4] Backend 7 static/ratchet gates (F823 + error_catalog + cross_module_calls + architecture_bounds + swallow + structure_ratchet + media_permissions)"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_static_f823.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_error_catalog.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_cross_module_calls.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_architecture_bounds.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_swallow.py" --baseline
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_structure_ratchet.py" --baseline
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_media_permissions.py"

echo "==> [3/4] Frontend unit tests, type-check & build"
pnpm --dir "$ROOT_DIR/frontend" test
pnpm --dir "$ROOT_DIR/frontend" build

echo "==> [4/4] Hygiene reminder"
if command -v git >/dev/null 2>&1 && [ -d "$ROOT_DIR/.git" ]; then
  if ! git -C "$ROOT_DIR" diff --quiet -- backend/data/secrets.json 2>/dev/null; then
    echo "[WARN] backend/data/secrets.json was modified; run: git -C \"$ROOT_DIR\" checkout -- backend/data/secrets.json" >&2
  fi
fi

echo "==> ALL GATES PASSED (APP_DATA_DIR=$APP_DATA_DIR)"
