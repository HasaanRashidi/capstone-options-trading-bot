"""
Manual trading controls (operator -> bot).

The React frontend calls POST /api/commands; the API puts the command on the
running engine's ControlChannel. The engine reads it at the start of every
loop, and checks for a kill command while an order is being worked, so the
kill switch acts within about one second.

    {"type": "pause"}                              stop NEW automatic entries (exits keep running)
    {"type": "resume"}
    {"type": "enter", "side": "call"|"put"}         manual entry now (all safety checks still apply)
    {"type": "exit",  "side": "call"|"put"|"all"}   close the position(s) now
    {"type": "set_params", "params": {...}}         parameter change -> safety validator -> next trades
    {"type": "ask_ai"}                              ask the AI engine for a suggestion now
    {"type": "kill"}                                emergency KILL SWITCH

KILL SWITCH behaviour (documented for the safety form):
    * blocks every new entry immediately (automatic and manual);
    * cancels any working (pending) paper order;
    * closes all open paper positions as soon as valid quotes exist
      (risk.flatten_on_halt = true; set it to false to leave them open);
    * stays latched until the session is restarted.
"""
from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Dict, List

VALID = {"pause", "resume", "enter", "exit", "set_params", "ask_ai", "kill"}


def validate_command(cmd: Dict) -> Dict:
    if not isinstance(cmd, dict) or cmd.get("type") not in VALID:
        raise ValueError(f"unknown command {cmd.get('type') if isinstance(cmd, dict) else cmd!r}")
    if cmd["type"] == "enter" and cmd.get("side") not in ("call", "put"):
        raise ValueError("enter needs side = call | put")
    if cmd["type"] == "exit" and cmd.get("side", "all") not in ("call", "put", "all"):
        raise ValueError("exit needs side = call | put | all")
    if cmd["type"] == "set_params" and not isinstance(cmd.get("params"), dict):
        raise ValueError("set_params needs a params object")
    return dict(cmd, sent_at=datetime.now().isoformat(timespec="seconds"))


class ControlChannel(ABC):
    @abstractmethod
    def poll(self) -> List[Dict]:
        """Return commands received since the last poll."""

    def has_kill(self) -> bool:
        """Cheap check used while an order is being worked."""
        return False


class NullControlChannel(ControlChannel):
    def poll(self) -> List[Dict]:
        return []


class QueueControlChannel(ControlChannel):
    """Thread-safe in-memory queue (API thread -> engine thread)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: List[Dict] = []

    def send(self, cmd: Dict) -> Dict:
        cmd = validate_command(cmd)
        with self._lock:
            self._pending.append(cmd)
        return cmd

    def poll(self) -> List[Dict]:
        with self._lock:
            out, self._pending = self._pending, []
        return out

    def has_kill(self) -> bool:
        with self._lock:
            return any(c["type"] == "kill" for c in self._pending)
