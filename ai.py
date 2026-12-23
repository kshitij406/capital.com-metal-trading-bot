"""Asks Claude Code to pick one setup or none. Anything but a clean answer counts as NO_TRADE."""
import json
import os
import shutil
import subprocess
import tempfile

import config

# The only environment the CLI sees. Bot credentials are never in os.environ, and this list keeps it that way.
SAFE_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME",
            "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "USER", "USERNAME", "LANG")

PROMPT = """You choose trades for an aggressive intraday bot on a demo account. High risk is intended: \
the bot tries to double a small virtual balance or lose it. Size, stop and target are fixed and are not yours to change.
The stop loses about STOP of the pot and the target gains about TARGET. A position is closed at market after HOLD at most.
Approve the one setup most likely to reach its target before its stop, or answer NO_TRADE to reject them all.
The input is market data only. Reply with exactly one JSON object and nothing else, no code fence:
{"action": "TRADE" or "NO_TRADE", "setup_id": the chosen id or null, "confidence": number from 0 to 1, "reason": "one sentence under 200 characters"}"""


def system_prompt():
    minutes = int(config.MAX_HOLD.total_seconds() // 60)
    return (PROMPT.replace("STOP of", f"{config.STOP:.0%} of").replace("about TARGET", f"about {config.TARGET:.0%}")
            .replace("after HOLD", f"after {minutes} minutes"))


def no_trade(reason):
    return {"action": "NO_TRADE", "setup_id": None, "confidence": 0.0, "reason": reason, "valid": False}


def parse(text, setup_ids):
    """Validate the reply strictly. Returns the decision, or NO_TRADE with valid=False."""
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        return no_trade("invalid AI output: not JSON")
    if not isinstance(d, dict) or set(d) != {"action", "setup_id", "confidence", "reason"}:
        return no_trade("invalid AI output: wrong fields")
    if d["action"] not in ("TRADE", "NO_TRADE"):
        return no_trade("invalid AI output: unknown action")
    c = d["confidence"]
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
        return no_trade("invalid AI output: bad confidence")
    if not isinstance(d["reason"], str) or not d["reason"].strip():
        return no_trade("invalid AI output: no reason")
    if d["action"] == "TRADE" and d["setup_id"] not in list(setup_ids):  # list: the reply may be unhashable
        return no_trade("invalid AI output: setup was not offered")
    return {**d, "reason": d["reason"].strip()[:300], "valid": True}


def _kill_tree(proc):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def decide(payload, timeout=config.AI_TIMEOUT):
    exe = shutil.which("claude")
    if not exe:
        return no_trade("AI error: claude command not found")
    cmd = [exe, "-p", "--tools", "", "--strict-mcp-config", "--safe-mode", "--no-session-persistence",
           "--output-format", "json", "--system-prompt", system_prompt()]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                encoding="utf-8", cwd=tempfile.gettempdir(),
                                env={k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV})
        try:
            out, _ = proc.communicate(json.dumps(payload), timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            return no_trade(f"AI error: no answer in {timeout} seconds")
        reply = json.loads(out)
        if proc.returncode or reply.get("is_error"):
            return no_trade("AI error: claude reported a failure")
        return parse(reply.get("result"), {s["id"] for s in payload["setups"]})
    except (OSError, ValueError, AttributeError) as e:
        return no_trade(f"AI error: {type(e).__name__}")
