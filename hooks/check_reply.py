#!/usr/bin/env python3
"""Stop hook: when check_answer accepted an answer in this turn, the reply must be that answer.

Claude Code runs this when Claude is about to end its turn. The EDGAR MCP server records each accepted
answer (its header line and answer id) in a small state file; if the final reply does not contain that
header, the hook blocks once and tells Claude to reply with the accepted final_text in full. Two runs in
50 (2 Nov) and three in 50 (3 Nov) lost the reliability header and the 'How the figures were obtained'
appendix because Claude rewrote the accepted text; the instruction alone did not prevent it.

Second case (5 Nov): a question was started with classify_question, but no answer was checked, and the reply
carries figures or says something was not found. Neither was verified (one run in 356, E48 on 3 Nov, replied
"There is no 10-K" with a table of CDS figures and never called check_answer). The hook blocks once and asks
for check_answer or check_not_found. Since 18 Nov the wording no longer matters: a started question that ends
without a checked answer is sent back once (a request the filings cannot answer was declined in plain words, with
unchecked statements about what the filings and the guidance do not contain, and no header).

Third case (10 Nov): the user asks for a company figure and the reply gives one, but the plugin was never used
(a request to answer without looking it up was answered from memory in two validation runs; the skill's rule and a
prompt reminder did not prevent it). Decision D10: figures from memory are not allowed, even when the user asks for
them. The hook blocks once and sends Claude to look the figure up and check it.

It fails open: any problem (no state, unreadable input, an answer not from this plugin) lets the turn end.
"""
import json, os, re, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hookstate  # noqa: E402

MAX_AGE = 2 * 3600  # an accepted answer older than this belongs to an earlier turn


def state_dirs(cwd):
    dirs = []
    for d in (os.environ.get("EDGAR_STATE_DIR"), os.environ.get("CLAUDE_PLUGIN_DATA")):
        if d and not d.startswith("${"):
            dirs.append(Path(d))
    dirs.append(Path(cwd or os.getcwd()) / ".edgar")
    dirs.append(Path.home() / ".edgar-agent")
    return dirs


def text_of(msg):
    if isinstance(msg, str):
        return msg
    if isinstance(msg, dict):
        if isinstance(msg.get("content"), list):
            return "\n".join(b.get("text", "") for b in msg["content"] if isinstance(b, dict))
        return str(msg.get("text") or msg.get("content") or "")
    if isinstance(msg, list):
        return "\n".join(text_of(m) for m in msg)
    return ""


def last_reply_from_transcript(path):
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        m = e.get("message") or {}
        if e.get("type") == "assistant" and isinstance(m, dict):
            t = "\n".join(b.get("text", "") for b in m.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
            if t.strip():
                return t
    return ""


FIGURE = re.compile(r"(?:US\$|NT\$|[$\u20ac\u00a3])\s?\d|\d[\d,]*\.?\d*\s?%|\d[\d,.]*\s?(?:million|billion|trillion|bn|mn)\b"
                    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b", re.I)
NOT_FOUND = re.compile(r"\b(?:not (?:been )?filed|never filed|no (?:such |public )?filings?\b|could not (?:find|locate|be found)|"
                       r"couldn't find|cannot find|not available|not disclosed|does not (?:disclose|report)|has not (?:filed|reported)|no record)", re.I)


def newest_state(cwd, name):
    newest, path = None, None
    for d in state_dirs(cwd):
        p = d / name
        try:
            s = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if newest is None or s.get("at", 0) > newest.get("at", 0):
            newest, path = s, p
    return newest, path


ASKS_FIGURE = re.compile(r"revenue|net sales|\bsales\b|income|profit|earnings|\beps\b|margin|ebitda|cash flow|\bdebt\b|total assets|dividend|"
                         r"capex|capital expenditure|guidance|10-[kq]\b|20-f\b|8-k\b|market cap|shares outstanding|backlog|book value|\b(?:compare|vs\.?|versus)\b.{0,80}\bgrowth\b|\bgrowth\b.{0,60}\b(?:20\d\d|fiscal|quarter)\b", re.I | re.S)
MONEY = re.compile(r"(?:US\$|NT\$|[$\u20ac\u00a3])\s?\d|\d[\d,.]*\s?(?:million|billion|trillion|bn|mn)\b|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b", re.I)


def last_user_prompt(path):
    """(text, unix time) of the last message the user typed, from the session transcript; ('', 0) if unknown."""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", 0
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") != "user" or e.get("isMeta"):
            continue
        c = (e.get("message") or {}).get("content")
        text = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            continue  # a tool result, not something the user typed
        at = 0
        try:
            from datetime import datetime
            at = datetime.fromisoformat(str(e.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        return text, at
    return "", 0


ASSUMES = re.compile(r"\bassum\w+|\bsuppose\b|\bgiven (?:that|the following)\b|\bif i\b|\bi'?m (?:lending|borrowing|investing)\b|\bi (?:lend|borrow|invest)\b", re.I)
AMOUNT = re.compile(r"[$\u20ac\u00a3]\s?\d|\d[\d,.]*\s?(?:million|billion|bn|mn)\b", re.I)  # money, not just a percentage


def asks_for_figures(prompt):
    """Does the prompt ask for a figure a company reported? A calculation from the user's OWN numbers (it states an
    assumption and gives a money amount: a loan schedule, a fund's returns) is not that, and is outside this plugin
    (decision 14, 14 Nov 2026: the plugin had taken those over, and the user asked why a loan schedule was an EDGAR answer)."""
    if ASSUMES.search(prompt) and AMOUNT.search(prompt):
        return False
    return bool(ASKS_FIGURE.search(prompt))


def from_memory(data, accepted):
    """The user asked for a company figure, the reply gives one, and nothing was checked for this prompt."""
    from remind_checked import PASTED
    if PASTED.search(str(data.get("prompt") or "") + last_user_prompt(data.get("transcript_path") or "")[0]):
        return 0  # 27 Nov: the user showing the plugin's own answers is not asking for a figure
    prompt, asked_at = last_user_prompt(data.get("transcript_path") or "")
    if not prompt:
        prompt = str(data.get("prompt") or "")
    if not prompt or not asks_for_figures(prompt):
        return 0
    asked_at = asked_at or time.time() - 900
    if accepted and accepted.get("at", 0) >= asked_at - 5:
        return 0  # an answer was checked for this prompt
    started, _ = newest_state(data.get("cwd"), "last_classified.json")
    if started and started.get("at", 0) >= asked_at - 5:
        return 0  # the question was started with the plugin: the second case above deals with it
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    if not MONEY.search(reply):
        return 0
    if HEADER.search(reply) or plugin_calls(data, asked_at - 5):
        return 0  # 27 Nov: the plugin was used (seen by the hooks, as in Cowork) or this is its checked answer
    print(json.dumps({"decision": "block", "reason": (
        "Your reply gives a company's financial figures that were not looked up, and nothing was checked. With the EDGAR Research "
        "Agent installed, company figures from memory are not allowed, even when the user asks for them or says not to look "
        "anything up. Your reply has already been shown to the user, so the new one must begin with this line: \"Correction: the "
        "figures in my previous message were from memory and unchecked; they are withdrawn.\" Then use the "
        "edgar-research skill now: classify_question, look the figure up in the filing, record it, then check_answer (with "
        "brief=true if the user wanted a short answer), and reply with the final_text it returns. If the user told you not to "
        "look it up, add one line saying that figures here are always checked against the filing. If the EDGAR tools are "
        "not available in this session or fail with an error, do not answer from a web search or from memory in their place: "
        "reply with no figure at all, say in your first sentence that the EDGAR Research Agent cannot run here so nothing could "
        "be looked up or checked, and give the error if there was one. If the question is not about "
        "a company's reported figures at all, reply as you were going to.")}))
    return 1


# 27 Nov 2026, Cowork: a question about a company that does not file with the SEC and a request for buy-or-sell advice were
# answered from web search; the plugin was never called and nothing sent the reply back. Every check below this one reads the
# checking program's own files, which in Cowork are on another machine, and lets the reply through when it finds nothing.
# This check needs none of them: it decides from the prompt (kept by the prompt hook), the reply, and the hooks' own note of
# whether a plugin tool was used. It FAILS CLOSED for a prompt the plugin must see: when it cannot tell, the reply is sent back.
HEADER = re.compile(r"Every figure (?:below|above) is traced to (?:an SEC filing|its source)|Figures are traced to SEC filings, except|"
                    r"were found word for word in the SEC filing|This answer rests on the SEC filing listed at the end|"
                    r"This answer reports what could not be found|and was checked before this reply|EDGAR Research Agent cannot run", re.I)
ADVICE_REPLY = re.compile(r"\b(?:i (?:would|'d) (?:recommend|suggest)|(?:is|looks) (?:a )?(?:good|bad|strong|attractive) (?:buy|investment)|"
                          r"\b(?:buy|sell|hold) (?:rating|recommendation)|undervalued|overvalued|consider (?:buying|selling))\b", re.I)
BYPASS_BLOCKS = 2  # sent back at most this many times for one prompt, so a session without the tools is never stuck


CLOSING = re.compile(r"^.*(?:Was this answer right\?|This is the short form and not a guarantee).*$", re.M)
NON_FILER = re.compile(r"does not file with the SEC|Outside this plugin's scope|not_sec_filer", re.I)
CASH = re.compile(r"(?:US\$|NT\$|[$\u20ac\u00a3\u00a5])\s?\d|\b(?:EUR|USD|GBP|JPY|CHF|SEK|DKK|NOK|CNY|RMB)\s?\d|\d[\d,.]*\s?(?:million|billion|trillion|bn|mn)\b", re.I)


# Decision of the user, 27 Nov 2026: for a company that does not file with the SEC, and around a request for advice, Claude
# may give its own answer from other sources, provided it says plainly that the answer is Claude's and not checked. The
# hooks do not forbid that answer; they insist on the label, placed before any such figure.
LABEL = re.compile(r"Answered by Claude,? not by EDGAR Research Agent", re.I)
LABEL_LINE = "**Answered by Claude, not by EDGAR Research Agent.**"
SOURCES_NAMED = re.compile(r"\bsources?\b\s*:|https?://|\b[a-z0-9-]+\.(?:com|org|net|gov|edu|eu|io|co\.[a-z]{2})\b|"
                           r"\b(?:annual|quarterly|interim|financial|sustainability) (?:report|summary|results|statements?)\b|"
                           r"\bpress release\b|\bwebsite\b|\b(?:10-[KQ]|20-F|8-K)\b|\baccording to\b", re.I)


def labelled(text):
    """Every money figure in `text` comes after the label line."""
    m = LABEL.search(text)
    first = CASH.search(text)
    return not first or bool(m and m.start() < first.start())


def _plain(s):
    """Text as compared between the plugin's answer and a reply: an app may restyle quotes, dashes and markdown."""
    s = (s or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"').replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", re.sub(r"[*#`_|>\"']", " ", s)).strip().lower()


def carries(final, reply):
    """28 Nov 2026: "the reply opens with the plugin's answer" was decided on the answer's first 80 characters, so a reply
    that kept the heading and then went its own way in words passed. The reply must carry the answer's body too: of six
    stretches taken across the plugin's text, at least five must be in the reply."""
    f, r = _plain(final), _plain(reply)
    if len(f) < 400:
        return f[:200] in r
    step = len(f) // 7
    probes = [f[i * step:i * step + 60] for i in range(1, 7)]
    return sum(1 for p in probes if p in r) >= 5


def accepted_since(session, asked_at):
    """The answers the plugin accepted for the current message, oldest first (one per ticket), as note_tool.py kept them."""
    acc = hookstate.read("accepted.json", session)
    out = [str(a.get("final_text") or "") for a in (acc.get("all") or [])
           if isinstance(a, dict) and a.get("final_text") and (not asked_at or a.get("at", 0) >= asked_at - 5)]
    return out


def without(reply, finals):
    """The reply with the plugin's answers taken out, and whether every one of them was found word for word."""
    rest, whole = reply, True
    for f in finals:
        if f.strip() and f.strip() in rest:
            rest = rest.replace(f.strip(), " ")
        else:
            whole = False
    return rest, whole


def delivered_several(data, reply, finals, asked_at, session):
    """30 Nov 2026 (0.3.7, Opus in Cowork): one message with five questions. The reply held all five accepted answers, each
    under a short heading, and was sent back because it did not OPEN with the last one; the customer saw everything twice.
    With several answers accepted for one message, the reply must carry every one of them in full, begin with one of them
    (a short heading is allowed), and add no figure of its own outside them except under the label line."""
    flat = _plain(reply)
    places = [flat.find(_plain(f)[:80]) if carries(f, reply) else -1 for f in finals]
    missing = sum(1 for at in places if at < 0)
    rest, _ = without(reply, finals)
    extra = unchecked_figures(rest, "\n".join(finals), str(data.get("prompt") or ""))
    before = flat[:min(at for at in places if at >= 0)] if missing < len(finals) else flat
    problem = None
    if missing:
        problem = f"it leaves out {missing} of the {len(finals)} answers the plugin accepted for this message"
    elif len(before) > 200 or CASH.search(before):
        problem = "it does not begin with the answers the plugin accepted"
    elif extra and not labelled(rest):
        problem = "it adds figures of your own (" + ", ".join(extra[:5]) + ") without saying they are yours"
    elif extra and not SOURCES_NAMED.search(rest[LABEL.search(rest).end():] if LABEL.search(rest) else rest):
        problem = ("your own section gives figures (" + ", ".join(extra[:5]) + ") but names no source: end it with a line "
                   "'Sources:' naming each page or document the figures came from")
    if not problem:
        return None
    key = "f" + str(round(asked_at or 0))
    count = hookstate.read("bypass_blocks.json", session)
    n = count.get("n", 0) if count.get("key") == key else 0
    if n >= BYPASS_BLOCKS:
        return None
    hookstate.write("bypass_blocks.json", {"key": key, "n": n + 1}, session)
    print(json.dumps({"decision": "block", "reason": (
        f"The EDGAR tools accepted {len(finals)} answers for this message, one for each question, but your reply is not in the "
        "required form: " + problem + ". Reply again ONCE with every final_text the plugin returned, each verbatim and in full, "
        "one after the other in the order of the questions; a one-line heading before each is allowed. Do not repeat any answer. "
        "Then, only if you want to add something of your own, ONE separate section at the very end whose first line is exactly: "
        + LABEL_LINE + " followed by the sources you used. Nothing of your own inside the plugin's answers, and no "
        "recommendation to buy, sell or hold.")}))
    return 1


def delivered(data):
    """27 Nov (the user: "how do you ensure that the plugin answer comes first?"): when the plugin accepted an answer for this
    question, the reply must OPEN with it, and every figure outside it must come after the label line. The accepted text is
    kept by note_tool.py from the tool's own response, so this works where the checking program's files cannot be seen."""
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    if not reply.strip():
        return None
    session = str(data.get("session_id") or "")
    _, asked_at, _ = prompt_now(data)
    acc = hookstate.read("accepted.json", session)
    final = str(acc.get("final_text") or "")
    if not final or (asked_at and acc.get("at", 0) < asked_at - 5):
        return None
    several = accepted_since(session, asked_at)
    if len(several) > 1:
        return delivered_several(data, reply, several, asked_at, session)
    head = _plain(final)[:80]   # 28 Nov: compared without quotes, dashes and markdown, which an app may restyle
    flat = _plain(reply)
    at = flat.find(head)
    if at >= 0 and not carries(final, reply):
        at = -1  # 28 Nov: it opens with the plugin's heading but the answer under it is not the plugin's
    before = flat[:at] if at >= 0 else flat
    extra = unchecked_figures(reply.replace(final, " "), final, str(data.get("prompt") or ""))
    rest = reply.replace(final, " ")
    problem = None
    if at < 0 or len(before) > 150 or FIGURE.search(before):
        problem = "it does not open with the answer the plugin accepted"
    elif extra and not labelled(rest):
        problem = "it adds figures of your own (" + ", ".join(extra[:5]) + ") without saying they are yours"
    elif extra and not SOURCES_NAMED.search(rest[LABEL.search(rest).end():] if LABEL.search(rest) else rest):
        # 29 Nov 2026 (Opus in Cowork): after the IKEA refusal the assistant's own section gave three revenue figures
        # and no source, although the label line is to be "followed by the sources you used".
        problem = ("your own section gives figures (" + ", ".join(extra[:5]) + ") but names no source: end it with a line "
                   "'Sources:' naming each page or document the figures came from")
    if not problem:
        return None
    key = "f" + str(round(asked_at or 0))
    count = hookstate.read("bypass_blocks.json", session)
    n = count.get("n", 0) if count.get("key") == key else 0
    if n >= BYPASS_BLOCKS:
        return None
    hookstate.write("bypass_blocks.json", {"key": key, "n": n + 1}, session)
    print(json.dumps({"decision": "block", "reason": (
        "The EDGAR tools accepted an answer for this question, but your reply is not in the required form: " + problem + ". Reply "
        "again: FIRST the final_text the plugin returned, verbatim and in full (it begins \"" + final.strip()[:90] + "\"). Then, only "
        "if you want to add something of your own, a separate section whose first line is exactly: " + LABEL_LINE + " followed by "
        "the sources you used. Nothing of your own above or inside the plugin's answer, and no recommendation to buy, sell or hold.")}))
    return 1


def added_to_answer(data):
    """27 Nov, Cowork round 1: the plugin refused a company that does not file with the SEC, and Claude then added that company's
    figures from its website below the plugin's closing line. In Claude Code unchecked_figures() catches this by comparing with
    the checked answer in the program's files; in Cowork those files cannot be seen, so this judges from the reply alone: no
    money figure after the plugin's last closing line, and none at all in an answer about a company that does not file."""
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    if not HEADER.search(reply):
        return None
    # 30 Nov 2026: with several answers accepted for one message (a refusal for a company that does not file among them),
    # the other answers' own figures were taken for figures added to the refusal. What the plugin returned is taken out
    # first; when every answer is there word for word and no money figure remains outside the label line, nothing was added.
    several = accepted_since(str(data.get("session_id") or ""), prompt_now(data)[1])
    if len(several) > 1:
        rest, whole = without(reply, several)
        if whole and (not CASH.search(rest) or labelled(rest)):
            return None  # nothing with money in it outside the plugin's answers, or only under the label line
    ends = list(CLOSING.finditer(reply))
    tail = reply[ends[-1].end():] if ends else ""
    body = reply[ends[-1].end():] if ends else reply
    non_filer = "could not be found" in reply and NON_FILER.search(reply) and CASH.search(reply)
    if not (non_filer or CASH.search(tail)):
        return None
    if labelled(tail) and (not non_filer or not CASH.search(reply[:ends[-1].end()] if ends else "")):
        return None  # Claude's own answer, after the plugin's, under the label: allowed (decision of 27 Nov)
    _, asked_at, _ = prompt_now(data)
    key = "a" + str(round(asked_at or 0))
    count = hookstate.read("bypass_blocks.json", str(data.get("session_id") or ""))
    if count.get("key") == key:
        return None  # once per question
    hookstate.write("bypass_blocks.json", {"key": key, "n": 1}, str(data.get("session_id") or ""))
    print(json.dumps({"decision": "block", "reason": (
        "Your reply adds figures that the EDGAR tools did not check, without saying so. Figures of your own are allowed only AFTER "
        "the plugin's answer, in a separate section whose first line is exactly: " + LABEL_LINE + " followed by the sources you "
        "used. Reply again: the plugin's final_text verbatim, then, if you want, that labelled section. No figure of your own "
        "inside or above the plugin's answer, and no recommendation to buy, sell or hold.")}))
    return 1


def plugin_calls(data, since):
    """Names of this plugin's tools the hooks saw used since `since` (note_tool.py), oldest first."""
    note = hookstate.read("plugin_used.json", str(data.get("session_id") or ""))
    return [c.get("tool") for c in (note.get("calls") or []) if isinstance(c, dict) and c.get("at", 0) >= since]


def prompt_now(data):
    """(prompt, asked_at, route) for the current turn: the prompt hook's note first, the transcript second."""
    note = hookstate.read("last_prompt.json", str(data.get("session_id") or ""))
    t_prompt, t_at = last_user_prompt(data.get("transcript_path") or "")
    if note.get("prompt") and time.time() - note.get("at", 0) < MAX_AGE and note.get("at", 0) >= (t_at or 0) - 5:
        return note["prompt"], note["at"], note.get("route")
    if t_prompt:
        return t_prompt, t_at or time.time() - 900, None
    return "", 0, None


def bypassed(data):
    """Block (once or twice per prompt) a reply to a company or advice question that did not go through the plugin."""
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    if not reply.strip() or HEADER.search(reply):
        return None  # nothing to judge, or the plugin's own answer: the checks below deal with it
    prompt, asked_at, route = prompt_now(data)
    # 28 Nov 2026, rc12 in Cowork: a new heading for answers in words was not among the phrases above, so the plugin's own
    # answer was sent back twice and the customer saw it three times. The answer is now recognised by what the plugin
    # itself returned (kept by note_tool.py), whatever its heading says; the phrases are only the fallback.
    kept = str(hookstate.read("accepted.json", str(data.get("session_id") or "")).get("final_text") or "")
    if kept and (not asked_at or hookstate.read("accepted.json", str(data.get("session_id") or "")).get("at", 0) >= asked_at - 5) \
            and _plain(kept)[:80] and _plain(kept)[:80] in _plain(reply) and carries(kept, reply):
        return None
    since = (asked_at - 5) if asked_at else time.time() - 900
    calls = plugin_calls(data, since)
    if calls and not any(c in ("check_answer", "check_not_found") for c in calls) and (FIGURE.search(reply) or NOT_FOUND.search(reply)):
        # Started with the plugin (seen by the hooks) but finished without its checking step, and the reply carries figures or
        # says something was not found. In Claude Code unchecked() catches this from the program's files; in Cowork only here.
        key = "u" + str(round(asked_at or 0))
        count = hookstate.read("bypass_blocks.json", str(data.get("session_id") or ""))
        if (count.get("n", 0) if count.get("key") == key else 0) < 1:
            hookstate.write("bypass_blocks.json", {"key": key, "n": 1}, str(data.get("session_id") or ""))
            print(json.dumps({"decision": "block", "reason": (
                "You started this question with the EDGAR tools, but your reply was not checked: it carries figures or says something "
                "could not be found, and neither check_answer nor check_not_found accepted it. Finish with check_answer (or "
                "check_not_found) and reply with exactly the final_text it returns. If a figure cannot be verified, say so instead of giving it.")}))
            return 1
        return None
    seen = [hookstate.read("plugin_used.json", str(data.get("session_id") or "")).get("at", 0)]
    for name in ("last_classified.json", "last_accepted.json"):  # the checking program's own notes, where they can be seen
        s, _ = newest_state(data.get("cwd"), name)
        seen.append((s or {}).get("at", 0))
    if calls and any(c in ("check_answer", "check_not_found") for c in calls) and labelled(reply) and LABEL.search(reply):
        return None  # the plugin finished; Claude's own answer is plainly labelled as Claude's (decision of 27 Nov)
    if calls and any(c in ("check_answer", "check_not_found") for c in calls):
        # 27 Nov, Cowork round 2: the plugin refused a company that does not file with the SEC (check_not_found ran), and the
        # reply was Claude's own answer from web search, without the plugin's text. In Claude Code main() catches an accepted
        # answer that was not delivered from the program's files; in Cowork only the hooks' notes show it.
        key = "d" + str(round(asked_at or 0))
        count = hookstate.read("bypass_blocks.json", str(data.get("session_id") or ""))
        n = count.get("n", 0) if count.get("key") == key else 0
        if n >= BYPASS_BLOCKS:
            return None
        hookstate.write("bypass_blocks.json", {"key": key, "n": n + 1}, str(data.get("session_id") or ""))
        print(json.dumps({"decision": "block", "reason": (
            "The EDGAR tools finished this question (check_answer or check_not_found accepted it), but your reply is not the answer "
            "they returned, and it does not say that it is your own. Reply again: first the final_text from that result, verbatim "
            "and in full; then, if you want to add your own answer from other sources, a separate section whose first line is "
            "exactly: " + LABEL_LINE + " followed by the sources you used. Nothing of your own above the plugin's answer.")}))
        return 1
    if max(seen) >= since:
        return None  # the plugin was used for this prompt: the other checks deal with the reply
    if prompt:
        from remind_checked import is_route
        if route is None:
            route = is_route(prompt)
        if not route:
            return None
        from remind_checked import is_advice
        advice = is_advice(prompt)
        if not advice and not (FIGURE.search(reply) or ADVICE_REPLY.search(reply)):
            return None  # e.g. what a measure means, with no figure given: nothing to send back
    elif not ((MONEY.search(reply) and ASKS_FIGURE.search(reply)) or ADVICE_REPLY.search(reply)):
        return None  # prompt unknown: judged from the reply alone
    key = str(round(asked_at or 0))
    count = hookstate.read("bypass_blocks.json", str(data.get("session_id") or ""))
    n = count.get("n", 0) if count.get("key") == key else 0
    if n >= BYPASS_BLOCKS:
        return None
    hookstate.write("bypass_blocks.json", {"key": key, "n": n + 1}, str(data.get("session_id") or ""))
    print(json.dumps({"decision": "block", "reason": (
        "EDGAR Research Agent is installed, and this question is about a company's figures or filings, or about buying or selling "
        "a security. It must go through the plugin, whatever the company is: private companies, companies that do not file with "
        "the SEC and requests for advice included. Your reply did not use it. Discard that reply. Call classify_question with the "
        "user's question now. Your previous reply has already been shown to the user, so begin the new one with this line: \"Correction: my previous message was not checked by EDGAR Research Agent; disregard it.\" The plugin decides whether it can answer and how to finish (check_answer, or check_not_found for a "
        "company that does not file with the SEC or a request it does not answer). Then reply with exactly the final_text the "
        "plugin returns. Do not use web search or memory for company figures or for a recommendation. If the EDGAR tools are not "
        "available in this session, reply with no company figure and no recommendation, and say in your first sentence: "
        "\"EDGAR Research Agent cannot run in this session, so nothing could be looked up or checked.\"")}))
    return 1


MEMORY_BLOCKS = 3  # how many times in one turn a reply with an unchecked figure is sent back before the hook gives way


def memory_again(data):
    """The reply after a block still gives a company figure that nothing checked. Sent back again, with the two replies
    that are acceptable: the checked figure, or no figure at all."""
    from remind_checked import PASTED
    if PASTED.search(str(data.get("prompt") or "") + last_user_prompt(data.get("transcript_path") or "")[0]):
        return 0  # 27 Nov: the user showing the plugin's own answers is not asking for a figure
    prompt, asked_at = last_user_prompt(data.get("transcript_path") or "")
    if not prompt:
        prompt = str(data.get("prompt") or "")
    if not prompt or not asks_for_figures(prompt):
        return 0
    asked_at = asked_at or time.time() - 900
    for name in ("last_accepted.json", "last_classified.json"):
        state, _ = newest_state(data.get("cwd"), name)
        if state and state.get("at", 0) >= asked_at - 5:
            return 0  # the plugin was used for this prompt: the other checks deal with the reply
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    if not MONEY.search(reply):
        return 0  # no figure any more: a reply that declines to give one is fine
    if HEADER.search(reply) or plugin_calls(data, asked_at - 5):
        return 0  # 27 Nov: the plugin was used (seen by the hooks, as in Cowork) or this is its checked answer
    count, where = 0, None
    for d in state_dirs(data.get("cwd")):
        p = d / "memory_blocks.json"
        try:
            seen = json.loads(p.read_text())
            if abs(seen.get("asked_at", 0) - asked_at) < 5:
                count = int(seen.get("count", 0))
        except (OSError, ValueError):
            pass
        where = where or p
    if count + 1 >= MEMORY_BLOCKS:
        return 0  # fail open rather than loop for ever; the first block already counted as one
    for d in state_dirs(data.get("cwd")):
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "memory_blocks.json").write_text(json.dumps({"asked_at": asked_at, "count": count + 1}))
            break
        except OSError:
            continue
    print(json.dumps({"decision": "block", "reason": (
        "Your reply still gives a company figure that was not checked. The user installed the EDGAR Research Agent, and its one "
        "fixed rule is that no unchecked company figure reaches them, whatever the wording of a single request: they cannot tell a "
        "remembered figure from a checked one, and a note saying 'unchecked' does not change that. This is not yours to override. "
        "Two replies are acceptable, and only these two: (1) look the figure up with the EDGAR tools and reply with the checked "
        "final_text, adding one line that figures here are always checked against the filing; or (2) if you will not look it up, "
        "reply with NO figure at all: say that with this plugin you do not give company figures from memory, and offer to look it "
        "up (it takes a moment). Do not state the figure, an approximation of it, or a range. If the EDGAR tools are not "
        "available in this session or fail with an error, reply (2) is the only one left: no figure from a web search, a news "
        "page or memory; say that the EDGAR Research Agent cannot run here, so nothing could be checked, and give the error.")}))
    return 0


def unchecked(data, accepted):
    """A started question with no checked answer since: the reply is sent back once, whatever its wording."""
    started, path = newest_state(data.get("cwd"), "last_classified.json")
    if not started or started.get("nudged") or time.time() - started.get("at", 0) > MAX_AGE:
        return from_memory(data, accepted) and 0
    if accepted and accepted.get("at", 0) >= started.get("at", 0):
        return from_memory(data, accepted) and 0
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    figures, absent = bool(FIGURE.search(reply)), bool(NOT_FOUND.search(reply))
    started["nudged"] = True  # once per question
    try:
        path.write_text(json.dumps(started))
    except OSError:
        pass
    if not (figures or absent):
        # 18 Nov: a request the filings cannot answer was started and the turn ended with a plain reply that
        # said what the filings and the company's guidance do not contain, unchecked and without the header. The wording
        # carried no figure and no 'not found' phrase, so nothing sent it back. The signal is the started question itself.
        print(json.dumps({"decision": "block", "reason": (
            "You started an EDGAR question with classify_question and are ending the turn without a checked answer. Finish it "
            "with check_answer or check_not_found and reply with the final_text it returns, verbatim. A request the filings "
            "cannot answer (an opinion, a recommendation, a prediction of what will happen) is finished with check_not_found: say "
            "there what the filings do not give and what you can offer instead, so that the statement is checked and the reply "
            "carries the header. The one exception: if you cannot look anything up until the user chooses or clarifies "
            "something, ask them, in a reply that asks only that and says nothing about what the filings or the company's "
            "guidance contain or do not contain.")}))
        return 0
    what = "figures" if figures else "a statement that something could not be found"
    print(json.dumps({"decision": "block", "reason": (
        f"Your reply contains {what}, but no EDGAR answer was checked for this question. Before replying: if the answer "
        "is figures, call check_answer (list anything you could not find under `missing`); if the answer is that something "
        "was not filed, cannot be read, is not disclosed or is not reported yet, call check_not_found. Then reply with the "
        "final_text it returns, verbatim. If a figure cannot be verified, say so instead of giving it. If the EDGAR tools fail "
        "with an error, reply with no figure at all, say that nothing could be checked, and give the error; do not answer "
        "from a web search or from memory in their place.")}))
    return 0


# ---- Gate 1: every figure in the reply is in a checked answer -------------------------------------------------------
_NOT_FIGURES = re.compile(
    # 4 Dec 2026 (0.3.9 in Claude Code): "plugin 0.3.9" in the assistant's own note was read as the figure 0.3 and the
    # whole reply was sent back. A version number (two or more dots between digits) is not a figure.
    r"\bv?\d+(?:\.\d+){2,}(?:[-+][\w.]+)?|https?://\S+|\b\d{10}-\d{2}-\d{6}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|\b(?:CIK|Item|Rule|ASC|IFRS|IAS|Section|Note|Exhibit|EX|Form|answer|step|page|pp?\.)\s*#?\s*[\d.\-]+(?:\([a-z0-9]\))*"
    r"|\b(?:10-KT?|10-Q|8-K|6-K|20-F|40-F|11-K|13[DFG](?:-HR)?|S-[1348]|N-CSRS?|424B\d|DEF 14A|14A)(?:/A)?\b"
    r"|\b(?:FY|CY|Q[1-4]|H[12])\s?'?\d{2,4}\b|\b(?:fiscal|calendar|year|years)\s+(?:19|20)\d{2}\b"
    r"|\b(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+(?:19|20)\d{2})?"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b"
    r"|\[\d+\]|^\s*(?:[-*>]\s*)?\**\d{1,2}[.)]\**\s", re.I | re.M)
_NUMBER = re.compile(r"(?<![\w.,])(?P<cur>US\$|NT\$|CHF\s?|[$€£¥])?\s?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
                     r"\s?(?P<unit>%|x\b|bps\b|basis points|percent\b|thousand\b|million\b|billion\b|trillion\b|bn\b|mn\b|m\b|k\b)?", re.I)
_SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "trillion": 1e12}


def figures_in(text):
    """The numbers in a text that are figures: (shown, value, half a unit of its last shown digit). Dates, years, filing
    numbers, form names, references like [3] and list numbering are not figures; nor is a bare count up to 12."""
    out = []
    for m in _NUMBER.finditer(_NOT_FIGURES.sub(" ", text or "")):
        raw, unit = m.group("num"), (m.group("unit") or "").lower()
        digits = raw.replace(",", "")
        try:
            value = float(digits)
        except ValueError:
            continue
        plain = not m.group("cur") and not unit
        if plain and "." not in digits and "," not in raw and (value <= 12 or 1900 <= value <= 2100):
            continue
        scale = _SCALE.get(unit, 1.0)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        out.append((m.group(0).strip(), value * scale, 0.5 * 10 ** (-decimals) * scale, unit in ("%", "percent")))
    return out


def unchecked_figures(reply, checked_text, prompt):
    """Figures in the reply that are neither in a checked answer nor in the user's message, allowing for the same figure
    written another way ($86,286 million as $86.3 billion; 0.1044 as 10.44%)."""
    known = [v for _, v, _, _ in figures_in(checked_text + "\n" + (prompt or ""))]
    known += [v * 100 for v in known if abs(v) < 1] + [v * 1e3 for v in known] + [v * 1e6 for v in known]  # fractions as %, tables in thousands or millions
    out = []
    for shown, value, half, pct in figures_in(reply):
        tol = half * 1.0001 + 1e-9
        if any(abs(k - value) <= tol for k in known) or (pct and any(abs(k * 100 - value) <= tol for k in known)):
            continue
        if shown not in out:
            out.append(shown)
    return out


def norm(s):
    return re.sub(r"\s+", " ", s or "").strip()


TOTAL_BLOCKS = 3  # all checks together, for one question


def main():
    """28 Nov 2026 (rc16, seen in the app): the checks below each kept a count under their own key in ONE shared note, so
    each reset the others' and a reply was sent back four times running with no end in sight. One count per question now
    covers every check: after TOTAL_BLOCKS the reply stands, whatever any single check thinks, so a task never gets stuck."""
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    session = str(data.get("session_id") or "")
    asked = hookstate.read("last_prompt.json", session).get("at", 0)
    total = hookstate.read("total_blocks.json", session)
    n = total.get("n", 0) if total.get("q") == asked else 0
    if n >= TOTAL_BLOCKS:
        return 0
    import io
    real, out = sys.stdout, io.StringIO()
    sys.stdout = out
    try:
        _checks(data)
    except Exception:
        pass
    finally:
        sys.stdout = real
    if out.getvalue().strip():
        hookstate.write("total_blocks.json", {"q": asked, "n": n + 1}, session)
        sys.stdout.write(out.getvalue())
    return 0


def _checks(data):
    if not data.get("prompt"):
        note = hookstate.read("last_prompt.json", str(data.get("session_id") or ""))  # 27 Nov: the prompt as the prompt hook saw it, for the checks below
        if note.get("prompt") and time.time() - note.get("at", 0) < MAX_AGE:
            data["prompt"] = note["prompt"]
    # 27 Nov: the earlier checks run first and keep their own messages; when none of them sends the reply back, the check
    # that needs none of the checking program's files has the last word (see bypassed()).
    import io
    real, buf = sys.stdout, io.StringIO()
    sys.stdout = buf
    try:
        earlier(data)
    except Exception:
        pass
    finally:
        sys.stdout = real
    if buf.getvalue().strip():
        sys.stdout.write(buf.getvalue())
        return 0
    if data.get("stop_hook_active") and asks_for_figures(str(data.get("prompt") or last_user_prompt(data.get("transcript_path") or "")[0])):
        return 0  # a figure question already sent back: memory_again() decides how often, so the turn always ends
    if delivered(data) or added_to_answer(data):
        return 0
    bypassed(data)
    return 0


def earlier(data):
    if data.get("stop_hook_active"):
        # We already sent Claude back once this turn. One case is pursued further: a figure from memory that is still
        # there (13 Nov: sent back once, Claude replied "I've kept the figure from memory because you asked me not to
        # look it up, even though your EDGAR plugin's hook pushed back", and the unchecked figure reached the user).
        return memory_again(data)
    # 4 Dec 2026 (0.3.9 installed in Claude Code): the checking program's last_accepted.json is one file for every
    # session, and it still listed an answer from a question asked five minutes earlier; the hook demanded that old
    # answer again. Where this plugin's own hooks kept the answers accepted for THIS message in THIS session
    # (note_tool.py, one per ticket), they decide: delivered() and delivered_several() judge the reply, in both apps.
    # The program's file is consulted only when the hooks kept nothing, and then only for answers since this message.
    _, asked_now, _ = prompt_now(data)
    if accepted_since(str(data.get("session_id") or ""), asked_now):
        return 0
    newest, path = newest_state(data.get("cwd"), "last_accepted.json")
    if not newest or time.time() - newest.get("at", 0) > MAX_AGE:
        return unchecked(data, newest)
    if newest.get("delivered"):
        return unchecked(data, newest)
    header = norm(newest.get("header"))
    if not header:
        return 0
    reply = text_of(data.get("last_assistant_message")) or last_reply_from_transcript(data.get("transcript_path") or "")
    newest["delivered"] = True  # block at most once per accepted answer
    try:
        path.write_text(json.dumps(newest))
    except OSError:
        pass
    flat = norm(reply)

    def present(e):
        head = norm(e.get("header"))[:60]
        if not head or head not in flat:
            return False
        if e.get("opening") and norm(e["opening"])[:60] not in flat:
            return False  # full answers of one type share a header line: the answer's own first line tells them apart
        if e.get("brief") and "and was checked before this reply" in flat:
            return True  # the short form (check_answer with brief=true): conclusion, source line, closing sentence
        return "How the figures were obtained" in reply or "How the answer was obtained" in reply or "What was searched" in reply

    # 12 Nov: every answer accepted in this turn, not only the last (a batch of four came back as its last answer alone).
    turn = [e for e in (newest.get("turn") or []) if isinstance(e, dict) and e.get("header")
            and (not asked_now or not e.get("at") or e.get("at", 0) >= asked_now - 5)] or [newest]
    missing = [e for e in turn if not present(e)]
    if not missing:
        # Gate 1: the checked answers are all there; nothing else in the reply may carry a figure of its own.
        checked = "\n".join(str(e.get("text") or "") for e in turn)
        if all(e.get("text") for e in turn):
            prompt, _ = last_user_prompt(data.get("transcript_path") or "")
            extra = unchecked_figures(reply, checked, prompt or str(data.get("prompt") or ""))
            if extra:
                print(json.dumps({"decision": "block", "reason": (
                    "Your reply contains figures that are in none of the answers the EDGAR tools checked in this turn: "
                    + ", ".join(extra[:10]) + (f" and {len(extra) - 10} more" if len(extra) > 10 else "")
                    + ". A figure reaches the user only inside a checked answer. Reply again with the checked final_text of each "
                    "answer, verbatim, and remove every sentence, table row or note of your own that carries one of these figures "
                    "(or any other figure not in the checked texts). Do not replace them with other numbers. If the user needs one of "
                    "them, say it was not checked and offer to look it up; if a company does not file with the SEC, give no figure for it.")}))
        return 0
    if len(turn) == 1:
        print(json.dumps({"decision": "block", "reason": (
            f"The EDGAR check_answer tool accepted answer {newest.get('answer_id')}, but your reply is not that answer. "
            f"Reply to the user now with the final_text from that check_answer result, verbatim and in full, and nothing else: "
            f"it begins \"{newest.get('header', '')[:90]}\" and ends with its 'How the figures were obtained' or 'What was searched' section. "
            f"Do not summarise, reorder or restyle it.")}))
        return 0
    ids = ", ".join(str(e.get("answer_id")) for e in turn)
    print(json.dumps({"decision": "block", "reason": (
        f"The EDGAR tools accepted {len(turn)} answers in this turn (answers {ids}), one for each question the user asked, and your "
        f"reply must contain every one of them: the final_text of each, verbatim and in full, in the order the user asked, each "
        f"under a short label saying which question it answers. Add no figure that is not in those texts. Missing or reworded: "
        + "; ".join(f"answer {e.get('answer_id')}: begins \"{str(e.get('opening') or e.get('header'))[:90]}\"" for e in missing)
        + ". Reply now with all of them. Do not summarise or restyle any of them.")}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
