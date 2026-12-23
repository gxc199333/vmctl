"""Provider 注册表：按 profile 的 provider type 实例化驱动。

内置 kvm/docker/shell 驱动统一在此注册，内核始终通过 build_provider()
拿实例，不直接 import 驱动模块。
"""
from typing import Callable, Dict, List, Optional, Type

from ..transports import Executor
from .base import BaseProvider, ProviderError

_REGISTRY: Dict[str, Type[BaseProvider]] = {}
# 构造器接受 executor 关键字的驱动；kvm 走自带 virsh runner，不在此列。
_EXECUTOR_TYPES = set()


def register_provider(type_name: str, cls: Type[BaseProvider],
                      executor_injected: bool = False) -> None:
    _REGISTRY[type_name] = cls
    if executor_injected:
        _EXECUTOR_TYPES.add(type_name)


def build_provider(type_name: str, name: str, config: dict,
                   executor: Optional[Executor] = None) -> BaseProvider:
    if type_name not in _REGISTRY:
        raise ProviderError(
            "未知 provider 类型 %r（已注册: %s）"
            % (type_name, ", ".join(sorted(_REGISTRY)) or "无"))
    if executor is not None and type_name in _EXECUTOR_TYPES:
        # 生产装配层注入真实子进程执行器；单测直接构造或不传时保持 None，
        # 驱动内部的空值守卫（同步动作 fail-close）仍由既有测试覆盖。
        return _REGISTRY[type_name](name, config, executor=executor)
    return _REGISTRY[type_name](name, config)


def known_provider_types() -> List[str]:
    return sorted(_REGISTRY)


def _register_builtins() -> None:
    """惰性导入具体驱动，避免内核在无 libvirt 环境因驱动副作用而无法导入。"""
    from .docker import DockerProvider
    from .libvirt import LibvirtProvider
    from .shell import ShellProvider

    register_provider("kvm", LibvirtProvider)
    register_provider("docker", DockerProvider, executor_injected=True)
    register_provider("shell", ShellProvider, executor_injected=True)


_register_builtins()


__all__ = ["BaseProvider", "ProviderError", "register_provider",
           "build_provider", "known_provider_types"]
