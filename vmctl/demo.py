"""通用演示引擎：无真实 hypervisor / SSH 时，按 profile 结构回放模拟任务事件。

由旧 console_server.py 的 DemoMachine 演进，去掉所有场景专属词汇与固定节点状态表，
改为完全由加载的 Profile 驱动：
  - 演示哪些组、每组哪些资源，直接读 profile.groups / profile.resources；
  - 事件走统一 Event 契约（step/resource/state/msg），经 TaskManager.append_event 广播，
    与真实驱动事件同形，前端无法区分真实/演示来源；
  - 延迟、时钟、随机数均可注入，测试里可零等待、确定性跑完一轮。

引擎只产生事件，不触碰任何 Provider，也不执行子进程。
"""
import random
import time
from typing import Callable, List, Optional

from . import capabilities as caps
from .model import Event, Resource
from .profile import Profile
from .tasks import TaskManager
from .workflow import WorkflowEngine

# 演示任务固定命令面：只读巡检 + 一个通用"重置"动作，均不产生真实副作用。
DEMO_STATUS_CMD = "demo:status"
DEMO_RESET_CMD = "demo:reset"


class DemoEngine:
    """按 profile 结构生成模拟事件；状态仅用于让相邻轮次呈现变化。"""

    def __init__(self,
                 profile: Profile,
                 manager: TaskManager,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], str] = None,
                 rng: Optional[random.Random] = None):
        self.profile = profile
        self.manager = manager
        self._sleep = sleep
        self._clock = clock or (lambda: time.strftime("%Y-%m-%dT%H:%M:%S"))
        self._rng = rng or random.Random()
        # 资源 -> 当前模拟状态，跨轮次保留以便产生 running/shut off 切换。
        self._states = {rid: "running" for rid in profile.resources}
        self.round = 0

    def _emit(self, task: dict, step: str, resource: str,
              state: str, msg: str) -> None:
        event = Event(step=step, resource=resource, state=state,
                      msg=msg, ts=self._clock(), cmd=task["cmd"]).to_dict()
        self.manager.append_event(task, event)

    def demo_groups(self) -> List[str]:
        """可演示的组：profile 中至少含一个已声明资源的非空组，保持声明顺序。"""
        out = []
        for group, members in self.profile.groups.items():
            if any(rid in self.profile.resources for rid in members):
                out.append(group)
        return out

    def run_status(self, task: dict) -> int:
        """只读巡检：逐组逐资源报当前模拟状态，恒定成功。"""
        self._sleep(0.05)
        for group in self.demo_groups():
            self._emit(task, "group", group, "info", "巡检组 %s" % group)
            for rid in self.profile.groups[group]:
                resource = self.profile.resources.get(rid)
                if resource is None:
                    continue
                self._sleep(0.02)
                self._emit(task, "state", rid, "ok",
                           "%s 当前 %s" % (rid, self._states[rid]))
        self._emit(task, "summary", "-", "ok", "巡检完成，共 %d 个资源"
                   % len(self.profile.resources))
        return 0

    def run_reset(self, task: dict) -> int:
        """模拟重置：在 profile 组间轮转，每轮处理一组，呈现关机->回滚->开机三段。"""
        groups = self.demo_groups()
        if not groups:
            self._emit(task, "reset", "-", "fail", "profile 没有可演示的组")
            return 1
        group = groups[self.round % len(groups)]
        self.round += 1
        members = [rid for rid in self.profile.groups[group]
                   if rid in self.profile.resources]
        self._emit(task, "plan", group, "info",
                   "演示重置组 %s，共 %d 个资源" % (group, len(members)))
        for rid in members:
            self._sleep(0.03)
            self._emit(task, "poweroff", rid, "ok", "已关机（模拟）")
            self._states[rid] = "shut off"
            self._sleep(0.03)
            self._emit(task, "revert", rid, "ok", "已回滚到基线快照（模拟）")
            self._sleep(0.03)
            self._emit(task, "start", rid, "ok", "已开机（模拟）")
            self._states[rid] = "running"
        self._emit(task, "done", group, "ok", "组 %s 演示重置完成" % group)
        return 0

    def run_action(self, action: str, resource: Resource,
                   task: dict, params: dict) -> int:
        """工作流的单资源动作回调：只模拟耗时并回报成功。

        动作级 ok/fail 事件由 WorkflowEngine 统一发出，回调不重复发事件，
        保证真实驱动与演示驱动产出同形、无重复的事件流。params 仅透传不落地，
        演示引擎不执行子进程。内置能力动作补放分阶段模拟事件，与 RealEngine 同形。
        """
        self._sleep(0.02)
        if caps.is_builtin_action(action):
            self._simulate_capability(action, resource, task)
        return 0

    def _simulate_capability(self, action: str, resource: Resource,
                             task: dict) -> None:
        """回放电源/快照的阶段事件（纯模拟，不触碰 provider）。"""
        rid = resource.id
        if action == caps.POWER_OFF:
            self._states[rid] = "shut off"
            self._emit(task, action, rid, "ok", "已关机（模拟）")
        elif action == caps.POWER_ON:
            self._states[rid] = "running"
            self._emit(task, action, rid, "ok", "已开机（模拟）")
        elif action == caps.RESTART:
            self._emit(task, action, rid, "ok", "已重启（模拟）")
        elif action in (caps.SNAPSHOT, caps.REVERT):
            was_running = self._states.get(rid) != "shut off"
            if was_running:
                self._emit(task, caps.POWER_OFF, rid, "ok", "已关机（模拟）")
                self._states[rid] = "shut off"
            else:
                self._emit(task, caps.POWER_OFF, rid, "ok",
                           "已关机，跳过关机（模拟）")
            if action == caps.SNAPSHOT:
                name = "%s-demo-%s" % (
                    "base", self._clock().replace(":", "").replace("-", ""))
                self._emit(task, action, rid, "ok",
                           "快照 %s 已创建（模拟）" % name)
            else:
                self._emit(task, action, rid, "ok",
                           "已回滚到基线快照（模拟）")
            if was_running:
                self._emit(task, caps.POWER_ON, rid, "ok", "已恢复开机（模拟）")
                self._states[rid] = "running"
                if action == caps.REVERT:
                    self._emit(task, caps.VERIFY, rid, "ok",
                               "运行状态与端口探测通过（模拟）")
            elif action == caps.REVERT:
                self._emit(task, caps.VERIFY, rid, "ok",
                           "资源保持关机，状态验证通过（模拟）")
        elif action == caps.ROLLBACK:
            # 纯回滚不触碰电源：沿用当前模拟状态，只回放回滚事件。
            self._emit(task, action, rid, "ok", "已回滚到基线快照（模拟）")
        elif action == caps.VERIFY:
            if self._states.get(rid) == "shut off":
                self._emit(task, action, rid, "ok",
                           "资源已关机，状态验证通过，跳过端口探测（模拟）")
            else:
                self._emit(task, action, rid, "ok",
                           "运行状态与端口探测通过（模拟）")

    def _capability_available(self, action_name: str,
                              resource: Resource) -> bool:
        """演示工作流过滤器：与 server 自描述同源，按 provider type 静态判定。"""
        return action_name in caps.resource_capabilities(self.profile).get(
            resource.id, [])

    def run_single_capability(self, task: dict) -> int:
        """单资源内置动作演示：argv[1] 为目标资源 id。"""
        argv = task.get("argv", [])
        action_name = task["cmd"]
        if len(argv) < 2 or argv[1] not in self.profile.resources:
            self._emit(task, action_name, "-", "fail", "目标资源不存在")
            return 1
        resource = self.profile.resources[argv[1]]
        if action_name not in caps.resource_capabilities(self.profile).get(
                resource.id, []):
            self._emit(task, action_name, resource.id, "fail",
                       "资源无该内置动作的执行通道（模拟）")
            return 1
        self._simulate_capability(action_name, resource, task)
        self._emit(task, action_name, resource.id, "ok",
                   "%s完成（模拟）" % caps.get_builtin_action(action_name).label)
        return 0

    def run_workflow(self, task: dict) -> int:
        """把工作流任务交给通用引擎，逐资源回调本类的 run_action 产出演示事件。"""
        wf = self.profile.workflows.get(task["cmd"])
        if wf is None:
            self._emit(task, "workflow", "-", "fail",
                       "未在 profile 中找到工作流 %s" % task["cmd"])
            return 1
        engine = WorkflowEngine(self.profile, self.manager, self.run_action,
                                clock=self._clock,
                                capability_filter=self._capability_available)
        return engine.run(wf, task)

    def runner(self, task: dict, manager: TaskManager) -> int:
        """适配 TaskManager 的 Runner 签名：按 cmd 分派到对应演示流程。"""
        if task["cmd"] in self.profile.workflows:
            return self.run_workflow(task)
        if caps.is_builtin_action(task["cmd"]):
            return self.run_single_capability(task)
        if task["cmd"] == DEMO_RESET_CMD:
            return self.run_reset(task)
        if task["cmd"] == DEMO_STATUS_CMD:
            return self.run_status(task)
        self._emit(task, "workflow", "-", "fail",
                   "演示引擎不认识的命令: %s" % task["cmd"])
        return 1
