"""步骤 7d 验收：零构建前端可被 ConsoleApp 静态服务，且源码零场景字面量。

前端是纯静态文件，没有可单测的运行时；这里冻结两条通用化红线：
  1. index.html / app.js / app.css 能经 server 的静态路由正常返回；
  2. 前端源码不写死任何比赛场景词汇与固定分组/级别，全部靠 /api/config 驱动。
"""
import os
import unittest

from vmctl.profile import Profile
from vmctl.server import ConsoleApp
from vmctl.tasks import TaskManager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
WEB = os.path.join(ROOT, "vmctl", "web")

# 这些词只允许出现在 profile（业务层），前端内核源码一律不得出现。
BANNED = ("spectre", "Spectre", "sqli", "l1-1", "l2-win", "NEST",
          "裁决", "赛题", "openresty", "ops-agent", "notify")


class WebFrontendTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(COMP)
        self.manager = TaskManager(lambda task, mgr: 0)
        self.app = ConsoleApp(self.profile, self.manager, web_root=WEB)

    def _get(self, path):
        return self.app.handle_request("GET", path, {}, b"", "127.0.0.1")

    def test_index_and_assets_served(self):
        for path, mime in (
                ("/index.html", "text/html"),
                ("/assets/app.js", "application/javascript"),
                ("/assets/app.css", "text/css")):
            status, headers, data = self._get(path)
            self.assertEqual(status, 200, path)
            self.assertIn(mime, headers["Content-Type"])
            self.assertTrue(data, path)
        # 根路径也回到 index.html
        self.assertEqual(self._get("/")[0], 200)

    def test_frontend_sources_contain_no_scenario_literals(self):
        for rel in ("index.html", "assets/app.js", "assets/app.css"):
            with open(os.path.join(WEB, rel), encoding="utf-8") as fh:
                source = fh.read()
            for banned in BANNED:
                self.assertNotIn(banned, source,
                                 "%s 不应包含场景字面量 %r" % (rel, banned))

    def test_frontend_is_data_driven_not_hardcoded_groups(self):
        # 不得写死旧的固定级别选项；分组/动作只从接口拿
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("/api/config", js)
        self.assertIn("/api/resources", js)
        self.assertIn("/api/tasks", js)
        self.assertIn("/api/stream", js)
        for hardcoded in ('value="l1"', 'value="l2"', 'value="l3"',
                          'value="l4"', "EXEC_ACTIONS", "IO_SOURCES"):
            self.assertNotIn(hardcoded, js)

    def test_frontend_uses_token_header_and_event_source_query(self):
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        # fetch 走自定义令牌头；EventSource 走 query token（浏览器无法给 SSE 加头）
        self.assertIn("X-Vmctl-Token", js)
        self.assertIn("?token=", js)

    def test_frontend_has_no_removed_param_placeholder_field(self):
        # 删除的是步骤参数的 placeholder 配置契约；HTML 输入框原生 placeholder
        # 仍可用于日志过滤等提示，不能按普通字符串在整个页面禁用。
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertNotIn("placeholder", js)

    def test_frontend_select_blank_option_rules(self):
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        # resource 选择器仍渲染空白首项（留空=整组）；static/group 下拉不再有空白项
        self.assertIn('p.source === "resource"', js)
        # group 与 static 共用字符串选项分支（o 即组名/选项值），不渲染空白首项
        self.assertIn("p.source === \"resource\" ? o.id : o", js)
        # static 分支不再无条件插入空白 option（旧实现的 <option value=""></option>）
        self.assertNotIn(': \'<option value=""></option>\';', js)
        # 步骤徽章按 target_type 区分组/资源样式
        self.assertIn("s.target_type", js)


    def test_action_form_wide_compact_and_button_hover_contrast(self):
        with open(os.path.join(WEB, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(WEB, "assets", "app.css"), encoding="utf-8") as fh:
            css = fh.read()
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn('class="card action-card"', html)
        self.assertIn('class="action-fields"', html)
        self.assertIn(".action-card { max-width: none; border-color: rgba(6, 182, 212, .35); }", css)
        self.assertIn(".wf-card[open] { border-color: rgba(6, 182, 212, .35); }", css)
        self.assertIn(".action-fields {", css)
        self.assertIn("flex: 1 1 220px", css)
        # 动作参数与目标/动作使用相同的标签字号、控件高度、圆角和字号。
        self.assertIn(".action-fields .param-ctl {", css)
        self.assertIn("font-size: 12.5px; color: var(--muted);", css)
        self.assertIn("padding: 10px 12px;", css)
        self.assertIn("border-radius: 9px; font-size: 14px;", css)
        # 工作流列表不套用日志节点容器的左右/底部内边距，宽度和间距与任务输出卡一致。
        self.assertIn(".wf-head .wf-run {", css)
        self.assertIn("padding: 5px 14px; font-size: 13px;", css)
        self.assertIn("#statusMeta { margin: 0; padding: 12px 18px 14px; }", css)
        self.assertIn("#workflowList {", css)
        self.assertIn("padding: 0;", css)
        # 亮色主题实心按钮 hover 必须保持深色底/白字，不能被通用浅底 hover 覆盖。
        self.assertIn(':root[data-theme="light"] .btn-primary:hover', css)
        self.assertIn("background: #2563eb", css)
        self.assertIn("color: #fff", css)
        # 共用 optional_key 的多个步骤在前端同步勾选状态。
        self.assertIn("s.optional_key || s.action", js)
        self.assertIn('getAttribute("data-flag")', js)

    def test_console_task_history_selectors_are_wired(self):
        with open(os.path.join(WEB, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn('id="hostBadge"', html)
        self.assertIn('id="sideLogo"', html)
        self.assertIn('hostIp.split(".").pop()', js)
        self.assertIn('state.config.host_ip', js)
        self.assertIn('classList.toggle("offline", !online)', js)
        self.assertIn('id="actionTaskSelect"', html)
        self.assertIn('id="wfTaskSelect"', html)
        self.assertIn("function renderSlotSelect", js)
        self.assertIn("function rememberSlotTask", js)
        self.assertIn("prefs.slotTask", js)
        self.assertIn("排队中，等待前序写操作完成", js)
        # 首屏拉取历史后也要立即填充两个输出槽，不能等下一条 SSE 事件。
        self.assertIn("renderTasks();\n      renderSlotConsoles();", js)
        # 新提交的 queued 任务即使还没有 activity 事件，也要进入队列弹层。
        self.assertIn('t.status === "running" || t.status === "queued"', js)
        self.assertIn("queue: running.filter", js)
        # 自动滚动开关必须参与渲染，不再是无行为的装饰控件。
        self.assertIn('"actionAutoScroll"', js)
        self.assertIn('"wfAutoScroll"', js)

        with open(os.path.join(WEB, "assets", "app.css"), encoding="utf-8") as fh:
            css = fh.read()
        self.assertIn(".log-line { display: flex; gap: 8px;", css)
        self.assertIn(".log-line .s { flex: none; min-width: 34px;", css)
        self.assertIn(".log-line .v { flex: none; min-width: 30px;", css)

    def test_action_run_button_color_and_confirmation_by_write_flag(self):
        with open(os.path.join(WEB, "assets", "app.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn('runBtn.classList.toggle("btn-primary", readonly);', js)
        self.assertIn('runBtn.classList.toggle("btn-danger", !readonly);', js)
        # 只读直接提交；写操作统一进入确认弹窗，dangerous 不再是唯一确认条件。
        self.assertIn("if (a && a.readonly) { run(); return; }", js)
        self.assertIn('"确认执行写操作"', js)


if __name__ == "__main__":
    unittest.main()
