#!/usr/bin/env python3
"""一键离线演示入口（零参数、零第三方依赖、零真实副作用）。

直接 `python demo.py` 即可在本机起一个完整控制台：
  - 默认加载 competition-example profile（可用 --profile 切换到 minimal-docker）；
  - 未注入任何真实 hypervisor / SSH / docker 驱动，任务全部由内置演示引擎回放，
    不会触碰真实资源，适合离线体验与开源首屏试用；
  - 绑定回环地址、自动选择空闲端口，并打印访问地址与停止方式。

需要对外提供服务或接入真实驱动时，请改用 `python -m vmctl.server`。
"""
import argparse
import os
import sys
import webbrowser

from vmctl.profile import Profile
from vmctl.server import ConsoleApp, _QuietHTTPServer, _Handler
from vmctl.tasks import TaskManager
from vmctl.demo import DemoEngine

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROFILE = os.path.join(
    ROOT, "tests", "profiles", "competition-example", "profile.json")


def _free_port(preferred: int) -> int:
    import socket
    for port in range(preferred, preferred + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("127.0.0.1 的 %d 起 50 个端口均被占用" % preferred)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="vmctl 一键离线演示")
    parser.add_argument("--profile", default=DEFAULT_PROFILE,
                        help="profile.json 路径（默认 competition-example）")
    parser.add_argument("--no-browser", action="store_true",
                        help="只启动服务，不自动打开浏览器")
    args = parser.parse_args(argv)

    profile = Profile.load(args.profile)
    web_root = os.path.join(ROOT, "vmctl", "web")
    manager = TaskManager(lambda task, mgr: 0)
    engine = DemoEngine(profile, manager)
    app = ConsoleApp(profile, manager, web_root=web_root)
    manager._runner = engine.runner

    port = _free_port(int(profile.console.get("port", 18080)))
    server = _QuietHTTPServer(("127.0.0.1", port), _Handler)
    _Handler.app = app
    url = "http://127.0.0.1:%d/" % port
    print("=" * 64)
    print(" vmctl 离线演示已启动（演示引擎，无任何真实副作用）")
    print(" profile : %s" % os.path.relpath(args.profile, ROOT))
    print(" 地址    : %s" % url)
    print(" 停止    : 在本窗口按 Ctrl+C")
    print("=" * 64)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n演示已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
