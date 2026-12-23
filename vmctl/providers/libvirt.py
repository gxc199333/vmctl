"""libvirt/KVM 驱动：纯标准库 subprocess 调用宿主机标准 virsh，完全自包含。

设计原则（与 shell/docker 驱动同构）：
- 不 shell 任何项目自带 CLI，不依赖外部 inventory 文件；资源清单只来自 profile 静态声明，
  经 bind_resources() 注入。
- 仅依赖系统自带的 virsh（libvirt-client）。无 libvirt/virsh 的机器仍可导入本模块并跑单测
  （runner 可注入 fake），核心不 import 任何第三方 libvirt 绑定。
- 所有 virsh 动词是固定白名单，domain 名作为独立 argv 元素传入（subprocess 不经 shell），
  杜绝自由文本注入；rc != 0 统一抛 ProviderError，不把堆栈泄漏到前端。
- 能力集只声明 list/state/power/snapshot：脚本动作与日志采集归 shell provider，
  本驱动不实现 CAP_ACTION/CAP_LOGS。"复位"语义由上层工作流用 power_off→revert→power_on 表达。
"""
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from ..model import PowerState, Resource
from .base import (CAP_LIST, CAP_POWER, CAP_SNAPSHOT, CAP_STATE,
                   BaseProvider, CapabilityNotSupported, ProviderError)

# 可注入的子进程执行器：argv -> (returncode, stdout, stderr)。
Runner = Callable[[List[str]], Tuple[int, str, str]]

# virsh domstate 文本 -> 统一电源状态。
_STATE_MAP = {
    "running": PowerState.RUNNING,
    "shut off": PowerState.STOPPED,
    "paused": PowerState.PAUSED,
    "crashed": PowerState.CRASHED,
}

# 允许下发的 virsh 动词白名单；任何不在表内的动词一律拒绝。
_ALLOWED_VERBS = frozenset({
    "domstate", "dominfo", "start", "resume", "shutdown", "destroy", "reboot",
    "snapshot-create-as", "snapshot-revert", "snapshot-list",
    "snapshot-delete",
})


def subprocess_runner(argv: List[str],
                      on_start: Optional[Callable[..., None]] = None
                      ) -> Tuple[int, str, str]:
    """默认子进程执行器：不经 shell，合并文本输出。"""
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if on_start is not None:
        on_start(proc)
    out, err = proc.communicate()
    return proc.returncode, out, err


class LibvirtProvider(BaseProvider):
    """经本地 virsh 管理 libvirt 域；资源静态声明、能力显式声明。"""

    def __init__(self, name: str, config: dict,
                 resources: Optional[List[Resource]] = None,
                 runner: Optional[Runner] = None):
        config = dict(config)
        # 仅声明本驱动真正具备的能力；动作/日志不在此列。
        config["capabilities"] = [CAP_LIST, CAP_STATE, CAP_POWER, CAP_SNAPSHOT]
        super().__init__(name, config)
        self.uri = self.config.get("uri", "qemu:///system")
        self.snapshot_prefix = self.config.get("snapshot_prefix", "base")
        self.snapshot_keep = int(self.config.get("snapshot_keep", 3))
        self.start_timeout = max(
            0.0, float(self.config.get("start_timeout", 60)))
        self.destroy_timeout = max(
            0.0, float(self.config.get("destroy_timeout", 10)))
        configured_shutdown = self.config.get("shutdown_timeout")
        self.shutdown_timeout = (
            None if configured_shutdown is None
            else max(0.0, float(configured_shutdown)))
        self.state_poll_interval = max(
            0.05, float(self.config.get("state_poll_interval", 1.0)))
        self._resources: Dict[str, Resource] = {}
        self._runner: Runner = runner or subprocess_runner
        self._cancel_lock = threading.Lock()
        self._task_thread: Optional[int] = None
        self._task_proc = None
        self._stop_requested = False
        self._power_recovery_depth = 0
        if resources:
            self.bind_resources(resources)

    # —— 静态资源注入（与 shell/docker 同构）——
    def bind_resources(self, resources: List[Resource]) -> None:
        self._resources = {r.id: r for r in resources}

    def list_resources(self) -> List[Resource]:
        return list(self._resources.values())

    def _find(self, rid: str) -> Resource:
        if rid not in self._resources:
            raise CapabilityNotSupported("libvirt 资源不存在: %s" % rid)
        return self._resources[rid]

    def _domain(self, resource: Resource) -> str:
        # domain 来自 profile 资源字段，取不到即 fail-close。
        return resource.render_value("domain")

    # —— 任务级停止：只跟踪 worker 线程中的 virsh，不影响并发状态轮询 ——
    def begin_task(self) -> None:
        with self._cancel_lock:
            self._task_thread = threading.get_ident()
            self._task_proc = None
            self._stop_requested = False
            self._power_recovery_depth = 0

    def end_task(self) -> None:
        ident = threading.get_ident()
        with self._cancel_lock:
            if self._task_thread != ident:
                return
            self._task_thread = None
            self._task_proc = None
            self._stop_requested = False
            self._power_recovery_depth = 0

    def begin_power_recovery(self) -> None:
        """取消后的电源恢复是清理动作，只在当前任务的恢复窗口内放行。"""
        ident = threading.get_ident()
        with self._cancel_lock:
            if self._task_thread == ident:
                self._power_recovery_depth += 1

    def end_power_recovery(self) -> None:
        ident = threading.get_ident()
        with self._cancel_lock:
            if self._task_thread == ident and self._power_recovery_depth > 0:
                self._power_recovery_depth -= 1

    def cancel_current(self) -> None:
        with self._cancel_lock:
            if self._task_thread is None:
                return
            self._stop_requested = True
            proc = self._task_proc
            recovering = self._power_recovery_depth > 0
            if proc is not None and not recovering and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def _check_task_stop(self) -> None:
        ident = threading.get_ident()
        with self._cancel_lock:
            stopped = (self._task_thread == ident
                       and self._stop_requested
                       and self._power_recovery_depth == 0)
        if stopped:
            raise ProviderError("任务已停止，不再执行后续 virsh 命令")

    def _on_task_proc_start(self, proc) -> None:
        ident = threading.get_ident()
        with self._cancel_lock:
            if self._task_thread != ident:
                return
            self._task_proc = proc
            stopped = (self._stop_requested
                       and self._power_recovery_depth == 0)
        if stopped and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _finish_task_proc(self) -> None:
        ident = threading.get_ident()
        with self._cancel_lock:
            if self._task_thread == ident:
                self._task_proc = None

    def _virsh(self, verb: str, domain: str, *extra: str) -> str:
        """执行白名单 virsh 动词，返回 stdout；rc != 0 抛 ProviderError。"""
        if verb not in _ALLOWED_VERBS:
            raise ProviderError("不允许的 virsh 动词: %r" % verb)
        self._check_task_stop()
        # domain 与参数各自作为独立 argv 元素，subprocess 不经 shell，无需拼接转义。
        argv = ["virsh", "-c", self.uri, verb, domain, *extra]
        try:
            if self._runner is subprocess_runner:
                rc, out, err = subprocess_runner(
                    argv, on_start=self._on_task_proc_start)
            else:
                rc, out, err = self._runner(argv)
        finally:
            self._finish_task_proc()
        if rc != 0:
            raise ProviderError(
                "virsh %s %s 失败 (rc=%d): %s"
                % (verb, domain, rc, (err or out).strip()))
        return out

    # —— 只读状态 ——
    def _query_state(self, domain: str) -> PowerState:
        out = self._virsh("domstate", domain)
        return _STATE_MAP.get(out.strip(), PowerState.UNKNOWN)

    def get_state(self, rid: str) -> PowerState:
        resource = self._find(rid)
        domain = self._domain(resource)
        try:
            return self._query_state(domain)
        except ProviderError:
            # virsh 不可达或域不存在时不抛出，降级为 UNKNOWN，由上层决定展示。
            return PowerState.UNKNOWN

    def _wait_for_state(self, domain: str, target: PowerState,
                        timeout: float) -> PowerState:
        """轮询真实域状态；超时返回最后一次观测值，由调用方决定是否报错。"""
        deadline = time.monotonic() + max(0.0, timeout)
        last = PowerState.UNKNOWN
        while True:
            self._check_task_stop()
            try:
                last = self._query_state(domain)
            except ProviderError:
                # 单次 domstate 失败可能是瞬时连接问题；任务取消不能被吞掉。
                self._check_task_stop()
                last = PowerState.UNKNOWN
            if last == target:
                return last
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return last
            time.sleep(min(self.state_poll_interval, remaining))

    # —— 电源生命周期（写操作由单写者队列串行调用）——
    def power_on(self, rid: str) -> None:
        resource = self._find(rid)
        domain = self._domain(resource)
        try:
            self._virsh("start", domain)
        except ProviderError:
            # 幂等：域已运行时 start 会报 already active；暂停态则改用 resume。
            current = self.get_state(rid)
            if current == PowerState.RUNNING:
                return
            if current != PowerState.PAUSED:
                raise
            self._virsh("resume", domain)
        current = self._wait_for_state(
            domain, PowerState.RUNNING, self.start_timeout)
        if current != PowerState.RUNNING:
            raise ProviderError(
                "virsh 已发送启动命令，但域 %s 在 %.0f 秒内未进入 running"
                "（当前 %s）" % (domain, self.start_timeout, current.value))

    def power_off(self, rid: str) -> None:
        # shutdown 仅表示已受理 ACPI 请求；必须等到 shut off 后才能做快照/恢复。
        resource = self._find(rid)
        domain = self._domain(resource)
        timeout = self.shutdown_timeout
        if timeout is None:
            os_name = str(resource.extra.get("os", "")).strip().lower()
            timeout = 45.0 if os_name.startswith("win") else 10.0
        try:
            self._virsh("shutdown", domain)
        except ProviderError:
            # 命令本身失败时不等待完整宽限期；若域恰好已关闭则直接成功。
            if self.get_state(rid) == PowerState.STOPPED:
                return
        else:
            state = self._wait_for_state(
                domain, PowerState.STOPPED, timeout)
            if state == PowerState.STOPPED:
                return
        # 优雅关机失败或超时后强制断电，并同样等待状态落定。
        try:
            self._virsh("destroy", domain)
        except ProviderError:
            if self.get_state(rid) == PowerState.STOPPED:
                return
            raise
        state = self._wait_for_state(
            domain, PowerState.STOPPED, self.destroy_timeout)
        if state != PowerState.STOPPED:
            raise ProviderError(
                "virsh destroy 后域 %s 在 %.0f 秒内仍未进入 shut off"
                "（当前 %s）" % (domain, self.destroy_timeout, state.value))

    def restart(self, rid: str) -> None:
        self._virsh("reboot", self._domain(self._find(rid)))

    # —— 快照 ——
    def snapshot(self, rid: str, name: str) -> None:
        self._virsh("snapshot-create-as", self._domain(self._find(rid)),
                    name)

    def revert(self, rid: str, name: Optional[str] = None) -> None:
        resource = self._find(rid)
        domain = self._domain(resource)
        if not name:
            raise CapabilityNotSupported(
                "revert 需要显式快照名（资源 %s）" % rid)
        self._virsh("snapshot-revert", domain, name)

    def list_snapshots(self, rid: str) -> List[str]:
        """返回域名下的快照名列表（snapshot-list --name，每行一个）。"""
        out = self._virsh("snapshot-list", self._domain(self._find(rid)),
                          "--name")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def delete_snapshot(self, rid: str, name: str) -> None:
        self._virsh("snapshot-delete", self._domain(self._find(rid)), name)
