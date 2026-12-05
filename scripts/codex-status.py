#!/usr/bin/env python3
"""Run Codex's interactive /status command and print its status panel.

Usage: python3 scripts/codex-status.py [--timeout 30] [--directory PATH]
Requires Python 3 and Codex CLI on macOS/Linux. No model prompt is submitted.
"""

import argparse
import errno
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import time


def plain_text(raw):
    text = raw.decode("utf-8", errors="replace")
    text = re.sub(r"\x1b\].*?(?:\x07|\x1b\\)", "", text, flags=re.S)
    text = re.sub(r"\x1b\[\d+;\d+[Hf]", "\n", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1b[ -/]*[@-Z\\-_]", "", text)
    return text.replace("\r", "")


def read_status(executable, directory, timeout):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
    env = dict(os.environ, TERM="xterm-256color")
    process = None
    try:
        process = subprocess.Popen(
            [executable, "--no-alt-screen", "--no-daemon", "-s", "read-only",
             "-a", "never", "-C", str(directory)],
            stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
        )
        os.close(slave)
        slave = None
        deadline = time.monotonic() + timeout
        raw = bytearray()
        sent_at = None
        submitted = False
        status_at = None
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    raise RuntimeError("Codex exited before returning /status.")
                raw.extend(chunk)
            text = plain_text(raw)
            if sent_at is None and ("for agents" in text or "state=idle" in raw.decode(errors="replace")):
                os.write(master, b"/status")
                sent_at = time.monotonic()
                raw.clear()
            elif sent_at is not None and not submitted and time.monotonic() - sent_at > 0.5:
                os.write(master, b"\r")
                submitted = True
                raw.clear()
            elif submitted:
                if "Session status" in text or "5h limit:" in text:
                    if status_at is None:
                        status_at = time.monotonic()
                    if time.monotonic() - status_at >= 1:
                        if "refresh requested" in text:
                            os.write(master, b"\x1b")
                            raw.clear()
                            sent_at = None
                            submitted = False
                            status_at = None
                            continue
                        lines = [line.strip() for line in text.splitlines() if line.strip()]
                        start = next((i for i, line in enumerate(lines) if "Session status" in line), 0)
                        panel = []
                        for line in lines[start:]:
                            if "tabs" in line and "close" in line:
                                break
                            panel.append(line)
                        return "\n".join(panel)
            if "trust this" in text.lower() or "sign in" in text.lower():
                raise RuntimeError("Codex needs interactive setup. Run codex in this directory first.")
        raise RuntimeError("Timed out waiting for /status; the Codex TUI may have changed.")
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        os.close(master)
        if slave is not None:
            os.close(slave)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=30, help="Maximum wait in seconds")
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    executable = shutil.which("codex")
    if executable is None:
        parser.exit(127, "Error: codex is not on PATH. Install Codex CLI first.\n")
    try:
        print(read_status(executable, args.directory.resolve(), args.timeout))
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
