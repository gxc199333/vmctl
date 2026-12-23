"""Provider 抽象基类：内核只依赖此接口，不 import 具体驱动。

能力差异用 supports() 声明，前端据此隐藏不支持的按钮，而非写 if kind==...。
M1 仅落实动作/日志两条边界与能力声明；电源、快照、驱动实现留待 M2/M3。
"""
import socket
from typing import Callable, Dict, List, Optional, Tuple

from ..log_processors import resolve_processors
from ..model import (ActionSpec, LogSourceSpec, PowerState, Resource,
                     ResourceKind)
from ..transports import Executor, render_args


class ProviderError(Exception):
    """驱动层统一异常；内核捕获后转 fail 事件，不把堆栈泄漏到前端。"""


class CapabilityNotSupported(ProviderError):
    """资源不具备某能力（如纯 SSH 节点做快照、Windows 节点做 exec）。"""


# 能力名常量，避免散落字符串。
CAP_LIST = "list"
CAP_STATE = "state"
CAP_POWER = "power"
CAP_SNAPSHOT = "snapshot"
CAP_ACTION = "action"
CAP_LOGS = "logs"

DEFAULT_CAPABILITIES = (CAP_LIST, CAP_STATE, CAP_ACTION, CAP_LOGS)


class BaseProvider:
    """所有驱动实现同一接口。"""

    kind: ResourceKind

    def __init__(self, name: str, config: dict):
        self.name = name
        self.config = config
        self._capabilities = set(config.get("capabilities", DEFAULT_CAPABILITIES))

    # —— 能力声明 ——
    def supports(self, capability: str) -> bool:
        return capability in self._capabilities

    # —— 只读 ——
    def list_resources(self) -> List[Resource]:
        raise NotImplementedError

    def get_state(self, rid: str) -> PowerState:
        raise NotImplementedError

    def check_reachable(self, resource: Resource, timeout: float = 3.0) -> bool:
        """默认 TCP 冒烟：address 为 ip:port 时探测业务端口；无地址视为不可探活。"""
        if not resource.address or ":" not in resource.address:
            return False
        host, _, port_s = resource.address.rpartition(":")
        try:
            port = int(port_s)
        except ValueError:
            return False
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    # —— 电源与生命周期（M2/M3 实现；写操作由单写者队列串行调用）——
    def power_off(self, rid: str) -> None:
        raise CapabilityNotSupported("%s 不支持 power_off" % self.name)

    def power_on(self, rid: str) -> None:
        raise CapabilityNotSupported("%s 不支持 power_on" % self.name)

    def restart(self, rid: str) -> None:
        raise CapabilityNotSupported("%s 不支持 restart" % self.name)

    # —— 快照 / 复位（能力可选）——
    def snapshot(self, rid: str, name: str) -> None:
        raise CapabilityNotSupported("%s 不支持 snapshot" % self.name)

    def revert(self, rid: str, name: Optional[str] = None) -> None:
        raise CapabilityNotSupported("%s 不支持 revert" % self.name)

    # —— 声明式动作（A 档零代码的核心路径）——
    def run_action(self, resource: Resource, action: ActionSpec,
                   executor: Optional[Executor] = None,
                   params: Optional[dict] = None) -> Tuple[int, str]:
        raise CapabilityNotSupported(
            "%s provider 不支持声明式动作" % self.name)

    # —— 日志：后端固定命令模板 + 可选钩子链 ——
    def _log_remote_script(self, resource: Resource,
                           source: LogSourceSpec) -> str:
        """按 backend 生成只读远程命令片段；路径/容器名来自 profile，前端不可改。"""
        # target 走占位符渲染，取不到字段时 fail-close，杜绝前端塞路径。
        target = render_args([source.target], resource)[0]
        tail = int(source.tail_lines)
        if source.backend == "file":
            return "tail -n %d %s" % (tail, target)
        if source.backend == "docker":
            return "docker logs --tail %d %s 2>&1" % (tail, target)
        if source.backend == "outfiles":
            return "ls -lh %s" % target
        raise CapabilityNotSupported(
            "未知日志 backend: %r" % source.backend)

    def build_log_command(self, resource: Resource,
                          source: LogSourceSpec) -> List[str]:
        """生成单源完整远程 argv。

        基类仅能用 config 里的 user 拼裸 ssh（无 port/key），作为未持有规范化
        transport 的兜底；ShellProvider 覆写 wrap_log_script 复用规范化 SshTransport，
        确保远端日志的端口/密钥与动作执行一致。
        """
        remote = self._log_remote_script(resource, source)
        return self.wrap_log_script(resource, remote)

    def wrap_log_script(self, resource: Resource,
                        remote_script: str) -> List[str]:
        """把一次采集多源的整段 shell 脚本包进远程执行 argv（基类兜底裸 ssh）。"""
        host = resource.render_value("ip")
        return ["ssh",
                "%s@%s" % (self.config.get("user", "root"), host),
                remote_script]

    def log_env(self) -> Dict[str, str]:
        """日志采集远程命令需要的额外环境变量；默认无，docker 通道覆写注入 DOCKER_HOST。"""
        return {}

    def read_log_source(self, resource: Resource, source: LogSourceSpec,
                        raw_lines: List[str]) -> List[str]:
        """采集引擎拿到原始行后调用；处理规则在 profile 声明，默认原样返回。"""
        process = resolve_processors(source.processors)
        return process(raw_lines)
