# 这份文件目前不在 GitHub 仓库里。
# 来源：本机工作区 /workspace/indicator/tests/test_core.py（从未推送）。
# 若同意纳入仓库，请复制为 tests/test_core.py。
# CI 里的 unit-core job 会在该路径存在时自动跑；需要 python3-gi / GLib，不需要显示器。
#
"""不需要显示器的核心逻辑测试：python3 -m unittest discover -s tests"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gi.repository import GLib  # noqa: E402

from proc_indicator import config as cfgmod  # noqa: E402
from proc_indicator.filters import Filter  # noqa: E402
from proc_indicator.pipeline import EventPipeline  # noqa: E402
from proc_indicator.procinfo import ProcInfo  # noqa: E402


def make_cfg(extra=""):
    import tempfile
    d = tempfile.mkdtemp()
    p = Path(d) / "config.toml"
    p.write_text(extra)
    return cfgmod.load(p)


def run_loop(sec):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + sec
    while time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.005)


def wait_until(predicate, timeout=5.0, message="condition not met"):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        ctx.iteration(False)
        time.sleep(0.005)
    raise AssertionError(message)


class FilterTests(unittest.TestCase):
    def test_builtin_and_user_rules(self):
        cfg = make_cfg('[blacklist]\nnames=["foo*"]\npaths=["/opt/secret/*"]\ncmdlines=["*--quiet-mode*"]\n'
                       'name_regex=["^tmp[0-9]+$"]\ncmdline_regex=["token=\\\\w+"]\n[whitelist]\nnames=["kded6"]\n')
        f = Filter(cfg)
        hid = lambda **kw: f.hidden(ProcInfo(pid=1, **kw))  # noqa: E731
        self.assertTrue(hid(comm="foobar"))
        self.assertTrue(hid(comm="x", exe="/opt/secret/bin/x"))
        self.assertTrue(hid(comm="x", cmdline="x --quiet-mode"))
        self.assertTrue(hid(comm="tmp123"))
        self.assertTrue(hid(comm="curl", cmdline="curl https://a?token=abc"))
        self.assertTrue(hid(comm="systemd-userwor"))          # 内置
        self.assertTrue(hid(comm="chrome", cmdline="/opt/google/chrome/chrome --type=renderer"))  # 内置
        self.assertTrue(hid(comm="kworker/0:1", kthread=True))  # 内核线程
        self.assertFalse(hid(comm="kded6"))                    # 白名单优先
        self.assertFalse(hid(comm="firefox", exe="/usr/lib/firefox/firefox"))

    def test_builtin_off(self):
        f = Filter(make_cfg('[blacklist]\nuse_builtin=false\nhide_kernel_threads=false\n'))
        self.assertFalse(f.hidden(ProcInfo(pid=1, comm="systemd-userwor")))
        self.assertFalse(f.hidden(ProcInfo(pid=2, comm="kthreadd", kthread=True)))

    def test_bad_toml_falls_back(self):
        cfg = make_cfg("this is = = not toml")
        self.assertTrue(cfg.errors)
        self.assertEqual(cfg.num("behavior", "max_cards", 18), 5)  # 默认值来自 default-config.toml


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.out = []
        cfg = make_cfg('[behavior]\nmax_events_per_second=5\nmerge_window_ms=20\n[blacklist]\nnames=["hideme"]\n')
        self.p = EventPipeline(cfg, Filter(cfg), self.out.append)

    def test_fork_exec_merged_into_create(self):
        self.p.feed({"e": "fork", "pid": 10, "ppid": 1, "comm": "bash", "t": 1.0})
        self.p.feed({"e": "exec", "pid": 10, "ppid": 1, "comm": "ls", "exe": "/usr/bin/ls", "cmd": "ls -l", "t": 1.001})
        self.p.feed({"e": "exit", "pid": 10, "code": 2, "sig": 0, "t": 1.5})
        kinds = [(e.kind, e.name) for e in self.out]
        self.assertEqual(kinds, [("create", "ls"), ("exit", "ls")])
        self.assertIn("(10) ls -l", self.out[0].detail)
        self.assertIn("退出代码 2", self.out[1].detail)
        self.assertIn("500ms", self.out[1].detail)

    def test_signal_and_fork_only(self):
        self.p.feed({"e": "fork", "pid": 11, "ppid": 1, "comm": "zsh", "t": 1.0})
        run_loop(0.08)  # 超过 merge window，没有 exec → 仍然显示为创建
        self.p.feed({"e": "exit", "pid": 11, "code": 0, "sig": 9, "t": 2.0})
        self.assertEqual([e.kind for e in self.out], ["create", "exit"])
        self.assertIn("SIGKILL(9)", self.out[1].detail)

    def test_exec_of_existing_process(self):
        self.p.feed({"e": "exec", "pid": 12, "ppid": 1, "comm": "vim", "cmd": "vim a.txt"})
        self.assertEqual(self.out[0].kind, "exec")

    def test_blacklist_and_kthread(self):
        self.p.feed({"e": "fork", "pid": 13, "ppid": 2, "comm": "kworker/1:0", "k": 1})
        self.p.feed({"e": "exit", "pid": 13, "code": 0, "sig": 0, "k": 1})
        self.p.feed({"e": "fork", "pid": 14, "ppid": 1, "comm": "x"})
        self.p.feed({"e": "exec", "pid": 14, "ppid": 1, "comm": "hideme", "cmd": "hideme"})
        self.p.feed({"e": "exit", "pid": 14, "code": 0, "sig": 0})
        self.assertEqual(self.out, [])

    def test_rate_limit_merges(self):
        for i in range(200):
            pid = 1000 + i
            self.p.feed({"e": "fork", "pid": pid, "ppid": 1, "comm": "make"})
            self.p.feed({"e": "exec", "pid": pid, "ppid": 1, "comm": "cc1", "cmd": "cc1 x.c"})
        shown = len(self.out)
        self.assertLessEqual(shown, 6)
        wait_until(
            lambda: self.out and self.out[-1].kind == "merged",
            timeout=5.0,
            message="expected a merged event within 5s",
        )
        self.assertEqual(self.out[-1].kind, "merged")
        self.assertIn("cc1", self.out[-1].detail)

    def test_poll_unknown_exit_code(self):
        info = ProcInfo(pid=20, comm="sleep", cmdline="sleep 9")
        self.p.feed({"e": "create", "info": info})
        self.p.feed({"e": "exit", "pid": 20, "info": info, "code": None})
        self.assertIn("退出代码未知", self.out[1].detail)


if __name__ == "__main__":
    unittest.main()
