"""Find any EDGAR filer (company, fund, trust) and describe it.

`ticker_to_cik` only knows operating companies listed in the SEC's ticker
file. Closed-end funds, ETFs and many trusts are missing from it, so this
module adds a second route: EDGAR's own entity lookup, the one that powers the
"company name" box on the SEC's full-text search page. It knows every filer
and the tickers EDGAR has on record for them.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import List, Optional
from urllib.parse import urlencode

from .client import EdgarClient, EdgarError
from .companies import TICKERS_URL, format_cik

LOOKUP_URL = "https://efts.sec.gov/LATEST/search-index"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"


COMPANY_SEARCH_URL = "https://www.sec.gov/cgi-bin/browse-edgar"


class EntityNotFoundError(EdgarError):
    """No filer matched the name or ticker."""


@dataclass(frozen=True)
class EntityMatch:
    cik: str  # 10 digits
    name: str
    tickers: List[str] = field(default_factory=list)
    matched_on: str = ""  # "ticker" or "name"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class EntityProfile:
    cik: str
    name: str
    tickers: List[str]
    exchanges: List[str]
    entity_type: str  # for example "operating", or an investment-company code
    sic: str
    sic_description: str
    fiscal_year_end: str  # "MM-DD" as EDGAR records it, or "". Self-reported: the month is
    # reliable, the day is not (one fund says "10-30" but reports to 31 October). Confirm
    # the exact date from a filing's period of report before using it in a calculation.
    state_of_incorporation: str
    former_names: List[dict]  # [{"name", "from", "to"}]

    def to_dict(self) -> dict:
        return asdict(self)


def resolve_entity(query: str, limit: int = 5, client: Optional[EdgarClient] = None) -> List[EntityMatch]:
    """Find filers by ticker or name. Best match first.

    A ticker match (exact, any case) comes first. Then EDGAR's entity lookup
    is asked for the text, which finds funds and trusts that the ticker file
    does not list, and names such as "Saba Capital".
    """
    text = (query or "").strip()
    if not text:
        raise ValueError("query is empty")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    client = client or EdgarClient()
    wanted = text.upper()
    matches: List[EntityMatch] = []
    seen = set()

    if re.fullmatch(r"[A-Z0-9.\-]{1,10}", wanted):
        for entry in client.get_json(TICKERS_URL).values():
            if str(entry.get("ticker", "")).upper() == wanted:
                cik = format_cik(entry["cik_str"])
                matches.append(EntityMatch(cik=cik, name=entry.get("title", ""), tickers=[wanted], matched_on="ticker"))
                seen.add(cik)
                break

    data = client.get_json(LOOKUP_URL + "?" + urlencode({"keysTyped": text}))
    for raw in data.get("hits", {}).get("hits", []):
        cik_raw = str(raw.get("_id", "")).strip()
        if not cik_raw.isdigit():
            continue
        cik = format_cik(cik_raw)
        source = raw.get("_source", {})
        tickers = _tickers(source.get("tickers"))
        name = _strip_parens(str(source.get("entity", "")))
        matched_on = "ticker" if wanted in tickers else "name"
        if cik in seen:
            continue
        seen.add(cik)
        matches.append(EntityMatch(cik=cik, name=name, tickers=tickers, matched_on=matched_on))

    matches.sort(key=lambda m: 0 if m.matched_on == "ticker" else 1)
    tickerish = bool(re.fullmatch(r"[A-Z0-9.\-]{1,6}", wanted))
    # 28 Nov 2026, Cowork: "Apple" came back with Apple Hospitality REIT first, and only the assistant's own attention
    # stopped a checked answer about the wrong company. Root cause: name matches were returned in the order the SEC's
    # lookup gave them. When no ticker matches, a listed company whose name IS the words asked for ("Apple Inc." for
    # "Apple") now comes first, ahead of names that merely contain them.
    want_name = _bare(text)
    if len(want_name) >= 3 and not any(m.matched_on == "ticker" for m in matches):
        # 28 Nov 2026 (rc14, the real EDGAR): "Target" returned Silicon Laboratories first and Target Corp third, because a
        # short name was tried as a former ticker and those hits were put in front. Order now: a listed company whose
        # name IS the words asked for ("Target Corp" for "Target"), then listed companies whose name BEGINS with them
        # ("Costco Wholesale" for "Costco"), in the SEC's own order (largest first); only then anything else.
        exact, begins = [], []
        for entry in client.get_json(TICKERS_URL).values():
            title = _bare(str(entry.get("title", "")))
            if title == want_name or title.startswith(want_name + " "):
                cik = format_cik(entry["cik_str"])
                if cik in {m.cik for m in exact + begins}:
                    continue
                (exact if title == want_name else begins).append(EntityMatch(
                    cik=cik, name=entry.get("title", ""), tickers=[str(entry.get("ticker", "")).upper()], matched_on="name (ticker file)"))
        listed = exact + begins[:5]
        if listed:
            listed_ciks = {m.cik for m in listed}
            matches = listed + [m for m in matches if m.cik not in listed_ciks]
            tickerish = False  # the words are a listed company's name: do not go looking for them as a former ticker
    if matches and len(want_name) >= 3 and not any(m.matched_on == "ticker" or _bare(m.name) == want_name for m in matches):
        # rc20, in the app: "Square Inc" returned five companies with "Square" in their names and not Block, Inc., which
        # filed under that name until 2021. When no company carries exactly the words asked for, the SEC's company
        # search is asked for one that does or did, and it goes first.
        named = _company_search_matches(text, client, limit, exact_only=True)
        named_ciks = {m.cik for m in named}
        matches = named + [m for m in matches if m.cik not in named_ciks]
    if not matches and not tickerish:
        matches = _name_matches_from_ticker_file(text, client, seen)  # "Victoria's Secret": the lookup chokes on punctuation
    if tickerish and not any(m.matched_on == "ticker" for m in matches):
        # No filer carries this ticker in the SEC's file (Victoria's Secret is listed there as VSXY, not its NYSE
        # symbol VSCO; Seagen's SGEN left when it was acquired). A name that merely starts with the letters
        # ("VScoop Inc." for VSCO) must not win: look for the symbol on cover pages first.
        former = _former_ticker_matches(wanted, client, limit)
        former_ciks = {m.cik for m in former}
        matches = former + [m for m in matches if m.cik not in former_ciks]
    if not matches:
        # 29 Nov 2026: "Lancaster Colony Corp", "NortonLifeLock Inc." and "Facebook Inc" found nothing, and the scope check
        # then refused them as companies that do not file with the SEC. The lookups above know only a company's CURRENT
        # name (they file today as Marzetti Co, Gen Digital and Meta Platforms). The SEC's company search also matches
        # former names, and says which company carries them now.
        matches = _company_search_matches(text, client, limit)
    if not matches:
        raise EntityNotFoundError(
            f"no EDGAR filer matches {query!r}"
            + (". Not a current ticker: the company may have been acquired, renamed or delisted; search by company name."
               if re.fullmatch(r"[A-Z0-9.\-]{1,6}", wanted) else ""))
    return matches[:limit]


def _parse_company_search(body: str) -> List[dict]:
    """[{cik, name, former: [names]}] from the SEC company search (output=atom). One match comes back as that company's
    page (company-info with conformed-name and formerly-names); several come back as one entry each."""
    import html
    from xml.etree import ElementTree as ET

    def local(el):
        return str(el.tag).rsplit("}", 1)[-1].lower()

    def text_of(el):
        return " ".join("".join(el.itertext()).split())

    def read(block, title=""):
        cik, name, former = "", "", []
        for el in block.iter():
            tag = local(el)
            if tag == "cik" and not cik:
                cik = re.sub(r"\D", "", text_of(el))
            elif tag == "conformed-name" and not name:
                name = text_of(el)
            elif tag == "formerly-names":
                kids = [text_of(k) for k in el.iter() if local(k) == "name" and text_of(k)]
                former += kids or re.findall(r"<name>(.*?)</name>", html.unescape("".join(el.itertext())), re.S)
        if not cik:
            m = re.search(r"cik=0*(\d{1,10})", "".join(block.itertext()))
            cik = m.group(1) if m else ""
        return {"cik": cik, "name": name or title, "former": [" ".join(f.split()) for f in former if f.strip()]}

    out = []
    try:
        feed = ET.fromstring(body.encode("utf-8") if isinstance(body, str) else body)
    except ET.ParseError:
        return out
    entries = [el for el in feed.iter() if local(el) == "entry"]
    listing = [e for e in entries if any(local(x) == "cik" for x in e.iter()) or "cik=" in "".join(e.itertext())]
    top = [el for el in feed if local(el) == "company-info"]
    if top:  # one company: its own page
        out.append(read(top[0]))
    else:
        for e in listing:
            title = next((text_of(x) for x in e if local(x) == "title"), "")
            row = read(e, title)
            if not row["former"]:  # the summary carries "formerly: X (filings through ...)"
                summary = html.unescape(next(("".join(x.itertext()) for x in e if local(x) == "summary"), ""))
                m = re.search(r"formerly:(.*)", summary, re.S)
                if m:
                    row["former"] = [" ".join(re.sub(r"\(filings through.*?\)\)?", "", part).split())
                                     for part in re.split(r"<br\s*/?>", m.group(1)) if re.sub(r"\(filings through.*", "", part).strip()]
            out.append(row)
    return [r for r in out if r["cik"] and r["name"]]


def _company_search_matches(text: str, client: EdgarClient, limit: int, exact_only: bool = False) -> List[EntityMatch]:
    """Filers whose current OR former name is the words asked for, from the SEC's company search. A former name is
    reported as one ("former name: Facebook Inc"), so the caller can say which company carries it now."""
    want = _bare(text)
    if len(want) < 3:
        return []
    # rc21, in the app: "Square Inc" did not find Block, Inc. The search returns the first 40 names beginning with the
    # word, and Block (matched through its former name) was not among them; limited to companies that file annual
    # reports it was. So: annual-report filers first (10-K, then 20-F), then everyone.
    rows, seen_ciks = [], set()
    for form in ("10-K", "20-F", ""):
        try:
            body = client.get_text(COMPANY_SEARCH_URL + "?" + urlencode(
                {"action": "getcompany", "company": want, **({"type": form} if form else {}), "owner": "include", "count": "40", "output": "atom"}), ttl=86400)
        except Exception:  # noqa: BLE001  (this search is a last resort: its failure must leave "not found", not an error)
            continue
        for row in _parse_company_search(body):
            if row["cik"] not in seen_ciks:
                seen_ciks.add(row["cik"])
                rows.append(row)
    exact, begins = [], []
    for row in rows:
        cik = format_cik(row["cik"])
        hit = None
        for label, names in (("name (company search)", [row["name"]]), ("former name", row["former"])):
            for n in names:
                b = _bare(n)
                if b == want:
                    hit = (0, label, n)
                elif b.startswith(want + " ") and hit is None:
                    hit = (1, label, n)
                if hit and hit[0] == 0:
                    break
            if hit and hit[0] == 0:
                break
        if not hit:
            continue
        matched_on = f"former name: {hit[2]}" if hit[1] == "former name" else hit[1]
        (exact if hit[0] == 0 else begins).append(EntityMatch(cik=cik, name=row["name"], tickers=[], matched_on=matched_on))
    return (exact if exact_only else exact + begins)[:limit]


_SUFFIXES = r"(?:inc|incorporated|corp|corporation|co|company|companies|ltd|limited|plc|llc|lp|l p|sa|s a|nv|n v|ag|se|holdings|holding|group|trust)"


def _simplify(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", name.lower().replace("&", " and ")).split(" inc")[0].strip()


def _bare(name: str) -> str:
    """A company's name as people say it: "TARGET CORP" -> "target", "COSTCO WHOLESALE CORP /NEW" -> "costco wholesale",
    "Apple Inc." -> "apple", "The Coca-Cola Company" -> "coca cola". State tags (/DE/, /NEW) and legal suffixes go."""
    s = re.sub(r"/[a-z]{2,4}/?\s*$", " ", name.lower().strip())
    s = re.sub(r"[^a-z0-9 ]+", " ", s.replace("&", " and "))
    s = re.sub(r"^\s*the\s+", "", s)
    words = s.split()
    while len(words) > 1 and re.fullmatch(_SUFFIXES, words[-1]):
        words.pop()
    return " ".join(words)


def _name_matches_from_ticker_file(text: str, client: EdgarClient, seen: set) -> List[EntityMatch]:
    """Match a company name against the titles in the SEC ticker file, ignoring punctuation and
    suffixes, so "Victoria's Secret & Co." finds "Victoria's Secret & Co." / VSCO."""
    want = _simplify(text)
    if len(want) < 3:
        return []
    out = []
    for entry in client.get_json(TICKERS_URL).values():
        title = _simplify(str(entry.get("title", "")))
        if title == want or title.startswith(want + " ") or want.startswith(title + " ") or (len(want) >= 8 and want in title):
            cik = format_cik(entry["cik_str"])
            if cik in seen:
                continue
            seen.add(cik)
            out.append(EntityMatch(cik=cik, name=entry.get("title", ""), tickers=[str(entry.get("ticker", "")).upper()], matched_on="name (ticker file)"))
    return out[:5]


def _former_ticker_matches(ticker: str, client: EdgarClient, limit: int) -> List[EntityMatch]:
    """A ticker that is no longer in the SEC's list (Seagen's SGEN after the Pfizer deal) still
    appears on the cover pages of the company's own filings, which the full-text search finds.
    The filer that most of those documents belong to is the company; a near-miss name such as
    "Sage Therapeutics" for SGEN is never substituted (eval question 15, 30 Oct)."""
    from .search import search_filings  # local import: search imports companies, not entities
    try:
        results = search_filings(f'"{ticker}"', form_types=["10-K", "10-Q", "8-K", "20-F"], limit=40, client=client)
    except EdgarError:
        return []
    counts: dict = {}
    names: dict = {}
    for hit in results.hits:
        if not hit.cik:
            continue
        counts[hit.cik] = counts.get(hit.cik, 0) + 1
        names.setdefault(hit.cik, hit.company)
    ranked = sorted(counts, key=lambda c: -counts[c])
    out = []
    for cik in ranked[:limit]:
        if counts[cik] < 2 and len(ranked) > 1:
            continue  # a stray mention of the symbol in someone else's filing
        out.append(EntityMatch(cik=format_cik(cik), name=names[cik], tickers=[],
                               matched_on=f"former ticker {ticker} on {counts[cik]} of its filings (full-text search); confirm the name"))
    return out


def get_entity_profile(cik, client: Optional[EdgarClient] = None) -> EntityProfile:
    """Describe a filer from its EDGAR submissions record: tickers, fiscal
    year end, former names and so on."""
    cik10 = format_cik(cik)
    client = client or EdgarClient()
    data = client.get_json(SUBMISSIONS_URL.format(cik=cik10))
    fye = str(data.get("fiscalYearEnd") or "").strip()
    return EntityProfile(
        cik=cik10,
        name=data.get("name", ""),
        tickers=[t for t in data.get("tickers", []) if t],
        exchanges=[e for e in data.get("exchanges", []) if e],
        entity_type=str(data.get("entityType") or ""),
        sic=str(data.get("sic") or ""),
        sic_description=data.get("sicDescription", "") or "",
        fiscal_year_end=f"{fye[:2]}-{fye[2:]}" if len(fye) == 4 and fye.isdigit() else "",
        state_of_incorporation=data.get("stateOfIncorporation", "") or "",
        former_names=[
            {"name": f.get("name", ""), "from": (f.get("from") or "")[:10], "to": (f.get("to") or "")[:10]}
            for f in data.get("formerNames", []) or []
        ],
    )


def _tickers(value) -> List[str]:
    if not value:
        return []
    if isinstance(value, list):
        items = value
    else:
        items = re.split(r"[,\s]+", str(value))
    return [t.strip().upper() for t in items if t and t.strip()]


def _strip_parens(name: str) -> str:
    """'Saba Capital Income & Opportunities Fund (BRW)' -> without the ticker."""
    return re.sub(r"\s*\([A-Z0-9.,\- ]{1,30}\)\s*$", "", name).strip()
