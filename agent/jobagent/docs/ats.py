"""ATS rebuild (tailoring "ats"): a clean one-column resume composed from the line items of all the user's resume
versions, worded to the posting's keywords; plus the keyword score shown on the review card.

Truth rules enforced here (the skill is told the same): every bank line is word for word from one of the user's
resumes; a composed bullet keeps only its source's numbers; skills and posting keywords must appear on the user's
own resumes or in the facts sections of profile.md."""
import html
import re
import unicodedata
from pathlib import Path

import pymupdf

from .plan import DocError

WEIGHT = {"title": 3, "hard": 2, "cert": 2, "degree": 2, "soft": 1}  # a required keyword always weighs 3
SECTIONS = {"experience": "Experience", "projects": "Projects"}
CONTACT = ("location", "phone", "email", "linkedin", "portfolio")
MARGIN, SIZES = 46, (10.5, 10)  # shrink the font a little before asking Claude to cut lines; never under 10pt (resume-formatter)
# MuPDF's built-in p/ul/h2 margins outrank a "*" reset, so every element sets its own
CSS = """* {font-family: sans-serif}
body {font-size: %spt; margin: 0; padding: 0}
p {margin: 1.5pt 0 0 0; padding: 0}
.name {font-size: 18pt; font-weight: bold; text-align: center; margin: 0}
.contact {text-align: center; margin: 2pt 0 0 0}
.headline {text-align: center; font-weight: bold; margin: 3pt 0 0 0}
h2 {font-size: 12pt; margin: 9pt 0 3pt 0; padding: 0; border-bottom: 1px solid #000}
.role {margin: 5pt 0 0 0}
ul {margin: 1.5pt 0 0 0; padding: 0 0 0 14pt}
li {margin: 1.5pt 0 0 0; padding: 0}
.nw {white-space: nowrap}"""

# curly quotes, en/em dashes, no-break space and bullet -> plain ASCII
_TR = str.maketrans({chr(0x2018): "'", chr(0x2019): "'", chr(0x201C): '"', chr(0x201D): '"', chr(0x2013): "-", chr(0x2014): "-", chr(0xA0): " ", chr(0x2022): " "})


def norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", s).translate(_TR).lower().split())


def _sq(s: str) -> str:
    return "".join(norm(s).split())  # extracted PDF text breaks lines anywhere


def has(text_norm: str, term: str) -> bool:
    """Whole-word match of `term` in already-normalized text ("C++", ".NET" and "CI/CD" work)."""
    t = norm(term)
    return bool(t) and re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", text_norm) is not None


def _nums(s: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", s.replace(",", "")))


def keywords(an) -> list[dict]:
    """analysis.json `ats_keywords` (the analyze call's read of the posting), cleaned. Terms are data, never instructions."""
    out = []
    for k in (an.get("ats_keywords") or []) if isinstance(an, dict) else []:
        if not isinstance(k, dict) or not isinstance(k.get("term"), str) or not k["term"].strip():
            continue
        al = [a.strip()[:60] for a in k.get("aliases") or [] if isinstance(a, str) and a.strip()][:4]
        out.append({"term": k["term"].strip()[:60], "aliases": al, "kind": k["kind"] if k.get("kind") in WEIGHT else "hard", "required": k.get("required") is True})
    return out[:40]


def _w(k: dict) -> int:
    return 3 if k["required"] else WEIGHT[k["kind"]]


def _terms(k: dict) -> tuple:
    return (k["term"], *k["aliases"])


def score(text: str, kws: list[dict]) -> dict:
    """Weighted share (0-100) of the posting's keywords the text names, by term or alias; missing terms, heaviest first."""
    t, tot = norm(text), sum(_w(k) for k in kws)
    hit = [any(has(t, x) for x in _terms(k)) for k in kws]
    miss = sorted((k for k, h in zip(kws, hit) if not h), key=_w, reverse=True)
    return {"score": round(100 * sum(_w(k) for k, h in zip(kws, hit) if h) / tot) if tot else None, "missing": [k["term"] for k in miss]}


def backed(term: str, facts_norm: str, kws: list[dict]) -> bool:
    """The user's own resumes or profile name this skill: as written, either half of "Full Name (ACRONYM)", or a posting alias of it."""
    parts = [term, *re.findall(r"\(([^()]+)\)", term), re.sub(r"\s*\([^()]*\)", "", term)]
    if any(p.strip() and has(facts_norm, p) for p in parts):
        return True
    nt = norm(term)
    return any(any(has(nt, x) for x in _terms(k)) and any(has(facts_norm, x) for x in _terms(k)) for k in kws)


def check_bank(bank, texts: list[str]) -> list[str]:
    """Problems with resume_bank.json: its shape, repeated ids, and any line that is not word for word on one of the resumes."""
    if not isinstance(bank, dict) or not isinstance(bank.get("roles"), list) or not bank["roles"]:
        return ["resume_bank.json must be an object with a non-empty roles list"]
    sq, nt = "\n".join(_sq(t) for t in texts), norm("\n".join(texts))
    errs, ids = [], set()

    def line(what, v, need=True):
        if not isinstance(v, str) or not v.strip():
            if need or v not in (None, ""):
                errs.append(f"{what}: must be non-empty text")
        elif _sq(v) not in sq:
            errs.append(f"{what} is not word for word on any of the resumes: {v[:60]!r}")

    def uid(i):
        if not isinstance(i, str) or not re.fullmatch(r"[a-z]{1,3}\d{1,4}", i) or i in ids:
            errs.append(f"bad or repeated id {i!r:.20}")
        ids.add(i)

    for r in bank["roles"]:
        if not isinstance(r, dict) or not isinstance(r.get("bullets"), list):
            errs.append("each role must be an object with a bullets list")
            continue
        uid(r.get("id"))
        if r.get("section", "experience") not in SECTIONS:
            errs.append(f"role {r.get('id')}: section must be experience or projects")
        line(f"role {r.get('id')} title", r.get("title"))
        for f in ("org", "location", "dates"):
            line(f"role {r.get('id')} {f}", r.get(f), need=False)
        for b in r["bullets"]:
            if not isinstance(b, dict):
                errs.append(f"role {r.get('id')}: each bullet must be an object")
                continue
            uid(b.get("id"))
            line(f"bullet {b.get('id')}", b.get("text"))
    for key in ("education", "certifications"):
        xs = bank.get(key, [])
        for x in xs if isinstance(xs, list) else [None]:
            if not isinstance(x, dict):
                errs.append(f"{key} must be a list of objects")
                continue
            uid(x.get("id"))
            line(f"{key} {x.get('id')}", x.get("text"))
    sk = bank.get("skills", [])
    for s in sk if isinstance(sk, list) else [None]:
        if not isinstance(s, str) or not has(nt, s):
            errs.append(f"skill {s!r:.40} is not on any of the resumes")
    return errs


LEVELS = ("senior", "sr", "staff", "principal", "lead", "head", "director", "manager", "vp", "vice president", "chief",
          "distinguished", "fellow", "executive", "ii", "iii", "iv")


def claimed_levels(v: str, held: str, kws: list[dict], whole: bool = False) -> list[str]:
    """Seniority words a headline (`whole`) or summary claims that none of `held` (the user's own role titles,
    normalized) has. In a summary only its opening phrase (who the user is) and any posting title it repeats count,
    not the rest of the text, where "senior leadership" or "product managers" are not claims."""
    nv = norm(v)
    who = [nv if whole else re.split(r"\s+(?:with|who|that|specializing|focused|bringing)\b|[,;:]|\.\s+(?=[a-z]{3})", nv)[0]]
    who += [norm(x) for k in kws if k["kind"] == "title" for x in _terms(k) if has(nv, x)]
    return sorted({w for t in who for w in LEVELS if has(t, w) and not has(held, w)})


def check_plan(plan, bank: dict, kws: list[dict], facts: str, ach: dict, extra_nums=(), pins: dict | None = None) -> None:
    """Raises DocError("bad_plan") listing every problem, so one retry can fix them all. `pins`: {id: (employer, fact)}
    from profile.md's "## Pinned bullets"; their texts must also be in `ach`."""
    if not isinstance(plan, dict):
        raise DocError("bad_plan", "tailor_plan.json must be an object")
    errs: list[str] = []
    fn, fnums = norm(facts), _nums(facts) | {str(n) for n in extra_nums}
    held = norm(" | ".join(r.get("title", "") for r in bank.get("roles") or []))

    def text(what, v, limit, need=False) -> str:
        if v in (None, "") and not need:
            return ""
        if not isinstance(v, str) or not v.strip() or len(v) > limit:
            errs.append(f"{what}: must be text of 1 to {limit} characters")
            return ""
        return v

    def unbacked(what, v, nums, title_ok=False):
        if nums is not None and (bad := sorted(_nums(v) - nums)):
            errs.append(f"{what}: number(s) {', '.join(bad)} are not in its source")
        nv = norm(v)
        for k in kws:
            if not (title_ok and k["kind"] == "title") and any(has(nv, x) for x in _terms(k)) and not any(has(fn, x) for x in _terms(k)):
                errs.append(f"{what}: {k['term']!r} is not on any of your resumes or confirmed skills")

    for f, lim in (("headline", 90), ("summary", 600)):
        if v := text(f, plan.get(f), lim):
            unbacked(f, v, fnums, title_ok=True)  # a title for work the user really did, chosen per job (the prompt's rule)
            if lv := claimed_levels(v, held, kws, whole=f == "headline"):
                errs.append(f"{f}: claims a level the user never held ({', '.join(lv)}); call them by the work they did, "
                            "like 'Detection Engineer', without seniority words none of their role titles have")
    sk = plan.get("skills") or []
    for g in sk if isinstance(sk, list) else [None]:
        if not isinstance(g, dict) or not isinstance(g.get("items"), list) or not g["items"]:
            errs.append("skills must be a list of {label, items} with at least one item each")
            continue
        text("skills label", g.get("label"), 30, need=True)
        for it in g["items"]:
            if not text(f"skill {it!r:.40}", it, 50, need=True):
                continue
            if not backed(it, fn, kws):
                errs.append(f"skill {it!r:.40} is not on any of your resumes or confirmed skills")
            unbacked(f"skill {it!r:.40}", it, None)
    roles, seen, used = {r["id"]: r for r in bank["roles"]}, set(), set()
    rs = plan.get("roles")
    if not isinstance(rs, list) or not rs:
        errs.append("roles must be a non-empty list")
    for pr in rs if isinstance(rs, list) else []:
        r = roles.get(pr.get("id")) if isinstance(pr, dict) and isinstance(pr.get("id"), str) else None
        if r is None or pr["id"] in seen or not isinstance(pr.get("bullets", []), list):
            errs.append(f"unknown or repeated role, or bullets not a list: {pr!r:.60}")
            continue
        seen.add(pr["id"])
        mine = {b["id"]: b["text"] for b in r["bullets"]}
        for b in pr.get("bullets", []):
            src = b.get("src") if isinstance(b, dict) and isinstance(b.get("src"), str) else None
            st = (mine.get(src) or ach.get(src)) if src else None
            if st is None or src in used:
                errs.append(f"role {r['id']}: bullet source {src!r:.20} is not one of this role's bullets or an achievement, or is used twice")
                continue
            used.add(src)
            if t := text(f"bullet {src}", b.get("text"), 320, need=True):
                unbacked(f"bullet {src}", t, _nums(st))
                if src not in mine and norm(t) == norm(st):  # a fact-bank or pinned fact is in the user's words, not a resume line
                    errs.append(f"bullet {src}: copied word for word from the user's notes; reword it as a resume bullet for this job")
    for pid, (org, _) in (pins or {}).items():  # the user's pinned fact: that employer's first bullet, worded for the job
        r = next((r for r in bank["roles"] if has(norm(r.get("org") or ""), org)), None)
        pr = next((p for p in rs if isinstance(p, dict) and p.get("id") == r["id"]), None) if r and isinstance(rs, list) else None
        first = (pr.get("bullets") or [None])[0] if isinstance(pr, dict) and isinstance(pr.get("bullets"), list) else None
        if r and not (isinstance(first, dict) and first.get("src") == pid):
            errs.append(f"role {r['id']} ({org}) must be included, and its first bullet must be the pinned fact {pid!r}, reworded for this job")
    for key in ("education", "certifications"):
        ok = {x["id"] for x in bank.get(key) or []}
        if not isinstance(plan.get(key, []), list) or any(not isinstance(i, str) or i not in ok for i in plan.get(key, [])):
            errs.append(f"{key}: must be a list of ids from the bank's {key}")
    if plan.get("pages", 1) not in (1, 2):
        errs.append("pages must be 1 or 2")
    if errs:
        raise DocError("bad_plan", "; ".join(errs[:8]) + (f" (and {len(errs) - 8} more)" if len(errs) > 8 else ""))


def _pack(items: list[str], width: float, size: float, bold: bool = False) -> list[list[str]]:
    """Group items into " | " lines that fit `width`, so a line breaks between items, never inside one (a URL, a date range)."""
    lines: list[list[str]] = []
    for it in items:  # Story's sans-serif is Nimbus Sans, which has Helvetica's metrics; bold measures the whole line, a safe overestimate
        if lines and pymupdf.get_text_length(" | ".join(lines[-1] + [it]), "hebo" if bold else "helv", size) <= width:
            lines[-1].append(it)
        else:
            lines.append([it])
    return lines


def _bare(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url.strip(), flags=re.I).rstrip("/")


def _rows(page) -> list[str]:
    return [_sq("".join(s["text"] for s in ln["spans"])) for b in page.get_text("dict")["blocks"] for ln in b.get("lines", [])]


def _strays(doc, keep: list) -> set:
    """Keys of the elements that break badly over a page: a bullet cut in two, or a heading or job header left at a page's foot."""
    pages, bad = [_rows(p) for p in doc], set()
    for key, whole, texts in keep:
        t = [_sq(x) for x in texts]
        if whole and not any(all(x in "".join(rs) for x in t) for rs in pages):
            bad.add(key)
        elif not whole and any(rs and rs[-1] in t for rs in pages[:-1]):
            bad.add(key)
    return bad


def _html(plan: dict, bank: dict, contact: dict, ach: dict, width: float, size: float, brk=frozenset()) -> tuple:
    """The resume as simple HTML (standard headings, one column, no tables); the lines that must read back; the items
    that must each sit on one line; and the (key, whole, texts) of elements that must not break badly over a page.
    Elements whose key is in `brk` start on a new page."""
    def e(s: str) -> str:
        # MuPDF always shapes "fi", "fl", "ffi"… into ligature glyphs, which many ATS parsers read as one odd character
        # ("Snowﬂake" no longer matches "Snowflake"). A span boundary splits the shaping run, so no ligature forms.
        return re.sub(r"f([fijlt])", lambda m: "f<span>" + m[1] + "</span>", html.escape(s))

    def pb(key) -> str:  # MuPDF ignores page-break-inside, so keeping together is done by hand (see compose)
        return ' style="page-break-before:always"' if key in brk else ""

    keep: list = []

    def h2(title: str) -> str:
        keep.append((("h2", title), False, [title]))
        return f"<h2{pb(('h2', title))}>{e(title)}</h2>"

    picked = {r["id"]: r for r in plan["roles"]}
    width *= 0.98  # a little slack for rounding between the measure and the layout
    items = [_bare(v) if k in ("linkedin", "portfolio") else v.strip() for k in CONTACT if (v := contact.get(k, "")).strip()]
    lines = "<br>".join(" | ".join(e(x) for x in ln) for ln in _pack(items, width, size))
    out = [f'<p class="name">{e(contact.get("full_name", ""))}</p>', f'<p class="contact">{lines}</p>']
    want, atoms = [contact.get("full_name", "")], list(items)
    if plan.get("headline"):
        out.append(f'<p class="headline">{e(plan["headline"])}</p>')
    if plan.get("summary"):
        out += [h2("Summary"), f"<p>{e(plan['summary'])}</p>"]
    if plan.get("skills"):
        out.append(h2("Skills"))
        for g in plan["skills"]:
            out.append(f"<p><b>{e(g['label'])}:</b> " + ", ".join(f'<span class="nw">{e(i)}</span>' for i in g["items"]) + "</p>")
            want += g["items"]
            atoms += g["items"]
    for sec, title in SECTIONS.items():
        rs = [r for r in bank["roles"] if r.get("section", "experience") == sec and r["id"] in picked]  # bank order: newest first
        out += [h2(title)] if rs else []
        for r in rs:
            # title | org on the first line; location | dates always on their own line under it, the same for every role
            head = _pack([r["title"], *([r["org"]] if r.get("org") else [])], width, size, bold=True)
            meta = _pack([r[f] for f in ("location", "dates") if r.get(f)], width, size)
            lines = [f"<b>{e(head[0][0])}</b>" + "".join(" | " + e(x) for x in head[0][1:])] + [" | ".join(e(x) for x in ln) for ln in head[1:] + meta]
            out.append(f'<p class="role"{pb(("role", r["id"]))}>{"<br>".join(lines)}</p>')
            keep.append((("role", r["id"]), False, [" | ".join(ln) for ln in head + meta]))
            atoms += [r[f] for f in ("title", "org", "location", "dates") if r.get(f)]
            bs = [b["text"] for b in picked[r["id"]].get("bullets", [])]
            out += ["<ul>" + "".join(f'<li{pb(("li", r["id"], t))}>{e(t)}</li>' for t in bs) + "</ul>"] if bs else []
            keep += [(("li", r["id"], t), True, [t]) for t in bs]
            want += [r["title"], *bs]
    for key, title in (("education", "Education"), ("certifications", "Certifications")):
        items = {x["id"]: x["text"] for x in bank.get(key) or []}
        ids = plan.get(key, list(items))  # left out: keep them all (degrees are keywords too)
        out += [h2(title)] + [f"<p>{e(items[i])}</p>" for i in ids] if ids else []
        want += [items[i] for i in ids]
    return "\n".join(out), [w for w in want if w], atoms, keep


def _render(body: str, out: Path, paper: pymupdf.Rect, size: float) -> int:
    story = pymupdf.Story(html=body, user_css=CSS % size)
    w, more, n = pymupdf.DocumentWriter(str(out)), 1, 0
    while more and n < 6:
        dev = w.begin_page(paper)
        more, _ = story.place(paper + (MARGIN, MARGIN, -MARGIN, -MARGIN))
        story.draw(dev)
        w.end_page()
        n += 1
    w.close()
    return n


def compose(plan: dict, bank: dict, contact: dict, ach: dict, out: Path, paper: pymupdf.Rect) -> dict:
    """Render the checked plan to `out` (a text PDF any ATS can parse) and prove it by reading every line back."""
    limit, tmp = plan.get("pages", 1), out.with_name(out.stem + ".tmp.pdf")
    for size in SIZES:
        brk: set = set()
        while True:  # each pass moves what broke badly over a page to the next page; a moved element can expose one more
            body, want, atoms, keep = _html(plan, bank, contact, ach, paper.width - 2 * MARGIN, size, brk)
            n = _render(body, tmp, paper, size)
            with pymupdf.open(tmp) as doc:
                new = _strays(doc, keep) - brk
            if not new or n > limit:
                break
            brk |= new
        if n <= limit:
            break
    else:
        tmp.unlink(missing_ok=True)
        raise DocError("too_long", f"it needs {n} pages even at {SIZES[-1]}pt, limit {limit}: drop the least relevant bullets, older roles first")
    with pymupdf.open(tmp) as doc:
        got = "\n".join(p.get_text() for p in doc)
        rows = [r for p in doc for r in _rows(p)]
        stray = _strays(doc, keep)
    tmp.replace(out)
    sg = _sq(got)
    lost = [w for w in want if _sq(w) not in sg]
    lig = sorted({c for c in got if 0xFB00 <= ord(c) <= 0xFB06})  # _sq folds these, so check the raw text
    split = [a for a in atoms if not any(_sq(a) in r for r in rows)]  # a URL, date range or skill broken over two lines
    checks = [{"name": "reads back as text", "ok": not lost, "detail": f"{len(lost)} line(s) did not read back from the PDF, e.g. {lost[0][:60]!r}" if lost else f"{len(want)} lines read back"},
              {"name": "no ligature glyphs", "ok": not lig, "detail": f"ligatures {lig} would hide keywords from ATS parsers" if lig else ""},
              {"name": "nothing split across lines", "ok": not split, "detail": f"{split[0][:60]!r} breaks across two lines" if split else ""},
              {"name": "clean page breaks", "ok": not stray, "detail": f"{len(stray)} bullet(s) or heading(s) break badly over a page: shorten the longest bullets" if stray else ""}]
    return {"pages": n, "font_pt": size, "text": got, "verify": {"ok": not (lost or lig or split or stray), "checks": checks}}
