import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from telegram_ai_bridge import bridge, cli  # noqa: E402

TOKEN_ENV = {"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_TELEGRAM_USER_IDS": "1, 2"}


class TempHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        self.backends = bridge.load_backends(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def make_bridge(self, **env):
        cfg = bridge.parse_config({**TOKEN_ENV, **env}, self.backends, self.home)
        b = bridge.Bridge(cfg, self.backends)
        self.sent = []
        b.tg.send = lambda chat_id, text, markup=None, **_: self.sent.append(text)
        return b


class BackendRegistryTests(TempHome):
    def test_bundled_registry_has_presets(self):
        self.assertEqual(set(self.backends), {"agy", "claude", "gemini", "codex", "aider", "ollama"})
        self.assertEqual(self.backends["claude"]["input_mode"], "stdin")
        self.assertEqual(self.backends["agy"]["output_parser"], "stream-json")
        self.assertEqual(self.backends["ollama"]["args"], ["run", "llama3.2"])

    def test_root_and_bundled_copies_match(self):
        self.assertEqual(json.loads((ROOT / "backends.json").read_text(encoding="utf-8")),
                         json.loads(bridge.BUNDLED_BACKENDS.read_text(encoding="utf-8")))

    def test_home_backends_json_overrides_bundled(self):
        (self.home / "backends.json").write_text(json.dumps(
            {"echo": {"command": "echo", "args": ["{prompt}"]}}), encoding="utf-8")
        loaded = bridge.load_backends(self.home)
        self.assertEqual(list(loaded), ["echo"])
        self.assertEqual(loaded["echo"]["continue_args"], [])
        self.assertEqual(loaded["echo"]["output_parser"], "text")

    def test_invalid_registries_rejected(self):
        for bad in ({}, [], {"bad name": {"command": "x", "args": ["{prompt}"]}},
                    {"x": {"args": ["{prompt}"]}},
                    {"x": {"command": "x", "args": "{prompt}"}},
                    {"x": {"command": "x", "args": ["{prompt}"], "input_mode": "pipe"}},
                    {"x": {"command": "x", "args": ["{prompt}"], "output_parser": "xml"}},
                    {"x": {"command": "x", "args": ["-p"], "input_mode": "arg"}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bridge.parse_backends(bad)

    def test_build_command_arg_and_stdin(self):
        argv, stdin_text = bridge.build_command(self.backends["gemini"], "hello world")
        self.assertEqual(argv[1:], ["-p", "hello world"])
        self.assertIsNone(stdin_text)
        argv, stdin_text = bridge.build_command(self.backends["claude"], "hi", continue_session=True)
        self.assertNotIn("hi", argv)
        self.assertEqual(argv[-1], "--continue")
        self.assertEqual(stdin_text, "hi")
        argv, _ = bridge.build_command(self.backends["agy"], "hi", continue_session=False)
        self.assertNotIn("--continue", argv)

    def test_cmd_shim_rejects_metacharacters(self):
        with mock.patch.object(bridge.shutil, "which", return_value="C:/bin/gemini.cmd"):
            with self.assertRaises(ValueError):
                bridge.build_command(self.backends["gemini"], "a & b")
            bridge.build_command(self.backends["gemini"], "plain prompt")


class ParserTests(unittest.TestCase):
    def test_stream_json_claude_events(self):
        s = bridge.make_parser("stream-json")
        for ev in [{"type": "system", "subtype": "init"},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking..."}]}},
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}]:
            s.feed(json.dumps(ev))
        self.assertEqual(s.latest, "tool: Bash")
        s.feed(json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "ignored"}]}}))
        s.feed(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Done!"}))
        self.assertEqual(s.final_text(), "Done!")
        self.assertFalse(s.is_error)

    def test_stream_json_error_and_generic_events(self):
        s = bridge.StreamState()
        s.feed(json.dumps({"type": "result", "subtype": "error_max_turns", "result": "x"}))
        self.assertTrue(s.is_error)
        s = bridge.StreamState()
        s.feed('{"type": "message", "text": "hello"}\n')
        s.feed('{"type": "message", "content": "world"}')
        self.assertEqual(s.final_text(), "hello\n\nworld")

    def test_stream_json_raw_fallback(self):
        s = bridge.StreamState()
        s.feed("plain text line\n")
        s.feed("[1, 2]")
        s.feed("")
        self.assertEqual(s.final_text(), "plain text line\n[1, 2]")
        self.assertEqual(s.latest, "[1, 2]")

    def test_text_parser_keeps_output_verbatim(self):
        s = bridge.make_parser("text")
        for line in ["line 1\n", "\n", '{"type": "result", "result": "not parsed"}\n']:
            s.feed(line)
        self.assertEqual(s.final_text(), 'line 1\n\n{"type": "result", "result": "not parsed"}')
        self.assertEqual(s.latest, '{"type": "result", "result": "not parsed"}')


class PathJailTests(TempHome):
    def setUp(self):
        super().setUp()
        self.root = self.home / "allowed"
        (self.root / "sub").mkdir(parents=True)
        (self.root / "file.txt").write_text("x", encoding="utf-8")
        self.outside = self.home / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("s", encoding="utf-8")

    def test_within_roots(self):
        roots = [self.root]
        self.assertTrue(bridge.within_roots(self.root, roots))
        self.assertTrue(bridge.within_roots(self.root / "sub", roots))
        self.assertFalse(bridge.within_roots(self.outside, roots))
        self.assertFalse(bridge.within_roots(self.root / ".." / "outside", roots))
        self.assertFalse(bridge.within_roots(self.home / "allowed-evil", roots))  # prefix trick
        self.assertTrue(bridge.within_roots(self.outside, []))

    def test_parse_roots(self):
        roots = bridge.parse_roots(f" allowed , {self.outside} ,", self.home)
        self.assertEqual(roots, [self.root, self.outside])
        self.assertEqual(bridge.parse_roots("", self.home), [])

    def test_workspace_must_be_inside_roots(self):
        with self.assertRaises(ValueError):
            bridge.parse_config({**TOKEN_ENV, "WORKSPACE_DIR": str(self.outside),
                                 "ALLOWED_ROOTS": str(self.root)}, self.backends, self.home)

    def test_commands_enforce_roots(self):
        b = self.make_bridge(WORKSPACE_DIR=str(self.root), ALLOWED_ROOTS=str(self.root))
        b.cmd_cd(1, "sub")
        self.assertEqual(b.cwd, self.root / "sub")
        b.cmd_cd(1, str(self.outside))
        self.assertEqual(b.cwd, self.root / "sub")
        self.assertIn("outside ALLOWED_ROOTS", self.sent[-1])
        b.cmd_cd(1, "../..")
        self.assertIn("outside ALLOWED_ROOTS", self.sent[-1])

        b.cmd_project(1, f"add evil {self.outside}")
        self.assertIn("outside ALLOWED_ROOTS", self.sent[-1])
        self.assertNotIn("evil", b.projects())
        b.cmd_project(1, f"add ok {self.root}")
        self.assertEqual(b.projects()["ok"], str(self.root))

        with mock.patch.object(b.tg, "send_file") as send_file:
            b.cmd_get(1, str(self.outside / "secret.txt"))
            self.assertIn("outside ALLOWED_ROOTS", self.sent[-1])
            b.cmd_get(1, str(self.root / "file.txt"))
            time.sleep(0.2)  # upload runs on a thread
            send_file.assert_called_once()

    def test_bookmark_outside_roots_cannot_be_switched_to(self):
        bridge.save_projects({"evil": str(self.outside)}, self.home / "projects.json")
        b = self.make_bridge(WORKSPACE_DIR=str(self.root), ALLOWED_ROOTS=str(self.root))
        b.switch_project(1, "evil")
        self.assertEqual(b.cwd, self.root)


class QueueTests(TempHome):
    def test_fifo_order_and_messages(self):
        b = self.make_bridge()
        b.enqueue(1, "first")
        self.assertEqual(self.sent, [])  # idle: no "Queued" notice
        b.running = True
        b.enqueue(1, "second")
        b.enqueue(1, "third")
        self.assertTrue(self.sent[-1].startswith("Queued at #3"), self.sent[-1])
        self.assertEqual([b.queue.get_nowait()[1] for _ in range(3)], ["first", "second", "third"])

    def test_worker_runs_in_order(self):
        b = self.make_bridge()
        ran = []
        b.run_prompt = lambda chat_id, prompt: ran.append(prompt)
        for p in ("a", "b", "c"):
            b.enqueue(1, p)
        import threading
        threading.Thread(target=b.worker, daemon=True).start()
        deadline = time.time() + 5
        while len(ran) < 3 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(ran, ["a", "b", "c"])

    def test_clearqueue(self):
        b = self.make_bridge()
        b.running = True
        b.enqueue(1, "x")
        b.enqueue(1, "y")
        b.cmd_clearqueue(1, "")
        self.assertTrue(b.queue.empty())
        self.assertIn("Cleared 2", self.sent[-1])
        q = queue.Queue()
        self.assertEqual(bridge.drain_queue(q), 0)


class ConfigTests(TempHome):
    def test_env_file_parsing(self):
        p = self.home / ".env"
        p.write_text("# c\nA=1\nB = \"x y\"\n\nC='z'\nBAD\nD=a=b\n", encoding="utf-8")
        self.assertEqual(bridge.load_env_file(p), {"A": "1", "B": "x y", "C": "z", "D": "a=b"})
        self.assertEqual(bridge.load_env_file(self.home / "missing"), {})

    def test_update_env_file_preserves_other_lines(self):
        p = self.home / ".env"
        p.write_text("# keep me\nA=1\nPAIRING_CODE=X\n", encoding="utf-8")
        bridge.update_env_file(p, {"A": "2", "PAIRING_CODE": None, "NEW": "v"})
        self.assertEqual(p.read_text(encoding="utf-8"), "# keep me\nA=2\nNEW=v\n")

    def test_defaults(self):
        cfg = bridge.parse_config(TOKEN_ENV, self.backends, self.home)
        self.assertEqual(cfg["allowed"], {1, 2})
        self.assertEqual(cfg["backend"], "claude")
        self.assertEqual(cfg["workspace"], self.home)
        self.assertEqual(cfg["timeout"], 1800)
        self.assertEqual(cfg["roots"], [])
        self.assertEqual(cfg["transcribe_model"], "whisper-1")

    def test_bad_configs(self):
        for bad in ({"ALLOWED_TELEGRAM_USER_IDS": ""}, {"ALLOWED_TELEGRAM_USER_IDS": "a"},
                    {"TELEGRAM_BOT_TOKEN": ""}, {"DEFAULT_BACKEND": "nope"},
                    {"WORKSPACE_DIR": str(self.home / "missing")}, {"COMMAND_TIMEOUT_SEC": "x"},
                    {"COMMAND_TIMEOUT_SEC": "0"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bridge.parse_config({**TOKEN_ENV, **bad}, self.backends, self.home)

    def test_projects_autocreated_with_workspace(self):
        pf = self.home / "projects.json"
        self.assertEqual(bridge.load_projects(pf, self.home), {"default": str(self.home)})
        self.assertTrue(pf.is_file())


class ChunkingTests(unittest.TestCase):
    def test_long_single_line(self):
        chunks = bridge.chunk_text("a" * 10000)
        self.assertTrue(all(len(c) <= bridge.MSG_LIMIT for c in chunks))
        self.assertEqual("".join(chunks), "a" * 10000)

    def test_line_boundaries(self):
        text = "".join(f"line {i}\n" for i in range(2000))
        chunks = bridge.chunk_text(text)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(c.endswith("\n") and len(c) <= bridge.MSG_LIMIT for c in chunks))

    def test_empty(self):
        self.assertEqual(bridge.chunk_text(""), ["(empty output)"])


class PairingTests(TempHome):
    def test_verify_pairing_code(self):
        self.assertTrue(bridge.verify_pairing_code(" ab12cd34 ", "AB12CD34"))
        self.assertFalse(bridge.verify_pairing_code("AB12CD35", "AB12CD34"))
        self.assertFalse(bridge.verify_pairing_code("", ""))
        self.assertFalse(bridge.verify_pairing_code("x", ""))
        code = bridge.generate_pairing_code()
        self.assertEqual(len(code), 8)
        self.assertNotEqual(code, bridge.generate_pairing_code())

    def pairing_bridge(self):
        (self.home / ".env").write_text("TELEGRAM_BOT_TOKEN=t\nALLOWED_TELEGRAM_USER_IDS=\nPAIRING_CODE=CODE1234\n",
                                        encoding="utf-8")
        env = bridge.load_env_file(self.home / ".env")
        cfg = bridge.parse_config(env, self.backends, self.home)
        b = bridge.Bridge(cfg, self.backends)
        self.sent = []
        b.tg.send = lambda chat_id, text, markup=None, **_: self.sent.append(text)
        return b

    @staticmethod
    def msg(text, uid=42):
        return {"chat": {"id": uid}, "from": {"id": uid}, "text": text}

    def test_pairing_flow(self):
        b = self.pairing_bridge()
        self.assertTrue(b.pairing_active())
        b.handle(self.msg("/help"))           # not paired yet: ignored
        self.assertEqual(self.sent, [])
        b.handle(self.msg("/pair WRONG"))
        self.assertEqual(self.sent[-1], "Wrong pairing code.")
        b.handle(self.msg("/pair code1234"))
        self.assertIn("Paired", self.sent[-1])
        self.assertEqual(b.cfg["allowed"], {42})
        self.assertFalse(b.pairing_active())
        env = bridge.load_env_file(self.home / ".env")
        self.assertEqual(env["ALLOWED_TELEGRAM_USER_IDS"], "42")
        self.assertNotIn("PAIRING_CODE", env)
        b.handle(self.msg("/pair code1234", uid=99))  # one-time: a second user cannot pair
        self.assertEqual(b.cfg["allowed"], {42})

    def test_pairing_locks_after_max_attempts(self):
        b = self.pairing_bridge()
        for _ in range(bridge.PAIRING_MAX_ATTEMPTS):
            b.handle(self.msg("/pair nope"))
        self.assertFalse(b.pairing_active())
        b.handle(self.msg("/pair CODE1234"))
        self.assertEqual(b.cfg["allowed"], set())

    def test_allowed_ids_disable_pairing(self):
        cfg = bridge.parse_config({**TOKEN_ENV, "PAIRING_CODE": "X"}, self.backends, self.home)
        self.assertEqual(cfg["pairing_code"], "")


class ProcessTests(unittest.TestCase):
    def test_kill_tree_stops_process_and_children(self):
        code = ("import subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", code], **bridge.popen_kwargs())
        time.sleep(0.5)
        bridge.kill_tree(proc, grace=2)
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.poll())
        bridge.kill_tree(proc)  # already dead: no-op

    def test_run_prompt_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            script = home / "fake_cli.py"
            script.write_text("import sys\nprint('got:', sys.stdin.read().strip())\n", encoding="utf-8")
            (home / "backends.json").write_text(json.dumps({"fake": {
                "command": sys.executable, "args": [str(script)],
                "continue_args": ["--continue"], "input_mode": "stdin", "output_parser": "text"}}),
                encoding="utf-8")
            backends = bridge.load_backends(home)
            cfg = bridge.parse_config({**TOKEN_ENV, "DEFAULT_BACKEND": "fake"}, backends, home)
            b = bridge.Bridge(cfg, backends)
            sent = []
            b.tg.send = lambda chat_id, text, markup=None, **_: sent.append(text) or {"message_id": 1}
            b.tg.edit = lambda *a, **k: None
            b.run_prompt(1, "hello")
            self.assertIn("got: hello", sent[-1])
            self.assertIn("[fake | exit 0]", sent[-1])
            self.assertTrue(b.continue_session)


class MarkdownHtmlTests(unittest.TestCase):
    md = staticmethod(bridge.markdown_to_telegram_html)

    def test_escapes_plain_text(self):
        self.assertEqual(self.md("a < b && c > d"), "a &lt; b &amp;&amp; c &gt; d")

    def test_code_fence_inline_bold_heading(self):
        self.assertEqual(self.md("```python\nif a < b:\n    x = '**no**'\n```"),
                         "<pre><code>if a &lt; b:\n    x = '**no**'</code></pre>")
        self.assertEqual(self.md("```ls -la```"), "<pre><code>ls -la</code></pre>")
        self.assertEqual(self.md("run `rm <x>` now"), "run <code>rm &lt;x&gt;</code> now")
        self.assertEqual(self.md("a **bold & b** c"), "a <b>bold &amp; b</b> c")
        self.assertEqual(self.md("# Title\n## Sub ##\nbody #not"), "<b>Title</b>\n<b>Sub</b>\nbody #not")

    def test_unclosed_and_odd_markup_stays_literal(self):
        self.assertEqual(self.md("```\nopen fence <tag>"), "```\nopen fence &lt;tag&gt;")
        self.assertEqual(self.md("a ** b ** and `x"), "a ** b ** and `x")
        self.assertEqual(self.md(""), "")


class TelegramFormattingTests(unittest.TestCase):
    def setUp(self):
        self.tg = bridge.Telegram("t")
        self.calls = []

    def fake_call(self, reject_html):
        def call(method, timeout=60, **params):
            self.calls.append(params)
            if reject_html and params.get("parse_mode") == "HTML":
                raise bridge.TelegramError("Bad Request: can't parse entities", code=400)
            return {"message_id": 7}
        return call

    def test_send_html(self):
        self.tg.call = self.fake_call(reject_html=False)
        self.assertEqual(self.tg.send(1, "**hi**", parse_mode="HTML"), {"message_id": 7})
        self.assertEqual(self.calls, [{"chat_id": 1, "text": "<b>hi</b>", "parse_mode": "HTML"}])

    def test_send_falls_back_to_plain_on_400(self):
        self.tg.call = self.fake_call(reject_html=True)
        self.tg.send(1, "**hi**", markup={"k": 1}, parse_mode="HTML")
        self.assertEqual(self.calls[-1], {"chat_id": 1, "text": "**hi**", "reply_markup": {"k": 1}})

    def test_edit_fallback_and_plain_default(self):
        self.tg.call = self.fake_call(reject_html=True)
        self.tg.edit(1, 2, "`x`", parse_mode="HTML")
        self.assertEqual(self.calls[-1], {"chat_id": 1, "message_id": 2, "text": "`x`"})
        self.calls.clear()
        self.tg.send(1, "**hi**")  # no parse_mode: a single plain call
        self.assertEqual(self.calls, [{"chat_id": 1, "text": "**hi**"}])

    def test_other_errors_not_swallowed(self):
        def call(method, timeout=60, **params):
            raise bridge.TelegramError("Forbidden", code=403)
        self.tg.call = call
        with self.assertRaises(bridge.TelegramError):
            self.tg.call_text("sendMessage", {"chat_id": 1, "text": "x"}, "HTML")


class FeatureTests(TempHome):
    def test_per_project_sessions(self):
        a, c = self.home / "a", self.home / "c"
        a.mkdir()
        c.mkdir()
        b = self.make_bridge()
        b.cmd_cd(1, str(a))
        b.continue_session = True          # as after a successful run
        b.cmd_cd(1, str(c))
        self.assertFalse(b.continue_session)
        self.assertIn("fresh session", self.sent[-1])
        b.cmd_cd(1, str(a))
        self.assertTrue(b.continue_session)
        self.assertIn("Continuing", self.sent[-1])
        b.cmd_backend(1, "agy")            # sessions are per backend too
        self.assertFalse(b.continue_session)
        b.cmd_backend(1, "claude")
        self.assertTrue(b.continue_session)
        b.cmd_cd(1, str(c))
        b.continue_session = True
        b.cmd_cd(1, str(a))
        b.cmd_new(1, "")                   # resets only the active pair
        self.assertFalse(b.continue_session)
        self.assertEqual(b.sessions, {(str(c), "claude")})

    def test_run_records_session_for_its_own_project(self):
        b = self.make_bridge()
        other = self.home / "other"
        other.mkdir()
        b.tg.edit = lambda *a, **k: None

        class Proc:
            stdout, returncode, pid, stdin = iter(()), 0, 1, mock.Mock()

            def wait(self):
                b.cwd = other              # user switches project mid-run
        with mock.patch.object(bridge.subprocess, "Popen", return_value=Proc()):
            b.run_prompt(1, "hi")
        self.assertEqual(b.sessions, {(str(self.home), "claude")})

    def test_host_label(self):
        self.assertEqual(bridge.parse_config(TOKEN_ENV, self.backends, self.home)["host_label"], "")
        b = self.make_bridge(HOST_LABEL="laptop")
        b.reply(1, "claude", "done", "exit 0")
        self.assertTrue(self.sent[-1].startswith("[laptop] [claude | exit 0]"), self.sent[-1])
        b.cmd_status(1, "")
        self.assertTrue(self.sent[-1].startswith("[laptop] Backend:"))
        self.make_bridge().reply(1, "claude", "done", "exit 0")
        self.assertTrue(self.sent[-1].startswith("[claude | exit 0]"))

    def test_mode_args(self):
        claude, agy, gemini = self.backends["claude"], self.backends["agy"], self.backends["gemini"]
        argv, _ = bridge.build_command(claude, "hi", True, mode="plan")
        self.assertEqual(argv[-3:], ["--permission-mode", "plan", "--continue"])
        self.assertNotIn("acceptEdits", argv)
        argv, _ = bridge.build_command(claude, "hi")
        self.assertEqual(argv[-2:], ["--permission-mode", "acceptEdits"])
        self.assertEqual(bridge.build_command(agy, "hi", mode="plan")[0][-2:], ["--mode", "plan"])
        self.assertEqual(bridge.build_command(agy, "hi")[0][-2:], ["--mode", "accept-edits"])
        self.assertEqual(bridge.build_command(gemini, "hi", mode="plan")[0][1:], ["-p", "hi"])
        with self.assertRaises(ValueError):
            bridge.parse_backends({"x": {"command": "x", "args": ["{prompt}"], "plan_args": "--plan"}})

    def test_mode_command_and_toggle(self):
        b = self.make_bridge()
        b.cmd_mode(1, "PLAN")
        self.assertEqual(b.mode, "plan")
        b.cmd_mode(1, "bogus")
        self.assertEqual(b.mode, "plan")
        self.assertIn("Usage", self.sent[-1])
        b.tg.call = lambda *a, **k: None
        b.handle_callback({"id": "q", "from": {"id": 1}, "message": {"chat": {"id": 1}}, "data": "mode"})
        self.assertEqual(b.mode, "edit")
        b.backend = "gemini"
        b.cmd_mode(1, "plan")
        self.assertIn("no plan_args", self.sent[-1])
        labels = [btn["text"] for row in bridge.actions_kb("plan")["inline_keyboard"] for btn in row]
        self.assertIn("Mode: Plan", labels)
        self.assertIn("Git Diff", labels)

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=self.home, check=True, capture_output=True)

    @mock.patch.dict(os.environ)
    def test_diff(self):
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.home.parent)  # temp dir may sit inside a repo
        b = self.make_bridge()
        b.cmd_diff(1, "")
        self.assertIn("Not a git repository", self.sent[-1])
        self.git("init", "-q")
        (self.home / "f.txt").write_text("one\n", encoding="utf-8")
        self.git("add", "f.txt")
        self.git("commit", "-qm", "init")
        b.cmd_diff(1, "")
        self.assertIn("(clean)", self.sent[-1])
        (self.home / "f.txt").write_text("two\n", encoding="utf-8")
        b.cmd_diff(1, "")
        self.assertIn("+two", self.sent[-1])
        self.assertIn("1 file changed", self.sent[-1])
        (self.home / "f.txt").write_text("x" * 5000 + "\n", encoding="utf-8")
        with mock.patch.object(b.tg, "send_file") as send_file:
            b.cmd_diff(1, "")
        self.assertNotIn("xxxx", self.sent[-1])
        self.assertEqual(send_file.call_args[0][1], "changes.diff")
        self.assertIn(b"+xxxx", send_file.call_args[0][2])

    def test_schedules_persist_and_fire(self):
        b = self.make_bridge()
        for bad in ("", "0 hi", "x hi", "5", "-1 hi"):
            b.cmd_every(1, bad)
            self.assertIn("Usage", self.sent[-1])
        b.cmd_every(1, "5 check the build")
        b.cmd_every(1, "1 ping")
        saved = bridge.load_schedules(self.home / "schedules.json")
        self.assertEqual([(s["id"], s["minutes"], s["prompt"]) for s in saved],
                         [(1, 5, "check the build"), (2, 1, "ping")])
        b2 = self.make_bridge()                     # survives a restart
        b2.cmd_schedules(1, "")
        self.assertIn("#1 every 5 min", self.sent[-1])
        now = time.time()
        self.assertEqual(b2.run_due_schedules(now), 0)
        self.assertEqual(b2.run_due_schedules(now + 61), 1)
        self.assertEqual(b2.queue.get_nowait(), (1, "ping"))
        self.assertEqual(b2.run_due_schedules(now + 100), 0)  # ping re-armed to now+121
        self.assertEqual(b2.run_due_schedules(now + 301), 2)
        self.assertEqual([b2.queue.get_nowait()[1] for _ in range(2)], ["check the build", "ping"])
        self.assertEqual(b2.run_due_schedules(now + 1000), 2)
        self.assertEqual(b2.run_due_schedules(now + 2000), 0)  # both still queued: no duplicates
        self.assertEqual(b2.queue.qsize(), 2)
        b2.cmd_unschedule(1, "#1")
        self.assertIn("Removed schedule #1", self.sent[-1])
        b2.cmd_unschedule(1, "9")
        self.assertIn("No schedule", self.sent[-1])
        self.assertEqual([s["id"] for s in bridge.load_schedules(self.home / "schedules.json")], [2])


class ChatAndSessionTests(TempHome):
    """/chats, /resume, /sessions, /session against a fake home folder and workspace."""

    def setUp(self):
        super().setUp()
        self.proj = self.home / "proj"
        self.proj.mkdir()
        patcher = mock.patch.object(bridge.Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bridge_with_markup(self, **env):
        b = self.make_bridge(WORKSPACE_DIR=str(self.proj), **env)
        self.markups = []

        def send(chat_id, text, markup=None, **_):
            self.sent.append(text)
            self.markups.append(markup)
        b.tg.send = send
        b.tg.call = lambda *a, **k: None  # answerCallbackQuery
        b.tg.edit = lambda *a, **k: None
        return b

    def run_fake(self, b, prompt="hi"):
        """run_prompt with a fake successful CLI; returns (argv, stdin text)."""
        stdin = mock.Mock()

        class Proc:
            stdout, returncode, pid = iter(()), 0, 1

            def __init__(self):
                self.stdin = stdin

            def wait(self):
                pass
        with mock.patch.object(bridge.subprocess, "Popen", return_value=Proc()) as popen:
            b.run_prompt(1, prompt)
        return popen.call_args[0][0], (stdin.write.call_args[0][0] if stdin.write.called else None)

    def write_claude_chats(self):
        d = self.home / ".claude" / "projects" / re.sub(r"[:\\/.]", "-", str(self.proj.resolve()))
        d.mkdir(parents=True)
        old, new = d / "11111111-aaaa.jsonl", d / "22222222-bbbb.jsonl"
        old.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n", encoding="utf-8")
        new.write_text("not json\n" + "\n".join(json.dumps(e) for e in [
            {"type": "summary", "summary": "s"},
            {"type": "user", "isMeta": True, "message": {"content": "caveat"}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "message": {"content": [{"type": "text", "text": "fix the bug"}]}},
        ]) + "\n", encoding="utf-8")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))

    def test_resume_args_in_build_command(self):
        claude, agy, gemini = self.backends["claude"], self.backends["agy"], self.backends["gemini"]
        argv, _ = bridge.build_command(claude, "hi", True, resume_id="abc-1")
        self.assertEqual(argv[-2:], ["--resume", "abc-1"])
        self.assertNotIn("--continue", argv)
        self.assertEqual(bridge.build_command(agy, "hi", resume_id="x")[0][-2:], ["--conversation", "x"])
        self.assertEqual(bridge.build_command(gemini, "hi", resume_id="x")[0][1:], ["-p", "hi"])  # no resume_args
        with self.assertRaises(ValueError):
            bridge.parse_backends({"x": {"command": "x", "args": ["{prompt}"], "resume_args": ["--resume"]}})

    def test_discover_local_chats(self):
        self.write_claude_chats()
        chats = bridge.discover_local_chats("claude", self.proj)
        self.assertEqual([(c["id"], c["snippet"]) for c in chats],
                         [("22222222-bbbb", "fix the bug"), ("11111111-aaaa", "hello there")])
        self.assertEqual(len(bridge.discover_local_chats("claude", self.proj, limit=1)), 1)
        self.assertEqual(bridge.discover_local_chats("claude", self.home), [])
        brain = self.home / ".gemini" / "antigravity" / "brain" / "conv-1"
        brain.mkdir(parents=True)
        (brain / "task.md").write_text("\n# Ship the feature\n- [ ] step\n", encoding="utf-8")
        self.assertEqual(bridge.discover_local_chats("agy", self.proj),
                         [{"id": "conv-1", "mtime": brain.stat().st_mtime, "snippet": "Ship the feature"}])
        self.assertEqual(bridge.discover_local_chats("gemini", self.proj), [])

    def test_chats_and_resume_flow(self):
        self.write_claude_chats()
        b = self.bridge_with_markup()
        b.cmd_chats(1, "")
        self.assertIn("fix the bug", self.sent[-1])
        datas = [row[0]["callback_data"] for row in self.markups[-1]["inline_keyboard"]]
        self.assertEqual(datas, ["cb:resume:22222222", "cb:resume:11111111"])
        b.handle_callback({"id": "q", "from": {"id": 1}, "message": {"chat": {"id": 1}}, "data": datas[0]})
        self.assertEqual(b.pending_resume, {(str(self.proj), "claude"): "22222222-bbbb"})
        self.assertIn("resumes claude chat 22222222-bbbb", self.sent[-1])
        argv, _ = self.run_fake(b)
        self.assertEqual(argv[-2:], ["--resume", "22222222-bbbb"])
        self.assertNotIn("--continue", argv)
        self.assertEqual(b.pending_resume, {})                    # used once...
        self.assertEqual(self.run_fake(b)[0][-1], "--continue")   # ...then normal --continue
        b.cmd_resume(1, "a&b")
        self.assertIn("Invalid chat id", self.sent[-1])
        b.cmd_resume(1, "11111111")
        b.cmd_new(1, "")
        self.assertEqual(b.pending_resume, {})
        b.cmd_backend(1, "gemini")
        b.cmd_chats(1, "")
        self.assertIn("no resume_args", self.sent[-1])

    def test_sessions_and_session_context(self):
        b = self.bridge_with_markup()
        b.cmd_sessions(1, "")
        self.assertIn("No SESSION_CONTEXT.md", self.sent[-1])
        (self.proj / "SESSION_CONTEXT.md").write_text("# Active Session Pointer\nTopic: api", encoding="utf-8")
        sdir = self.proj / ".sessions"
        sdir.mkdir()
        old, new = sdir / "2026-01-01_old-task.md", sdir / "2026-01-02_new-task.md"
        old.write_text("old notes", encoding="utf-8")
        new.write_text("new notes", encoding="utf-8")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        b.cmd_sessions(1, "")
        self.assertIn("Active Session Pointer", self.sent[-1])
        self.assertLess(self.sent[-1].index("new-task"), self.sent[-1].index("old-task"))
        datas = [row[0]["callback_data"] for row in self.markups[-1]["inline_keyboard"]]
        self.assertEqual(datas, ["cb:sess:0", "cb:sess:1", "cb:sess:2"])
        key = (str(self.proj), "claude")
        b.handle_callback({"id": "q", "from": {"id": 1}, "message": {"chat": {"id": 1}}, "data": "cb:sess:1"})
        self.assertEqual(b.session_prefix[key], "Context from .sessions/2026-01-02_new-task.md:\nnew notes\n\n")
        self.assertIn("new notes", self.sent[-1])
        b.cmd_session(1, "old")
        self.assertIn("old notes", b.session_prefix[key])
        b.cmd_session(1, "task")
        self.assertIn("matches", self.sent[-1])
        b.cmd_session(1, "nope")
        self.assertIn("No session file", self.sent[-1])
        b.cmd_session(1, "")
        self.assertTrue(b.session_prefix[key].startswith("Context from SESSION_CONTEXT.md:\n# Active"))
        _, stdin_text = self.run_fake(b, "continue")
        self.assertTrue(stdin_text.startswith("Context from SESSION_CONTEXT.md:"))
        self.assertTrue(stdin_text.endswith("\n\ncontinue"))
        self.assertEqual(b.session_prefix, {})                 # one-time
        self.assertEqual(self.run_fake(b, "next")[1], "next")
        b.cmd_backend(1, "agy")                                 # arg-mode CLI: single-line pointer
        b.cmd_session(1, "1")
        self.assertNotIn("\n", b.session_prefix[(str(self.proj), "agy")])
        labels = [btn["text"] for row in bridge.actions_kb()["inline_keyboard"] for btn in row]
        self.assertIn("Chats", labels)
        self.assertIn("Sessions", labels)


class InitWizardTests(TempHome):
    def run_wizard(self, answers):
        it = iter(answers)
        with mock.patch.object(bridge.Telegram, "call", side_effect=OSError("offline")), \
                mock.patch("builtins.print"):
            return cli.run_init(self.home, ask=lambda _prompt: next(it))

    def test_pairing_mode(self):
        self.assertEqual(self.run_wizard(["123:abc", "gemini", str(self.home), "", ""]), 0)
        env = bridge.load_env_file(self.home / ".env")
        self.assertEqual(env["TELEGRAM_BOT_TOKEN"], "123:abc")
        self.assertEqual(env["DEFAULT_BACKEND"], "gemini")
        self.assertEqual(env["ALLOWED_TELEGRAM_USER_IDS"], "")
        self.assertEqual(len(env["PAIRING_CODE"]), 8)
        projects = json.loads((self.home / "projects.json").read_text(encoding="utf-8"))
        self.assertEqual(projects, {"default": str(self.home)})
        bridge.parse_config(env, self.backends, self.home)  # result is a runnable config

    def test_manual_ids_with_retries(self):
        self.run_wizard(["", "123:abc", "bogus", "claude", str(self.home / "missing"), str(self.home),
                         str(self.home / "elsewhere"), str(self.home), "3", "2", "x", "11, 22"])
        env = bridge.load_env_file(self.home / ".env")
        self.assertEqual(env["ALLOWED_TELEGRAM_USER_IDS"], "11,22")
        self.assertEqual(env["ALLOWED_ROOTS"], str(self.home))
        self.assertNotIn("PAIRING_CODE", env)


class CliTests(unittest.TestCase):
    def test_list_backends_and_self_test(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("builtins.print"):
            self.assertEqual(cli.main(["--home", d, "--list-backends"]), 0)
            self.assertEqual(cli.main(["--home", d, "--self-test"]), 0)


class NoPersonalDataTests(unittest.TestCase):
    """Guard for the open-source tree: no personal paths, company names or secrets."""

    def test_repo_is_clean(self):
        banned = [w.lower() for w in ("Tan" + "ish", "Der" + "tour", "Obs" + "idian", "bed" + "rock",
                                      "Ad" + "min")]
        for path in ROOT.rglob("*"):
            rel = path.relative_to(ROOT)
            if (not path.is_file() or path.name in (".env", "projects.json", "schedules.json", "LICENSE")
                    or path.suffix == ".log"
                    or any(part in (".git", "__pycache__", "inbox", "build", "dist")
                           or part.endswith(".egg-info") for part in rel.parts)):
                continue  # git-ignored runtime files may legitimately hold local paths
            text = path.read_text(encoding="utf-8", errors="ignore").lower().replace("tan" + "ishdrove", "")
            for word in banned:
                self.assertNotIn(word, text, f"{word!r} found in {path.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()
