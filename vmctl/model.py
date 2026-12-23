"""统一资源模型与声明式动作 / 日志源 / 工作流的数据结构。

前端、任务队列、审计只依赖这里的抽象，不感知 libvirt / docker / ssh 的具体差异。
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class ResourceKind(str, Enum):
    VM = "vm"                  # libvirt 域
    CONTAINER = "container"    # Docker 容器
    NODE = "node"              # 通用主机（SSH 节点或 vmctl 本机 shell）


class PowerState(str, Enum):
    RUNNING = "running"
    STOPPED = "shut off"
    PAUSED = "paused"
    CRASHED = "crashed"
    UNKNOWN = "unknown"


class ProfileError(ValueError):
    """profile 配置非法。启动加载阶段即抛出，不拖到运行期才失败。"""


@dataclass
class Resource:
    """归一化后的资源。extra 存放类型特有字段（domain/container/ssh 等）。

    一个资源可同时挂多个 provider（如一台 vm 既由 libvirt 管电源/快照，又经 ssh 跑
    运维脚本）。providers 为完整通道列表，provider 为首元素的兼容别名（展示、占位符
    与单通道旧代码继续可用）。
    """

    id: str
    kind: ResourceKind
    provider: str
    groups: List[str] = field(default_factory=list)
    address: str = ""                 # ip:port，用于展示与冒烟
    protected: bool = False           # 批量操作自动排除
    state: PowerState = PowerState.UNKNOWN
    extra: Dict[str, Any] = field(default_factory=dict)
    # 该资源挂载的全部 provider 名；由解析层从 provider（字符串或列表）归一化填充。
    providers: List[str] = field(default_factory=list)

    # 占位符允许暴露给模板渲染的内置字段（白名单），其余只从 extra 取标量。
    _BUILTIN_FIELDS = ("id", "address", "provider")

    def __post_init__(self) -> None:
        # 兼容仅传 provider 单字符串的旧调用方（含全部既有单测）：补齐 providers 列表。
        if not self.providers:
            self.providers = [self.provider] if self.provider else []

    def supports_provider(self, name: str) -> bool:
        """该资源是否挂在指定 provider 通道上。"""
        return name in self.providers

    def render_value(self, key: str) -> str:
        """占位符取值，fail-close：取不到或取到复合字段直接报错。"""
        if key in self._BUILTIN_FIELDS:
            return str(getattr(self, key))
        if key in self.extra:
            value = self.extra[key]
            if isinstance(value, (dict, list)):
                raise ProfileError(
                    "资源 %s 的占位符 %r 不能引用复合字段" % (self.id, key))
            return str(value)
        raise ProfileError(
            "资源 %s 缺少占位符字段 %r" % (self.id, key))


@dataclass(frozen=True)
class ActionSpec:
    """声明式动作（替代旧代码写死的 EXEC_ACTIONS / EXEC_DIRS）。

    args 中的 {{field}} 取目标资源自身字段，{{params.xxx}} 取运行期参数
    （来自工作流/单动作页的表单），均在白名单内安全渲染。执行方式由选中的 provider
    决定。readonly 动作不占单写者槽。params 仅含 source=static 的表单参数。
    """

    name: str
    label: str
    kinds: List[ResourceKind]
    args: List[str] = field(default_factory=list)
    script: Optional[str] = None          # shell 通道的部署脚本（profile scripts/）
    remote_dir: Optional[str] = None
    sync_dirs: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    readonly: bool = False
    params: List["StepParam"] = field(default_factory=list)
    # 该动作需要的执行通道（provider 名白名单）。空列表＝不限制通道（沿用旧行为）；
    # 非空时仅当资源挂载的 providers 与之有交集，动作才适用（前端下拉据此过滤、工作流
    # 据此跳过无对应通道的资源），从根源避免把 ssh 动作派给只有 libvirt 的 windows 节点。
    providers: List[str] = field(default_factory=list)
    # 以下白名单之间取 AND，各列表内部取 OR；空列表＝该维度不限制。
    # resources 精确限定资源 ID；exclude_resources 优先级最高，用于组内例外。
    groups: List[str] = field(default_factory=list)
    resources: List[str] = field(default_factory=list)
    exclude_resources: List[str] = field(default_factory=list)

    def accepts(self, kind: ResourceKind) -> bool:
        return not self.kinds or kind in self.kinds

    def supports_resource(self, resource: "Resource") -> bool:
        """资源是否满足类型、分组、ID、排除项和执行通道白名单。"""
        if resource.id in self.exclude_resources:
            return False
        if not self.accepts(resource.kind):
            return False
        if self.groups and not any(g in self.groups for g in resource.groups):
            return False
        if self.resources and resource.id not in self.resources:
            return False
        if not self.providers:
            return True
        return any(resource.supports_provider(name) for name in self.providers)

    def unsupported_message(self, resource: "Resource") -> str:
        """说明资源未通过白名单的原因；通道不匹配时列出所需与实际通道。"""
        message = ("资源 %s 不在动作 %s 的适用范围（类型/分组/资源/通道）内"
                   % (resource.id, self.name))
        if self.providers and not any(
                resource.supports_provider(name) for name in self.providers):
            message += "；动作需要通道 %s，资源当前通道为 %s" % (
                "/".join(self.providers),
                "/".join(resource.providers) or "无")
        return message


@dataclass(frozen=True)
class LogTargetSpec:
    """日志视图中的一个节点选择器。

    groups 与 resources 在选择器内取并集，exclude_resources 从本次选择中排除；
    sources 只决定该选择器命中的节点采集哪些全局日志源。
    """

    groups: List[str] = field(default_factory=list)
    resources: List[str] = field(default_factory=list)
    exclude_resources: List[str] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class LogViewSpec:
    """一个独立日志页签，可组合多个资源组、显式节点及各自的日志源。"""

    label: str
    targets: List[LogTargetSpec] = field(default_factory=list)


@dataclass(frozen=True)
class LogSourceSpec:
    """全局声明的日志源（替代旧代码写死的 IO_SOURCES / EXEC_SOURCES）。

    backend 决定后端固定生成的远程命令（file/docker/outfiles），前端不能传路径。
    processors 为可选处理规则列表，默认空列表＝原样返回，不做任何场景化解码。
    """

    key: str
    label: str
    backend: str                          # file | docker | outfiles
    target: str = ""                      # docker: 容器名；file/outfiles: 路径
    tail_lines: int = 200
    processors: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Event:
    """跨驱动统一事件（沿用旧 vmctl --json 的 step/vm/state/msg/ts 结构）。

    `resource` 取代旧键名 `vm` 以适配容器/主机，但序列化时仍输出 `vm` 键，
    保证现有前端与 events.jsonl 解析零改动。非 JSON 文本用 state="raw" 透传。
    """

    step: str
    resource: str
    state: str                 # ok | fail | info | warn | raw
    msg: str = ""
    ts: str = ""
    cmd: str = ""
    ms: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ts": self.ts, "cmd": self.cmd, "step": self.step,
            "vm": self.resource, "state": self.state, "msg": self.msg,
        }
        if self.ms is not None:
            out["ms"] = self.ms
        return out


@dataclass(frozen=True)
class StepParam:
    """步骤/动作的统一表单参数。

    用 source 区分三类用途：
      - source="group"：组选择器（仅工作流 target_type=group 步可用）。可选项由 profile 在
        options 里显式给出组名白名单，运行期下拉选组来重定目标，避免为每个组各写一个步骤；
        选中即把本步目标切换为该组，必选其一（无空白项）。属编排控件，不透传给脚本，也不与
        source=resource 同存。name 可省略，由解析层按 `<target>_group` 派生。
      - source="resource"：资源选择器（仅工作流 target_type=group 步可用）。可选项运行期由
        目标候选资源派生，不写死在 profile；选中则把作用范围收窄为该单个资源，留空作用整组。
        name 可省略，由解析层按 `<target>_target` 派生。
      - source="static"：透传给后台脚本的值参数。ptype=select 时 options 为静态候选；
        ptype=text 时为自由输入，提示语并入 label 文案。运行期以 {{params.<name>}} 占位
        渲染进 action.args，必须显式声明 name。required 表示不允许留空。
    """

    name: str
    label: str
    ptype: str = "select"                 # text | select
    source: str = "static"                # static | resource | group
    options: List[str] = field(default_factory=list)
    default: str = ""
    required: bool = False


@dataclass(frozen=True)
class WorkflowStep:
    """工作流中的一步。

    target 配合 target_type 显式表达目标：
      - target_type="group"：target 为默认组名，作用整组，可配 only_kinds / only_fields 过滤；
      - target_type="resource"：target 为单个资源 id，不支持这两类过滤。
    params 为统一参数列表：group 项运行期重定目标组，resource 项收窄到单资源，static 项透传脚本参数。
    optional_key 允许多个可选步骤共用同一个 argv 开关（如同一 --win 同时控制复位与验证）；
    label 仅覆盖工作流步骤的显示名，不参与动作分发。
    """

    action: str
    # group：target 是组名；resource：target 是单个资源 id。
    target_type: str
    target: str
    only_kinds: List[ResourceKind] = field(default_factory=list)
    # 可选步骤：默认跳过，仅当任务以 switch_key 提交布尔开关时才执行；
    # switch_key 默认是动作名，显式 optional_key 可让多个步骤共用一个开关。
    optional: bool = False
    params: List[StepParam] = field(default_factory=list)
    optional_key: str = ""
    # 资源字段精确匹配过滤，如 {"os": "windows"}；键可为内置字段或资源 extra 字段。
    only_fields: Dict[str, str] = field(default_factory=dict)
    label: str = ""

    @property
    def switch_key(self) -> str:
        return self.optional_key or self.action


@dataclass(frozen=True)
class WorkflowSpec:
    """多步有序编排（替代 round-reset 专用硬编码分支）。"""

    name: str
    label: str
    steps: List[WorkflowStep]
    # 工作流顶部统一渲染的公共参数；步骤通过同名 params 项继承显示定义，
    # 并各自声明 source=group/resource/static，引擎仍按原步骤语义取值。
    common_params: List[StepParam] = field(default_factory=list)
