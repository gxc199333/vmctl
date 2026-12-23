"""M2 装配验收：profile 经 registry 实例化驱动、绑定资源、接入日志引擎全链路。

不连真实 hypervisor / SSH：libvirt 注入内存 FakeRunner 承接 virsh argv，日志用内存采集器。
验证"业务在 profile、内核只认抽象"在两个示例 profile 上都成立。
"""
import os
import unittest

from vmctl.logs import MARK, LogPoller, build_segment_script
from vmctl.profile import Profile
from vmctl.providers import build_provider, known_provider_types
from vmctl.providers.base import CapabilityNotSupported
from vmctl.providers.libvirt import LibvirtProvider
from vmctl.providers.shell import ShellProvider

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMP = os.path.join(ROOT, "tests", "profiles", "competition-example", "profile.json")
DOCKER = os.path.join(ROOT, "tests", "profiles", "minimal-docker", "profile.json")


class FakeVirsh:
    """记录全部 virsh argv，按动词回预置 (rc, stdout, stderr)，默认成功空输出。"""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb = argv[3] if len(argv) > 3 else ""
        return self.responses.get(verb, (0, "", ""))



class CompetitionProfileWiringTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(COMP)

    def test_all_providers_build_through_registry(self):
        self.assertIn("kvm", known_provider_types())
        self.assertIn("shell", known_provider_types())
        built = {}
        for name, conf in self.profile.providers.items():
            built[name] = build_provider(conf["type"], name, conf)
        self.assertIsInstance(built["kvm"], LibvirtProvider)
        self.assertIsInstance(built["shell"], ShellProvider)

    def test_resources_bound_to_declared_providers(self):
        # 按 provider 分组；每个 ssh provider 注入归属它的静态资源清单
        by_provider = {}
        for res in self.profile.resources.values():
            for pname in res.providers:
                by_provider.setdefault(pname, []).append(res)
        for name, conf in self.profile.providers.items():
            if conf["type"] != "shell":
                continue
            shell = build_provider("shell", name, conf)
            shell.bind_resources(by_provider.get(name, []))
            self.assertEqual(
                {r.id for r in shell.list_resources()},
                {r.id for r in by_provider.get(name, [])})
        # 13 个资源全部能映射到已声明 provider：12 vm 同时挂 kvm/shell，
        # node-a 只挂 shell。
        self.assertEqual(len(self.profile.resources), 13)
        self.assertTrue(set(by_provider) <= set(self.profile.providers))
        self.assertEqual(set(by_provider), {"kvm", "shell"})
        self.assertEqual(
            {r.id for r in by_provider["shell"]},
            set(self.profile.resources))
        self.assertEqual(
            len(by_provider["kvm"]), 12)
        self.assertTrue(
            all(r.kind.value == "vm" for r in by_provider["kvm"]))

    def test_libvirt_resources_bound_and_virsh_argv_whitelisted(self):
        # 资源只来自 profile 静态声明经 bind_resources 注入，不再做运行时枚举。
        runner = FakeVirsh({"domstate": (0, "running\n", "")})
        provider = LibvirtProvider(
            "kvm", self.profile.providers["kvm"], runner=runner)
        libvirt_resources = [r for r in self.profile.resources.values()
                             if r.provider == "kvm"]
        provider.bind_resources(libvirt_resources)
        self.assertEqual(len(provider.list_resources()), 12)
        # 真实状态查询走标准 virsh，argv 固定前缀且动词在白名单内。
        self.assertEqual(provider.get_state("l1-1").value, "running")
        argv = runner.calls[0]
        self.assertEqual(argv[:3], ["virsh", "-c", "qemu:///system"])
        self.assertEqual(argv[3], "domstate")
        self.assertNotIn("--inventory", argv)

    def test_log_sources_drive_engine_one_cycle(self):
        # 取日志视图展开后的首个节点，内存采集器回灌分段输出
        self.assertTrue(self.profile.log_views)
        view_name = next(iter(self.profile.log_views))
        view = self.profile.log_views[view_name]
        resource, specs = self.profile.resolve_log_targets(view)[0]
        script = build_segment_script(resource, specs)
        self.assertIn(MARK, script)

        def fake_collector(_res, srcs):
            sections = []
            for spec in srcs:
                sections.append("%s SECTION %s" % (MARK, spec.key))
                sections.append("%s-line-1" % spec.key)
                sections.append("%s END" % MARK)
            return True, "\n".join(sections)

        poller = LogPoller([(resource, specs)], fake_collector)
        changed = poller.cycle(view_name)
        node = changed[resource.id]
        self.assertTrue(node["ok"])
        self.assertEqual(set(node["sources"]), {s.key for s in specs})

    def test_windows_node_rejects_ssh_exec_and_logs(self):
        win = next(r for r in self.profile.resources.values()
                   if r.extra.get("os") == "windows")
        ssh = ShellProvider("shell", self.profile.providers["shell"])
        with self.assertRaises(CapabilityNotSupported):
            ssh.build_log_command(win, None)


class DockerProfileWiringTests(unittest.TestCase):
    def setUp(self):
        self.profile = Profile.load(DOCKER)

    def test_container_profile_builds_and_renders_log_target(self):
        # M3：docker-host 现在是独立 docker provider，而非通用 ssh provider
        from vmctl.providers.docker import DockerProvider
        provider = build_provider(
            "docker", "docker-host", self.profile.providers["docker-host"])
        self.assertIsInstance(provider, DockerProvider)
        view = self.profile.log_views["app"]
        web, specs = self.profile.resolve_log_targets(view)[0]
        script = build_segment_script(web, specs)
        # 容器名占位符已按资源字段渲染进只读 docker logs，模板不残留
        self.assertEqual(web.render_value("container"), "demo-web")
        self.assertIn("docker logs --tail 100 demo-web", script)
        self.assertNotIn("{{container}}", script)
        self.assertEqual(self.profile.groups["app"], ["web", "cache"])


if __name__ == "__main__":
    unittest.main()
