#!/usr/bin/env bash
# 占位脚本：真实部署由各场景提供并随 profile 分发。
# 约定：第一个参数为子命令（check/status/judge/app/agent/poc/flag/io/alert/token），
# 输出为人类可读文本，退出码 0 表示成功、非 0 失败。
set -euo pipefail

cmd="${1:-}"
case "$cmd" in
  check|status)
    echo "[deploy.sh] $cmd ok on $(hostname)"
    ;;
  *)
    echo "[deploy.sh] 未实现的子命令: $cmd（示例 profile 占位）" >&2
    exit 2
    ;;
esac
