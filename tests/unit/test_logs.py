"""通用日志引擎测试：内存假采集器，不连真实 SSH/落盘敏感目录。"""
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from vmctl.logs import (FULL_LOG_CAP, INTERVAL_RANGE, KEEP_RANGE,
                        TAIL_RANGE, LogPersister, LogPoller, MARK,
                        build_segment_script, clamp, parse_line_time_ms,
                        parse_segments, select_log_lines)
from vmctl.model import LogSourceSpec, Resource, ResourceKind
from vmctl.providers.shell import ShellProvider


def _resource(rid="l1-1"):
    return Resource(id=rid, kind=ResourceKind.NODE, provider="ssh-1",
                    address="192.0.2.11:22", extra={"ip": "192.0.2.11"})


def _sources():
    return [
        LogSourceSpec(key="web", label="web 容器", backend="docker",
                      target="sqli-lab-web", tail_lines=50),
        LogSourceSpec(key="agent", label="agent 日志", backend="file",
                      target="/var/log/ops-agent.log", tail_lines=50),
    ]


def _segmented(payload_by_key):
    lines = []
    for key, text in payload_by_key.items():
        lines.append("%s SECTION %s" % (MARK, key))
        lines.extend(text.splitlines())
        lines.append("%s END" % MARK)
    lines.append("%s DONE" % MARK)
    return "\n".join(lines)


class ClampTests(unittest.TestCase):
    def test_clamps_to_range_and_handles_garbage(self):
        self.assertEqual(clamp(999, INTERVAL_RANGE), INTERVAL_RANGE[1])
        self.assertEqual(clamp(99999, TAIL_RANGE), TAIL_RANGE[1])
        self.assertEqual(clamp(-5, KEEP_RANGE), KEEP_RANGE[0])
        self.assertEqual(clamp("x", INTERVAL_RANGE), INTERVAL_RANGE[0])
        self.assertEqual(clamp(10, (1, 60)), 10)


class SegmentScriptTests(unittest.TestCase):
    def test_script_is_readonly_and_whitelisted(self):
        res = Resource(id="n1", kind=ResourceKind.NODE, provider="ssh-1",
                       extra={"ip": "192.0.2.11"})
        script = build_segment_script(res, _sources())
        self.assertIn("docker logs --tail 50 sqli-lab-web", script)
        self.assertIn("tail -n 50 /var/log/ops-agent.log", script)
        self.assertIn("SECTION", script)
        # 只读：不允许出现写命令（2>/dev/null 的重定向不算写操作）
        for banned in ("rm ", "mv ", "tee", "mkfifo", ">>", "| sh", "bash -c"):
            self.assertNotIn(banned, script)

    def test_template_target_renders_from_resource(self):
        res = Resource(id="web", kind=ResourceKind.CONTAINER,
                       provider="ssh-1", extra={"container": "demo-web"})
        src = [LogSourceSpec(key="out", label="out", backend="docker",
                             target="{{container}}")]
        script = build_segment_script(res, src)
        self.assertIn("docker logs --tail 200 demo-web", script)
        self.assertNotIn("{{container}}", script)

    def test_missing_template_field_fails_closed(self):
        res = Resource(id="web", kind=ResourceKind.CONTAINER, provider="p")
        src = [LogSourceSpec(key="out", label="out", backend="docker",
                             target="{{container}}")]
        with self.assertRaises(Exception):
            build_segment_script(res, src)

    def test_unknown_backend_fails_closed(self):
        res = _resource()
        bad = [LogSourceSpec(key="x", label="x", backend="webshell")]
        with self.assertRaises(ValueError):
            build_segment_script(res, bad)


class ParseSegmentsTests(unittest.TestCase):
    def test_parses_sections_and_bounds_keep_lines(self):
        raw = _segmented({
            "web": "\n".join("line-%d" % i for i in range(100)),
            "agent": "a\nb",
        })
        result = parse_segments(raw, _sources(), keep_lines=30)
        self.assertEqual(result["web"]["ok"], True)
        self.assertEqual(len(result["web"]["lines"]), 30)
        # 尾部保留：最新行在最后
        self.assertEqual(result["web"]["lines"][-1], "line-99")
        self.assertEqual(result["agent"]["lines"], ["a", "b"])

    def test_missing_source_gets_fallback_marker(self):
        raw = _segmented({"web": "only-web"})  # agent 段缺失
        result = parse_segments(raw, _sources())
        self.assertFalse(result["agent"]["ok"])
        self.assertEqual(result["agent"]["error"], "本轮未采集到")
        self.assertEqual(result["agent"]["lines"], [])

    def test_unclosed_section_is_drained(self):
        raw = ("%s SECTION web\nx\ny" % MARK)  # 无 END/DONE，远端异常
        result = parse_segments(raw, _sources())
        self.assertEqual(result["web"]["lines"], ["x", "y"])


class PersisterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vmctl-logs-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _file(self):
        days = [d for d in os.listdir(self.tmp) if d.isdigit()]
        self.assertTrue(days)
        names = os.listdir(os.path.join(self.tmp, days[0]))
        return os.path.join(self.tmp, days[0], names[0])

    def test_first_frame_then_incremental_append(self):
        p = LogPersister(self.tmp)
        p.append_incremental("l1", "l1-1", "web", ["a", "b", "c"])
        p.append_incremental("l1", "l1-1", "web", ["b", "c", "d"])
        with open(self._file(), encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines()
                     if not ln.startswith("#")]
        # 首帧全量 a/b/c，第二帧只追加锚点 c 之后的新行 d，不重复 b/c
        self.assertEqual(lines, ["a", "b", "c", "d"])

    def test_repeated_tail_line_uses_full_sequence_overlap(self):
        p = LogPersister(self.tmp)
        p.append_incremental("l1", "l1-1", "web", ["a", "x"])
        # 上一帧尾行 x 在新帧中重复出现；若只匹配最后一个 x，会漏掉 b 和新 x。
        p.append_incremental("l1", "l1-1", "web", ["a", "x", "b", "x"])
        # 窗口继续滑动，三行后缀重叠后只追加 c。
        p.append_incremental("l1", "l1-1", "web", ["x", "b", "x", "c"])
        with open(self._file(), encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines()
                     if not ln.startswith("#")]
        self.assertEqual(lines, ["a", "x", "b", "x", "c"])

    def test_empty_frame_resets_anchor_before_new_window(self):
        p = LogPersister(self.tmp)
        p.append_incremental("l1", "l1-1", "web", ["a", "b"])
        p.append_incremental("l1", "l1-1", "web", [])
        # 空帧后的 b 属于新窗口，不能用清空前的后缀匹配吞掉整帧快照。
        p.append_incremental("l1", "l1-1", "web", ["b", "c"])
        with open(self._file(), encoding="utf-8") as fh:
            body = fh.read()
        lines = [ln for ln in body.splitlines() if not ln.startswith("#")]
        self.assertIn("窗口跳变", body)
        self.assertEqual(lines, ["a", "b", "b", "c"])

    def test_new_day_file_starts_with_full_window(self):
        p = LogPersister(self.tmp)
        with mock.patch.object(p, "_cleanup_old"):
            with mock.patch("vmctl.logs.time.strftime",
                            side_effect=lambda fmt: "20261220"):
                p.append_incremental("l1", "l1-1", "web", ["a", "b"])
            with mock.patch("vmctl.logs.time.strftime",
                            side_effect=lambda fmt: "20261221"):
                # b 与前一天窗口重叠，但新一天不能只写新增的 c。
                p.append_incremental("l1", "l1-1", "web", ["b", "c"])
        path = os.path.join(self.tmp, "20261221", "l1_l1-1_web.log")
        with open(path, encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines()
                     if not ln.startswith("#")]
        self.assertEqual(lines, ["b", "c"])

    def test_window_rotation_rewrites_full_snapshot(self):
        p = LogPersister(self.tmp)
        p.append_incremental("l1", "l1-1", "web", ["a", "b"])
        # 上一轮尾行 b 已滚出窗口，找不到锚点 -> 全量补写并标注跳变
        p.append_incremental("l1", "l1-1", "web", ["x", "y"])
        with open(self._file(), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("窗口跳变", body)
        self.assertIn("y", body)

    def test_cleanup_selects_expired_day_dirs(self):
        p = LogPersister(self.tmp, retain_days=7)
        old = os.path.join(self.tmp, "20000101")
        fresh = os.path.join(self.tmp, time.strftime("%Y%m%d"))
        os.makedirs(old)
        os.makedirs(fresh)
        with mock.patch("vmctl.logs.shutil.rmtree") as removed:
            p._cleanup_old(time.strftime("%Y%m%d"))
        removed_paths = [call.args[0] for call in removed.call_args_list]
        # 过期目录被选中清理，当天目录不动（不依赖真实删除，兼容沙箱重定向）
        self.assertIn(old, removed_paths)
        self.assertNotIn(fresh, removed_paths)


class PollerTests(unittest.TestCase):
    def _poller(self, payloads, sources=None, provider=None,
                persister=None, on_update=None):
        sources = sources or _sources()
        resource = _resource()
        calls = {"n": 0}

        def collector(res, srcs):
            idx = min(calls["n"], len(payloads) - 1)
            calls["n"] += 1
            return payloads[idx]

        poller = LogPoller(
            [(resource, sources)], collector, provider=provider,
            persister=persister, on_update=on_update)
        return poller, resource, calls

    def test_first_cycle_emits_node_second_identical_is_suppressed(self):
        raw = _segmented({"web": "w1", "agent": "a1"})
        updates = []
        poller, _res, _calls = self._poller(
            [(True, raw), (True, raw)], on_update=lambda s, p: updates.append(p))
        first = poller.cycle("l1")
        second = poller.cycle("l1")
        self.assertIn("l1-1", first)
        self.assertEqual(first["l1-1"]["ok"], True)
        # 内容哈希未变且连通性未变 -> 无增量
        self.assertEqual(second, {})
        self.assertEqual(len(updates), 1)

    def test_content_change_is_re_emitted(self):
        raw1 = _segmented({"web": "w1", "agent": "a1"})
        raw2 = _segmented({"web": "w2", "agent": "a1"})
        poller, _res, _calls = self._poller([(True, raw1), (True, raw2)])
        poller.cycle("l1")
        changed = poller.cycle("l1")
        self.assertIn("l1-1", changed)
        self.assertEqual(
            changed["l1-1"]["sources"]["web"]["lines"], ["w2"])

    def test_failed_collection_degrades_without_killing_poller(self):
        good = _segmented({"web": "w1", "agent": "a1"})
        poller, _res, _calls = self._poller(
            [(True, good), (False, "ssh: connection refused")])
        poller.cycle("l1")
        changed = poller.cycle("l1")
        node = changed["l1-1"]
        self.assertFalse(node["ok"])
        self.assertIn("connection refused", node["error"])

    def test_collector_exception_is_caught(self):
        def boom(_res, _srcs):
            raise RuntimeError("boom")
        poller = LogPoller([(_resource(), _sources())], boom)
        changed = poller.cycle("l1")
        self.assertFalse(changed["l1-1"]["ok"])

    def test_provider_processors_rewrite_lines(self):
        # ShellProvider.read_log_source 执行 source 上显式声明的处理规则。
        provider = ShellProvider(
            "ssh-1", {"host": "{{ip}}", "user": "root"})
        sources = [LogSourceSpec(
            key="web", label="web", backend="docker",
            target="sqli-lab-web",
            processors=[{"type": "drop_lines_containing", "text": "[AUDIT]"}])]
        raw = _segmented({"web": "keep\n[AUDIT] drop\nalso-keep"})
        poller = LogPoller([(_resource(), sources)],
                           lambda r, s: (True, raw), provider=provider)
        changed = poller.cycle("l1")
        self.assertEqual(
            changed["l1-1"]["sources"]["web"]["lines"],
            ["keep", "also-keep"])

    def test_configure_clamps_and_reports(self):
        poller, _r, _c = self._poller([(True, "")])
        out = poller.configure(interval=9999, tail_lines=-1,
                               keep_lines="bad")
        self.assertEqual(out["interval"], INTERVAL_RANGE[1])
        self.assertEqual(out["tail_lines"], TAIL_RANGE[0])
        self.assertEqual(out["keep_lines"], KEEP_RANGE[0])
        self.assertTrue(out["changed"])

    def test_persister_receives_changed_frames(self):
        tmp = tempfile.mkdtemp(prefix="vmctl-logs-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        persister = LogPersister(tmp)
        raw = _segmented({"web": "w1", "agent": "a1"})
        resource = _resource()
        poller = LogPoller([(resource, _sources())],
                           lambda r, s: (True, raw), persister=persister)
        poller.cycle("l1")
        poller.cycle("l1")
        days = os.listdir(tmp)
        self.assertEqual(len(days), 1)
        files = os.listdir(os.path.join(tmp, days[0]))
        self.assertTrue(any("web" in f for f in files))


class SelectLogLinesTests(unittest.TestCase):
    """full 历史筛选：关键字小写子串、时间继承、cap 保留最新命中。"""

    def test_keyword_case_insensitive_substring(self):
        lines = ["Hello World", "another line", "WORLD again"]
        matched, total, truncated = select_log_lines(lines, kw="world")
        self.assertEqual(total, 2)
        self.assertFalse(truncated)
        self.assertEqual(matched, ["Hello World", "WORLD again"])

    def test_cap_keeps_latest_matches_and_flags_truncation(self):
        lines = ["kw line %05d" % i for i in range(FULL_LOG_CAP + 5)]
        matched, total, truncated = select_log_lines(lines, kw="kw")
        self.assertEqual(len(matched), FULL_LOG_CAP)
        self.assertEqual(total, FULL_LOG_CAP + 5)
        self.assertTrue(truncated)
        # deque(maxlen=cap) 保留最新：最早 5 条被挤出
        self.assertEqual(matched[0], "kw line 00005")
        self.assertEqual(matched[-1],
                         "kw line %05d" % (FULL_LOG_CAP + 4))

    def test_time_window_uses_inherited_timestamp(self):
        t1 = parse_line_time_ms("2026-12-15T10:00:00 x", None)
        t2 = parse_line_time_ms("2026-12-15T11:00:00 x", None)
        lines = ["2026-12-15T10:00:00 early", "inherited early line",
                 "2026-12-15T11:00:00 late", "inherited late line"]
        matched, total, _ = select_log_lines(
            lines, start_ms=t2, end_ms=t2 + 60000)
        self.assertEqual(total, 2)
        self.assertEqual(matched,
                         ["2026-12-15T11:00:00 late",
                          "inherited late line"])
        # 继承链对被过滤行同样推进：窗口外行不影响后续行的时间判定
        self.assertTrue(t1 < t2)

    def test_timestampless_line_hidden_under_time_filter(self):
        stamped = "2026-12-15T10:00:00 stamped"
        t = parse_line_time_ms(stamped, None)
        matched, total, _ = select_log_lines(
            ["no timestamp here", stamped], start_ms=t - 1000)
        self.assertEqual(total, 1)
        self.assertEqual(matched, [stamped])

    def test_no_filter_returns_everything(self):
        lines = ["a", "b", "c"]
        matched, total, truncated = select_log_lines(lines)
        self.assertEqual((matched, total, truncated), (lines, 3, False))


if __name__ == "__main__":
    unittest.main()
