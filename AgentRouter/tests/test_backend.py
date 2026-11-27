#!/usr/bin/env python3
"""Edge-case tests for backend/claude_usage.py using synthetic transcripts.

Run: python3 -m unittest discover -s tests -v
"""
import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "claude_usage", os.path.join(HERE, "..", "backend", "claude_usage.py"))
cu = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cu)


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def asst(mid, ts, out=10, inp=1, cr=100, cw=5, block=None, stop="end_turn", sid="s1", cwd="/tmp/proj"):
    block = block or {"type": "text", "text": "x"}
    return {"type": "assistant", "timestamp": iso(ts), "sessionId": sid, "cwd": cwd,
            "message": {"id": mid, "model": "claude-test-1", "stop_reason": stop,
                        "content": [block],
                        "usage": {"input_tokens": inp, "output_tokens": out,
                                  "cache_read_input_tokens": cr,
                                  "cache_creation_input_tokens": cw}}}


def user(ts, text, sid="s1"):
    return {"type": "user", "timestamp": iso(ts), "sessionId": sid, "cwd": "/tmp/proj",
            "message": {"role": "user", "content": text}}


class BackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.proj = os.path.join(self.tmp, "projects", "-tmp-proj")
        os.makedirs(self.proj)
        self.cache = os.path.join(self.tmp, "cache")
        self.f = os.path.join(self.proj, "s1.jsonl")
        self.now = time.time()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_backend(self, *extra):
        buf = io.StringIO()
        with redirect_stdout(buf):
            cu.main(["--projects-dir", os.path.join(self.tmp, "projects"),
                     "--cache-dir", self.cache] + list(extra))
        return json.loads(buf.getvalue())

    def write(self, objs, mode="a", raw=b""):
        with open(self.f, mode + "b") as fh:
            for o in objs:
                fh.write(json.dumps(o).encode() + b"\n")
            fh.write(raw)

    def test_dedupe_and_incremental(self):
        t = self.now - 60
        self.write([user(t - 5, "hello"), asst("m1", t), asst("m1", t), asst("m2", t + 1)])
        s1 = self.run_backend()
        self.assertEqual(s1["today"]["tokens"]["output"], 20)
        self.write([asst("m2", t + 1), asst("m3", t + 2)])
        s2 = self.run_backend()
        self.assertEqual(s2["today"]["tokens"]["output"], 30)
        s3 = self.run_backend("--rebuild")
        self.assertEqual(s3["today"]["tokens"], s2["today"]["tokens"])

    def test_partial_and_malformed(self):
        t = self.now - 60
        partial = json.dumps(asst("m2", t + 1)).encode()
        self.write([asst("m1", t)], raw=b"{\"type\":\"assistant\", broken\n" + partial[:40])
        s = self.run_backend()
        self.assertEqual(s["today"]["tokens"]["output"], 10)
        self.assertEqual(s["meta"]["malformed_lines"], 1)
        with open(self.f, "ab") as fh:  # complete the partial line
            fh.write(partial[40:] + b"\n")
        s = self.run_backend()
        self.assertEqual(s["today"]["tokens"]["output"], 20)

    def test_unterminated_quiet_last_line(self):
        t = self.now - 60
        self.write([asst("m1", t)], raw=json.dumps(asst("m2", t + 1)).encode())
        old = time.time() - 120
        os.utime(self.f, (old, old))
        s = self.run_backend()
        self.assertEqual(s["today"]["tokens"]["output"], 20)

    def test_rotation_and_delete(self):
        t = self.now - 60
        self.write([asst("m1", t), asst("m2", t + 1)])
        self.run_backend()
        # replace with a shorter file that re-contains m1 plus new m9
        os.unlink(self.f)
        self.write([asst("m1", t), asst("m9", t + 3)], mode="w")
        s = self.run_backend()
        self.assertEqual(s["today"]["tokens"]["output"], 30)
        os.unlink(self.f)
        s = self.run_backend()
        self.assertEqual(s["meta"]["files"], 0)
        self.assertEqual(s["today"]["tokens"]["output"], 30)

    def test_status(self):
        tool = {"type": "tool_use", "id": "tu1", "name": "Edit",
                "input": {"file_path": "/x/foo.py"}}
        self.write([user(self.now - 8, "do it"), asst("m1", self.now - 5, block=tool, stop="tool_use")])
        s = self.run_backend()
        self.assertEqual(s["now"]["status"], "working")
        self.assertEqual(s["now"]["action"], "Editing foo.py")
        self.assertEqual(s["today"]["tool_calls"], 1)
        self.assertEqual(s["now"]["latest_prompt"], "do it")
        self.write([asst("m2", self.now - 1)])
        self.assertEqual(self.run_backend()["now"]["status"], "waiting")

    def test_detail_path(self):
        tool = {"type": "tool_use", "id": "tu1", "name": "Edit",
                "input": {"file_path": "/tmp/proj/Shared/Snapshot.swift"}}
        self.write([user(self.now - 8, "do it"),
                    asst("m1", self.now - 5, block=tool, stop="tool_use")])
        s = self.run_backend()
        self.assertEqual(s["now"]["action"], "Editing Snapshot.swift")
        self.assertEqual(s["now"]["detail"], "Shared/Snapshot.swift")
        # Bash commands are not exposed as detail; a reply clears it
        bash = {"type": "tool_use", "id": "tu2", "name": "Bash",
                "input": {"command": "secret --token x"}}
        self.write([asst("m2", self.now - 4, block=bash, stop="tool_use")])
        self.assertEqual(self.run_backend()["now"]["detail"], "")
        self.write([asst("m3", self.now - 3, block=tool, stop="tool_use"), asst("m4", self.now - 1)])
        s = self.run_backend()
        self.assertEqual(s["now"]["status"], "waiting")
        self.assertEqual(s["now"]["detail"], "")

    def test_week_messages_and_active(self):
        base = self.now - 600
        if cu.day_key(base) != cu.day_key(self.now):
            self.skipTest("too close to midnight")
        self.write([asst("a", base), asst("b", base + 60), asst("c", base + 120)])
        s = self.run_backend()
        self.assertEqual(s["week"]["messages"], 3)
        self.assertEqual(s["week"]["days"][-1]["messages"], 3)
        self.assertAlmostEqual(s["week"]["active_minutes"], s["today"]["active_minutes"], delta=0.01)
        self.assertAlmostEqual(s["week"]["active_minutes"], 2.0, delta=0.34)

    def test_idle_and_active_time(self):
        base = self.now - 3600
        # gaps: 60s, 60s, 1000s (ignored)
        self.write([asst("a", base), asst("b", base + 60), asst("c", base + 120),
                    asst("d", base + 1120)])
        s = self.run_backend()
        self.assertEqual(s["now"]["status"], "idle")
        if cu.day_key(base) == cu.day_key(base + 120) == cu.day_key(self.now):
            self.assertAlmostEqual(s["today"]["active_minutes"], 2.0, delta=0.34)


if __name__ == "__main__":
    unittest.main()
