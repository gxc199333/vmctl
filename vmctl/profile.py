"""profile 加载与启动期校验（方案 §5.6）。

未知 provider 类型、悬空 group、非法日志处理规则、动作引用缺失字段等问题在启动时
一次性报错，而不是运行到一半才失败。纯 json 标准库，不引 YAML（离线零依赖）。
"""
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .capabilities import is_builtin_action
from .log_processors import parse_processors
from .logs import DEFAULT_TAIL, INTERVAL_RANGE, KEEP_RANGE, TAIL_RANGE
from .model import (ActionSpec, LogSourceSpec, LogTargetSpec, LogViewSpec,
                    ProfileError, Resource, ResourceKind, StepParam,
                    WorkflowSpec, WorkflowStep)
from .providers import known_provider_types

PROFILE_VERSION = 1
VALID_KINDS = {k.value for k in ResourceKind}
VALID_BACKENDS = {"file", "docker", "outfiles"}
VALID_PARAM_TYPES = {"text", "select"}
VALID_PARAM_SOURCES = {"static", "resource", "group"}
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 安全卫生：主 profile 文件禁止出现明文凭据字段，密码须走独立 600 文件/环境变量。
_FORBIDDEN_SECRET_KEYS = {"password", "passwd", "secret", "token"}


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ProfileError(msg)


class Profile:
    def __init__(self, raw: Dict[str, Any], base_dir: "str | Path | None" = None):
        self.raw = raw
        self.base_dir = Path(base_dir).resolve() if base_dir else None
        self.console: Dict[str, Any] = {}
        # 日志落盘配置：默认开启、目录 data/logs；可被 console.log_persist=false 关闭。
        self.log_dir: str = "data/logs"
        self.log_persist: bool = True
        self.providers: Dict[str, dict] = {}
        self.resources: Dict[str, Resource] = {}
        self.groups: Dict[str, List[str]] = {}
        self.actions: Dict[str, ActionSpec] = {}
        self.workflows: Dict[str, WorkflowSpec] = {}
        self.log_sources: Dict[str, LogSourceSpec] = {}
        self.log_views: Dict[str, LogViewSpec] = {}
        self.log_defaults: Dict[str, int] = {}
        self._parse()
        self._validate_references()

    @classmethod
    def load(cls, path: "str | Path") -> "Profile":
        profile_path = Path(path).resolve()
        with open(profile_path, "r", encoding="utf-8") as fh:
            return cls(json.load(fh), base_dir=profile_path.parent)

    def _parse(self) -> None:
        _require(isinstance(self.raw, dict), "profile 顶层必须是 JSON 对象")
        _require(self.raw.get("version") == PROFILE_VERSION,
                 "缺少 version: %d" % PROFILE_VERSION)

        self.console = dict(self.raw.get("console", {}))
        self.log_dir = str(self.console.get("log_dir", "data/logs")).strip()
        _require(bool(self.log_dir), "console.log_dir 不能为空")
        if "log_persist" in self.console:
            _require(isinstance(self.console["log_persist"], bool),
                     "console.log_persist 必须是布尔值 true/false")
            self.log_persist = self.console["log_persist"]
        self.providers = self.raw.get("providers", {})
        _require(isinstance(self.providers, dict) and self.providers,
                 "providers 不能为空")
        known_types = set(known_provider_types())
        for pname, pconf in self.providers.items():
            _require(isinstance(pconf, dict), "provider %s 配置须为对象" % pname)
            if pconf.get("type") == "ssh":
                raise ProfileError(
                    "provider %s 的 type=ssh 已合并到 shell；请改为 shell，"
                    "host 省略表示本机，host 可填固定地址或 {{ip}} 等资源模板"
                    % pname)
            # 注册类型已就绪时强校验；所有 provider 均只消费 profile 静态资源，无外部清单。
            if known_types and pconf.get("type") not in known_types:
                raise ProfileError(
                    "provider %s 类型 %r 未注册（已知: %s）"
                    % (pname, pconf.get("type"), ", ".join(known_types)))
            self._check_no_inline_secret(pname, pconf)
            local_root = pconf.get("local_root")
            if isinstance(local_root, str) and local_root.strip():
                root = Path(local_root).expanduser()
                if not root.is_absolute() and self.base_dir is not None:
                    root = self.base_dir / root
                pconf["local_root"] = str(root.resolve())

        self.groups = self.raw.get("groups", {})
        _require(isinstance(self.groups, dict), "groups 须为对象")
        # 顶层 groups 是成员关系的唯一声明；资源上的 groups 仅为旧配置兼容字段，
        # 不参与成员关系，避免同一归属在两处维护。
        resource_groups: Dict[str, List[str]] = {}
        for group, members in self.groups.items():
            _require(isinstance(members, list),
                     "分组 %s 的成员须为列表" % group)
            for rid in members:
                _require(isinstance(rid, str) and rid,
                         "分组 %s 含非法资源 ID: %r" % (group, rid))
                groups_for_resource = resource_groups.setdefault(rid, [])
                if group not in groups_for_resource:
                    groups_for_resource.append(group)

        for rid, item in self.raw.get("resources", {}).items():
            self._require_no_secret("resources.%s" % rid, item)
            kind = item.get("kind")
            _require(kind in VALID_KINDS,
                     "资源 %s 的 kind 非法: %r" % (rid, kind))
            # provider 支持字符串（单通道，向后兼容）或字符串列表（多通道）。
            raw_provider = item.get("provider", "")
            if isinstance(raw_provider, str):
                provider_list = [raw_provider] if raw_provider else []
            elif isinstance(raw_provider, list) and raw_provider:
                provider_list = [str(p) for p in raw_provider]
            else:
                provider_list = []
                _require(False, "资源 %s 的 provider 须为非空字符串或列表" % rid)
            _require(len(provider_list) == len(set(provider_list)),
                     "资源 %s 的 provider 列表存在重复项" % rid)
            self.resources[rid] = Resource(
                id=rid,
                kind=ResourceKind(kind),
                provider=provider_list[0],
                providers=provider_list,
                groups=resource_groups.get(rid, []),
                address=item.get("address", ""),
                protected=bool(item.get("protected", False)),
                extra={k: v for k, v in item.items()
                       if k not in ("kind", "provider", "groups",
                                    "address", "protected")},
            )

        for name, item in self.raw.get("actions", {}).items():
            self.actions[name] = self._parse_action(name, item)

        self._parse_workflows()
        self._parse_log_sources()

    def _parse_action(self, name: str, item: dict) -> ActionSpec:
        run = item.get("run", {})
        kinds = item.get("kinds", [])
        _require(all(k in VALID_KINDS for k in kinds),
                 "动作 %s 的 kinds 含非法值" % name)
        raw_groups = item.get("groups", [])
        _require(isinstance(raw_groups, list) and
                 all(isinstance(g, str) and g for g in raw_groups),
                 "动作 %s 的 groups 须为非空字符串列表" % name)
        action_groups = list(raw_groups)
        _require(len(action_groups) == len(set(action_groups)),
                 "动作 %s 的 groups 列表存在重复项" % name)
        action_resources: Dict[str, List[str]] = {}
        for field_name in ("resources", "exclude_resources"):
            values = item.get(field_name, [])
            _require(isinstance(values, list) and
                     all(isinstance(rid, str) and rid for rid in values),
                     "动作 %s 的 %s 须为非空字符串列表" % (name, field_name))
            _require(len(values) == len(set(values)),
                     "动作 %s 的 %s 列表存在重复项" % (name, field_name))
            action_resources[field_name] = list(values)
        _require("transport" not in run,
                 "动作 %s 的 run.transport 已移除，请用 run.providers "
                 "声明执行 provider" % name)
        # providers 为可选执行通道白名单；缺省为空＝不限制（沿用旧行为）。
        action_providers = [str(p) for p in run.get("providers", [])]
        _require(len(action_providers) == len(set(action_providers)),
                 "动作 %s 的 providers 列表存在重复项" % name)
        sync_dirs = [str(d) for d in run.get("sync_dirs", [])]
        _require(all(d.strip() for d in sync_dirs),
                 "动作 %s 的 sync_dirs 含空目录名" % name)
        # 动作参数只能是透传脚本的 static 参数；资源选择器是工作流编排概念。
        params = [self._parse_param("动作 %s" % name, raw, group_name=None,
                                    target_type="resource")
                  for raw in item.get("params", [])]
        for spec in params:
            _require(spec.source == "static",
                     "动作 %s 不允许 source=resource 参数" % name)
        return ActionSpec(
            name=name,
            label=item.get("label", name),
            kinds=[ResourceKind(k) for k in kinds],
            args=list(run.get("args", [])),
            script=run.get("script"),
            remote_dir=run.get("remote_dir"),
            sync_dirs=sync_dirs,
            env=dict(run.get("env", {})),
            readonly=bool(item.get("readonly", False)),
            params=params,
            providers=action_providers,
            groups=action_groups,
            resources=action_resources["resources"],
            exclude_resources=action_resources["exclude_resources"],
        )

    def _parse_param(self, scope: str, raw: Any,
                     group_name: Optional[str],
                     target_type: str = "group") -> StepParam:
        """解析统一参数对象。

        group_name 为 None 表示动作上下文（禁止资源选择器）；工作流 group 步传入组名。
        target_type 为步骤的 target_type，resource 步同样禁止资源选择器。
        """
        _require(isinstance(raw, dict), "%s 的参数项须为对象" % scope)
        ptype = raw.get("type", "select")
        source = raw.get("source", "static")
        _require(ptype in VALID_PARAM_TYPES,
                 "%s 的参数 type 非法: %r（仅 text/select）" % (scope, ptype))
        _require(source in VALID_PARAM_SOURCES,
                 "%s 的参数 source 非法: %r（仅 static/resource/group）"
                 % (scope, source))
        if source in ("resource", "group"):
            _require(ptype == "select",
                     "%s 的 source=%s 参数仅支持 type=select" % (scope, source))
            _require(group_name is not None and target_type == "group",
                     "%s 的 %s 选择器只能用于 target_type=group 的工作流步骤"
                     % (scope, source))
            suffix = "_target" if source == "resource" else "_group"
            name = raw.get("name") or (group_name + suffix)
        else:
            name = raw.get("name", "")
            _require(bool(name) and _PARAM_NAME_RE.match(name),
                     "%s 的 static 参数缺少合法 name（标识符）" % scope)
        options = [str(o) for o in raw.get("options", [])]
        if source == "group":
            # 组选择器：options 是显式组名白名单，必选其一（无空白项）
            _require(options, "%s 的 group 参数 %r 须用 options 列出候选组"
                     % (scope, name))
        if ptype == "select" and source == "static":
            _require(options, "%s 的 select 参数 %r 须声明非空 options"
                     % (scope, name))
        default = str(raw.get("default", ""))
        if source in ("static", "group") and ptype == "select":
            # 未给 default（或为空）时规范化为首项，保证下拉始终有选中值
            if not default:
                default = options[0]
            _require(default in options,
                     "%s 的参数 %r 默认值 %r 不在 options 内"
                     % (scope, name, default))
        elif source == "static" and ptype == "text":
            # text 输入框用 default 预填，强制显式声明，避免页面出现空输入框
            _require(bool(default),
                     "%s 的 text 参数 %r 必须声明非空 default"
                     % (scope, name))
        return StepParam(
            name=name,
            label=raw.get("label", name),
            ptype=ptype,
            source=source,
            options=options,
            default=default,
            required=bool(raw.get("required", False)),
        )

    def _parse_workflows(self) -> None:
        for name, item in self.raw.get("workflows", {}).items():
            steps: List[WorkflowStep] = []
            raw_common = item.get("common_params", [])
            _require(isinstance(raw_common, list),
                     "工作流 %s 的 common_params 须为列表" % name)
            common_raw: Dict[str, dict] = {}
            common_params: List[StepParam] = []
            for raw_param in raw_common:
                common_scope = "工作流 %s 的 common_params" % name
                spec = self._parse_param(common_scope, raw_param, None, "resource")
                _require(spec.name not in common_raw,
                         "工作流 %s 的公共参数重复: %s" % (name, spec.name))
                common_raw[spec.name] = raw_param
                common_params.append(spec)
            used_common = set()
            # 提交 key（可选步开关 + static/resource 参数）默认必须唯一；显式
            # optional_key 的多个可选步允许共用同一个开关（如 --win 同时控制复位与验证）。
            key_owners: Dict[str, List[str]] = {}
            for index, raw_step in enumerate(item.get("steps", []), start=1):
                scope = "工作流 %s 第 %d 步" % (name, index)
                only = raw_step.get("only_kinds", [])
                _require(all(k in VALID_KINDS for k in only),
                         "工作流 %s 的 only_kinds 含非法值" % name)
                raw_fields = raw_step.get("only_fields", {})
                _require(isinstance(raw_fields, dict),
                         "%s 的 only_fields 须为对象" % scope)
                only_fields: Dict[str, str] = {}
                for field_key, expected in raw_fields.items():
                    _require(isinstance(field_key, str) and field_key.strip(),
                             "%s 的 only_fields 含非法字段名 %r"
                             % (scope, field_key))
                    _require(isinstance(expected, str) and expected != "",
                             "%s 的 only_fields.%s 须为非空字符串"
                             % (scope, field_key))
                    only_fields[field_key] = expected
                is_optional = bool(raw_step.get("optional", False))
                optional_key = raw_step.get("optional_key", "")
                if optional_key:
                    _require(is_optional,
                             "%s 的 optional_key 仅可用于 optional: true 的步骤"
                             % scope)
                    _require(isinstance(optional_key, str)
                             and _PARAM_NAME_RE.match(optional_key),
                             "%s 的 optional_key %r 不是合法标识符"
                             % (scope, optional_key))
                label = raw_step.get("label", "")
                _require(isinstance(label, str),
                         "%s 的 label 须为字符串" % scope)
                target = raw_step.get("target")
                _require(bool(target) and isinstance(target, str),
                         "%s 缺少 target" % scope)
                target_type = raw_step.get("target_type")
                _require(target_type in ("group", "resource"),
                         "%s 的 target_type 必须是 group 或 resource，实际为 %r"
                         % (scope, target_type))
                if target_type == "group":
                    _require(target in self.groups,
                             "%s 目标组不存在: %r" % (scope, target))
                else:
                    _require(target in self.resources,
                             "%s 目标资源不存在: %r" % (scope, target))
                    _require(not only and not only_fields,
                             "%s 的 resource 单资源步骤不支持 only_kinds/only_fields"
                             % scope)
                # 资源/组选择器仅 group 步可用；_parse_param 内做最终强校验。
                group_for_param = target if target_type == "group" else None
                raw_params = raw_step.get("params", [])
                _require(isinstance(raw_params, list),
                         "%s 的 params 须为列表" % scope)
                param_specs = []
                for raw_param in raw_params:
                    # 同名公共参数提供 label/type/options/default，步骤只需保留
                    # name 与 source（组选择器、资源选择器或脚本参数）。
                    if isinstance(raw_param, dict):
                        common_name = raw_param.get("name")
                        if common_name in common_raw:
                            merged = dict(common_raw[common_name])
                            merged.update(raw_param)
                            raw_param = merged
                            used_common.add(common_name)
                    param_specs.append(self._parse_param(
                        scope, raw_param, group_for_param, target_type))
                selector_sources = {p.source for p in param_specs
                                    if p.source in ("group", "resource")}
                _require(not {"group", "resource"} <= selector_sources,
                         "%s 的组选择器与资源选择器不能同存" % scope)
                for spec in param_specs:
                    if spec.source == "group":
                        unknown = [g for g in spec.options
                                   if g not in self.groups]
                        _require(not unknown,
                                 "%s 的 group 参数 %r 含不存在的组: %r"
                                 % (scope, spec.name, unknown))
                        _require(target in spec.options,
                                 "%s 默认 target %r 不在组选择器候选 %r 内"
                                 % (scope, target, spec.options))
                for spec in param_specs:
                    # group 组选择器是工作流级共享输入：允许跨步骤同名（如多个
                    # 阶段共享一个目标级别），引擎各步读同一 argv switch；
                    # static/resource 参数仍要求 key 唯一，避免提交歧义。
                    if spec.source != "group":
                        key_owners.setdefault(spec.name, []).append("param")
                step = WorkflowStep(
                    action=raw_step.get("action", ""),
                    target=target,
                    target_type=target_type,
                    only_kinds=[ResourceKind(k) for k in only],
                    optional=is_optional,
                    params=param_specs,
                    optional_key=optional_key,
                    only_fields=only_fields,
                    label=label,
                )
                steps.append(step)
                if is_optional:
                    owner = "shared" if optional_key else "action"
                    key_owners.setdefault(step.switch_key, []).append(owner)
            dup = set()
            for key, owners in key_owners.items():
                if len(owners) > 1 and not all(o == "shared" for o in owners):
                    dup.add(key)
            _require(not dup,
                     "工作流 %s 的步骤开关 key 重复，提交无法区分: %r"
                     % (name, sorted(dup)))
            unused_common = sorted(set(common_raw) - used_common)
            _require(not unused_common,
                     "工作流 %s 的公共参数未被任何步骤引用: %r"
                     % (name, unused_common))
            self.workflows[name] = WorkflowSpec(
                name=name, label=item.get("label", name), steps=steps,
                common_params=common_params)

    def _parse_log_sources(self) -> None:
        block = self.raw.get("log_sources", {})
        _require(isinstance(block, dict), "log_sources 须为对象")
        raw_defaults = block.get("defaults", {})
        _require(isinstance(raw_defaults, dict),
                 "log_sources.defaults 须为对象")
        # 轮询/缓冲参数只接受声明范围内的整数；越界或非整数启动期即 fail-close，
        # 不再像旧版那样被静默忽略。interval/keep_lines 为视图级轮询参数，tail_lines
        # 同时作为各源缺省值。
        self.log_defaults: Dict[str, int] = {}
        if "interval" in raw_defaults:
            self.log_defaults["interval"] = self._log_int(
                "log_sources.defaults.interval", raw_defaults["interval"],
                INTERVAL_RANGE)
        if "keep_lines" in raw_defaults:
            self.log_defaults["keep_lines"] = self._log_int(
                "log_sources.defaults.keep_lines", raw_defaults["keep_lines"],
                KEEP_RANGE)
        if "tail_lines" in raw_defaults:
            self.log_defaults["tail_lines"] = self._log_int(
                "log_sources.defaults.tail_lines", raw_defaults["tail_lines"],
                TAIL_RANGE)
        default_tail = self.log_defaults.get("tail_lines", DEFAULT_TAIL)
        _require("by_group" not in block,
                 "log_sources.by_group 已移除；请改用全局 sources 和独立 views")

        raw_sources = block.get("sources", {})
        _require(isinstance(raw_sources, dict),
                 "log_sources.sources 须为对象")
        for key, item in raw_sources.items():
            context = "日志源 %s" % key
            _require(isinstance(item, dict), "%s 的定义须为对象" % context)
            _require("hooks" not in item,
                     "%s.hooks 已改名为 processors，且每条规则须为对象" % context)
            backend = item.get("type", "")
            _require(backend in VALID_BACKENDS,
                     "%s 的 type 非法: %r" % (context, backend))
            processors = parse_processors(item.get("processors", []), context)
            tail_val = item.get("tail_lines", default_tail)
            tail_lines = self._log_int(
                "%s 的 tail_lines" % context, tail_val, TAIL_RANGE)
            self.log_sources[key] = LogSourceSpec(
                key=key,
                label=item.get("label", key),
                backend=backend,
                target=item.get("target", item.get("path", "")),
                tail_lines=tail_lines,
                processors=processors,
            )

        raw_views = block.get("views", {})
        _require(isinstance(raw_views, dict), "log_sources.views 须为对象")
        for name, item in raw_views.items():
            context = "日志视图 %s" % name
            _require(isinstance(item, dict), "%s 须为对象" % context)
            raw_targets = item.get("targets")
            _require(isinstance(raw_targets, list) and raw_targets,
                     "%s.targets 须为非空列表" % context)
            targets: List[LogTargetSpec] = []
            for index, raw_target in enumerate(raw_targets):
                target_context = "%s.targets[%d]" % (context, index)
                _require(isinstance(raw_target, dict),
                         "%s 须为对象" % target_context)
                values: Dict[str, List[str]] = {}
                for field in ("groups", "resources",
                              "exclude_resources", "sources"):
                    raw_values = raw_target.get(field, [])
                    _require(isinstance(raw_values, list)
                             and all(isinstance(value, str) and value
                                     for value in raw_values),
                             "%s.%s 须为非空字符串组成的列表"
                             % (target_context, field))
                    _require(len(raw_values) == len(set(raw_values)),
                             "%s.%s 存在重复项" % (target_context, field))
                    values[field] = list(raw_values)
                _require(values["groups"] or values["resources"],
                         "%s 至少要声明 groups 或 resources" % target_context)
                _require(values["sources"],
                         "%s.sources 不能为空" % target_context)
                targets.append(LogTargetSpec(
                    groups=values["groups"],
                    resources=values["resources"],
                    exclude_resources=values["exclude_resources"],
                    sources=values["sources"],
                ))
            label = item.get("label", name)
            _require(isinstance(label, str) and label,
                     "%s.label 须为非空字符串" % context)
            self.log_views[name] = LogViewSpec(label=label, targets=targets)

    @staticmethod
    def _log_int(scope: str, value: Any,
                 rng: "tuple[int, int]") -> int:
        """日志参数整数范围校验：bool/浮点/非整数/越界一律 ProfileError。"""
        if isinstance(value, bool) or not isinstance(value, int):
            raise ProfileError(
                "%s 必须是整数，实际为 %r" % (scope, value))
        low, high = rng
        if not low <= value <= high:
            raise ProfileError(
                "%s=%d 超出允许范围 [%d, %d]" % (scope, value, low, high))
        return value

    def _validate_references(self) -> None:
        for rid, res in self.resources.items():
            for pname in res.providers:
                _require(pname in self.providers,
                         "资源 %s 指向未知 provider %r" % (rid, pname))
        for aname, action in self.actions.items():
            for gname in action.groups:
                _require(gname in self.groups,
                         "动作 %s 引用未声明的分组 %r" % (aname, gname))
            for rid in action.resources + action.exclude_resources:
                _require(rid in self.resources,
                         "动作 %s 引用不存在的资源 %r" % (aname, rid))
            for pname in action.providers:
                _require(pname in self.providers,
                         "动作 %s 指向未知 provider %r" % (aname, pname))
            # 相对部署脚本与 rsync 同步目录都从 local_root 定位；缺失时启动期 fail-close。
            for pname in (action.providers or self._local_script_provider_names()):
                pconf = self.providers.get(pname, {})
                if pconf.get("type") != "shell":
                    continue
                script = action.script or pconf.get("script") or ""
                relative_script = (
                    isinstance(script, str) and bool(script.strip())
                    and not Path(script).expanduser().is_absolute())
                if action.sync_dirs or relative_script:
                    _require(bool(str(pconf.get("local_root", "")).strip()),
                             "动作 %s 使用相对 script 或 sync_dirs，"
                             "但 provider %s 未配置 local_root"
                             % (aname, pname))
            # 带通道白名单的动作：至少要有一个资源落在这些通道上，否则永远无可执行目标。
            if action.providers:
                reachable = any(action.supports_resource(r)
                               for r in self.resources.values())
                _require(reachable,
                         "动作 %s 的 providers %s 没有任何匹配资源"
                         % (aname, action.providers))
        for group, members in self.groups.items():
            for rid in members:
                _require(rid in self.resources,
                         "分组 %s 引用了不存在的资源 %r" % (group, rid))
        for view_name, view in self.log_views.items():
            for index, target in enumerate(view.targets):
                context = "日志视图 %s.targets[%d]" % (view_name, index)
                for group in target.groups:
                    _require(group in self.groups,
                             "%s 引用未声明的分组 %r" % (context, group))
                for rid in target.resources + target.exclude_resources:
                    _require(rid in self.resources,
                             "%s 引用不存在的资源 %r" % (context, rid))
                for source_key in target.sources:
                    _require(source_key in self.log_sources,
                             "%s 引用未声明的日志源 %r"
                             % (context, source_key))
        for wf in self.workflows.values():
            for step in wf.steps:
                # 步骤动作可以是 profile 声明的动作，也可以是内置能力动作（vm.*）。
                _require(step.action in self.actions
                         or is_builtin_action(step.action),
                         "工作流 %s 引用未知动作 %r" % (wf.name, step.action))
                if step.target_type == "group":
                    _require(step.target in self.groups,
                             "工作流 %s 引用未知组 %r"
                             % (wf.name, step.target))
                else:
                    res = self.resources.get(step.target)
                    _require(res is not None,
                             "工作流 %s 的 target 引用不存在的资源 %r"
                             % (wf.name, step.target))
                    if step.only_kinds:
                        _require(res.kind in set(step.only_kinds),
                                 "工作流 %s 的 target %r 类型不匹配 only_kinds"
                                 % (wf.name, step.target))
                eligible = {r.id for r in self.resolve_step_targets(step)}
                for spec in step.params:
                    if spec.source == "resource" and spec.default:
                        _require(spec.default in eligible,
                                 "工作流 %s 参数 %r 默认值 %r 不在本步可选资源内"
                                 % (wf.name, spec.name, spec.default))

    def _local_script_provider_names(self) -> List[str]:
        """可执行脚本的 shell provider，供未声明白名单的动作检查 local_root。"""
        return [name for name, conf in self.providers.items()
                if conf.get("type") == "shell"]

    # —— 便捷查询 ——
    def resources_of_group(self, group: str) -> List[Resource]:
        return [self.resources[rid] for rid in self.groups.get(group, [])]

    def resolve_log_targets(
            self, view: LogViewSpec
    ) -> List[Tuple[Resource, List[LogSourceSpec]]]:
        """按视图展开节点，并合并同一节点被多个选择器命中的日志源。

        节点顺序为选择器首次出现顺序；源顺序为各选择器 sources 的声明顺序，
        同一 source key 在同一节点上只出现一次。exclude_resources 仅作用于
        当前选择器，不会误删其他选择器显式加入的同一节点。
        """
        merged: Dict[str, Dict[str, LogSourceSpec]] = {}
        node_order: List[str] = []
        for selector in view.targets:
            candidates: List[str] = []
            for group in selector.groups:
                candidates.extend(self.groups.get(group, []))
            candidates.extend(selector.resources)
            excluded = set(selector.exclude_resources)
            seen_in_selector = set()
            for rid in candidates:
                if rid in excluded or rid in seen_in_selector:
                    continue
                seen_in_selector.add(rid)
                resource = self.resources.get(rid)
                if resource is None:
                    continue
                if rid not in merged:
                    merged[rid] = {}
                    node_order.append(rid)
                node_sources = merged[rid]
                for key in selector.sources:
                    node_sources.setdefault(key, self.log_sources[key])
        return [(self.resources[rid], list(merged[rid].values()))
                for rid in node_order]

    def resolve_step_targets(self, step: WorkflowStep) -> List[Resource]:
        """把一步展开为候选资源。

        target_type=group：组内成员 + only_kinds / only_fields 过滤；
        target_type=resource：仅返回 target 指向的单个资源。
        only_fields 为资源字段精确匹配；字段缺失或不可渲染的资源不匹配。
        """
        if step.target_type == "resource":
            res = self.resources.get(step.target)
            return [res] if res is not None else []
        members = self.resources_of_group(step.target)
        kind_set = set(step.only_kinds)
        out = []
        for res in members:
            if kind_set and res.kind not in kind_set:
                continue
            matched = True
            for key, expected in step.only_fields.items():
                try:
                    actual = res.render_value(key)
                except ProfileError:
                    matched = False
                    break
                if actual != expected:
                    matched = False
                    break
            if matched:
                out.append(res)
        return out

    @staticmethod
    def _check_no_inline_secret(scope: str, conf: dict) -> None:
        Profile._require_no_secret("providers.%s" % scope, conf)

    @staticmethod
    def _require_no_secret(scope: str, obj: Any) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key.lower() in _FORBIDDEN_SECRET_KEYS and value:
                    raise ProfileError(
                        "%s.%s 不允许内联明文凭据；请改用独立 600 权限文件或环境变量"
                        % (scope, key))
                Profile._require_no_secret("%s.%s" % (scope, key), value)

    def action(self, name: str) -> ActionSpec:
        _require(name in self.actions, "未知动作: %r" % name)
        return self.actions[name]

    def get_resource(self, rid: str) -> Optional[Resource]:
        return self.resources.get(rid)
