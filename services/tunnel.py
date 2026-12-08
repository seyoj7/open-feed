import csv
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def _validate_key(value: str) -> str:
    key = value.strip()
    if not key:
        raise RuntimeError("No runtime API key entered.")
    if any(character.isspace() for character in key):
        raise RuntimeError(
            "Paste only the runtime secret key, without a Bearer prefix or shell command."
        )
    if "*" in key or "…" in key or "..." in key:
        raise RuntimeError(
            "The key appears masked or truncated. Copy the complete runtime secret from OpenAI Platform."
        )
    return key


def _env_key(root: Path) -> str:
    path = root / ".env"
    if not path.is_file():
        return ""
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == "CONTROL_PLANE_API_KEY":
                values = shlex.split(value, comments=True)
                if len(values) > 1:
                    raise ValueError
                return values[0] if values else ""
    except (OSError, UnicodeError, ValueError):
        raise RuntimeError(
            'Cannot read CONTROL_PLANE_API_KEY from .env. Use KEY=value or KEY="value".'
        ) from None
    return ""


def _server_command(root: Path) -> str:
    # The client's command setting uses shell-style quoting inside a CSV field.
    # subprocess itself always receives an argument list, never shell=True.
    command = shlex.join(
        [Path(sys.executable).as_posix(), (root / "server.py").as_posix(), "serve"]
    )
    output = io.StringIO()
    csv.writer(output, lineterminator="").writerow(
        [f"command={command}", "channel=main"]
    )
    return output.getvalue()


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        # Ctrl+C reaches the foreground tunnel too; give it time to close its MCP child.
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run_tunnel(root: Path, detailed_logs: bool = False) -> None:
    binary = (
        root
        / "storage"
        / "tunnel"
        / "bin"
        / "v0.0.22"
        / ("tunnel-client.exe" if os.name == "nt" else "tunnel-client")
    )
    client = str(binary) if binary.is_file() else shutil.which("tunnel-client")
    profiles = root / "storage" / "tunnel" / "profiles"
    if not client:
        raise RuntimeError(
            "Tunnel client is missing. See the ChatGPT browser setup in GUIDE.md."
        )
    if not (profiles / "openfeed.yaml").is_file():
        raise RuntimeError(
            "Tunnel profile is missing. See the ChatGPT browser setup in GUIDE.md."
        )

    environment = os.environ.copy()
    process = None
    try:
        if not environment.get("CONTROL_PLANE_API_KEY"):
            environment["CONTROL_PLANE_API_KEY"] = _env_key(root)
        if not environment.get("CONTROL_PLANE_API_KEY"):
            raise RuntimeError(
                "Set CONTROL_PLANE_API_KEY in the project's .env file, then run python server.py gpt again."
            )
        environment["CONTROL_PLANE_API_KEY"] = _validate_key(
            environment["CONTROL_PLANE_API_KEY"]
        )
        common = [
            "--profile",
            "openfeed",
            "--profile-dir",
            str(profiles),
            "--mcp.command",
            _server_command(root),
        ]
        print("Checking the tunnel configuration...", flush=True)
        try:
            diagnostic = subprocess.run(
                [client, "doctor", *common, "--explain" if detailed_logs else "--json"],
                env=environment,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                "Tunnel checks timed out. Try again with --detailed-logs for diagnostics."
            ) from None
        if detailed_logs:
            for output in (diagnostic.stdout, diagnostic.stderr):
                if output:
                    print(
                        output.replace(
                            environment["CONTROL_PLANE_API_KEY"], "[redacted]"
                        ),
                        end="",
                        flush=True,
                    )
        elif diagnostic.returncode:
            try:
                checks = json.loads(diagnostic.stdout).get("checks", [])
                for check in checks:
                    if check.get("status") == "FAIL":
                        message = f"FAIL {check.get('id', 'unknown')}: {check.get('summary', 'check failed')}"
                        print(
                            message.replace(
                                environment["CONTROL_PLANE_API_KEY"], "[redacted]"
                            ),
                            flush=True,
                        )
            except (ValueError, TypeError, AttributeError):
                pass
        if diagnostic.returncode:
            raise RuntimeError(
                "Tunnel checks failed. Use the complete runtime secret key and check tunnel permissions. "
                "Run 'python server.py gpt --detailed-logs' for full diagnostics."
            )

        print(
            "Configuration checks passed. Starting OpenFeed for ChatGPT.\n"
            "Keep this terminal open; press Ctrl+C to stop.",
            flush=True,
        )
        arguments = [
            client,
            "run",
            *common,
            "--health.url-file",
            str(profiles.parent / "health.url"),
        ]
        if not detailed_logs:
            arguments.extend(["--log.level", "warn", "--log.format", "struct-text"])
        process = subprocess.Popen(arguments, env=environment, cwd=root)
        # The child inherited its own copy; retain no extra key in our environment copy.
        environment.pop("CONTROL_PLANE_API_KEY", None)
        code = process.wait()
        if code:
            raise RuntimeError(
                "Tunnel stopped with an error. Run with --detailed-logs for diagnostics."
            )
    except OSError:
        raise RuntimeError(
            "Could not start or stop the tunnel client. Check its installation and file permissions."
        ) from None
    finally:
        environment.clear()
        if process is not None:
            _stop_process(process)
