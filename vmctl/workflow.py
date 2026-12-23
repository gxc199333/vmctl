"""通用工作流引擎（方案 §5.5，替代 round-reset 硬编码分支）。

引擎本身不认识任何具体资源类型或执行通道，只做五件通用的事：
  1. 从任务 argv（`--key value` 形式）解析步骤开关与参数；
  2. 按 WorkflowStep 顺序，把每步展开为目标资源序列：target_type=group 步取组内经
     only_kinds 过滤的资源，target_type=resource 步取单个指定资源；
  3. 对 optional 步骤，仅当以其 switch_key（默认动作名，可由 optional_key 覆盖）
     提交的布尔开关为真时才执行，否则整步跳过；多个步骤可共用一个 optional_key；
     params 中 source=group 的选择器可在运行期把目标重定为候选组之一，source=resource
     的选择器选中具体资源时再把作用范围收窄为该资源；
  4. 收集 source=static 的脚本参数（提交值 > 步骤 default > 动作 default，
     required 缺失即 fail-fast）；
  5. 逐资源调用注入的动作执行回调并透传 static 参数，任一失败即终止，并经统一事件
     契约外推进度。

"一个动作到底怎么跑"由注入的 action_runner 决定（真实 provider 或演示引擎），
引擎与 TaskManager 都不 import 具体驱动，保持内核与资源类型无关。
"""
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from .capabilities import get_builtin_action, is_builtin_action
from .model import Event, Resource, WorkflowSpec, WorkflowStep
from .profile import Profile
from .tasks import TaskManager

# 动作执行回调：(动作名, 目标资源, 任务 dict, static 参数字典) -> 退出码（0 成功，非 0 失败）。
ActionRunner = Callable[[str, Resource, Dict, Dict[str, str]], int]

_TRUE = {"true", "1", "yes", "on"}


def parse_argv_params(argv: List[str]) -> Dict[str, str]:
    """把任务 argv 中的 `--key value` 段解析为字典；裸标志按布尔真处理。"""
    out: Dict[str, str] = {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("--"):
            key = token[2:]
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                out[key] = argv[i + 1]
                i += 2
            else:
                out[key] = "true"
                i += 1
        else:
            i += 1
    return out


def _truthy(value: Optional[str]) -> bool:
    """可选步骤开关归一：裸标志视为真，明确假词视为假，其余按假处理（fail-close 跳过）。"""
    if value is None:
        return False
    return str(value).strip().lower() in _TRUE


class WorkflowEngine:
    """顺序执行一份 WorkflowSpec，过程事件经 TaskManager 广播并落任务历史。"""

    def __init__(self,
                 profile: Profile,
                 manager: TaskManager,
                 action_runner: ActionRunner,
                 clock: Optional[Callable[[], str]] = None,
                 capability_filter: Optional[Callable[[str, Resource], bool]] = None):
        import time as _time
        self.profile = profile
        self.manager = manager
        self.action_runner = action_runner
        # 内置能力动作（vm.*）的通道过滤器：返回该资源是否具备执行通道。
        # profile 动作的通道过滤仍由 ActionSpec.supports_resource 内聚，不需要回调。
        self._capability_filter = capability_filter
        self._clock = clock or (lambda: _time.strftime("%Y-%m-%dT%H:%M:%S"))

    def _emit(self, task: Dict, step: str, resource: str,
              state: str, msg: str) -> None:
        event = Event(step=step, resource=resource, state=state, msg=msg,
                      ts=self._clock(), cmd=task["cmd"]).to_dict()
        self.manager.append_event(task, event)

    def _stopped(self, task: Dict) -> bool:
        if not self.manager.is_cancel_requested(task["id"]):
            return False
        self._emit(task, "workflow-stop", "-", "warn",
                   "任务已停止，不再执行后续资源或步骤")
        return True

    def run(self, wf: WorkflowSpec, task: Dict) -> int:
        if self._stopped(task):
            return 130
        # 可选步骤的开关与各参数都以 `--key value` 形式提交，统一解析为 switches。
        switches = parse_argv_params(task.get("argv", []))
        self._emit(task, "workflow-plan", "-", "info",
                   "工作流 %s 开始，共 %d 步" % (wf.label, len(wf.steps)))

        for index, step in enumerate(wf.steps, start=1):
            if self._stopped(task):
                return 130
            if step.optional and not _truthy(switches.get(step.switch_key)):
                self._emit(task, "workflow-skip", "-", "info",
                           "第 %d 步 %s 为可选步骤且未勾选，跳过"
                           % (index, step.action))
                continue

            # 组选择器：按运行期所选组重定本步目标（仅 group 步，候选已在加载期校验）。
            step = self._apply_group_choice(task, index, step, switches)
            if step is None:
                return 1

            target_label = step.target or "-"
            targets = self.profile.resolve_step_targets(step)

            # 资源选择器：未选择（空/缺省）保持原作用范围；选中则收窄为该单个资源。
            narrowed = False
            for spec in step.params:
                if spec.source != "resource":
                    continue
                chosen = (switches.get(spec.name) or "").strip()
                if not chosen:
                    continue
                matched = [r for r in targets if r.id == chosen]
                if not matched:
                    # 选中资源不在本步可选范围（越权/类型不符）：fail-close，整步跳过。
                    self._emit(task, "workflow-skip", target_label, "warn",
                               "第 %d 步参数 %s 选中的 %r 不在本步可选范围，跳过"
                               % (index, spec.name, chosen))
                    targets = []
                    break
                targets = matched
                narrowed = True
                target_label = chosen

            static_params = self._collect_static(step, switches)
            if static_params is None:
                self._emit(task, "workflow-fail", target_label, "fail",
                           "第 %d 步缺少必填参数，已中止" % index)
                return 1

            # 通道白名单过滤：
            #  - profile 动作声明了 providers 时，资源须挂在对应通道上才执行；
            #  - 内置能力动作（vm.*）经注入的 capability_filter 判定 provider 能力，
            #    且受保护资源不参与批量危险操作。
            # 不匹配（如只有 libvirt 的 windows 节点遇到 ssh 动作）的资源逐条 emit skip
            # 并继续，不中断工作流——这是"无对应通道即跳过"，区别于执行失败的 fail-close。
            step_action = self.profile.actions.get(step.action)
            if is_builtin_action(step.action):
                if self._capability_filter is None:
                    targets = []
                else:
                    eligible = []
                    readonly = get_builtin_action(step.action).readonly
                    for res in targets:
                        if res.protected and not readonly:
                            self._emit(task, "workflow-skip", res.id, "info",
                                       "资源 %s 受保护，批量操作跳过 %s"
                                       % (res.id, step.action))
                        elif self._capability_filter(step.action, res):
                            eligible.append(res)
                        else:
                            self._emit(task, "workflow-skip", res.id, "info",
                                       "资源 %s 无动作 %s 的执行通道，跳过"
                                       % (res.id, step.action))
                    targets = eligible
            elif step_action is not None:
                skipped = [r for r in targets
                           if not step_action.supports_resource(r)]
                for res in skipped:
                    self._emit(task, "workflow-skip", res.id, "info",
                               step_action.unsupported_message(res) + "，跳过")
                targets = [r for r in targets
                           if step_action.supports_resource(r)]

            if not targets:
                self._emit(task, "workflow-step", target_label, "warn",
                           "第 %d 步没有匹配的资源，步骤空跑" % index)
                continue

            scope = ("选中资源 %s" % target_label) if narrowed else (
                "目标 %s（%d 个资源）" % (target_label, len(targets)))
            self._emit(task, "workflow-step", target_label, "info",
                       "第 %d 步：动作 %s 作用于%s"
                       % (index, step.action, scope))

            for resource in targets:
                if self._stopped(task):
                    return 130
                try:
                    rc = self.action_runner(step.action, resource, task,
                                            static_params)
                except Exception as exc:  # 驱动异常不外泄栈，转 fail 事件并终止
                    if self._stopped(task):
                        return 130
                    self._emit(task, step.action, resource.id, "fail",
                               "动作执行异常: %s" % exc)
                    self._emit(task, "workflow-fail", resource.id, "fail",
                               "工作流在资源 %s 处失败，已中止后续步骤"
                               % resource.id)
                    return 1
                if self._stopped(task):
                    return 130
                if rc != 0:
                    self._emit(task, step.action, resource.id, "fail",
                               "动作返回非零退出码 %d" % rc)
                    self._emit(task, "workflow-fail", resource.id, "fail",
                               "工作流在资源 %s 处失败，已中止后续步骤"
                               % resource.id)
                    return 1
                self._emit(task, step.action, resource.id, "ok",
                           "动作 %s 完成" % step.action)

        if self._stopped(task):
            return 130
        self._emit(task, "workflow-done", "-", "ok",
                   "工作流 %s 全部步骤完成" % wf.label)
        return 0

    def _apply_group_choice(self, task: Dict, index: int,
                            step: WorkflowStep,
                            switches: Dict[str, str]) -> Optional[WorkflowStep]:
        """按 source=group 选择器重定本步目标组。

        未提交时取参数 default（加载期已保证其在候选白名单内）；提交值必须命中本步
        options，否则 fail-close 终止整个工作流。返回重定后的步骤；非法选择返回 None。
        """
        group_specs = [p for p in step.params if p.source == "group"]
        if not group_specs:
            return step
        spec = group_specs[0]
        chosen = (switches.get(spec.name) or "").strip() or spec.default
        if chosen not in spec.options or chosen not in self.profile.groups:
            self._emit(task, "workflow-fail", step.target, "fail",
                       "第 %d 步组选择器选中的 %r 不在候选 %r 内，已中止"
                       % (index, chosen, spec.options))
            return None
        if chosen != step.target:
            self._emit(task, "workflow-step", chosen, "info",
                       "第 %d 步目标组切换为 %s" % (index, chosen))
        return replace(step, target=chosen)

    def _collect_static(self, step, switches: Dict[str, str]
                        ) -> Optional[Dict[str, str]]:
        """收集本步 static 参数，并合并动作级 static 参数的默认值。

        取值优先级：任务提交值 > 步骤级参数 default > 动作级同名参数 default。
        step.params 声明的 static 可覆盖动作级同名项；动作级声明而步骤未声明的
        参数以其 default 补入，使动作 args 里的 ``{{params.x}}`` 在工作流路径与
        单动作路径行为一致。动作级参数不读取工作流未声明的外部提交（白名单
        fail-close），要在工作流里定制就必须在 step.params 显式声明。任一
        required 参数（步骤级或动作级）最终仍无值时返回 None，由调用方 fail-fast。
        """
        result: Dict[str, str] = {}
        for spec in step.params:
            if spec.source != "static":
                continue
            value = (switches.get(spec.name) or "").strip() or spec.default
            if value:
                result[spec.name] = value

        action = self.profile.actions.get(step.action)
        action_static = [p for p in action.params
                         if p.source == "static"] if action else []
        # 动作级默认值只补步骤未提供的键，绝不覆盖步骤级，也不读外部提交值。
        for spec in action_static:
            if spec.name not in result and spec.default:
                result[spec.name] = spec.default

        required = {s.name for s in step.params
                    if s.source == "static" and s.required}
        required |= {s.name for s in action_static if s.required}
        if any(not result.get(name) for name in required):
            return None
        return result
