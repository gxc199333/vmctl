"""ShellProvider 部署同步（rsync sync_dirs）专项测试。

不连真实主机、不 fork rsync/ssh：Executor 用内存 fake 承接所有 argv 并断言。
本地源根用 tempfile 建真实目录，以验证"源目录缺失即 fail-close"的文件系统判定，
无需为生产代码额外注入路径检查接缝。
"""
import os
import tempfile
import unittest

from vmctl.model import ActionSpec, LogSourceSpec, Resource, ResourceKind
from vmctl.providers.base import CapabilityNotSupported, ProviderError
from vmctl.providers.shell import ShellProvider


def make_resource(rid="h1", os_name="linux"):
    return Resource(id=rid, kind=ResourceKind.NODE, provider="shell",
                    groups=["g"], address="192.0.2.10:22",
                    extra={"ip": "192.0.2.10", "os": os_name})


class RecordingExecutor:
    """按命令可执行名分发预置结果，并完整记录每次 (argv, env)。"""

    def __init__(self, fail_on=None):
        self.calls = []
        # fail_on: 命令名集合（如 {"rsync"}），命中即返回非零。
        self.fail_on = set(fail_on or [])

    def __call__(self, argv, env):
        self.calls.append((list(argv), dict(env)))
        if argv and argv[0] in self.fail_on:
            return 1, "boom from %s" % argv[0]
        return 0, "ok-%d" % len(self.calls)

    def names(self):
        return [c[0][0] for c in self.calls]

    def argvs(self):
        return [c[0] for c in self.calls]


class SyncDirsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        # 本地源根：deploy.sh + 两个同步子目录。
        self.script = os.path.join(self.root, "deploy.sh")
        with open(self.script, "w") as fh:
            fh.write("#!/bin/bash\n")
        os.mkdir(os.path.join(self.root, "conf"))
        os.mkdir(os.path.join(self.root, "bin"))

    def tearDown(self):
        self.tmp.cleanup()

    def _provider(self, **overrides):
        cfg = {"type": "shell", "host": "{{ip}}",
               "user": "ops", "port": 2222,
               "key_path": "~/.ssh/id_ed25519", "remote_root": "/opt/app",
               "local_root": self.root, "sudo": False}
        cfg.update(overrides)
        p = ShellProvider("shell", cfg, resources=[make_resource()])
        return p

    def _action(self, **overrides):
        spec = dict(name="deploy", label="部署", kinds=[ResourceKind.NODE],
                    script="deploy.sh",
                    args=["app", "reset"], sync_dirs=["conf", "bin"])
        spec.update(overrides)
        return ActionSpec(**spec)

    def test_full_flow_order_and_argv(self):
        ex = RecordingExecutor()
        progress = []
        ex.on_progress = lambda step, msg: progress.append((step, msg))
        p = self._provider()
        rc, _ = p.run_action(make_resource(), self._action(), ex)
        self.assertEqual(rc, 0)
        self.assertEqual([step for step, _ in progress],
                         ["ssh", "rsync", "rsync", "rsync", "ssh", "ssh"])
        self.assertIn("创建远端目录", progress[0][1])
        self.assertIn("deploy.sh", progress[1][1])
        self.assertIn("conf", progress[2][1])
        self.assertIn("bin", progress[3][1])
        self.assertIn("执行远程命令", progress[4][1])
        self.assertIn("cd /opt/app", progress[4][1])
        self.assertIn("bash deploy.sh app reset", progress[4][1])
        self.assertIn("清理远端推送物", progress[5][1])
        # 顺序：mkdir → rsync(脚本) → rsync(conf) → rsync(bin) → ssh 执行 → rm 清理。
        self.assertEqual(ex.names(),
                         ["ssh", "rsync", "rsync", "rsync", "ssh", "ssh"])

        mkdir_cmd, rs_script, rs_conf, rs_bin, run_cmd, rm_cmd = ex.argvs()
        # mkdir 落在 remote_root。
        self.assertIn("mkdir -p /opt/app", mkdir_cmd[-1])
        # 三条 rsync：脚本不带 --delete，两个目录带 --delete。
        self.assertNotIn("--delete", rs_script)
        self.assertIn("--delete", rs_conf)
        self.assertIn("--delete", rs_bin)
        for argv in (rs_script, rs_conf, rs_bin):
            self.assertEqual(argv[0], "rsync")
            self.assertIn("-az", argv)
            self.assertIn("-v", argv)
            # 目标固定为 ops@host:/opt/app/
            self.assertEqual(argv[-1], "ops@192.0.2.10:/opt/app/")
        # 源路径正确拼到 local_root。
        self.assertEqual(rs_conf[-2], os.path.join(self.root, "conf"))
        self.assertEqual(rs_bin[-2], os.path.join(self.root, "bin"))
        self.assertEqual(rs_script[-2], self.script)
        # 执行命令含 cd 部署根与脚本。
        self.assertIn("cd /opt/app", run_cmd[-1])
        self.assertIn("bash deploy.sh app reset", run_cmd[-1])
        # 清理覆盖两个目录与脚本。
        self.assertIn("rm -rf", rm_cmd[-1])
        self.assertIn("/opt/app/conf", rm_cmd[-1])
        self.assertIn("/opt/app/bin", rm_cmd[-1])
        self.assertIn("/opt/app/deploy.sh", rm_cmd[-1])

    def test_rsync_reuses_ssh_credentials(self):
        ex = RecordingExecutor()
        p = self._provider()
        p.run_action(make_resource(), self._action(), ex)
        for argv in ex.argvs():
            if argv[0] != "rsync":
                continue
            e_idx = argv.index("-e")
            ssh_e = argv[e_idx + 1]
            # -e 透传的 ssh 选项与普通 ssh 命令同源：端口、key（~ 已展开）、用户。
            self.assertIn("2222", ssh_e)
            self.assertIn(os.path.expanduser("~/.ssh/id_ed25519"), ssh_e)
            self.assertIn("BatchMode=yes", ssh_e)
        # 普通 ssh 命令也走同一 user/port/key（验证连接参数接线修复）。
        plain_ssh = [a for a in ex.argvs() if a[0] == "ssh"][0]
        self.assertIn("2222", plain_ssh)
        self.assertIn(os.path.expanduser("~/.ssh/id_ed25519"), plain_ssh)
        self.assertEqual(plain_ssh[-2].split("@")[0], "ops")

    def test_missing_local_dir_fails_close(self):
        ex = RecordingExecutor()
        p = self._provider()
        action = self._action(sync_dirs=["conf", "missing-dir"])
        with self.assertRaises(ProviderError) as ctx:
            p.run_action(make_resource(), action, ex)
        self.assertIn("本地同步目录不存在", str(ctx.exception))
        # 已执行 mkdir + 脚本 rsync + conf，到 missing 即中止：没有 ssh 执行、没有清理。
        self.assertNotIn("ssh", [n for n in ex.names()][3:])
        self.assertTrue(all(n != "ssh" or "mkdir" in a[-1]
                            for n, a in zip(ex.names(), ex.argvs())))

    def test_missing_script_fails_close(self):
        ex = RecordingExecutor()
        p = self._provider()
        action = self._action(script="nope.sh", sync_dirs=[])
        with self.assertRaises(ProviderError) as ctx:
            p.run_action(make_resource(), action, ex)
        self.assertIn("本地部署脚本不存在", str(ctx.exception))
        # 只发了 mkdir，未进入 rsync。
        self.assertEqual(ex.names(), ["ssh"])

    def test_mkdir_failure_aborts(self):
        ex = RecordingExecutor(fail_on={"ssh"})  # 第一条 ssh 即 mkdir 失败
        p = self._provider()
        with self.assertRaises(ProviderError) as ctx:
            p.run_action(make_resource(), self._action(), ex)
        self.assertIn("创建远端目录", str(ctx.exception))
        self.assertNotIn("rsync", ex.names())

    def test_rsync_failure_aborts_before_run(self):
        ex = RecordingExecutor(fail_on={"rsync"})
        p = self._provider()
        with self.assertRaises(ProviderError) as ctx:
            p.run_action(make_resource(), self._action(), ex)
        self.assertIn("同步", str(ctx.exception))
        # 失败后不应出现远端脚本执行（带 bash 的 ssh）或清理。
        for argv in ex.argvs():
            if argv[0] == "ssh":
                self.assertNotIn("bash deploy.sh", argv[-1])
                self.assertNotIn("rm -rf", argv[-1])

    def test_clean_false_retains_remote_files(self):
        ex = RecordingExecutor()
        p = self._provider(clean=False)
        rc, _ = p.run_action(make_resource(), self._action(), ex)
        self.assertEqual(rc, 0)
        # 无清理 rm：最后一条是 ssh 执行而非 rm。
        self.assertEqual(ex.names()[-1], "ssh")
        for argv in ex.argvs():
            if argv[0] == "ssh":
                self.assertNotIn("rm -rf", argv[-1])

    def test_sudo_prefixes_remote_commands(self):
        ex = RecordingExecutor()
        p = self._provider(sudo=True)
        p.run_action(make_resource(), self._action(), ex)
        mkdir_cmd, _, _, _, run_cmd, rm_cmd = ex.argvs()
        self.assertTrue(mkdir_cmd[-1].startswith("sudo mkdir"))
        self.assertIn("sudo bash deploy.sh", run_cmd[-1])
        self.assertTrue(rm_cmd[-1].startswith("sudo rm -rf"))

    def test_relative_sync_requires_local_root(self):
        ex = RecordingExecutor()
        p = self._provider(local_root="")
        with self.assertRaises(ProviderError) as ctx:
            p.run_action(make_resource(), self._action(), ex)
        self.assertIn("local_root", str(ctx.exception))

    def test_absolute_sync_dir_bypasses_local_root(self):
        ex = RecordingExecutor()
        # 绝对目录建在 local_root 之外：若被二次拼接会产生不存在的嵌套路径。
        outside = tempfile.mkdtemp()
        try:
            p = self._provider(local_root=self.root)
            action = self._action(sync_dirs=[outside])
            rc, _ = p.run_action(make_resource(), action, ex)
            self.assertEqual(rc, 0)
            rs = [a for a in ex.argvs()
                  if a[0] == "rsync" and "--delete" in a]
            self.assertEqual(rs[0][-2], outside)
        finally:
            os.rmdir(outside)

    def test_plain_command_without_sync_skips_rsync(self):
        ex = RecordingExecutor()
        p = self._provider()
        action = ActionSpec(
            name="check", label="自检", kinds=[ResourceKind.NODE],
            args=["echo", "{{ip}}"])  # 无 script、无 sync_dirs
        rc, _ = p.run_action(make_resource(), action, ex)
        self.assertEqual(rc, 0)
        self.assertEqual(ex.names(), ["ssh"])  # 单条远程命令，无 rsync/mkdir/rm

    def test_provider_default_script_used_when_action_omits(self):
        ex = RecordingExecutor()
        p = self._provider(script="deploy.sh")  # provider 级默认脚本
        action = self._action(script=None)      # 动作未声明脚本
        rc, _ = p.run_action(make_resource(), action, ex)
        self.assertEqual(rc, 0)
        # 仍走完整同步流程并以 deploy.sh 执行。
        run_cmd = [a for a in ex.argvs() if a[0] == "ssh" and "bash" in a[-1]][0]
        self.assertIn("bash deploy.sh", run_cmd[-1])

    def test_windows_still_rejected(self):
        p = self._provider()
        with self.assertRaises(CapabilityNotSupported):
            p.run_action(make_resource(rid="w1", os_name="windows"),
                         self._action(), RecordingExecutor())

    # —— 日志采集命令必须复用规范化 ssh 凭据（回归裸 ssh 丢端口/密钥） ——
    def _log_source(self, backend, target):
        return LogSourceSpec(key="k", label="日志", backend=backend,
                             target=target, tail_lines=200)

    def test_log_command_carries_port_key_and_user(self):
        p = self._provider()  # port 2222 + key ~/.ssh/id_ed25519 + user ops
        res = make_resource()
        for backend, target, fragment in (
            ("file", "/var/log/app.log", "tail -n 200 /var/log/app.log"),
            ("docker", "web", "docker logs --tail 200 web 2>&1"),
            ("outfiles", "/out", "ls -lh /out"),
        ):
            argv = p.build_log_command(res, self._log_source(backend, target))
            self.assertEqual(argv[0], "ssh")
            self.assertIn("2222", argv)
            self.assertIn(os.path.expanduser("~/.ssh/id_ed25519"), argv)
            self.assertIn("ops@192.0.2.10", argv)
            self.assertEqual(argv[-1], fragment)

    def test_log_command_rejects_unknown_backend(self):
        p = self._provider()
        with self.assertRaises(CapabilityNotSupported):
            p.build_log_command(
                make_resource(), self._log_source("bogus", "/x"))

    def test_log_command_rejects_windows(self):
        p = self._provider()
        with self.assertRaises(CapabilityNotSupported):
            p.build_log_command(
                make_resource(rid="w1", os_name="windows"),
                self._log_source("file", "/x.log"))


if __name__ == "__main__":
    unittest.main()
