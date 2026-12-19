"""Generate a user launchd job or cron entry without registering it."""

import argparse
import os
import plistlib
import re
import shlex
import shutil
import sys
from pathlib import Path

MACOS_LABEL = "ru.prime.replay"


def daily_time(value: str) -> tuple[int, int]:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("Use a local time in HH:MM format")
    hour, minute = value.split(":")
    return int(hour), int(minute)


def macos_plist(
    root: Path, command: list[str], hour: int, minute: int, log_dir: Path
) -> bytes:
    return plistlib.dumps(
        {
            "Label": MACOS_LABEL,
            "ProgramArguments": command,
            "WorkingDirectory": str(root),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StandardOutPath": str(log_dir / "macos-replay.stdout.log"),
            "StandardErrorPath": str(log_dir / "macos-replay.stderr.log"),
        }
    )


def linux_cron(
    root: Path, command: list[str], hour: int, minute: int, log_dir: Path
) -> bytes:
    log_path = log_dir / "linux-replay.log"
    if any("\n" in part or "\r" in part for part in [str(root), *command]):
        raise ValueError("Cron paths must not contain line breaks")
    shell = (
        f"cd {shlex.quote(str(root))} && "
        f"/bin/mkdir -p {shlex.quote(str(log_dir))} && "
        f"{shlex.join(command)} >> {shlex.quote(str(log_path))} 2>&1"
    )
    # Cron treats unescaped percent signs as line breaks, even inside quotes.
    escaped = shell.replace("%", r"\%")
    return f"{minute} {hour} * * * {escaped}\n".encode()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("macos", "linux"))
    parser.add_argument("--at", type=daily_time, default="09:00", metavar="HH:MM")
    parser.add_argument("--uv-path", type=Path)
    parser.add_argument("--output", type=Path, help="Write to a new file, not stdout")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--send", action="store_true")
    parser.add_argument("--namespace", choices=("test", "production"), default="test")
    args = parser.parse_args(argv)

    uv = args.uv_path or shutil.which("uv")
    if not uv:
        parser.error("uv not found; pass its path with --uv-path")
    uv_path = Path(uv).expanduser().resolve()
    if not uv_path.is_file() or not os.access(uv_path, os.X_OK):
        parser.error("--uv-path must point to an executable file")

    root = Path(__file__).resolve().parents[1]
    log_dir = root / "logs" / "scheduler"
    command = [str(uv_path), "run", "--locked", "prime", "replay"]
    if args.offline:
        command.append("--offline")
    if args.send:
        command.extend(["--send", "--namespace", args.namespace])

    hour, minute = args.at
    try:
        if args.platform == "macos":
            content = macos_plist(root, command, hour, minute, log_dir)
        else:
            content = linux_cron(root, command, hour, minute, log_dir)
        if args.output is None:
            sys.stdout.buffer.write(content)
        else:
            output = args.output.expanduser()
            output.parent.mkdir(parents=True, exist_ok=True)
            if args.platform == "macos":
                log_dir.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as file:
                file.write(content)
    except FileExistsError:
        parser.exit(1, "Output already exists; it was not overwritten.\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not generate schedule: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
