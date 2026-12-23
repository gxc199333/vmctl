"""内置能力动作目录：把 provider 的类型化能力（电源 / 快照）暴露为引擎可分派的动作。

与 profile 声明式动作互补：常规运维走 ActionSpec（provider + 参数模板渲染成具体命令
argv），而关机/开机/重启/建快照/回滚这类**类型化 provider 能力**没有 argv 模板——
它们对应 BaseProvider 的 power_off/power_on/restart/snapshot/revert 方法，且快照带有
自动命名、自动选最新基线、按保留份数清理等逻辑，无法用静态模板表达。

这些动作不进 profile、不进 ActionSpec，由本模块集中登记（vm.* 命名空间），引擎按资源
挂载的 provider 是否 supports() 对应能力来选路；前端经 /api/config 的 builtin_actions
自描述渲染，内核之外没有任何场景字面量。
"""
from dataclasses import dataclass
from typing import Dict, List, Optional

from .model import Resource, ResourceKind
from .providers.base import (CAP_POWER, CAP_SNAPSHOT, CAP_STATE, BaseProvider)

# 内置动作统一命名空间前缀，避免与 profile 自定义动作重名。
BUILTIN_PREFIX = "vm."

# 旧 vmctl 用幂等动词；这里沿用同一套 step 名，事件流语义与老控制台一致。
POWER_OFF = "vm.power-off"
POWER_ON = "vm.power-on"
RESTART = "vm.restart"
SNAPSHOT = "vm.snapshot"
REVERT = "vm.revert"
# 纯回滚：旧 vmctl do_revert 的语义，要求关机态、只回滚不触碰电源，
# 供显式三阶段复位工作流（关机 → 回滚 → 开机）使用；REVERT 保留一体机语义。
ROLLBACK = "vm.rollback"
# 存在性/电源状态 + address 端口冒烟验证；关机是预期状态，运行中才探测业务端口。
VERIFY = "vm.verify"


@dataclass(frozen=True)
class CapabilityAction:
    """一个内置能力动作的静态声明（不可变、无运行期状态）。"""

    name: str
    label: str
    capability: str          # 对应 BaseProvider.supports() 的能力名
    dangerous: bool          # 危险写操作，前端弹确认；只读动作不占写槽（当前均为写）
    readonly: bool = False
    kinds: Optional[tuple] = None  # 适用资源类型；None＝不限制
    description: str = ""

    def accepts(self, resource: Resource) -> bool:
        return self.kinds is None or resource.kind in self.kinds


# 目录顺序即前端按钮顺序。
_BUILTIN_ACTIONS = (
    CapabilityAction(
        POWER_ON, "开机", CAP_POWER, dangerous=False,
        kinds=(ResourceKind.VM,), description="经 hypervisor 启动虚拟机"),
    CapabilityAction(
        POWER_OFF, "关机", CAP_POWER, dangerous=True,
        kinds=(ResourceKind.VM,), description="经 hypervisor 关闭虚拟机"),
    CapabilityAction(
        RESTART, "重启", CAP_POWER, dangerous=True,
        kinds=(ResourceKind.VM,), description="经 hypervisor 重启虚拟机"),
    CapabilityAction(
        SNAPSHOT, "新建快照", CAP_SNAPSHOT, dangerous=True,
        kinds=(ResourceKind.VM,),
        description="按需关机创建 base-<时间戳> 快照，并恢复操作前的开关机状态"),
    CapabilityAction(
        REVERT, "回滚快照", CAP_SNAPSHOT, dangerous=True,
        kinds=(ResourceKind.VM,),
        description="按需回滚最新 base-* 基线，恢复原电源状态并自动验证；"
                    "仅开机时探测业务端口"),
    CapabilityAction(
        ROLLBACK, "回滚（不开关机）", CAP_SNAPSHOT, dangerous=True,
        kinds=(ResourceKind.VM,),
        description="要求资源已关机，直接回滚到最新 base-* 基线快照，不改变电源状态"),
    CapabilityAction(
        VERIFY, "状态验证", CAP_STATE, dangerous=False, readonly=True,
        kinds=(ResourceKind.VM,),
        description="关机视为验证通过；运行中等待探测 address 中的 host:port 可达，"
                    "未配置合法 host:port 时仅确认运行状态；域不存在、状态未知或异常时失败"),
)

_BY_NAME = {a.name: a for a in _BUILTIN_ACTIONS}


def is_builtin_action(name: str) -> bool:
    return name in _BY_NAME


def get_builtin_action(name: str) -> CapabilityAction:
    return _BY_NAME[name]


def builtin_action_names() -> List[str]:
    return [a.name for a in _BUILTIN_ACTIONS]


def all_builtin_actions() -> List[CapabilityAction]:
    return list(_BUILTIN_ACTIONS)


def provider_supports_action(provider: BaseProvider,
                             name: str,
                             resource: Resource) -> bool:
    """资源上的该内置动作是否可执行：类型匹配且挂载的 provider 声明了对应能力。"""
    spec = _BY_NAME.get(name)
    if spec is None or not spec.accepts(resource):
        return False
    return bool(provider.supports(spec.capability))


# 不在资源操作菜单展示，但仍可被既有工作流引用和执行。
_UI_HIDDEN_ACTIONS = {ROLLBACK}


def describe_for_config() -> List[dict]:
    """供 /api/config 自描述下发；前端据此渲染按钮与确认文案，不内置场景词汇。"""
    return [
        {
            "name": a.name,
            "label": a.label,
            "capability": a.capability,
            "kinds": [k.value for k in a.kinds] if a.kinds else [],
            "dangerous": a.dangerous,
            "readonly": a.readonly,
            "description": a.description,
        }
        for a in _BUILTIN_ACTIONS if a.name not in _UI_HIDDEN_ACTIONS
    ]


# provider type -> 该类型驱动声明的、与内置 vm.* 相关的能力集（电源/快照）。
# server/演示层不装配真实 provider 实例，仅凭 profile 静态推导资源有哪些内置动作可渲染，
# 避免在无 libvirt/SSH 客户端的机器上 import 具体驱动。
# docker 驱动有状态查询与容器生命周期电源（start/stop/restart），不实现 VM 式 commit 快照：
# 容器没有基线/回滚语义，其"复位"走 profile 动作或 compose 重建，故不声明 CAP_SNAPSHOT。
# 内置动作 kinds 仍限定 vm，容器资源本就不会出现 vm.* 按钮。
TYPE_CAPABILITIES = {
    "kvm": frozenset({CAP_STATE, CAP_POWER, CAP_SNAPSHOT}),
    "shell": frozenset({CAP_STATE}),
    "docker": frozenset({CAP_STATE, CAP_POWER}),
}


def provider_builtin_capabilities(config: dict) -> frozenset:
    """shell 仅在远端模式提供 TCP 状态观测；本机模式不声明 state。"""
    ptype = config.get("type", "")
    if ptype == "shell" and not str(config.get("host") or "").strip():
        return frozenset()
    return TYPE_CAPABILITIES.get(ptype, frozenset())


def resource_capabilities(profile) -> Dict[str, List[str]]:
    """按 profile 的 provider type 与资源挂载关系，推导每个资源可用的内置动作名。"""
    result: Dict[str, List[str]] = {}
    for rid, resource in profile.resources.items():
        enabled: List[str] = []
        for action in _BUILTIN_ACTIONS:
            if not action.accepts(resource):
                continue
            available = any(
                action.capability in provider_builtin_capabilities(
                    profile.providers.get(pname, {}))
                for pname in resource.providers)
            if available:
                enabled.append(action.name)
        result[rid] = enabled
    return result
