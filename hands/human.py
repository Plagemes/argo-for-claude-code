"""Human gate for human-only operations (Constitution Art. 2).

Human-only operations: decisions with ``--source user`` (adopt, reject, watch, unreject,
rollback), ``install --source user``, ``rollback --source user`` and ``guard.py seal --human``.

Design (defense in depth against an agent or an injected subagent impersonating the human):
  1. The regular CLIs (memcli, adopt.py, guard.py) accept a human-only operation only from an
     interactive terminal, after an explicit y/N confirmation typed on stdin. Non-interactive
     callers are refused (exit 6) and pointed to the dedicated entry point.
  2. The dedicated entry point ``argo_human.py`` is the only non-interactive path. ``install.py``
     adds Claude Code permission **ask** rules for it to ``~/.claude/settings.json``, so every call
     made from Claude Code must be approved by the user in the Claude Code UI.
  3. When ``argo_human.py`` itself runs in a terminal it also asks for y/N confirmation.
Limits: code that imports these modules directly in-process, or a Claude Code session running
with permission prompts bypassed, is outside this gate; the gate protects the documented paths.
"""
from __future__ import annotations

import sys
from pathlib import Path

ENTRY_POINT = "argo_human.py"
ARGO_HOME = Path(__file__).resolve().parents[1]


class HumanGateError(Exception):
    """A human-only operation was not confirmed by a human."""


def _is_console(stream) -> bool:
    """True only for a real terminal. On Windows ``isatty()`` is also true for the NUL device,
    so the console mode of the underlying handle is checked as well."""
    try:
        if stream is None or not stream.isatty():
            return False
        if sys.platform != "win32":
            return True
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):
        return False


def is_interactive() -> bool:
    """A human at a terminal: both stdin and stderr (where the prompt goes) are consoles."""
    return _is_console(sys.stdin) and _is_console(sys.stderr)


def confirm(action: str) -> bool:
    """Ask a y/N question on the terminal; only an explicit yes confirms."""
    try:
        print(f"[argo] Human-only operation: {action}\n[argo] Confirm? [y/N] ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline()
    except (OSError, ValueError):
        return False
    return answer.strip().lower() in ("y", "yes")


def hint(action: str) -> str:
    return (f"'{action}' is a human-only operation. Run it in an interactive terminal, or through "
            f"python \"{(ARGO_HOME / ENTRY_POINT).as_posix()}\" (Claude Code asks the user to approve each call).")


def require_human(action: str) -> None:
    """Gate for the regular CLIs: interactive confirmation, otherwise refuse."""
    if is_interactive():
        if confirm(action):
            return
        raise HumanGateError(f"'{action}' was not confirmed")
    raise HumanGateError(hint(action))


def entry_point_gate(action: str) -> None:
    """Gate for argo_human.py: confirm when interactive; otherwise the Claude Code ask rule
    installed by install.py is the approval."""
    if is_interactive() and not confirm(action):
        raise HumanGateError(f"'{action}' was not confirmed")
