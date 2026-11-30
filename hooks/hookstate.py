"""Notes the plugin's hooks share with EACH OTHER (27 Nov 2026).

In Cowork the hooks run in the task's own workspace, which is not where the plugin's checking program runs: a note the
program leaves on the user's Mac is not visible to a hook, and the reverse (27 Nov: the review record never arrived, and two
questions that bypassed the plugin were not sent back). The hooks therefore keep the notes they need among themselves, in the
home folder of wherever they run, and decide from those notes and from what Claude Code hands them, never from the program's
files. Nothing here is sent anywhere."""
import json
import os
import time
from pathlib import Path


def folder() -> Path:
    explicit = os.environ.get("EDGAR_HOOK_STATE_DIR")
    return Path(explicit) if explicit and not explicit.startswith("${") else Path.home() / ".edgar-agent-hooks"


def _file(name: str, session: str) -> Path:
    """One note per conversation, so two sessions open at once never answer for each other."""
    safe = "".join(c for c in str(session or "") if c.isalnum() or c in "-_")[:80] or "nosession"
    return folder() / f"{safe}-{name}"


def read(name: str, session: str = "") -> dict:
    try:
        data = json.loads(_file(name, session).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write(name: str, data: dict, session: str = "") -> None:
    try:
        folder().mkdir(parents=True, exist_ok=True)
        _file(name, session).write_text(json.dumps({**data, "at": data.get("at", time.time())}))
    except OSError:
        pass
