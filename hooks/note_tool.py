#!/usr/bin/env python3
"""PostToolUse hook (27 Nov 2026): note that one of this plugin's tools was used, and when, so the Stop hook can tell a reply
that went through the plugin from one that bypassed it. Kept among the hooks (hookstate.py), because in Cowork the hooks
cannot see the checking program's own files. Never fails, prints nothing."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hookstate  # noqa: E402


def accepted_text(response):
    """The final_text of an accepted answer, from the tool's response however the app hands it over (text, a list of content
    blocks, or a dict); '' when the answer was not accepted."""
    def parse(x):
        if isinstance(x, dict):
            if "final_text" in x or "accepted" in x:
                return x
            for k in ("content", "result", "text", "output"):
                if k in x:
                    got = parse(x[k])
                    if got:
                        return got
            return None
        if isinstance(x, list):
            for b in x:
                got = parse(b)
                if got:
                    return got
            return None
        if isinstance(x, str):
            try:
                return parse(json.loads(x))
            except ValueError:
                return None
        return None
    r = parse(response) or {}
    return str(r.get("final_text") or "") if r.get("accepted") else ""


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    name = str(data.get("tool_name") or "")
    if "edgar" not in name.lower():
        return 0
    short = name.rsplit("__", 1)[-1]
    session = str(data.get("session_id") or "")
    note = hookstate.read("plugin_used.json", session)
    calls = [c for c in (note.get("calls") or []) if isinstance(c, dict) and time.time() - c.get("at", 0) < 7200]
    hookstate.write("plugin_used.json", {"at": time.time(), "last": short, "calls": (calls + [{"tool": short, "at": time.time()}])[-80:]}, session)
    if short in ("check_answer", "check_not_found"):
        # 27 Nov: keep the answer the plugin accepted, so the Stop hook can see in Cowork, where the checking program's files
        # are out of reach, that the reply opens with that answer and adds nothing unlabelled to it.
        final = accepted_text(data.get("tool_response"))
        if final:
            hookstate.write("accepted.json", {"at": time.time(), "tool": short, "final_text": final[:60000]}, session)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
