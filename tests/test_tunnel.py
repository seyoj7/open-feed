
import csv
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import server
from services.tunnel import _server_command, _stop_process, run_tunnel


class TunnelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        binary = self.root / "storage/tunnel/bin/v0.0.22" / (
            "tunnel-client.exe" if os.name == "nt" else "tunnel-client"
        )
        binary.parent.mkdir(parents=True)
        binary.touch()
        profiles = self.root / "storage/tunnel/profiles"
        profiles.mkdir()
        (profiles / "openfeed.yaml").write_text("# fixture", encoding="utf-8")
        self.process = Mock()
        self.process.wait.return_value = 0
        self.process.poll.return_value = 0
        self.doctor_environment = {}
        self.run_environment = {}

    def doctor(self, args, **kwargs):
        self.doctor_environment = kwargs["env"].copy()
        return subprocess.CompletedProcess(args, 0, stdout='{"result":"ok","checks":[]}', stderr="")

    def start(self, args, **kwargs):
        self.run_environment = kwargs["env"].copy()
        return self.process

    def test_environment_key_is_trimmed_and_never_changes_parent_environment(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "  fake-runtime-key  "}), \
                patch("services.tunnel.subprocess.run", side_effect=self.doctor) as doctor, \
                patch("services.tunnel.subprocess.Popen", side_effect=self.start) as start, redirect_stdout(output):
            run_tunnel(self.root)
            self.assertEqual(os.environ["CONTROL_PLANE_API_KEY"], "  fake-runtime-key  ")
        self.assertEqual(self.doctor_environment["CONTROL_PLANE_API_KEY"], "fake-runtime-key")
        self.assertEqual(self.run_environment["CONTROL_PLANE_API_KEY"], "fake-runtime-key")
        self.assertNotIn("fake-runtime-key", output.getvalue())
        self.assertIn("--json", doctor.call_args.args[0])
        self.assertIn("warn", start.call_args.args[0])
        self.assertIn("struct-text", start.call_args.args[0])
        self.assertNotIn("fake-runtime-key", start.call_args.args[0])
        self.assertEqual(start.call_args.kwargs["env"], {})

    def test_dotenv_key_starts_tunnel_without_changing_parent_environment(self):
        (self.root / ".env").write_text('# comment\nCONTROL_PLANE_API_KEY="fake-file-key"\n', encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), \
                patch("services.tunnel.subprocess.run", side_effect=self.doctor), \
                patch("services.tunnel.subprocess.Popen", side_effect=self.start), redirect_stdout(io.StringIO()):
            run_tunnel(self.root)
            self.assertNotIn("CONTROL_PLANE_API_KEY", os.environ)
        self.assertEqual(self.run_environment["CONTROL_PLANE_API_KEY"], "fake-file-key")

    def test_missing_key_reports_dotenv_setup(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("services.tunnel.subprocess.run") as doctor:
            with self.assertRaisesRegex(RuntimeError, r"\.env"):
                run_tunnel(self.root)
        doctor.assert_not_called()

    def test_environment_key_takes_precedence_over_dotenv(self):
        (self.root / ".env").write_text("CONTROL_PLANE_API_KEY=file-key\n", encoding="utf-8")
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "environment-key"}), \
                patch("services.tunnel.subprocess.run", side_effect=self.doctor), \
                patch("services.tunnel.subprocess.Popen", side_effect=self.start), redirect_stdout(io.StringIO()):
            run_tunnel(self.root)
        self.assertEqual(self.run_environment["CONTROL_PLANE_API_KEY"], "environment-key")

    def test_malformed_dotenv_does_not_expose_secret_or_start_client(self):
        (self.root / ".env").write_text('CONTROL_PLANE_API_KEY="fake-secret\n', encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), patch("services.tunnel.subprocess.run") as doctor:
            with self.assertRaisesRegex(RuntimeError, "Cannot read") as caught:
                run_tunnel(self.root)
        self.assertNotIn("fake-secret", str(caught.exception))
        doctor.assert_not_called()

    def test_blank_whitespace_and_masked_keys_stop_before_startup(self):
        for key in (" ", "Bearer fake-key", "fake-key***", "fake...key"):
            with self.subTest(key=key), patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": key}), \
                    patch("services.tunnel.subprocess.run") as doctor:
                with self.assertRaises(RuntimeError):
                    run_tunnel(self.root)
                doctor.assert_not_called()

    def test_failed_check_is_concise_redacted_and_does_not_start_tunnel(self):
        diagnostic = {"checks": [
            {"id": "config_source", "status": "PASS", "summary": "not shown"},
            {"id": "control_plane_api_key", "status": "FAIL", "summary": "bad fake-secret-key"},
        ]}
        completed = subprocess.CompletedProcess([], 2, stdout=json.dumps(diagnostic), stderr="")
        output = io.StringIO()
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "fake-secret-key"}), \
                patch("services.tunnel.subprocess.run", return_value=completed) as doctor, \
                patch("services.tunnel.subprocess.Popen") as start, redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "Tunnel checks failed"):
                run_tunnel(self.root)
        start.assert_not_called()
        self.assertIn("FAIL control_plane_api_key: bad [redacted]", output.getvalue())
        self.assertNotIn("not shown", output.getvalue())
        self.assertNotIn("fake-secret-key", output.getvalue())
        self.assertEqual(doctor.call_args.kwargs["env"], {})

    def test_detailed_mode_preserves_full_diagnostics_without_key_disclosure(self):
        completed = subprocess.CompletedProcess([], 0, stdout="CHECK config_source PASS fake-secret-key\n", stderr="")
        output = io.StringIO()
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "fake-secret-key"}), \
                patch("services.tunnel.subprocess.run", return_value=completed) as doctor, \
                patch("services.tunnel.subprocess.Popen", side_effect=self.start) as start, redirect_stdout(output):
            run_tunnel(self.root, detailed_logs=True)
        self.assertIn("--explain", doctor.call_args.args[0])
        self.assertNotIn("--log.level", start.call_args.args[0])
        self.assertIn("CHECK config_source PASS [redacted]", output.getvalue())

    def test_interruption_waits_for_foreground_child_and_clears_key_copy(self):
        self.process.wait.side_effect = [KeyboardInterrupt, 0]
        self.process.poll.return_value = None
        with patch.dict(os.environ, {"CONTROL_PLANE_API_KEY": "fake-secret-key"}), \
                patch("services.tunnel.subprocess.run", side_effect=self.doctor), \
                patch("services.tunnel.subprocess.Popen", side_effect=self.start) as start, redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                run_tunnel(self.root)
        self.process.wait.assert_any_call(timeout=5)
        self.assertEqual(start.call_args.kwargs["env"], {})

    def test_windows_forced_shutdown_only_targets_its_own_process_tree(self):
        process = Mock(pid=12345)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("test", 5), 0]
        with patch("services.tunnel.os.name", "nt"), patch("services.tunnel.subprocess.run") as kill:
            _stop_process(process)
        self.assertEqual(kill.call_args.args[0], ["taskkill", "/PID", "12345", "/T", "/F"])

    def test_child_command_quotes_paths_and_always_forces_stdio(self):
        root = self.root / "a folder with spaces"
        fields = next(csv.reader(io.StringIO(_server_command(root))))
        command = shlex.split(fields[0].removeprefix("command="))
        self.assertEqual(command, [Path(sys.executable).as_posix(), (root / "server.py").as_posix(), "serve"])
        self.assertEqual(fields[1], "channel=main")


class ServerModeTests(unittest.TestCase):
    def test_interactive_default_starts_stdio(self):
        with patch.object(sys, "argv", ["server.py"]), \
                patch.object(sys, "stdin", Mock(isatty=Mock(return_value=True))), \
                patch.object(server, "run_tunnel") as tunnel, patch.object(server, "create_server") as stdio:
            server.main()
        tunnel.assert_not_called()
        stdio.return_value.run.assert_called_once_with(transport="stdio", show_banner=False)

    def test_explicit_tunnel_commands_start_chatgpt(self):
        for command in ("gpt", "chatgpt"):
            with self.subTest(command=command), \
                    patch.object(sys, "argv", ["server.py", command, "--detailed-logs"]), \
                    patch.object(server, "run_tunnel") as tunnel, \
                    patch.object(server, "create_server") as stdio:
                server.main()
            tunnel.assert_called_once_with(Path(server.__file__).resolve().parent, detailed_logs=True)
            stdio.assert_not_called()

    def test_piped_default_preserves_existing_mcp_clients(self):
        with patch.object(sys, "argv", ["server.py"]), \
                patch.object(sys, "stdin", Mock(isatty=Mock(return_value=False))), \
                patch.object(server, "run_tunnel") as tunnel, patch.object(server, "create_server") as stdio:
            server.main()
        tunnel.assert_not_called()
        stdio.return_value.run.assert_called_once_with(transport="stdio", show_banner=False)

    def test_serve_never_prompts_for_tunnel_key_even_in_a_terminal(self):
        with patch.object(sys, "argv", ["server.py", "serve"]), \
                patch.object(sys, "stdin", Mock(isatty=Mock(return_value=True))), \
                patch.object(server, "run_tunnel") as tunnel, patch.object(server, "create_server") as stdio:
            server.main()
        tunnel.assert_not_called()
        stdio.return_value.run.assert_called_once()
