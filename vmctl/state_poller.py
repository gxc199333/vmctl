"""真实模式资源状态后台轮询（纯标准库，与 LogPoller 同构的守护线程机制）。

演示模式不需要本模块：DemoEngine 自己产生任务事件。真实驱动模式下 profile 的静态
资源 state 恒为 UNKNOWN，本模块周期性经各 provider 观测真实电源状态，解决总览页
「状态未知」：

  - 选路：每个资源在其挂载的 provider 中，优先选同时具备 power+state 能力的通道
    （libvirt/docker），纯 state 通道（远端 shell TCP 冒烟）仅作兜底，避免对 hypervisor
    直管的 VM 再发一轮远程探活；
  - 复用批量观测：docker 的 list_resources 已用一次 docker ps 回填全部容器状态，
    直接采用，只有 UNKNOWN 时才回退 get_state 单点探测；
  - 变化外推：缓存 {rid: state}，仅在整表变化时经 on_change 回调广播，由上层桥接
    成 SSE 事件；单 provider/单资源异常降级 UNKNOWN，不打死线程。

模块不含任何场景字面量，轮询对象完全由注入的 providers 与其绑定资源决定。
"""
import threading
import time
from typing import Callable, Dict, Optional

from .model import PowerState, Resource
from .providers.base import (BaseProvider, CAP_POWER, CAP_STATE)

DEFAULT_INTERVAL = 10
INTERVAL_RANGE = (3, 300)


def clamp(value, rng):
    """把轮询间隔钳制到允许范围；非法输入回落为下界。"""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = rng[0]
    return max(rng[0], min(rng[1], value))


class StatePoller:
    """周期性观测全部 provider 绑定资源的电源状态，线程安全、可无线程同步驱动。"""

    def __init__(self,
                 providers: Dict[str, BaseProvider],
                 interval: int = DEFAULT_INTERVAL,
                 on_change: Optional[Callable[[Dict], None]] = None,
                 clock: Optional[Callable[[], str]] = None):
        self._providers = dict(providers)
        self.interval = clamp(interval, INTERVAL_RANGE)
        self._on_change = on_change or (lambda payload: None)
        self._clock = clock or (
            lambda: time.strftime("%Y-%m-%dT%H:%M:%S"))
        self._states: Dict[str, str] = {}
        self._provider_ids: Dict[str, set] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # —— 选路 ——
    def _select_provider(self,
                         resource: Resource) -> Optional[BaseProvider]:
        """在资源挂载的通道中选状态观测源：优先 power+state，退化为纯 state。"""
        powered: list = []
        state_only: list = []
        for name in resource.providers:
            provider = self._providers.get(name)
            if provider is None or not provider.supports(CAP_STATE):
                continue
            if provider.supports(CAP_POWER):
                powered.append(provider)
            else:
                state_only.append(provider)
        candidates = powered or state_only
        return candidates[0] if candidates else None

    def _read_state(self, provider: BaseProvider,
                    resource: Resource) -> PowerState:
        # docker list_resources 已批量回填观测状态，直接复用避免逐个 ssh inspect；
        # 静态/未知（libvirt 清单不观测、docker ps 失败）时回退单点 get_state。
        if resource.state != PowerState.UNKNOWN:
            return resource.state
        try:
            return provider.get_state(resource.id)
        except Exception:
            # 驱动约定 get_state 多已内部降级；这里再兜一层，保证单资源失败不扩散。
            return PowerState.UNKNOWN

    # —— 轮询 ——
    def cycle(self) -> Dict[str, str]:
        """跑一轮观测并更新缓存；状态表变化时触发 on_change。同步入口，可直接测试。"""
        observed: Dict[str, str] = {}
        for name, provider in self._providers.items():
            if not provider.supports(CAP_STATE):
                continue
            try:
                resources = provider.list_resources()
            except Exception:
                # 整通道本轮不可用：保留上一轮资源 ID 并显式降级为 unknown，
                # 不能让 ID 从完整状态表中消失，否则 REST 会回落静态状态、SSE 又保留旧值。
                for rid in self._provider_ids.get(name, ()):
                    observed.setdefault(rid, PowerState.UNKNOWN.value)
                continue
            selected_ids = set()
            for resource in resources:
                # 一个资源可能挂多个通道，只由选中的观测源轮一次，避免重复探测。
                if self._select_provider(resource) is not provider:
                    continue
                selected_ids.add(resource.id)
                observed[resource.id] = self._read_state(
                    provider, resource).value
            self._provider_ids[name] = selected_ids
        with self._lock:
            changed = observed != self._states
            self._states = dict(observed)
        if changed:
            self._on_change({"states": observed, "ts": self._clock()})
        return observed

    # —— 生命周期（与 LogPoller 同构：守护线程 + Event 可中断，首轮立即执行）——
    def start(self) -> None:
        with self._lock:
            self._stop.clear()
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop, name="vmctl-state-poller", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.cycle()
            except Exception:
                # 观测异常不能打死后台线程，下一轮继续。
                pass
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def snapshot(self) -> Dict[str, str]:
        """返回 {资源 id: 状态值} 浅拷贝，供 /api/resources 合并展示。"""
        with self._lock:
            return dict(self._states)
