#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Avvia e sorveglia i due bot (news webhook + musica) in un unico worker.

Uso:
    python run_all.py

Render: start command `python run_all.py`. Se un processo esce viene
riavviato con backoff; su SIGTERM entrambi vengono fermati.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from bot import ENV

BASE_DIR = Path(__file__).resolve().parent
PYTHON = sys.executable

BOTS = (
    ("news", [PYTHON, "-u", "webhook_bot.py"]),
    ("music", [PYTHON, "-u", "music_bot.py"]),
)

RESTART_DELAYS = (3, 5, 10, 20, 40, 60)
STABLE_AFTER = 60
STOP_TIMEOUT = 15

stop = threading.Event()
procs: dict[str, subprocess.Popen] = {}
started_at: dict[str, float] = {}
restarts: dict[str, int] = {}


def _log(text: str):
    sys.stdout.write(f"[supervisor] {text}\n")
    sys.stdout.flush()


def _check_env():
    required = ("WEBHOOK_URL", "DISCORD_TOKEN", "MUSIC_CHANNEL_ID")
    missing = [key for key in required if not (ENV.get(key) or "").strip()]
    if missing:
        raise SystemExit(
            "[supervisor] variabili mancanti: " + ", ".join(missing)
        )


def _pump(name: str, proc: subprocess.Popen):
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(f"[{name}] {line}")
        sys.stdout.flush()


def _start(name: str, cmd: list[str]):
    proc = subprocess.Popen(
        cmd,
        cwd=BASE_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    procs[name] = proc
    started_at[name] = time.monotonic()
    threading.Thread(
        target=_pump, args=(name, proc), daemon=True
    ).start()
    _log(f"{name} avviato (pid {proc.pid})")


def _stop_children():
    for name, proc in procs.items():
        if proc.poll() is None:
            _log(f"fermo {name}...")
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + STOP_TIMEOUT
    for name, proc in procs.items():
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _log(f"kill {name}")
            try:
                proc.kill()
            except OSError:
                pass


def _on_signal(signum, frame):
    stop.set()


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    _check_env()
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    for name, cmd in BOTS:
        restarts[name] = 0
        _start(name, cmd)

    while not stop.is_set():
        for name, cmd in BOTS:
            proc = procs.get(name)
            if proc is None or proc.poll() is None:
                continue
            if time.monotonic() - started_at[name] >= STABLE_AFTER:
                restarts[name] = 0
            index = min(restarts[name], len(RESTART_DELAYS) - 1)
            delay = RESTART_DELAYS[index]
            restarts[name] += 1
            _log(
                f"{name} uscito (code {proc.returncode}), "
                f"riavvio tra {delay}s"
            )
            if stop.wait(delay):
                break
            _start(name, cmd)
        stop.wait(1)

    _log("arresto")
    _stop_children()


if __name__ == "__main__":
    main()
