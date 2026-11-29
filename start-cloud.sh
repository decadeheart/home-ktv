#!/bin/sh
# Keep the caller's working directory so forwarded relative paths still work.
set -eu

PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DEFAULT_CONFIG="$PROJECT_DIR/data/cloud-bridge.json"
CONFIG_FILE="$DEFAULT_CONFIG"
EXPECT_CONFIG=0
for ARG in "$@"; do
    if [ "$EXPECT_CONFIG" -eq 1 ]; then
        CONFIG_FILE="$ARG"
        EXPECT_CONFIG=0
        continue
    fi
    case "$ARG" in
        --config) EXPECT_CONFIG=1 ;;
        --config=*) CONFIG_FILE=${ARG#--config=} ;;
    esac
done

if [ "$EXPECT_CONFIG" -eq 1 ]; then
    printf '%s\n' '请在 --config 后提供配置文件路径。' >&2
    exit 1
fi
if [ ! -f "$CONFIG_FILE" ]; then
    printf '%s\n' \
        '尚未找到云端同步配置。' \
        '请照 README 的“放到服务器上”一节，创建 data/cloud-bridge.json 和发布 token 文件。' \
        '也可使用：./start-cloud.sh --config /完整路径/cloud-bridge.json' >&2
    exit 1
fi

BRIDGE_PYTHON="$PROJECT_DIR/.venv/bin/python"
if [ ! -x "$BRIDGE_PYTHON" ]; then
    if ! command -v python3 >/dev/null 2>&1; then
        printf '%s\n' '请先安装 Python 3.9 或更新版本，再重新打开此启动器。' >&2
        exit 1
    fi
    if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
        printf '%s\n' '当前 python3 版本过旧，请安装 Python 3.9 或更新版本。' >&2
        exit 1
    fi
    printf '%s\n' '首次启动：正在准备本机 Python 环境……'
    if ! python3 -m venv "$PROJECT_DIR/.venv"; then
        printf '%s\n' '无法创建 Python 环境。Linux 用户请确认已安装 python3-venv。' >&2
        exit 1
    fi
fi

if ! "$BRIDGE_PYTHON" -c 'import aiohttp' >/dev/null 2>&1; then
    printf '%s\n' '首次启动：正在安装运行所需组件……'
    if ! "$BRIDGE_PYTHON" -m pip install -r "$PROJECT_DIR/requirements.txt"; then
        printf '%s\n' '组件安装失败，请检查网络连接后重试。' >&2
        exit 1
    fi
fi

export PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}"
printf '%s\n' '正在启动云端歌词同步。保持此窗口运行；按 Ctrl+C 停止。'
exec "$BRIDGE_PYTHON" -m ktv_sync.bridge --config "$DEFAULT_CONFIG" "$@"
