#!/usr/bin/env bash
# 启动对话服务。自动挑一个"真的装了依赖"的解释器，避免 python3 -m src.server 撞 ModuleNotFoundError。
#   ./run.sh          默认 8765 端口
#   ./run.sh 9000     指定端口
set -euo pipefail

cd "$(dirname "$0")"
PORT="${1:-8765}"
NEED="fastapi uvicorn pydantic openpyxl"

has_deps() {  # $1 = python 可执行文件
  [ -x "$1" ] || command -v "$1" >/dev/null 2>&1 || return 1
  "$1" - <<'PY' >/dev/null 2>&1
import importlib.util, sys
missing = [m for m in ("fastapi", "uvicorn", "pydantic", "openpyxl")
           if not importlib.util.find_spec(m)]
sys.exit(1 if missing else 0)
PY
}

# 优先项目内 venv（最可复现），其次当前已激活环境，再次同名/通用 conda 环境
CANDIDATES=("$PWD/.venv/bin/python")
[ -n "${VIRTUAL_ENV:-}" ] && CANDIDATES+=("$VIRTUAL_ENV/bin/python")
[ -n "${CONDA_PREFIX:-}" ] && CANDIDATES+=("$CONDA_PREFIX/bin/python")
for name in music_agent sonic-atlas agent; do
  for root in "$HOME/opt/miniconda3/envs" /opt/anaconda3/envs; do
    CANDIDATES+=("$root/$name/bin/python")
  done
done
for p in "$HOME"/opt/miniconda3/envs/*/bin/python /opt/anaconda3/envs/*/bin/python; do
  CANDIDATES+=("$p")
done
CANDIDATES+=("$(command -v python3 || true)")

PY=""
for c in "${CANDIDATES[@]}"; do
  [ -n "$c" ] || continue
  if has_deps "$c"; then PY="$c"; break; fi
done

if [ -z "$PY" ]; then
  echo "没有找到已装依赖的解释器，正在项目内建 .venv 并安装（约 1 分钟）…"
  python3 -m venv .venv
  ./.venv/bin/python -m pip install --quiet --upgrade pip
  if ! ./.venv/bin/python -m pip install --quiet -r requirements.txt; then
    echo "依赖安装失败。手动执行：python3 -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt" >&2
    exit 1
  fi
  PY="$PWD/.venv/bin/python"
fi

echo "使用解释器：$PY"

# 端口占用时提前说清楚是谁占着，别让 uvicorn 的 [Errno 48] 冒充启动成功
if command -v lsof >/dev/null 2>&1; then
  # 只认 LISTEN：不带 -sTCP:LISTEN 时，浏览器/WorkBuddy 自己连着的客户端 socket
  # 也会被算成"占用"，于是明明没人监听却拒绝启动（实测踩过）
  HOLDER=$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -1 || true)
  if [ -n "${HOLDER:-}" ]; then
    echo "端口 $PORT 已被进程 $HOLDER 占用（多半是上一次启动的服务还在跑）。" >&2
    echo "  停掉它：kill $HOLDER    或    pkill -f \"src[.]server\"" >&2
    echo "  换端口：./run.sh $((PORT + 1))" >&2
    exit 1
  fi
fi

echo "服务地址：http://localhost:$PORT"
exec "$PY" -m src.server "$PORT"
