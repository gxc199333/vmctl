"""真实运行期装配与任务 runner（去演示化的生产路径）。

职责两件，均与具体资源类型无关：
  1. build_providers()：按 profile 声明实例化各 provider，并把每个 provider 名下的静态
     资源经 bind_resources() 注入。内核不 import 具体驱动，只走 providers 注册表。
  2. RealEngine：实现 tasks.Runner 契约，把任务分派到真实 provider——
       - profile.workflows 中的命令交给通用 WorkflowEngine，逐资源回调本引擎的动作执行；
       - profile.actions 中的单资源动作，按资源所属 provider 调 run_action() 真实执行；
       - 其余命令一律 fail-close，拒绝执行 profile 白名单之外的任何东西。

与 DemoEngine 的区别仅在于动作回调真正落到 provider/transport，事件契约、工作流编排、
单写者队列完全复用同一套内核，前端无法从事件形态区分来源。
"""
import inspect
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

from . import capabilities as caps
from .model import Event, PowerState, Resource
from .profile import Profile
from .providers import BaseProvider, build_provider
from .providers.base import CapabilityNotSupported, ProviderError
from .tasks import TaskManager
from .transports import default_executor
from .workflow import WorkflowEngine, parse_argv_params


class _TaskStopped(Exception):
    """停止请求已生效，立即结束当前动作的后续阶段。"""


def build_providers(profile: Profile) -> Dict[str, BaseProvider]:
    """实例化 profile 中声明的全部 provider，并注入各自名下的静态资源。

    资源归属完全由资源的 provider 字段决定；没有任何资源引用的 provider 仍会实例化
    （其 bind_resources 收到空列表），保证 /api 自描述与后续动态扩容不缺驱动。
    """
    providers: Dict[str, BaseProvider] = {}
    for name, conf in profile.providers.items():
        # 生产路径统一注入子进程执行器：shell/docker 驱动的本机/远程动作据此真正
        # fork shell/ssh/rsync/docker；libvirt 内部自带 subprocess runner，不受此参数影响。
        providers[name] = build_provider(
            conf["type"], name, conf, executor=default_executor)

    grouped: Dict[str, List[Resource]] = {name: [] for name in providers}
    for resource in profile.resources.values():
        # 一个资源可挂多个 provider（如 vm 同时挂 libvirt 与 ssh），向每个通道各注入一份。
        # profile 启动校验已保证这些 provider 均已声明，这里直接取。
        for pname in resource.providers:
            grouped.setdefault(pname, []).append(resource)

    for name, provider in providers.items():
        binder = getattr(provider, "bind_resources", None)
        if callable(binder):
            binder(grouped.get(name, []))
    return providers


class RealEngine:
    """把任务真实分派到 provider 的 Runner；只产生统一事件，不内置任何场景字面量。"""

    def __init__(self,
                 profile: Profile,
                 manager: TaskManager,
                 providers: Dict[str, BaseProvider],
                 clock: Optional[Callable[[], str]] = None):
        import time as _time
        self.profile = profile
        self.manager = manager
        self.providers = providers
        self._clock = clock or (lambda: _time.strftime("%Y-%m-%dT%H:%M:%S"))

    def _emit(self, task: dict, step: str, resource: str,
              state: str, msg: str) -> None:
        event = Event(step=step, resource=resource, state=state, msg=msg,
                      ts=self._clock(), cmd=task["cmd"]).to_dict()
        self.manager.append_event(task, event)

    def _raise_if_stopped(self, task: dict) -> None:
        if self.manager.is_cancel_requested(task["id"]):
            raise _TaskStopped()

    def _task_executor(self, task: dict, action_name: str, rid: str):
        """把本地子进程的逐行输出转成任务 raw 事件，供 SSE/历史控制台回显。"""
        def execute(argv, env):
            if self.manager.is_cancel_requested(task["id"]):
                raise _TaskStopped()
            canceller = None

            def on_start(proc) -> None:
                nonlocal canceller

                def stop() -> None:
                    if proc.poll() is None:
                        proc.kill()

                canceller = stop
                self.manager.register_canceller(task["id"], stop)

            def on_output(line: str) -> None:
                text = line.rstrip("\r\n")
                # rsync -v 的固定开场白没有信息量，文件列表仍逐行保留。
                if (argv and argv[0] == "rsync"
                        and (text.strip().startswith("sending file")
                             or text.strip() == "sending incremental file list")):
                    return
                if text.strip():
                    self._emit(task, action_name, rid, "raw", text)
            try:
                try:
                    supports_start = "on_start" in inspect.signature(
                        default_executor).parameters
                except (TypeError, ValueError):
                    supports_start = False
                if supports_start:
                    return default_executor(
                        argv, env, on_output=on_output, on_start=on_start)
                return default_executor(argv, env, on_output=on_output)
            finally:
                if canceller is not None:
                    self.manager.unregister_canceller(task["id"], canceller)

        def on_progress(step: str, message: str) -> None:
            self._emit(task, step, rid, "info", message)

        execute.on_progress = on_progress
        return execute

    def _select_provider(self, action, resource: Resource):
        """按动作的通道白名单在资源挂载的 provider 中选一个已装配的执行通道。

        动作声明了 providers 时取两者交集的第一个；未声明（空＝不限制）时回退到资源
        首 provider，保持旧行为。无可执行通道返回 None（调用方据此跳过/报错）。
        """
        if action.providers:
            for name in action.providers:
                if resource.supports_provider(name) and name in self.providers:
                    return self.providers[name]
            return None
        return self.providers.get(resource.provider)

    def _select_capability_provider(self, action_name: str, resource: Resource
                                    ) -> Tuple[Optional[BaseProvider], Optional[str]]:
        """为内置能力动作在资源挂载的 provider 中选一个声明了对应能力的通道。

        返回 (provider, error)：成功时 error 为 None；无通道时 provider 为 None 并给出
        面向事件的中文原因，调用方据此 fail-close（单资源）或 skip（工作流）。
        """
        spec = caps.get_builtin_action(action_name)
        if not spec.accepts(resource):
            return None, "资源类型 %s 不支持内置动作 %s" % (
                resource.kind.value, action_name)
        for name in resource.providers:
            provider = self.providers.get(name)
            if provider is not None and provider.supports(spec.capability):
                return provider, None
        return None, "资源 %s 的执行通道 %s 均不提供能力 %s" % (
            resource.id, resource.providers, spec.capability)

    # —— 内置能力动作：电源 / 快照，复刻旧 vmctl 的幂等动词与多阶段编排 ——
    def _run_power(self, provider: BaseProvider, method_name: str,
                   resource: Resource) -> None:
        getattr(provider, method_name)(resource.id)

    def _offline_op_state(self, provider: BaseProvider,
                          resource: Resource) -> PowerState:
        """离线快照/回滚前确认真实电源状态；UNKNOWN 一律 fail-close。"""
        rid = resource.id
        state = provider.get_state(rid)
        if state == PowerState.UNKNOWN:
            raise ProviderError(
                "无法确认资源 %s 的电源状态，已中止快照/恢复操作" % rid)
        return state

    def _power_off_for_offline_op(self, provider: BaseProvider,
                                  resource: Resource, task: dict,
                                  state: PowerState) -> None:
        rid = resource.id
        if state == PowerState.STOPPED:
            self._emit(task, caps.POWER_OFF, rid, "ok", "已关机，跳过关机")
            return
        provider.power_off(rid)
        self._emit(task, caps.POWER_OFF, rid, "ok", "已关机")

    def _restore_power_state_after_offline_op(
            self, provider: BaseProvider, resource: Resource, task: dict,
            restore_power: bool, original_state: Optional[PowerState] = None,
            ensure_stopped: bool = False) -> None:
        """恢复操作前状态；原关机的 revert 即使失败也要关掉自动开机的域。"""
        rid = resource.id
        keep_stopped = ensure_stopped and original_state == PowerState.STOPPED
        if not restore_power and not keep_stopped:
            return
        # 在 finally 中调用时，sys.exc_info() 是尚未离开的原始操作异常。
        # 恢复失败不能覆盖它；两类错误都通过任务事件呈现。
        primary_error = sys.exc_info()[1]
        begin_recovery = getattr(provider, "begin_power_recovery", None)
        end_recovery = getattr(provider, "end_power_recovery", None)
        if callable(begin_recovery):
            begin_recovery()
        powered_off = False
        try:
            try:
                if restore_power:
                    provider.power_on(rid)
                elif keep_stopped:
                    state = provider.get_state(rid)
                    if state == PowerState.UNKNOWN:
                        raise ProviderError(
                            "无法确认资源 %s 回滚后的电源状态，无法恢复关机状态" % rid)
                    if state != PowerState.STOPPED:
                        provider.power_off(rid)
                        powered_off = True
            except Exception as exc:
                if primary_error is None:
                    raise
                self._emit(task,
                           caps.POWER_ON if restore_power else caps.POWER_OFF,
                           rid, "fail", "恢复操作前电源状态失败: %s" % exc)
                return
            if restore_power:
                self._emit(task, caps.POWER_ON, rid, "ok", "已恢复开机")
            elif powered_off:
                self._emit(task, caps.POWER_OFF, rid, "ok",
                           "域在回滚后自动开机，已恢复关机")
        finally:
            if callable(end_recovery):
                end_recovery()

    def _run_snapshot_flow(self, provider: BaseProvider,
                           resource: Resource, task: dict) -> None:
        """按需关机 → 建快照 → 恢复原电源状态 → 清理旧快照。"""
        rid = resource.id
        original_state = None
        restore_power = False
        try:
            original_state = self._offline_op_state(provider, resource)
            # 必须在可能失败的 power_off 之前确定恢复意图。
            restore_power = original_state != PowerState.STOPPED
            self._power_off_for_offline_op(
                provider, resource, task, original_state)
            self._raise_if_stopped(task)
            name = "%s-%s" % (provider.snapshot_prefix,
                              time.strftime("%Y%m%d-%H%M%S"))
            provider.snapshot(rid, name)
            self._emit(task, caps.SNAPSHOT, rid, "ok",
                       "快照 %s 已创建" % name)
            self._raise_if_stopped(task)
        finally:
            # 即使关机、建快照失败或收到取消请求，也尝试恢复原电源状态。
            self._restore_power_state_after_offline_op(
                provider, resource, task, restore_power, original_state)
        self._raise_if_stopped(task)
        self._prune_snapshots(provider, resource, task)

    def _prune_snapshots(self, provider: BaseProvider,
                         resource: Resource, task: dict) -> None:
        """只保留最新 snapshot_keep 份 base-* 快照，多余的最旧快照逐个删除。"""
        keep = int(provider.snapshot_keep)
        prefix = provider.snapshot_prefix + "-"
        try:
            snaps = provider.list_snapshots(resource.id)
        except (ProviderError, CapabilityNotSupported) as exc:
            self._emit(task, "snapshot-prune", resource.id, "info",
                       "快照清理跳过: %s" % exc)
            return
        bases = sorted((s for s in snaps if s.startswith(prefix)), reverse=True)
        for stale in bases[keep:]:
            self._raise_if_stopped(task)
            try:
                provider.delete_snapshot(resource.id, stale)
                self._emit(task, "snapshot-prune", resource.id, "info",
                           "已清理旧快照 %s" % stale)
            except (ProviderError, CapabilityNotSupported) as exc:
                self._emit(task, "snapshot-prune", resource.id, "info",
                           "旧快照 %s 清理失败: %s" % (stale, exc))

    def _run_revert_flow(self, provider: BaseProvider,
                         resource: Resource, task: dict) -> None:
        """按需关机 → 回滚最新基线 → 恢复电源状态 → 内置状态/端口验证。"""
        rid = resource.id
        prefix = provider.snapshot_prefix + "-"
        snaps = sorted(
            (s for s in provider.list_snapshots(rid) if s.startswith(prefix)),
            reverse=True)
        if not snaps:
            raise ProviderError(
                "资源 %s 没有 %s* 基线快照可回滚" % (rid, provider.snapshot_prefix))
        target = snaps[0]
        original_state = None
        restore_power = False
        try:
            original_state = self._offline_op_state(provider, resource)
            restore_power = original_state != PowerState.STOPPED
            self._power_off_for_offline_op(
                provider, resource, task, original_state)
            self._raise_if_stopped(task)
            provider.revert(rid, target)
            self._emit(task, caps.REVERT, rid, "ok",
                       "已回滚到基线快照 %s" % target)
            self._raise_if_stopped(task)
        finally:
            # 回滚失败或取消时同样恢复原电源状态；原关机的域若被快照自动开机，
            # 即使 revert 抛错也要尝试重新关闭。
            self._restore_power_state_after_offline_op(
                provider, resource, task, restore_power, original_state,
                ensure_stopped=True)
        self._raise_if_stopped(task)
        self._run_verify(provider, resource, task)

    def _run_rollback_only(self, provider: BaseProvider,
                           resource: Resource, task: dict) -> None:
        """旧 vmctl do_revert 语义：要求关机态，选最新 base-* 快照纯回滚，不碰电源。"""
        rid = resource.id
        state = provider.get_state(rid)
        if state != PowerState.STOPPED:
            raise ProviderError(
                "资源 %s 当前为 %s 状态，须先关机才能回滚快照"
                % (rid, state.value))
        prefix = provider.snapshot_prefix + "-"
        snaps = sorted(
            (s for s in provider.list_snapshots(rid) if s.startswith(prefix)),
            reverse=True)
        if not snaps:
            raise ProviderError(
                "资源 %s 没有 %s* 基线快照可回滚" % (rid, provider.snapshot_prefix))
        target = snaps[0]
        provider.revert(rid, target)
        self._emit(task, caps.ROLLBACK, rid, "ok",
                   "已回滚到基线快照 %s" % target)

    def _run_verify(self, provider: BaseProvider,
                    resource: Resource, task: dict) -> None:
        """校验存在性与电源状态；运行中才等待 address host:port 业务端口恢复。"""
        rid = resource.id
        state = provider.get_state(rid)
        if state == PowerState.STOPPED:
            self._emit(task, caps.VERIFY, rid, "ok",
                       "资源已关机，状态验证通过，跳过端口探测")
            return
        if state == PowerState.UNKNOWN:
            raise ProviderError("资源 %s 不存在或无法确认电源状态" % rid)
        if state != PowerState.RUNNING:
            raise ProviderError("资源 %s 当前为 %s，不是运行中或已关机"
                                % (rid, state.value))
        address = (resource.address or "").strip()
        host, sep, port_text = address.rpartition(":")
        if not sep or not host or not port_text.isdigit():
            self._emit(task, caps.VERIFY, rid, "info",
                       "未配置合法 host:port，仅确认运行状态")
            return
        cfg = getattr(provider, "config", {}) or {}
        timeout = max(0.0, float(cfg.get("verify_timeout", 90)))
        interval = max(0.1, float(cfg.get("verify_interval", 3)))
        deadline = time.monotonic() + timeout
        self._emit(task, caps.VERIFY, rid, "info",
                   "等待 %s 可达，最长 %.0f 秒" % (address, timeout))
        while True:
            self._raise_if_stopped(task)
            if provider.check_reachable(resource):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderError(
                    "资源 %s 已运行，但 %s 端口探测在 %.0f 秒内未通过"
                    % (rid, address, timeout))
            time.sleep(min(interval, remaining))

    def _run_capability(self, action_name: str, resource: Resource,
                        task: dict) -> int:
        """内置动作统一入口：能力选路、protected fail-close、分阶段事件。"""
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        provider, error = self._select_capability_provider(action_name, resource)
        if provider is None:
            self._emit(task, action_name, resource.id, "fail", error)
            return 1
        spec = caps.get_builtin_action(action_name)
        if resource.protected and not spec.readonly:
            self._emit(task, action_name, resource.id, "fail",
                       "资源 %s 受保护，拒绝危险操作 %s"
                       % (resource.id, spec.label))
            return 1

        begin_task = getattr(provider, "begin_task", None)
        end_task = getattr(provider, "end_task", None)
        canceller = getattr(provider, "cancel_current", None)
        if callable(begin_task):
            begin_task()
        if callable(canceller):
            self.manager.register_canceller(task["id"], canceller)
        try:
            self._raise_if_stopped(task)
            self._emit(task, action_name, resource.id, "info",
                       "开始执行%s" % spec.label)
            if action_name == caps.POWER_OFF:
                self._run_power(provider, "power_off", resource)
            elif action_name == caps.POWER_ON:
                self._run_power(provider, "power_on", resource)
            elif action_name == caps.RESTART:
                self._run_power(provider, "restart", resource)
            elif action_name == caps.SNAPSHOT:
                self._run_snapshot_flow(provider, resource, task)
            elif action_name == caps.REVERT:
                self._run_revert_flow(provider, resource, task)
            elif action_name == caps.ROLLBACK:
                self._run_rollback_only(provider, resource, task)
            elif action_name == caps.VERIFY:
                self._run_verify(provider, resource, task)
            self._raise_if_stopped(task)
        except _TaskStopped:
            self._emit(task, action_name, resource.id, "warn",
                       "任务已停止，后续步骤不再执行")
            return 130
        except Exception as exc:
            if self.manager.is_cancel_requested(task["id"]):
                self._emit(task, action_name, resource.id, "warn",
                           "任务已停止，后续步骤不再执行")
                return 130
            # 与单资源动作路径一致：驱动异常转 fail 事件，不外泄堆栈到前端。
            self._emit(task, action_name, resource.id, "fail",
                       "%s失败: %s" % (spec.label, exc))
            return 1
        finally:
            if callable(canceller):
                self.manager.unregister_canceller(task["id"], canceller)
            if callable(end_task):
                end_task()
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        self._emit(task, action_name, resource.id, "ok",
                   "%s完成" % spec.label)
        return 0

    # —— WorkflowEngine 的动作回调：真实执行单资源动作，只回 rc，不重复发事件 ——
    def _run_action(self, action_name: str, resource: Resource,
                    task: dict, params: dict) -> int:
        if caps.is_builtin_action(action_name):
            # 工作流级 skip/ok/fail 事件由 WorkflowEngine 统一发出；内部阶段事件仍直接落流。
            return self._run_capability(action_name, resource, task)
        action = self.profile.actions.get(action_name)
        if action is None:
            return 1
        provider = self._select_provider(action, resource)
        if provider is None:
            return 1
        try:
            rc, _output = provider.run_action(
                resource, action, params=params,
                executor=self._task_executor(task, action_name, resource.id))
        except Exception:
            if self.manager.is_cancel_requested(task["id"]):
                return 130
            # 工作流引擎会把异常转 fail 事件并 fail-fast，这里不吞错也不外泄堆栈。
            raise
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        return rc

    def _resolve_action_params(self, action, argv: List[str]):
        """从 argv 解析单动作参数，按 action.params 白名单过滤并做 required 校验。

        返回 (params, error)：成功时 error 为 None；未声明的 key 一律拒绝（fail-close）。
        """
        raw = parse_argv_params(argv)
        declared = {p.name: p for p in action.params if p.source == "static"}
        params: Dict[str, str] = {}
        for key, value in raw.items():
            if key not in declared:
                return None, "动作 %s 未声明参数 %r，拒绝执行" % (action.name, key)
        for name, spec in declared.items():
            value = (raw.get(name) or "").strip() or spec.default
            if not value:
                if spec.required:
                    return None, "动作 %s 缺少必填参数 %r" % (action.name, name)
                continue
            params[name] = value
        return params, None

    def _run_workflow(self, task: dict) -> int:
        wf = self.profile.workflows.get(task["cmd"])
        if wf is None:
            self._emit(task, "workflow", "-", "fail",
                       "未在 profile 中找到工作流 %s" % task["cmd"])
            return 1
        engine = WorkflowEngine(self.profile, self.manager,
                                self._run_action, clock=self._clock,
                                capability_filter=self._capability_available)
        return engine.run(wf, task)

    def _capability_available(self, action_name: str, resource: Resource) -> bool:
        """工作流过滤器：资源上的内置动作是否有具备对应能力的 provider 通道。"""
        provider, _error = self._select_capability_provider(action_name, resource)
        return provider is not None

    def _run_single_action(self, task: dict) -> int:
        """资源/分组动作：argv[1] 为目标 id，真实执行并按 rc 发 ok/fail 事件。"""
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        action_name = task["cmd"]
        action = self.profile.actions.get(action_name)
        argv = task.get("argv", [])
        if len(argv) < 2 or not argv[1]:
            self._emit(task, action_name, "-", "fail",
                       "动作 %s 缺少目标资源" % action_name)
            return 1
        target = argv[1]
        resource = self.profile.resources.get(target)
        if resource is None and target in self.profile.groups:
            # 资源操作页允许直接选分组。组内无匹配通道的成员（例如只有 libvirt
            # 的 Windows 节点）与工作流一致跳过，其余成员串行执行；单个成员失败
            # 不阻断组内其他只读检查，最终返回首个非零退出码。
            _params, param_error = self._resolve_action_params(action, argv[2:])
            if param_error:
                self._emit(task, action_name, target, "fail", param_error)
                return 1
            first_rc = 0
            executed = 0
            for member in self.profile.resources_of_group(target):
                if self.manager.is_cancel_requested(task["id"]):
                    return 130
                if not action.supports_resource(member):
                    self._emit(task, action_name, member.id, "info",
                               action.unsupported_message(member) + "，跳过")
                    continue
                child = dict(task)
                child["argv"] = list(argv)
                child["argv"][1] = member.id
                rc = self._run_single_action(child)
                executed += 1
                if rc != 0 and first_rc == 0:
                    first_rc = rc
            if executed == 0:
                self._emit(task, action_name, target, "fail",
                           "分组 %s 没有可执行动作 %s 的资源" % (target, action_name))
                return 1
            return first_rc
        if resource is None:
            self._emit(task, action_name, "-", "fail",
                       "目标资源不存在: %s" % target)
            return 1
        # 类型/分组/资源/通道白名单兜底：前端已过滤，后端再 fail-close 一次。
        if not action.supports_resource(resource):
            self._emit(task, action_name, target, "fail",
                       action.unsupported_message(resource))
            return 1
        provider = self._select_provider(action, resource)
        if provider is None:
            self._emit(task, action_name, target, "fail",
                       "资源 %s 没有可执行动作 %s 的 provider"
                       % (target, action_name))
            return 1
        # argv[0]=动作名、argv[1]=目标资源，其余为 --key value 参数。
        params, error = self._resolve_action_params(action, argv[2:])
        if error:
            self._emit(task, action_name, target, "fail", error)
            return 1
        self._emit(task, action_name, target, "info",
                   "开始执行动作 %s" % action.label)
        try:
            rc, output = provider.run_action(
                resource, action, params=params,
                executor=self._task_executor(task, action_name, resource.id))
        except Exception as exc:
            if self.manager.is_cancel_requested(task["id"]):
                return 130
            self._emit(task, action_name, target, "fail",
                       "动作执行异常: %s" % exc)
            return 1
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        if rc != 0:
            self._emit(task, action_name, target, "fail",
                       "动作返回非零退出码 %d: %s"
                       % (rc, (output or "").strip()))
            return rc
        self._emit(task, action_name, target, "ok",
                   "动作 %s 完成" % action.label)
        return 0

    def runner(self, task: dict, manager: TaskManager) -> int:
        """适配 TaskManager 的 Runner 签名：按 cmd 在白名单内分派。"""
        if task["cmd"] in self.profile.workflows:
            return self._run_workflow(task)
        if caps.is_builtin_action(task["cmd"]):
            return self._run_single_capability(task)
        if task["cmd"] in self.profile.actions:
            return self._run_single_action(task)
        # fail-close：任何未在 profile 声明或内置目录登记的命令都不执行。
        self._emit(task, "dispatch", "-", "fail",
                   "未在白名单声明的命令，拒绝执行: %s" % task["cmd"])
        return 1

    def _run_single_capability(self, task: dict) -> int:
        """资源或分组的内置动作：argv[1] 为目标 id，无表单参数。"""
        if self.manager.is_cancel_requested(task["id"]):
            return 130
        action_name = task["cmd"]
        argv = task.get("argv", [])
        if len(argv) < 2 or not argv[1]:
            self._emit(task, action_name, "-", "fail",
                       "动作 %s 缺少目标资源" % action_name)
            return 1
        target = argv[1]
        if target not in self.profile.resources and target in self.profile.groups:
            first_rc = 0
            executed = 0
            for member in self.profile.resources_of_group(target):
                if self.manager.is_cancel_requested(task["id"]):
                    return 130
                provider, error = self._select_capability_provider(action_name, member)
                if provider is None:
                    self._emit(task, action_name, member.id, "info",
                               "资源 %s 不适用，跳过：%s" % (member.id, error))
                    continue
                child = dict(task)
                child["argv"] = list(argv)
                child["argv"][1] = member.id
                rc = self._run_single_capability(child)
                executed += 1
                if rc != 0 and first_rc == 0:
                    first_rc = rc
            if executed == 0:
                self._emit(task, action_name, target, "fail",
                           "分组 %s 没有可执行动作 %s 的资源" % (target, action_name))
                return 1
            return first_rc
        resource = self.profile.resources.get(target)
        if resource is None:
            self._emit(task, action_name, "-", "fail",
                       "目标资源不存在: %s" % target)
            return 1
        return self._run_capability(action_name, resource, task)
