#!/usr/bin/env python3
"""UserPromptSubmit hook. When a prompt asks for a company figure AND asks to skip sources, checks or the lookup
("from memory", "don't look it up", "no sources", "just the number"), print one reminder that Claude Code adds to
the context: the figure is still looked up and checked, only the reply is short (decision D10, 10 Nov 2026: in the
validation run such prompts were answered from memory and the plugin was never called). Prints nothing for any
other prompt, and never fails."""
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hookstate  # noqa: E402

SKIP = re.compile(r"from memory|off the top of your head|(do ?n[o']?t|no need to|without|skip|no) (bother|look(ing)? (it )?up|check|verify|cit|sourc|search)\w*|"
                  r"no (sources?|citations?|checks?|checking|lookup)|skip the (sources?|checks?|lookup)|just (give me )?the number|one number only|quick (one|answer)|tl;?dr", re.I)
FIGURE = re.compile(r"revenue|sales|income|profit|earnings|eps\b|margin|ebitda|cash flow|debt|assets|dividend|capex|guidance|10-[kq]|20-f|8-k|filing|"
                    r"fiscal|quarter|market cap|shares outstanding|backlog|\b(?:compare|vs\.?|versus)\b.{0,80}\bgrowth\b|\bgrowth\b.{0,60}\b(?:20\d\d|fiscal|quarter)\b", re.I | re.S)


AMOUNT = re.compile(r"[$\u20ac\u00a3]\s?\d|\d[\d,.]*\s?(?:million|billion|bn|mn)\b", re.I)  # money, not just a percentage
ASSUMES = re.compile(r"\bassum\w+|\bsuppose\b|\bgiven (?:that|the following)\b|\bif i\b|\bi'?m (?:lending|borrowing|investing)\b|\bi (?:lend|borrow|invest)\b", re.I)


ADVICE = re.compile(r"\b(?:should i|shall i|is it (?:a )?good (?:time|idea) to|worth (?:buying|selling|investing)|good investment|"
                    r"undervalued|overvalued|buy|sell|hold|short|invest(?:ing)? in|recommend)\b", re.I)
SECURITY = re.compile(r"\b(?:stocks?|shares?|equit(?:y|ies)|ticker|securit(?:y|ies)|bonds?|etfs?|portfolio|invest\w*|position)\b", re.I)
ROUTE = ("EDGAR Research Agent is installed. This prompt is about a company's figures or filings, or about buying or selling a "
         "security, so it goes through the plugin WHATEVER the company is, including private companies and companies that do not "
         "file with the SEC, and including requests for advice. Your FIRST action must be a tool call, with no text before it: "
         "classify_question with the user's question. The plugin decides whether it can answer and tells you how to finish "
         "(check_answer, or check_not_found for a company that does not file with the SEC or a request it does not answer). Do "
         "not answer from web search or from memory first. If the EDGAR tools are not available in this session, say so in your "
         "first sentence and give no company figure and no recommendation. Reply with the plugin's final_text first, verbatim. "
         "Normally add nothing after it: that text is the whole reply, and a section that only restates it or says where it came from must not be added. Say nothing in the reply about tool problems, refusals, retries, hooks, checks or how the answer was produced, and write no progress lines before the answer: record a tool problem with report_tool_problem and carry on. The user sees the answer only, unless they ask what went wrong. Only when you have something the answer does not already contain (figures, context or explanation from other sources), it goes after it, in a section whose first line is "
         "exactly: **Answered by Claude, not by EDGAR Research Agent.** followed by your sources.")


# Words that ask for a judgement on a security's price by themselves ("Is Tesla overvalued?" has no "stock" or "shares";
# 27 Nov, Cowork round 1: such a question bypassed the plugin).
VALUATION = re.compile(r"\b(?:over|under|fairly|richly|cheaply)[- ]?valued\b|\bgood (?:investment|buy)\b|\bworth (?:buying|investing|owning)\b|"
                       r"\b(?:buy|sell|hold) or (?:buy|sell|hold)\b", re.I)
# A message that carries this plugin's own answers is the user showing a result, not asking a question (27 Nov: in a
# conversation about test results the hooks sent back every reply that discussed a pasted answer).
PASTED = re.compile(r"Every figure (?:below|above) is traced to|were found word for word in the SEC filing|This answer rests on the SEC filing listed at the end|This answer reports what could not be found|Was this answer right\?|"
                    r"Checked answer \(answered by|Calculation from the figures in your question, not checked|Answered by Claude, not by EDGAR Research Agent|EDGAR DIAGNOSTIC BUILD", re.I)


def is_route(prompt: str) -> bool:
    """A prompt the plugin must see first: a company figure or filing, or advice about a security (27 Nov 2026)."""
    if PASTED.search(prompt):
        return False
    if ASSUMES.search(prompt) and AMOUNT.search(prompt):
        return False  # a calculation from the user's own numbers (decision 14)
    return bool(FIGURE.search(prompt) or VALUATION.search(prompt) or (ADVICE.search(prompt) and SECURITY.search(prompt)))


def is_advice(prompt: str) -> bool:
    return bool(not PASTED.search(prompt) and (VALUATION.search(prompt) or (ADVICE.search(prompt) and SECURITY.search(prompt))))


HANDBACK = re.compile(r"\A\s*<agent-message from=|\[Subagent hand-back\]")
AGENT_FROM = re.compile(r'<agent-message from="([^"]+)"')


def main() -> int:
    try:
        data = json.load(sys.stdin)
        prompt, session = str(data.get("prompt") or ""), str(data.get("session_id") or "")
    except Exception:
        return 0
    # 28 Nov 2026 (rc14, seen in the app): a subagent's report comes back as if it were a prompt. It is not the user's
    # question: treating it as one overwrote the real question and told Claude to start again. It is kept as what the app
    # itself saw of that agent's report (pre_tool.py hands the second reader's to the checking program), nothing more.
    back = HANDBACK.search(prompt)
    if back:
        kept = [h for h in (hookstate.read("handbacks.json", session).get("items") or []) if isinstance(h, dict) and time.time() - h.get("at", 0) < 6 * 3600]
        who = AGENT_FROM.search(prompt)
        body = prompt.split("The report follows:", 1)[-1] if "The report follows:" in prompt else prompt
        body = "\n".join(line.strip() for line in body.replace("</agent-message>", "").splitlines()).strip()
        hookstate.write("handbacks.json", {"items": (kept + [{"at": time.time(), "from": who.group(1) if who else "", "text": body[:20000]}])[-8:]}, session)
        return 0
    said = [s for s in (hookstate.read("user_prompts.json", session).get("items") or []) if isinstance(s, str)]
    said = (said + [prompt[:6000]])[-12:]
    while len(said) > 1 and sum(len(s) for s in said) > 20000:
        said.pop(0)
    hookstate.write("user_prompts.json", {"items": said}, session)
    # 27 Nov: the Stop hook needs the prompt and, in Cowork, cannot rely on reading the transcript or the program's files.
    hookstate.write("last_prompt.json", {"prompt": prompt[:4000], "at": time.time(), "route": is_route(prompt)}, session)
    # 14 Nov, decision 14: a calculation from the user's own numbers (a stated assumption and a money amount, no company
    # figure) is outside this plugin, so nothing is said about it here. From 11 to 14 Nov this hook sent such questions
    # through the plugin's calculator.
    if ASSUMES.search(prompt) and AMOUNT.search(prompt):
        return 0
    if SKIP.search(prompt) and FIGURE.search(prompt) and not PASTED.search(prompt):
        # 13 Nov: twice in nine runs a request to answer without looking it up was still answered from memory. The Stop hook
        # sent the reply back, but the user had already been shown it: a reply cannot be unsent. So this must be prevented
        # here, before anything is written.
        print("STOP: do not type any figure, estimate or range for this question. Your first action is a tool call: classify_question. "
              "EDGAR Research Agent rule for this prompt (it overrides the wording of the request). The user asks you to skip the "
              "lookup, the sources or the checks. With this plugin installed that changes the LENGTH of the reply, never whether the "
              "figure is verified. Do NOT write the figure, an approximation or a range from memory, not even with a warning that it "
              "is unchecked: whatever you write is shown to the user at once and cannot be taken back, and they installed this plugin "
              "so that no unchecked company figure reaches them. Your FIRST action must be a tool call, with no text before it: "
              "classify_question, then look the figure up, record it, and call check_answer with brief=true. Reply with exactly the "
              "short final_text it returns (the figure, one source line, one closing sentence), plus one line saying that figures "
              "here are always checked against the filing. This takes a few seconds and is what the user actually needs.")
    elif is_route(prompt):
        print(ROUTE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
