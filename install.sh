#!/usr/bin/env bash
# vmctl 控制台 systemd 安装脚本（纯标准工具：bash/coreutils/systemd，无第三方依赖）。
#
# 设计原则：
#   - 非侵入式：默认原地运行，不复制代码、不 pip install；仅生成一个 systemd 单元与环境文件。
#   - 零运行期依赖：服务直接用 python3 -m vmctl.server 启动，核心仅需 Python 标准库。
#   - fail-close：缺 root / systemd / python3 或目录无效时直接报错退出，不做半吊子安装。
#   - 数据安全：卸载默认保留 profile.json / 任务历史，仅 --purge 才清理。
#
# 用法：
#   sudo ./install.sh install   [--name vmctl] [--user USER] [--dir DIR]
#                               [--python PYTHON] [--token TOKEN] [--demo]
#   sudo ./install.sh reload    [--name vmctl]
#   sudo ./install.sh uninstall [--name vmctl] [--purge]
#        ./install.sh status    [--name vmctl]
#
# 普通用户可直接执行 status；install/uninstall 需要 root。
set -euo pipefail

# ----------------------------- 默认参数 -----------------------------
SERVICE_NAME="vmctl"
RUN_USER="root"
# 脚本所在目录即应用根目录（含 vmctl/ 包与 profile.json）。
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN=""
CONSOLE_TOKEN=""
DEMO_MODE=0
PURGE=0
ACTION=""

UNIT_DIR="/etc/systemd/system"
STATE_ROOT="/var/lib"
# 端口仅用于 status 的 HTTP 探活，从 profile.json 读取，失败回退 18080。
DEFAULT_PORT=18080

# ----------------------------- 输出辅助 -----------------------------
c_red()   { printf '\033[31m%s\033[0m\n' "$*"; }
c_green() { printf '\033[32m%s\033[0m\n' "$*"; }
c_blue()  { printf '\033[36m%s\033[0m\n' "$*"; }
die()     { c_red "错误: $*" >&2; exit 1; }
info()    { c_blue "==> $*"; }
ok()      { c_green "✔ $*"; }

usage() {
    cat <<'EOF'
vmctl 控制台 systemd 安装脚本

用法:
  install.sh <action> [options]

动作:
  install     安装并启用 systemd 服务（默认开机自启 + 立即启动）
  reload      重新加载 systemd 并重启服务（改完 profile/单元后让配置生效）
  uninstall   停止并禁用服务、删除单元与环境文件（默认保留数据）
  status      查看服务状态与 HTTP 探活结果（无需 root）

选项:
  --name NAME     服务名（默认 vmctl，单元为 NAME.service）
  --user USER     运行服务的系统用户（默认 root）
  --dir DIR       应用根目录，须含 vmctl/ 包（默认脚本所在目录）
  --python BIN    python 解释器路径（默认自动探测 python3）
  --token TOKEN   写入环境文件的控制台访问令牌（默认不启用，仅回环可访问）
  --demo          以演示模式启动（--demo，不连真实驱动）
  --purge         卸载时连同 profile.json、data/ 任务历史与归档日志一并删除
  -h, --help      显示本帮助
EOF
}

# ----------------------------- 参数解析 -----------------------------
[ "$#" -ge 1 ] || { usage; exit 1; }
case "$1" in
    install|reload|uninstall|status) ACTION="$1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知动作: $1（应为 install / reload / uninstall / status）" ;;
esac

while [ "$#" -gt 0 ]; do
    case "$1" in
        --name)   SERVICE_NAME="${2:?--name 需要参数}"; shift 2 ;;
        --user)   RUN_USER="${2:?--user 需要参数}"; shift 2 ;;
        --dir)    APP_DIR="${2:?--dir 需要参数}"; shift 2 ;;
        --python) PYTHON_BIN="${2:?--python 需要参数}"; shift 2 ;;
        --token)  CONSOLE_TOKEN="${2:?--token 需要参数}"; shift 2 ;;
        --demo)   DEMO_MODE=1; shift ;;
        --purge)  PURGE=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "未知选项: $1" ;;
    esac
done

UNIT_FILE="${UNIT_DIR}/${SERVICE_NAME}.service"
ENV_FILE="${STATE_ROOT}/${SERVICE_NAME}/${SERVICE_NAME}.env"
STATE_DIR="${STATE_ROOT}/${SERVICE_NAME}"

# ----------------------------- 前置检查 -----------------------------
require_root() {
    [ "$(id -u)" -eq 0 ] || die "install/reload/uninstall 需要 root 权限，请用 sudo 运行"
}

require_systemd() {
    command -v systemctl >/dev/null 2>&1 \
        || die "未找到 systemctl，本脚本仅支持 systemd 系统"
    [ -d "$UNIT_DIR" ] || die "systemd 单元目录不存在: $UNIT_DIR"
}

resolve_python() {
    if [ -n "$PYTHON_BIN" ]; then
        command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "指定的 python 不存在: $PYTHON_BIN"
        echo "$PYTHON_BIN"
        return
    fi
    if command -v python3 >/dev/null 2>&1; then
        command -v python3
        return
    fi
    die "未找到 python3，请用 --python 指定解释器（要求 >= 3.8）"
}

# 从 profile.json 粗提取 console.port（仅依赖 grep/sed，不引 python 以外工具）。
detect_port() {
    local profile="$APP_DIR/profile.json"
    if [ -f "$profile" ]; then
        local port
        port="$(grep -o '"port"[[:space:]]*:[[:space:]]*[0-9]\+' "$profile" \
            | head -n1 | grep -o '[0-9]\+' || true)"
        if [ -n "$port" ]; then
            echo "$port"; return
        fi
    fi
    echo "$DEFAULT_PORT"
}

# ----------------------------- install -----------------------------
do_install() {
    require_root
    require_systemd
    local py; py="$(resolve_python)"

    # 校验应用目录：必须含 vmctl 包与 server 模块。
    [ -f "$APP_DIR/vmctl/server.py" ] \
        || die "应用目录无效（缺少 vmctl/server.py）: $APP_DIR"
    if ! id -u "$RUN_USER" >/dev/null 2>&1; then
        die "运行用户不存在: $RUN_USER（请先创建或用 --user 指定）"
    fi

    info "应用目录 : $APP_DIR"
    info "解释器   : $py"
    info "运行用户 : $RUN_USER"
    info "服务名   : $SERVICE_NAME"

    # 状态目录与环境文件（token 不落 profile/仓库，只进 root 可读的环境文件）。
    install -d -m 0750 -o "$RUN_USER" -g "$RUN_USER" "$STATE_DIR"
    {
        echo "# 由 install.sh 生成；VMCTL_CONSOLE_TOKEN 为空时服务仅允许本机回环访问。"
        if [ -n "$CONSOLE_TOKEN" ]; then
            echo "VMCTL_CONSOLE_TOKEN=$CONSOLE_TOKEN"
        else
            echo "# VMCTL_CONSOLE_TOKEN="
        fi
    } > "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
    chown "$RUN_USER:$RUN_USER" "$ENV_FILE"

    local server_args="--profile profile.json"
    [ "$DEMO_MODE" -eq 1 ] && server_args="$server_args --demo"

    # 生成 systemd 单元：WorkingDirectory 保证默认读到根目录 profile.json。
    cat > "$UNIT_FILE" <<EOF
[Unit]
Description=vmctl resource operations console
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${py} -m vmctl.server ${server_args}
Restart=on-failure
RestartSec=3
# 安全加固：限制提权与挂载能力，控制台本身不需要它们。
NoNewPrivileges=true
ProtectSystem=full
ProtectHome=read-only
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
    ok "已生成单元: $UNIT_FILE"

    # profile 缺失时给出明确提示（不阻断安装，用户可随后复制 example）。
    if [ ! -f "$APP_DIR/profile.json" ]; then
        c_red "警告: $APP_DIR/profile.json 不存在，服务将启动失败。"
        c_red "      请先执行: cp $APP_DIR/profile.json.example $APP_DIR/profile.json"
    fi

    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME.service" >/dev/null 2>&1 || true
    systemctl restart "$SERVICE_NAME.service"
    sleep 1

    if systemctl is-active --quiet "$SERVICE_NAME.service"; then
        local port; port="$(detect_port)"
        ok "服务已安装并启动（开机自启已启用）"
        echo "  状态: systemctl status $SERVICE_NAME"
        echo "  日志: journalctl -u $SERVICE_NAME -f"
        echo "  地址: http://127.0.0.1:${port}/"
    else
        c_red "服务未成功启动，请查看: journalctl -u $SERVICE_NAME -n 50"
        exit 1
    fi
}

# ----------------------------- reload ------------------------------
do_reload() {
    require_root
    require_systemd
    local unit="$SERVICE_NAME.service"
    [ -f "$UNIT_FILE" ] || die "未安装服务（缺少 $UNIT_FILE）。可执行: sudo ./install.sh install"

    info "重新加载 systemd 并重启 $unit ..."
    systemctl daemon-reload
    systemctl restart "$unit"
    sleep 1

    if systemctl is-active --quiet "$unit"; then
        local port; port="$(detect_port)"
        ok "服务已重载并正常运行"
        echo "  状态: systemctl status $SERVICE_NAME"
        echo "  日志: journalctl -u $SERVICE_NAME -f"
        echo "  地址: http://127.0.0.1:${port}/"
    else
        c_red "服务重启后未正常运行，请查看: journalctl -u $SERVICE_NAME -n 50"
        exit 1
    fi
}

# ----------------------------- uninstall -----------------------------
do_uninstall() {
    require_root
    require_systemd

    if [ ! -f "$UNIT_FILE" ]; then
        info "未发现单元 $UNIT_FILE，按已卸载处理"
    else
        info "停止并禁用服务..."
        systemctl disable "$SERVICE_NAME.service" >/dev/null 2>&1 || true
        systemctl stop "$SERVICE_NAME.service" >/dev/null 2>&1 || true
        rm -f "$UNIT_FILE"
        systemctl daemon-reload || true
        ok "已删除单元: $UNIT_FILE"
    fi

    if [ "$PURGE" -eq 1 ]; then
        # 状态目录保存环境文件；profile.json 与默认 data/ 运行数据位于应用目录，分别清理。
        if [ -d "$STATE_DIR" ]; then
            rm -rf "$STATE_DIR"
            ok "已清理状态目录: $STATE_DIR"
        fi
        if [ -f "$APP_DIR/profile.json" ]; then
            rm -f "$APP_DIR/profile.json"
            ok "已删除本机 profile: $APP_DIR/profile.json"
        fi
        if [ -d "$APP_DIR/data" ]; then
            rm -rf -- "$APP_DIR/data"
            ok "已清理任务历史与归档日志: $APP_DIR/data"
        fi
    else
        info "保留状态目录 $STATE_DIR、profile.json 与应用数据 data/；如需彻底清理请加 --purge"
    fi
    ok "卸载完成"
}

# ----------------------------- status -----------------------------
do_status() {
    require_systemd
    local unit="$SERVICE_NAME.service"
    if [ ! -f "$UNIT_FILE" ]; then
        die "未安装服务（缺少 $UNIT_FILE）。可执行: sudo ./install.sh install"
    fi

    systemctl status "$unit" --no-pager || true
    echo

    local active; active="$(systemctl is-active "$unit" 2>/dev/null || true)"
    if [ "$active" = "active" ]; then
        local port; port="$(detect_port)"
        info "HTTP 探活: http://127.0.0.1:${port}/api/config"
        if command -v curl >/dev/null 2>&1; then
            local code
            code="$(curl -s -o /dev/null -w '%{http_code}' \
                --max-time 5 "http://127.0.0.1:${port}/api/config" || true)"
            if [ "$code" = "200" ]; then
                ok "HTTP 200，控制台响应正常"
            else
                c_red "HTTP 探活未通过（code=${code:-无响应}），请检查 bind/token 与日志"
            fi
        else
            info "未安装 curl，跳过 HTTP 探活（服务本身为 active）"
        fi
    else
        c_red "服务未运行（is-active=${active:-unknown}）"
        echo "查看日志: journalctl -u $unit -n 50"
        exit 1
    fi
}

case "$ACTION" in
    install)   do_install ;;
    reload)    do_reload ;;
    uninstall) do_uninstall ;;
    status)    do_status ;;
esac
