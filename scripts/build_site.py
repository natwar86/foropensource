#!/usr/bin/env python3
"""Build the static site from data/offers/ into _site/.

Pages:
  /                       directory of all offers + client-side repo matcher
  /company/<slug>/        one page per company (SEO: "{company} open source")
  /category/<slug>/       one page per category
  /sponsors/              league table from data/exports/company-sponsorships.csv
Companies whose offers are all discontinued get a "graveyard" page with
alternatives instead of a directory entry.

Plus offers.json, offers.csv, rules.json (for the matcher), llms.txt,
llms-full.txt, sitemap.xml, robots.txt, 404.html, and og.png (copied
from assets/).
"""

import csv
import html
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent
OFFERS_DIR = ROOT / "data" / "offers"
RULES_PATH = ROOT / "matching" / "rules.yaml"
SPONSORSHIPS_CSV = ROOT / "data" / "exports" / "company-sponsorships.csv"
PROJECTS_CSV = ROOT / "data" / "exports" / "sponsored-projects.csv"
OUT_DIR = ROOT / "_site"
BADGES_DIR = ROOT / "assets" / "badges"

REPO_URL = "https://github.com/natwar86/foropensource"
SITE_URL = "https://foropensource.com"
GA_MEASUREMENT_ID = "G-WL62869LEP"

CATEGORY_LABELS = {
    "ci-cd": "CI/CD",
    "ide-tools": "IDEs and dev tools",
    "ai-ml": "AI and ML",
    "cdn": "CDN",
    "error-tracking": "error tracking",
    "project-management": "project management",
    "licensing-compliance": "license compliance",
    "other": "more tools",
}

# Extra search-only vocabulary per category: what people type vs. what the
# slug/label says. Folded into each row's data-search blob at build time.
CATEGORY_SYNONYMS = {
    "ci-cd": "continuous integration delivery build pipeline runners actions",
    "ide-tools": "editor ide license development",
    "ai-ml": "llm gpt machine learning model inference copilot code review",
    "cdn": "content delivery bandwidth edge",
    "error-tracking": "crash reporting exceptions",
    "monitoring": "apm observability uptime metrics logs alerting",
    "testing": "qa test browser e2e visual regression coverage",
    "security": "vulnerability scanning sast dependency audit pentest sbom",
    "hosting": "deploy cloud server vps paas compute credits",
    "documentation": "docs wiki knowledge base",
    "database": "postgres mysql sql data store",
    "storage": "object s3 backup files",
    "project-management": "issues kanban tracker boards",
    "email": "smtp newsletter transactional mail",
    "communication": "chat slack video meetings",
    "analytics": "stats metrics tracking web",
    "design": "figma icons ui ux",
    "auth": "authentication login sso identity",
    "networking": "vpn tunnel dns",
    "licensing-compliance": "sbom licenses legal audit",
}


def esc(value) -> str:
    return html.escape(str(value), quote=True)


_EM_DASH = re.compile(r"\s*(?:—|&mdash;|&#8212;|&#x2014;)\s*")


def no_em_dash(s):
    """Replace em dashes (literal or HTML entity) with commas, and tidy up.

    Applied to rendered pages and to offer text at load time, so em dashes
    never surface on the site — including in the client-side matcher output,
    whose JS string literals are part of the page and get converted too.
    """
    if not isinstance(s, str):
        return s
    if not any(t in s for t in ("—", "&mdash;", "&#8212;", "&#x2014;")):
        return s
    s = _EM_DASH.sub(", ", s)
    s = re.sub(r"([.!?;:])\s*,\s*", r"\1 ", s)  # sentence punctuation then comma
    s = re.sub(r"\s+,", ",", s)                 # no space before a comma
    s = re.sub(r",\s*,", ", ", s)               # collapse doubled commas
    return s


def normalize_doc(doc: dict) -> dict:
    """Strip em dashes from a loaded offer doc's text fields (in place)."""
    if isinstance(doc.get("company"), str):
        doc["company"] = no_em_dash(doc["company"])
    for o in doc.get("offers") or []:
        for k in ("product", "what_you_get", "how_to_apply"):
            if isinstance(o.get(k), str):
                o[k] = no_em_dash(o[k])
        elig = o.get("eligibility") or {}
        if isinstance(elig.get("notes"), str):
            elig["notes"] = no_em_dash(elig["notes"])
        if isinstance(o.get("verify_anchor"), list):
            o["verify_anchor"] = [no_em_dash(x) if isinstance(x, str) else x
                                  for x in o["verify_anchor"]]
    return doc


# Google truncates SERP titles around 60 chars and snippets around 155-160.
# Lengths are measured on the raw text, which is what Google renders — the
# HTML-escaped form is longer (an apostrophe becomes &#x27;) but that is not
# what gets counted.
TITLE_LIMIT = 60
DESC_LIMIT = 158


def short_name(company: str) -> str:
    """Drop a trailing parenthetical: titles want the brand, not the gloss.

    "Qlty Software (Code Climate)" -> "Qlty Software"
    """
    return re.sub(r"\s*\([^)]*\)\s*$", "", company).strip() or company


def possessive(name: str) -> str:
    """"Azure Pipelines'" not "Azure Pipelines's"."""
    return f"{name}'" if name.rstrip().endswith(("s", "S")) else f"{name}'s"


def fit_title(*candidates: str) -> str:
    """First candidate that fits the SERP width; else trim the last one.

    Callers pass richest-first, so a short brand keeps the full phrasing and a
    long one degrades to the bare keyword rather than being cut mid-word.
    """
    candidates = [no_em_dash(c) for c in candidates]
    for candidate in candidates:
        if len(candidate) <= TITLE_LIMIT:
            return candidate
    return clamp(candidates[-1], TITLE_LIMIT)


def clamp(text: str, limit: int) -> str:
    """Trim to a word boundary; SERP truncation cuts mid-word and looks broken."""
    text = no_em_dash(" ".join(str(text).split()))
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:—-") + "…"


def cat_label(slug: str) -> str:
    return CATEGORY_LABELS.get(slug, slug.replace("-", " "))


def n_companies(n: int) -> str:
    return f"{n} company" if n == 1 else f"{n} companies"


def eligibility_line(elig: dict) -> str:
    bits = []
    applies_to = elig.get("applies_to")
    if applies_to:
        bits.append(f"for the {applies_to}" if applies_to != "contributors" else "for contributors")
    if elig.get("osi_license_required"):
        bits.append("OSI license required")
    if elig.get("non_commercial_only"):
        bits.append("non-commercial only")
    if elig.get("public_repo_required"):
        bits.append("public repo required")
    age = elig.get("min_project_age_months")
    if age:
        bits.append(f"project at least {age} months old")
    notes = elig.get("notes")
    if notes:
        bits.append(notes)
    return "; ".join(bits)


STALE_DAYS = 45  # an active offer not re-verified in this many days shows "stale"


def _domain_path(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url or "").rstrip("/")


REF_VALUE = "foropensource.com"
# Our own destinations: tagging them tells us nothing we don't already know.
NO_REF_HOSTS = {"foropensource.com", "www.foropensource.com"}


def ref_url(url: str) -> str:
    """Tag an outbound link with ?ref=foropensource.com.

    Companies read `ref` in their own analytics, so every click we send them
    is attributable. Skips our own site and our own repo, keeps an existing
    `ref` if the offer URL already carries one, and preserves the fragment.
    """
    if not (url or "").startswith(("http://", "https://")):
        return url
    if url.startswith(REPO_URL):
        return url
    parts = urlsplit(url)
    if parts.netloc.lower().split(":")[0] in NO_REF_HOSTS:
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.lower() == "ref" for k, _ in query):
        return url
    query.append(("ref", REF_VALUE))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def offer_status(offer: dict) -> str:
    st = (offer.get("status") or "active").lower()
    if st == "discontinued":
        return "discontinued"
    # The weekly verifier writes status: stale when a page stops matching.
    # ADR-0005 keeps a human between that and discontinued, so show the offer
    # as re-check due until someone confirms, however fresh its date is.
    if st == "stale":
        return "stale"
    lv = offer.get("last_verified")
    if lv:
        try:
            y, m, d = map(int, lv.split("-"))
            if (date.today() - date(y, m, d)).days > STALE_DAYS:
                return "stale"
        except Exception:
            pass
    return "active"


def doc_status(doc: dict) -> str:
    sts = [offer_status(o) for o in doc["offers"]]
    if any(s == "active" for s in sts):
        return "active"
    if any(s == "stale" for s in sts):
        return "stale"
    return "discontinued"


_FREE_RE = re.compile(
    r"\bfree\b|no[- ]cost|zero cost|\$0\b|complimentary|100% off|at no charge|full access",
    re.I)


def badge_variant(doc: dict) -> str:
    """Pick the badge wording (a file in assets/badges/) from the offer data.

    The badge must not overstate the offer: credits and discounts get their
    own wording, and a company with no live offer gets a plain "listed" mark.
    """
    def kind(o: dict) -> str:
        text = f"{o.get('product', '')} {o.get('what_you_get', '')}"
        if _FREE_RE.search(text):
            elig = o.get("eligibility") or {}
            return "maintainers" if elig.get("applies_to") == "maintainer" else "free"
        return "credits" if re.search(r"credit", text, re.I) else "discount"

    kinds = {kind(o) for o in doc["offers"] if offer_status(o) != "discontinued"}
    for k in ("free", "maintainers", "credits", "discount"):
        if k in kinds:
            return k
    return "listed"


def badge_box(doc: dict) -> str:
    """Badge preview and embed code for the vendor, on its company page."""
    slug, company = doc["slug"], doc["company"]
    page_url = f"{SITE_URL}/company/{slug}/"
    alt = {"free": "Free for open source", "maintainers": "Free for OSS maintainers",
           "credits": "Credits for open source", "discount": "Open source discount",
           }.get(badge_variant(doc), "Listed on foropensource") + " - verified by foropensource.com"
    html_code = (f'<a href="{page_url}"><img src="{SITE_URL}/badge/{slug}.svg" '
                 f'alt="{alt}" height="44"></a>')
    md_code = f"[![{alt}]({SITE_URL}/badge/{slug}-small.svg)]({page_url})"
    return f"""<details class="badge-box">
<summary>Work at {esc(short_name(company))}? Add the badge to your open source page</summary>
<p>Show maintainers that your offer is listed and verified. The badge follows the
page's light or dark theme and links back to this record.</p>
<div class="badge-prev"><img src="/badge/{esc(slug)}.svg" alt="{alt}" height="44">
<img src="/badge/{esc(slug)}-small.svg" alt="{alt}" height="20"></div>
<div class="k">Website (HTML)</div><pre>{esc(html_code)}</pre>
<div class="k">README (Markdown)</div><pre>{esc(md_code)}</pre>
</details>"""


def requirement_tokens(elig: dict) -> list[str]:
    """Structured eligibility fields -> short requirement labels (repo-checkable)."""
    out = []
    if elig.get("osi_license_required"):
        out.append("OSI-approved license")
    m = elig.get("min_project_age_months")
    if m:
        out.append(f"project ≥ {m * 30} days" if m < 2 else f"project ≥ {m} months")
    if elig.get("active_development_required"):
        out.append("actively developed")
    if elig.get("public_repo_required"):
        out.append("public repository")
    if elig.get("non_commercial_only"):
        out.append("non-commercial / non-profit")
    return out


def applies_pair(elig: dict) -> tuple[str, str]:
    a = (elig.get("applies_to") or "").lower()
    return {
        "project": ("the project", "not individual maintainers"),
        "maintainer": ("an individual maintainer", ""),
        "contributors": ("contributors", ""),
        "both": ("project or maintainer", ""),
    }.get(a, (a or "—", ""))


def summarize(text: str, n: int = 104) -> str:
    text = " ".join((text or "").split())
    first = text.split(". ")[0]
    if len(first) > n:
        first = first[:n].rsplit(" ", 1)[0] + "…"
    elif len(first) < len(text) and not first.endswith("…"):
        first += "…"
    return first


def render_spec(offer: dict, discontinued: bool = False) -> str:
    """The standardized field grid for one offer — same fields, same order."""
    elig = offer.get("eligibility") or {}
    dp = _domain_path(offer.get("offer_url", ""))
    anchor = ""
    va = offer.get("verify_anchor")
    if va:
        anchor = f' &mdash; matched anchor <span class="anchor">&ldquo;{esc(va[0])}&rdquo;</span>'
    rows: list[tuple[str, str]] = []
    if discontinued:
        rows.append(("What it was", f'<div class="v prose">{esc(offer.get("what_you_get", ""))}</div>'))
        rows.append(("How to apply", f'<div class="v">{esc(offer.get("how_to_apply", ""))}</div>'))
        rows.append(("Provenance", f'<div class="v"><span class="prov">Checked '
                     f'<b>{esc(offer.get("last_verified", ""))}</b>: program page gone or offer '
                     f'withdrawn. Retained for the record.</span></div>'))
    else:
        al, an = applies_pair(elig)
        toks = requirement_tokens(elig)
        if toks:
            chips = "".join(
                f'<span class="req"><i class="mk"></i><span class="req-t">{esc(t)}</span></span>'
                for t in toks
            )
            reqs = (f'<div class="reqs">{chips}</div>'
                    '<div class="reqs-note">run a repo match above to see which you meet &rarr;</div>')
        else:
            reqs = '<span class="req-none">no stated requirements</span>'
        applies = (f'<span class="applies">{esc(al)}'
                   + (f' <span class="b">&mdash; {esc(an)}</span>' if an else "") + "</span>")
        rows.append(("What you get", f'<div class="v prose">{esc(offer.get("what_you_get", ""))}</div>'))
        rows.append(("Applies to", f'<div class="v">{applies}</div>'))
        rows.append(("Requirements", f'<div class="v">{reqs}</div>'))
        rows.append(("How to apply", f'<div class="v">{esc(offer.get("how_to_apply", ""))}</div>'))
        rows.append(("Provenance", f'<div class="v"><span class="prov">Confirmed against '
                     f'<b>{esc(dp)}</b> on <b>{esc(offer.get("last_verified", ""))}</b>{anchor}.</span></div>'))
    body = "".join(f'<div class="r"><div class="k">{esc(k)}</div>{v}</div>' for k, v in rows)
    return f'<div class="spec">{body}</div>'


def _offer_blocks(doc: dict, discontinued: bool) -> str:
    multi = len(doc["offers"]) > 1
    out = []
    for i, off in enumerate(doc["offers"]):
        label = (f'<div class="offer-label">Offer {i + 1} &mdash; {esc(off.get("product", ""))}</div>'
                 if multi else "")
        out.append(label + render_spec(off, discontinued))
    return "".join(out)


def render_row(doc: dict, with_check: bool = True) -> str:
    """A compressed directory row that expands to the full datasheet in place."""
    off0 = doc["offers"][0]
    st = doc_status(doc)
    st = st if st in ("active", "stale") else "active"
    sc = {"active": "a", "stale": "s"}[st]
    cats = doc.get("categories") or []
    cat_tags = "".join(
        f'<a class="tag" href="/category/{esc(c)}/">{esc(cat_label(c))}</a>' for c in cats
    )
    blob = " ".join(
        [doc["company"], doc.get("fos_id", "")] + cats
        + [cat_label(c) for c in cats]
        + [CATEGORY_SYNONYMS.get(c, "") for c in cats]
        + [o.get("product", "") + " " + o.get("what_you_get", "") for o in doc["offers"]]
    ).lower()
    ver = max((o.get("last_verified", "") for o in doc["offers"]), default="")
    verword = "re-check due" if st == "stale" else "verified"
    url = off0.get("offer_url", "#")
    check_btn = ('<button class="check-one">&#9889; Check my repo against this</button>'
                 if with_check else '<a class="prog" href="/#check">Check your repo &rarr;</a>')
    footer = (
        f'<a class="prog primary" href="{esc(ref_url(url))}" target="_blank" rel="noopener nofollow" '
        f'data-track="offer_click" data-company="{esc(doc["company"])}" '
        f'data-product="{esc(off0.get("product", ""))}">Open program page &nearr;</a>'
        f'{check_btn}'
    )
    detail = f'<div class="detail">{_offer_blocks(doc, False)}<div class="rec-ft">{footer}</div></div>'
    return f'''<div class="rowwrap" data-slug="{esc(doc["slug"])}" data-cats="{esc(" ".join(cats))}" data-status="{st}" data-name="{esc(doc["company"].lower())}" data-search="{esc(blob)}">
  <div class="row" tabindex="0">
    <span class="ix">{esc(doc.get("fos_id", ""))}</span>
    <span class="co"><a class="name" href="/company/{esc(doc["slug"])}/">{esc(doc["company"])}</a><span class="rtags">{cat_tags}</span></span>
    <span class="sum">{esc(summarize(off0.get("what_you_get", "")))}</span>
    <span class="rstatus"><span class="status {sc}"><i class="dot {sc}"></i>{st.upper()}</span></span>
    <span class="rver">{esc(verword)} {esc(ver)}</span>
    <span class="chev">&rsaquo;</span>
  </div>
  {detail}
</div>'''


def render_record(doc: dict, discontinued: bool = False) -> str:
    """A single standalone record (for company / graveyard pages)."""
    company = doc["company"]
    cats = doc.get("categories") or []
    cat_tags = "".join(
        f'<a class="tag" href="/category/{esc(c)}/">{esc(cat_label(c))}</a>' for c in cats
    )
    ver = max((o.get("last_verified", "") for o in doc["offers"]), default="")
    n = len(doc["offers"])
    prod = doc["offers"][0].get("product", "")
    prodline = f'<div class="prod">{esc(prod)}</div>' if n == 1 else f'<div class="prod">{n} offers</div>'
    if discontinued:
        cls, sc, slabel = " obsolete", "d", "DISCONTINUED"
        verline = f'confirmed gone <b>{esc(ver)}</b>'
        banner = ('<div class="obs-banner"><b>In the graveyard.</b> Kept on the record so you '
                  'don&rsquo;t waste an application &mdash; the dedicated program is gone.</div>')
        name_html = esc(company)
        footer = '<span class="no-apply">no application path &mdash; alternatives below</span>'
    else:
        s = doc_status(doc)
        s = s if s in ("active", "stale") else "active"
        sc, slabel = {"active": "a", "stale": "s"}[s], s.upper()
        verline = f'{"re-check due" if s == "stale" else "verified"} <b>{esc(ver)}</b>'
        banner, cls = "", ""
        name_html = (f'<a href="{esc(ref_url(doc["website"]))}" target="_blank" rel="noopener nofollow" '
                     f'data-track="company_click" data-company="{esc(company)}">{esc(company)}</a>')
        url = doc["offers"][0].get("offer_url", "#")
        footer = (f'<a class="prog primary" href="{esc(ref_url(url))}" target="_blank" rel="noopener nofollow" '
                  f'data-track="offer_click" data-company="{esc(company)}" data-product="{esc(prod)}">'
                  f'Open program page &nearr;</a>'
                  f'<a class="prog" href="/#check">Check your repo &rarr;</a>')
    return f'''<article class="rec{cls}">
  <div class="rec-hd">
    <span class="id">{esc(doc.get("fos_id", ""))}</span>
    <span class="right"><span class="status {sc}"><i class="dot {sc}"></i>{slabel}</span> <span class="verified">{verline}</span></span>
  </div>
  {banner}
  <div class="rec-id">
    <div><h2>{name_html}</h2>{prodline}</div>
    <div class="tags">{cat_tags}</div>
  </div>
  {_offer_blocks(doc, discontinued)}
  <div class="rec-ft">{footer}</div>
</article>'''


CSS = """
:root{
  --paper:#f2f1ea; --card:#fff; --ink:#1a1a15; --ink-2:#3a3a32; --muted:#6c6b61; --faint:#9d9b8f;
  --line:#e7e5db; --line-strong:#d8d6ca;
  --active:#137244; --active-bg:#e6f1ea; --active-brd:#bfe0cd;
  --stale:#8a6410; --stale-bg:#f4ecd1; --stale-brd:#e2d29a;
  --dead:#9f382f; --dead-bg:#f1e1de; --dead-brd:#e3c4bf;
  --link:#2a55b8; --met:#137244; --unknown:#8a6410;
  --mono:"IBM Plex Mono",ui-monospace,Menlo,monospace;
  --sans:"IBM Plex Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--paper);color:var(--ink);font-family:var(--sans);font-size:15px;line-height:1.5;-webkit-font-smoothing:antialiased}
a{color:inherit}
.wrap{max-width:1080px;margin:0 auto;padding:0 24px}

/* masthead */
.mast{border-bottom:1px solid var(--line-strong);background:var(--paper);position:sticky;top:0;z-index:30}
.mast .in{display:flex;align-items:center;justify-content:space-between;height:56px;gap:12px}
.bm{font-family:var(--mono);font-size:.9rem;font-weight:600;letter-spacing:-.01em;white-space:nowrap;text-decoration:none}
.bm .sub{color:var(--muted);font-weight:400}
.mnav{display:flex;gap:20px;font-family:var(--mono);font-size:.78rem;color:var(--muted)}
.mnav a{text-decoration:none}
.mnav a:hover{color:var(--ink)}
.mnav a.on{color:var(--ink);border-bottom:2px solid var(--ink);padding-bottom:2px}

/* hero */
.hero{padding:55px 0 50px}
.hero h1{font-size:clamp(2rem,4vw,2.9rem);font-weight:700;letter-spacing:-.025em;line-height:1.1}
.hero h1 em{font-style:normal;background:linear-gradient(transparent 60%,#cbe8d6 60%);padding:0 .04em}
.hero .tagline{font-size:1.12rem;color:var(--muted);margin-top:18px;line-height:1.55}
.hero-match{display:flex;gap:10px;margin-top:30px;max-width:540px}
.hero-match input{flex:1;padding:15px 17px;font-family:var(--mono);font-size:.95rem;border:1px solid var(--line-strong);
  border-radius:8px;background:var(--card);color:var(--ink)}
.hero-match input:focus{outline:none;border-color:var(--ink);box-shadow:0 0 0 3px rgba(0,0,0,.05)}
.hero-match input::placeholder{color:var(--faint)}
.hero-match button{padding:0 22px;font-family:var(--sans);font-weight:600;font-size:.95rem;border:none;border-radius:8px;
  background:var(--ink);color:var(--card);cursor:pointer;white-space:nowrap}
.hero-match button:hover{background:#000}
.hero-match button:disabled{opacity:.55;cursor:wait}
.browse{display:inline-block;margin-top:20px;font-family:var(--mono);font-size:.82rem;color:var(--muted);text-decoration:none}
.browse:hover{color:var(--ink)}
#match-status{font-family:var(--mono);font-size:.82rem;color:var(--muted);margin-top:14px;min-height:1em}

/* page heading (category / sponsors / 404) */
.crumbs{font-family:var(--mono);font-size:.78rem;color:var(--muted);padding:26px 0 0}
.crumbs a{color:var(--link);text-decoration:none}
.crumbs a:hover{text-decoration:underline}
.pagehead{padding:20px 0 8px;max-width:64ch}
.pagehead h1{font-size:clamp(1.7rem,3.4vw,2.4rem);font-weight:700;letter-spacing:-.02em;line-height:1.12}
.pagehead .sub{font-size:1.05rem;color:var(--muted);margin-top:14px;line-height:1.5}
.pagehead .sub a{color:var(--link);text-decoration:none}
.pagehead .sub a:hover{text-decoration:underline}
.catlinks a{color:var(--link);text-decoration:none}.catlinks a:hover{text-decoration:underline}
.note{border-left:3px solid var(--stale-brd);background:#faf7ee;padding:12px 16px;margin:18px 0;
  color:var(--ink-2);font-size:.92rem;border-radius:0 4px 4px 0}
.note strong{color:var(--ink)}
.pnote{color:var(--muted);font-size:.9rem;margin:22px 0}
.badge-box{border:1px solid var(--line-strong);border-radius:8px;background:var(--card);padding:0 18px;margin:0 0 40px}
.badge-box summary{cursor:pointer;padding:14px 0;font-family:var(--mono);font-size:.8rem;color:var(--ink-2)}
.badge-box p{font-size:.88rem;color:var(--muted);margin:0 0 14px}
.badge-prev{display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-bottom:6px}
.badge-box .k{font-family:var(--mono);font-size:.66rem;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:14px 0 6px}
.badge-box pre{font-family:var(--mono);font-size:.74rem;background:var(--paper);border:1px solid var(--line);border-radius:6px;
  padding:10px 12px;margin:0 0 4px;white-space:pre-wrap;word-break:break-all}
.badge-box pre:last-child{margin-bottom:18px}
.pnote a{color:var(--link);text-decoration:none}.pnote a:hover{text-decoration:underline}

/* directory header + filter */
#directory{scroll-margin-top:70px}
.dir-top{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;
  border-top:1px solid var(--line-strong);padding-top:30px}
.dir-top h2{font-size:1.4rem;font-weight:700;letter-spacing:-.01em}
.searchbar{flex:1;min-width:220px;max-width:360px;padding:10px 14px;font-family:var(--mono);font-size:.86rem;
  border:1px solid var(--line-strong);border-radius:6px;background:var(--card);color:var(--ink)}
.searchbar:focus{outline:none;border-color:var(--ink)}
.chips{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:18px}
.chips.collapsed .chip.extra{display:none}
.chip{font-family:var(--mono);font-size:.75rem;padding:.36rem .72rem;border:1px solid var(--line-strong);border-radius:999px;
  background:var(--card);color:var(--muted);cursor:pointer;transition:.12s}
.chip:hover{color:var(--ink);border-color:var(--faint)}
.chip.on{background:var(--ink);border-color:var(--ink);color:var(--card)}
.chip .c{opacity:.55;margin-left:.3rem}
.morechips{font-family:var(--mono);font-size:.74rem;color:var(--link);background:none;border:none;cursor:pointer;padding:.36rem .4rem}
.morechips:hover{text-decoration:underline}
.count{font-family:var(--mono);font-size:.76rem;color:var(--muted);margin:20px 0 4px}
.count b{color:var(--ink);font-weight:600}
.count .elig{color:var(--active)}

/* index rows */
.idx{border:1px solid var(--line-strong);border-radius:5px;overflow:hidden;background:var(--card);margin-top:8px}
.colhead,.row{display:grid;grid-template-columns:86px minmax(150px,1.1fr) 2fr 120px 150px 20px;gap:14px;align-items:center}
.colhead{padding:9px 16px;border-bottom:1px solid var(--line-strong);font-family:var(--mono);font-size:.66rem;
  letter-spacing:.09em;text-transform:uppercase;color:var(--faint);background:#faf9f5}
.colhead span{white-space:nowrap}
.rowwrap{border-bottom:1px solid var(--line)}
.rowwrap:last-child{border-bottom:none}
.row{padding:12px 16px;cursor:pointer;transition:.1s}
.row:hover{background:#faf9f5}
.row:focus{outline:none;background:#f6f4ee}
.ix{font-family:var(--mono);font-size:.74rem;color:var(--faint)}
.co .name{font-weight:600;font-size:1rem}
.co .rtags{display:block;margin-top:2px}
.rtags .tag{font-family:var(--mono);font-size:.64rem;color:var(--muted);border:1px solid var(--line-strong);
  border-radius:2px;padding:1px 5px;margin-right:3px;white-space:nowrap;text-decoration:none;display:inline-block}
.rtags .tag:hover{color:var(--ink)}
.sum{color:var(--ink-2);font-size:.9rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rstatus{justify-self:start}
.rver{font-family:var(--mono);font-size:.72rem;color:var(--muted);white-space:nowrap}
.chev{font-family:var(--mono);color:var(--faint);text-align:center;transition:.15s}
.rowwrap.open .chev{transform:rotate(90deg);color:var(--ink)}
.rowwrap.open .row{background:#f6f4ee}
.detail{display:none;border-top:1px solid var(--line-strong);background:#fcfbf8}
.rowwrap.open .detail{display:block}
.eligbadge{display:none}
body.checked .rowwrap[data-elig=yes] .eligbadge{display:inline-flex;align-items:center;gap:5px;
  font-family:var(--mono);font-size:.66rem;color:var(--active);background:var(--active-bg);border:1px solid var(--active-brd);
  border-radius:3px;padding:1px 6px;margin-left:8px}
.empty{display:none;text-align:center;padding:60px 0;color:var(--muted);font-family:var(--mono);font-size:.85rem}

/* status + dots */
.status{display:inline-flex;align-items:center;gap:5px;font-family:var(--mono);font-size:.7rem;font-weight:500;
  padding:2px 8px;border-radius:3px;border:1px solid}
.status.a{color:var(--active);background:var(--active-bg);border-color:var(--active-brd)}
.status.s{color:var(--stale);background:var(--stale-bg);border-color:var(--stale-brd)}
.status.d{color:var(--dead);background:var(--dead-bg);border-color:var(--dead-brd)}
.dot{width:6px;height:6px;border-radius:50%;display:inline-block}
.dot.a{background:var(--active)}.dot.s{background:var(--stale)}.dot.d{background:var(--dead)}

/* record (standalone, for company/graveyard pages) + shared spec grid */
.rec{background:var(--card);border:1px solid var(--line-strong);border-radius:5px;margin-top:18px;overflow:hidden}
.rec.obsolete{background:#faf7f5}
.rec-hd{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:11px 18px;
  border-bottom:1px solid var(--line);background:#fcfbf8}
.rec-hd .id{font-family:var(--mono);font-size:.78rem;color:var(--muted)}
.rec-hd .right{display:flex;align-items:center;gap:16px;font-family:var(--mono);font-size:.75rem}
.verified{color:var(--muted)}.verified b{color:var(--active);font-weight:500}
.rec-id{padding:16px 18px 4px;display:flex;justify-content:space-between;align-items:flex-start;gap:16px}
.rec-id h2{font-size:1.35rem;font-weight:700;letter-spacing:-.01em;line-height:1.1}
.rec-id h2 a{color:inherit;text-decoration:none}.rec-id h2 a:hover{color:var(--link)}
.rec-id .prod{font-family:var(--mono);font-size:.8rem;color:var(--muted);margin-top:4px}
.rec-id .tags{display:flex;gap:5px;flex-wrap:wrap;justify-content:flex-end;max-width:45%;margin:0}
.rec-id .tags .tag{font-family:var(--mono);font-size:.68rem;color:var(--ink-2);border:1px solid var(--line-strong);
  border-radius:3px;padding:2px 7px;white-space:nowrap;text-decoration:none}
.rec-id .tags .tag:hover{border-color:var(--faint)}
.obs-banner{font-family:var(--mono);font-size:.76rem;color:var(--dead);background:var(--dead-bg);
  border-top:1px solid var(--dead-brd);border-bottom:1px solid var(--dead-brd);padding:8px 18px}
.obs-banner b{font-weight:600}
.rec.obsolete .rec-id h2{color:var(--ink-2)}
.offer-label{font-family:var(--mono);font-size:.72rem;color:var(--muted);padding:12px 18px 0;text-transform:uppercase;letter-spacing:.06em}
.spec .r{display:grid;grid-template-columns:150px 1fr;gap:18px;padding:12px 18px;border-top:1px solid var(--line)}
.spec .k{font-family:var(--mono);font-size:.7rem;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);padding-top:2px}
.spec .v{color:var(--ink-2);font-size:.9rem;line-height:1.55}
.spec .v.prose{color:var(--ink)}
.spec .v code{font-family:var(--mono);font-size:.85em}
.applies{font-family:var(--mono);font-size:.82rem;color:var(--ink)}.applies .b{color:var(--muted)}
.reqs{display:flex;flex-wrap:wrap;gap:6px}
.req{display:inline-flex;align-items:center;gap:6px;font-family:var(--mono);font-size:.73rem;border:1px solid var(--line-strong);
  border-radius:3px;padding:3px 8px;color:var(--ink-2);background:#fbfaf7}
.req .mk{width:6px;height:6px;border-radius:1px;background:var(--faint)}
.req-none{font-family:var(--mono);font-size:.75rem;color:var(--faint)}
.reqs-note{font-family:var(--mono);font-size:.68rem;color:var(--faint);margin-top:7px}
body.checked .req[data-verdict=met]{border-color:var(--active-brd);background:var(--active-bg);color:var(--met)}
body.checked .req[data-verdict=met] .mk{background:var(--met)}
body.checked .req[data-verdict=met] .req-t::after{content:" \\2713";font-weight:600}
body.checked .req[data-verdict=unknown]{border-color:var(--stale-brd);background:var(--stale-bg);color:var(--unknown)}
body.checked .req[data-verdict=unknown] .mk{background:var(--unknown)}
body.checked .reqs-note{display:none}
.prov{font-family:var(--mono);font-size:.76rem;color:var(--muted);line-height:1.6}
.prov b{color:var(--ink-2);font-weight:500}
.prov .anchor{color:var(--ink-2);background:#f4f3ee;border:1px solid var(--line);border-radius:2px;padding:1px 5px}
.rec-ft{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 18px;
  border-top:1px solid var(--line-strong);background:#faf9f5;flex-wrap:wrap}
.rec-ft .prog{font-family:var(--mono);font-size:.79rem;color:var(--link);text-decoration:none}
.rec-ft .prog:hover{text-decoration:underline}
/* the one thing we want clicked: a real button, not a footnote link */
.rec-ft .prog.primary{font-family:var(--sans);font-size:1rem;font-weight:600;letter-spacing:-.005em;
  color:var(--card);background:var(--ink);border-radius:8px;padding:14px 24px;line-height:1.2;
  box-shadow:0 1px 2px rgba(0,0,0,.14);transition:background .12s,transform .12s}
.rec-ft .prog.primary:hover{background:#000;text-decoration:none;transform:translateY(-1px)}
.rec-ft .prog.primary:active{transform:none}
.rec-ft .check-one{font-family:var(--mono);font-size:.79rem;color:var(--muted);background:none;
  border:1px solid var(--line-strong);border-radius:6px;padding:9px 14px;cursor:pointer;transition:.12s}
.rec-ft .check-one:hover{border-color:var(--ink);color:var(--ink)}
.no-apply{font-family:var(--mono);font-size:.75rem;color:var(--faint)}

/* matcher report */
#match-report{margin-top:22px;max-width:760px}
#match-report .facts{font-family:var(--mono);font-size:.82rem;color:var(--ink-2);margin:0 0 10px}
#match-report .facts strong{color:var(--ink)}
#match-report h3{font-size:1rem;font-weight:700;margin:22px 0 8px}
#match-report .report-offer{border:1px solid var(--line-strong);border-radius:5px;background:var(--card);padding:14px 16px;margin-bottom:8px}
#match-report .report-offer p{margin:0 0 3px}
#match-report .report-offer a{color:var(--link);text-decoration:none}
#match-report .report-offer a:hover{text-decoration:underline}
#match-report .why{font-family:var(--mono);font-size:.76rem;color:var(--muted);margin:2px 0}
#match-report ul{margin:6px 0 0;padding-left:18px;font-size:.88rem}
#match-report li{margin:2px 0}
#match-report li a{color:var(--link);text-decoration:none}
#match-clear{font-family:var(--mono);background:none;border:1px solid var(--line-strong);color:var(--muted);
  border-radius:4px;padding:2px 8px;font-size:.72rem;cursor:pointer;margin-left:8px}
#match-clear:hover{border-color:var(--ink);color:var(--ink)}

/* sponsors */
.sp{border:1px solid var(--line-strong);background:var(--card);border-radius:5px;padding:12px 16px;margin-bottom:8px}
.sp summary{cursor:pointer;font-weight:600}
.sp summary a{color:inherit;text-decoration:none}.sp summary a:hover{color:var(--link)}
.sp summary .n{color:var(--muted);font-weight:400;font-size:.85rem;font-family:var(--mono)}
.sp ul{margin:10px 0 2px;padding-left:18px}
.sp li{font-size:.9rem;margin:3px 0}
.sp li a{color:var(--link);text-decoration:none}.sp li a:hover{text-decoration:underline}

/* project sponsor pages */
.facts{font-family:var(--mono);font-size:.86rem;color:var(--ink-2);margin:14px 0 4px}
.facts a{color:var(--link);text-decoration:none}.facts a:hover{text-decoration:underline}
.sponsor-list{list-style:none;margin:0;padding:0}
.sponsor-list li{display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;
  padding:13px 20px;border-bottom:1px solid var(--line);font-size:.95rem}
.sponsor-list li:last-child{border-bottom:none}
.sponsor-list .name{font-weight:600}
.sponsor-list a.name{color:var(--ink);text-decoration:none}
.sponsor-list a.name:hover{color:var(--link)}
.sponsor-list .via{font-family:var(--mono);font-size:.78rem;color:var(--muted)}
.sponsor-list .via a{color:var(--link);text-decoration:none}
.sponsor-list .via a:hover{text-decoration:underline}

/* footer */
.site-foot{border-top:1px solid var(--line-strong);margin-top:56px;padding:34px 0 60px;
  font-family:var(--mono);font-size:.78rem;color:var(--muted)}
.site-foot .fg{display:flex;justify-content:space-between;flex-wrap:wrap;gap:18px}
.site-foot a{color:var(--ink);text-decoration:none}
.site-foot a:hover{color:var(--link)}

@media(max-width:820px){
  .colhead{display:none}
  .row{grid-template-columns:1fr auto;grid-template-areas:"co status" "sum sum" "ver chev";gap:6px 10px}
  .ix{display:none}.co{grid-area:co}.sum{grid-area:sum;white-space:normal}
  .rstatus{grid-area:status;justify-self:end}.rver{grid-area:ver}.chev{grid-area:chev;justify-self:end}
  .mnav{display:none}.spec .r{grid-template-columns:1fr;gap:4px}
  .rec-id{flex-direction:column}.rec-id .tags{justify-content:flex-start;max-width:100%}
  .rec-ft{flex-direction:column;align-items:stretch}
  .rec-ft .prog.primary{text-align:center}
}
"""

INDEX_JS = """
(function () {
  const rows = [...document.querySelectorAll('.rowwrap')];
  const search = document.getElementById('search');
  const chips = [...document.querySelectorAll('.chip')];
  const count = document.getElementById('count');
  const empty = document.getElementById('empty');
  let cat = '';

  document.querySelectorAll('.row').forEach(r => {
    const w = r.closest('.rowwrap');
    r.addEventListener('click', e => { if (e.target.closest('a')) return; w.classList.toggle('open'); });
    r.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); w.classList.toggle('open'); }
    });
  });

  // Precompute word lists once; scoring runs per keystroke.
  for (const w of rows) {
    w._name = w.dataset.name || '';
    w._nameWords = w._name.split(/\\s+/);
    w._blobWords = (w.dataset.search || '').split(/[^a-z0-9+#./-]+/).filter(Boolean);
  }

  // true if a and b are within one edit (incl. transposition) - typo tolerance
  function near(a, b) {
    if (a === b) return true;
    const la = a.length, lb = b.length;
    if (Math.abs(la - lb) > 1) return false;
    let i = 0, j = 0, edits = 0;
    while (i < la && j < lb) {
      if (a[i] === b[j]) { i++; j++; continue; }
      if (++edits > 1) return false;
      if (la === lb && a[i] === b[j + 1] && a[i + 1] === b[j]) { i += 2; j += 2; }
      else if (la > lb) i++;
      else if (lb > la) j++;
      else { i++; j++; }
    }
    return edits + (la - i) + (lb - j) <= 1;
  }

  // Per-token score: 0 = no match (tokens are AND'd). Field-weighted so
  // company-name hits outrank category hits outrank description hits.
  function tokenScore(w, t) {
    if (w._name === t) return 100;
    if (w._name.startsWith(t)) return 60;
    if (w._nameWords.some(n => n.startsWith(t))) return 50;
    if (t.length >= 5 && w._nameWords.some(n => near(n, t))) return 30;
    const cats = w.dataset.cats;
    if (cats && cats.split(' ').some(c => c.startsWith(t))) return 25;
    if (w._blobWords.some(b => b.startsWith(t))) return 12;
    if (t.length >= 4 && w.dataset.search.includes(t)) return 6;
    if (t.length >= 5 && w._blobWords.some(b => near(b, t))) return 4;
    return 0;
  }

  function apply() {
    const q = search ? search.value.trim().toLowerCase() : '';
    const tokens = q ? q.split(/\\s+/).filter(Boolean) : [];
    let shown = 0, elig = 0;
    const scored = [];
    for (const w of rows) {
      const okCat = !cat || w.dataset.cats.split(' ').includes(cat);
      let s = 0;
      if (okCat && tokens.length) {
        for (const t of tokens) {
          const ts = tokenScore(w, t);
          if (!ts) { s = 0; break; }
          s += ts;
        }
      }
      const vis = okCat && (!tokens.length || s > 0);
      w.style.display = vis ? '' : 'none';
      if (vis) { shown++; if (w.dataset.elig === 'yes') elig++; scored.push([s, w]); }
    }
    // Rank by score while typing; restore registry order when cleared.
    const parent = rows[0] && rows[0].parentNode;
    if (parent) {
      const order = tokens.length
        ? scored.sort((a, b) => b[0] - a[0]).map(p => p[1])
        : rows;
      for (const w of order) parent.appendChild(w);
    }
    if (empty) empty.style.display = shown ? 'none' : 'block';
    let base = '<b>' + shown + '</b> of ' + rows.length + ' records';
    if (document.body.classList.contains('checked'))
      base += ' &middot; <span class="elig">' + elig + ' your repo likely qualifies for</span>';
    if (count) count.innerHTML = base;
  }
  window.fosApply = apply;

  if (search) {
    search.addEventListener('input', apply);
    const q = new URLSearchParams(location.search).get('q');
    if (q) search.value = q;
    document.addEventListener('keydown', e => {
      if (e.key === '/' && !(e.target.closest && e.target.closest('input,textarea,select'))) {
        e.preventDefault(); search.focus();
      }
    });
  }
  chips.forEach(c => c.addEventListener('click', () => {
    chips.forEach(x => x.classList.remove('on'));
    c.classList.add('on'); cat = c.dataset.cat; apply();
  }));
  const more = document.getElementById('more'), chipbox = document.getElementById('chips');
  if (more) more.addEventListener('click', () => {
    const col = chipbox.classList.toggle('collapsed');
    more.textContent = col ? 'show all categories \\u2192' : 'show fewer \\u2190';
  });
  apply();
})();
"""

TRACK_JS = """
document.addEventListener('click', (e) => {
  const a = e.target.closest('a[data-track]');
  if (!a || typeof gtag !== 'function') return;
  gtag('event', a.dataset.track, {
    company: a.dataset.company,
    product: a.dataset.product || undefined,
    link_url: a.href,
  });
});
"""

# Client-side port of scripts/match.py. Reads rules.json + offers.json, gathers
# repo facts from the GitHub public API (no auth; ~60 req/h per visitor IP).
MATCHER_JS = r"""
(function () {
  const input = document.getElementById('repo-input');
  const btn = document.getElementById('match-btn');
  const status = document.getElementById('match-status');
  const report = document.getElementById('match-report');
  const directory = document.getElementById('directory');
  if (!input) return;

  let RULES = null, OFFERS = null;

  function parseRepo(text) {
    text = text.trim().replace(/\.git$/, '').replace(/\/+$/, '');
    let m = text.match(/github\.com\/([^\/\s]+)\/([^\/\s#?]+)/i);
    if (m) return m[1] + '/' + m[2];
    m = text.match(/^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/);
    return m ? m[1] + '/' + m[2] : null;
  }

  async function gh(path) {
    const resp = await fetch('https://api.github.com' + path, {
      headers: { Accept: 'application/vnd.github+json' },
    });
    if (resp.status === 403 || resp.status === 429) throw new Error('rate');
    if (resp.status === 404) throw new Error('notfound');
    if (!resp.ok) throw new Error('api');
    return resp.json();
  }

  async function raw(repo, branch, path) {
    try {
      const resp = await fetch(
        'https://raw.githubusercontent.com/' + repo + '/' + branch + '/' + path);
      return resp.ok ? resp.text() : '';
    } catch (e) { return ''; }
  }

  function globToRe(pat) {
    return new RegExp('^' + pat.replace(/[.+^${}()|[\]\\]/g, '\\$&')
      .replace(/\*/g, '[^/]*').replace(/\?/g, '.') + '$');
  }

  function depsFromManifests(texts) {
    const deps = new Set();
    if (texts['package.json']) {
      try {
        const p = JSON.parse(texts['package.json']);
        for (const k of ['dependencies', 'devDependencies', 'optionalDependencies'])
          for (const d of Object.keys(p[k] || {})) deps.add(d.toLowerCase());
      } catch (e) {}
    }
    for (const f of ['requirements.txt', 'requirements-dev.txt']) {
      for (const line of (texts[f] || '').split('\n')) {
        const t = line.trim();
        if (t && !t.startsWith('#') && !t.startsWith('-'))
          deps.add(t.split(/[<>=\[~!;\s]/)[0].toLowerCase());
      }
    }
    if (texts['pyproject.toml'])
      for (const m of texts['pyproject.toml'].matchAll(/"([A-Za-z0-9_.-]+)\s*[<>=~!\[]/g))
        deps.add(m[1].toLowerCase());
    if (texts['Cargo.toml']) {
      let inDeps = false;
      for (const line of texts['Cargo.toml'].split('\n')) {
        if (/^\[.*dependencies.*\]/.test(line)) { inDeps = true; continue; }
        if (line.startsWith('[')) inDeps = false;
        if (inDeps) { const m = line.match(/^\s*([A-Za-z0-9_-]+)\s*=/); if (m) deps.add(m[1].toLowerCase()); }
      }
    }
    if (texts['go.mod'])
      for (const m of texts['go.mod'].matchAll(/^\t?([\w.\/-]+) v/gm))
        deps.add(m[1].split('/').pop().toLowerCase());
    if (texts['Gemfile'])
      for (const m of texts['Gemfile'].matchAll(/gem ["']([\w-]+)["']/g))
        deps.add(m[1].toLowerCase());
    return deps;
  }

  async function gatherFacts(repo) {
    status.textContent = 'Fetching repository info…';
    const meta = await gh('/repos/' + repo);
    const branch = meta.default_branch || 'main';
    status.textContent = 'Reading file tree…';
    const [langsResp, tree] = await Promise.all([
      gh('/repos/' + repo + '/languages').catch(() => ({})),
      gh('/repos/' + repo + '/git/trees/' + encodeURIComponent(branch) + '?recursive=1')
        .catch(() => ({ tree: [] })),
    ]);

    const files = [], basenames = new Set(), dirs = new Set();
    const skip = /(^|\/)(node_modules|vendor|dist|build|target|\.venv|venv|__pycache__|\.next|coverage|third[_-]party|deps)(\/|$)/;
    for (const e of tree.tree || []) {
      if (skip.test(e.path)) continue;
      if (e.type === 'tree') { dirs.add(e.path.split('/').pop().toLowerCase()); continue; }
      files.push(e.path);
      basenames.add(e.path.split('/').pop());
    }

    status.textContent = 'Reading manifests and CI config…';
    const manifestNames = ['package.json', 'pyproject.toml', 'Cargo.toml', 'go.mod',
      'Gemfile', 'requirements.txt', 'requirements-dev.txt'];
    const wanted = manifestNames.filter(n => basenames.has(n) && files.includes(n));
    const wfFiles = files.filter(f =>
      (f.startsWith('.github/workflows/') && /\.ya?ml$/.test(f)) ||
      ['.travis.yml', 'appveyor.yml', '.circleci/config.yml', '.cirrus.yml'].includes(f)
    ).slice(0, 12);

    const texts = {};
    await Promise.all(wanted.map(async n => { texts[n] = await raw(repo, branch, n); }));
    const wfTexts = await Promise.all(wfFiles.map(f => raw(repo, branch, f)));

    const langs = Object.entries(langsResp).sort((a, b) => b[1] - a[1])
      .slice(0, 4).map(e => e[0]);

    const flags = new Set();
    if (texts['package.json']) {
      try {
        const p = JSON.parse(texts['package.json']);
        const deps = new Set(Object.keys(Object.assign({}, p.dependencies, p.devDependencies)).map(d => d.toLowerCase()));
        if (!p.private && ['main', 'module', 'exports'].some(k => k in p) && !deps.has('electron'))
          flags.add('npm_published');
      } catch (e) {}
    }

    const spdx = meta.license && meta.license.spdx_id;
    return {
      name: meta.full_name,
      files, basenames, dirs, langs,
      deps: depsFromManifests(texts),
      workflowText: wfTexts.join('\n').toLowerCase(),
      license: (spdx && spdx !== 'NOASSERTION') ? spdx : null,
      createdAt: meta.created_at, pushedAt: meta.pushed_at,
      flags,
      truncated: !!tree.truncated,
    };
  }

  function signalHit(sig, facts) {
    if (sig.kind === 'dep') {
      for (const d of sig.any) if (facts.deps.has(d.toLowerCase())) return d;
    } else if (sig.kind === 'file') {
      for (const pat of sig.any) {
        if (pat.includes('/') || pat.includes('*')) {
          const re = globToRe(pat);
          const hit = facts.files.find(f => re.test(f));
          if (hit) return pat;
        } else if (facts.basenames.has(pat)) return pat;
      }
    } else if (sig.kind === 'dir') {
      for (const d of sig.any) if (facts.dirs.has(d.toLowerCase())) return d;
    } else if (sig.kind === 'workflow') {
      const m = facts.workflowText.match(new RegExp(sig.regex, 'i'));
      if (m) return m[0].trim().slice(0, 60);
    } else if (sig.kind === 'lang') {
      for (const l of sig.any) if (facts.langs.includes(l)) return l;
    } else if (sig.kind === 'flag') {
      for (const f of sig.any) if (facts.flags.has(f)) return f;
    }
    return null;
  }

  function eligibility(offer, facts) {
    const checks = [], e = offer.eligibility || {};
    let bad = false;
    if (e.osi_license_required) {
      checks.push(facts.license
        ? 'requires OSI license — detected ' + facts.license + ' ✓'
        : 'requires OSI license — none detected on GitHub, verify');
      }
    if (e.min_project_age_months && facts.createdAt) {
      const months = Math.floor((Date.now() - new Date(facts.createdAt)) / 2592000000);
      const ok = months >= e.min_project_age_months;
      checks.push('requires ≥' + e.min_project_age_months + ' months of history — ' +
        months + ' months ' + (ok ? '✓' : '✗'));
      if (!ok) bad = true;
    }
    if (e.non_commercial_only) checks.push('non-commercial projects only');
    if (e.active_development_required && facts.pushedAt) {
      const days = Math.floor((Date.now() - new Date(facts.pushedAt)) / 86400000);
      checks.push('requires active development — last push ' + days + 'd ago ' +
        (days < 90 ? '✓' : '✗'));
      if (days >= 90) bad = true;
    }
    return { checks, bad };
  }

  function h(s) {
    return String(s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  // Mirrors ref_url() in build_site.py — offers.json stays untagged, links don't.
  function refUrl(url) {
    if (!/^https?:\/\//.test(url || '')) return url;
    try {
      const u = new URL(url);
      if (u.hostname === 'foropensource.com' || u.hostname === 'www.foropensource.com') return url;
      if (u.searchParams.has('ref')) return url;
      u.searchParams.set('ref', 'foropensource.com');
      return u.toString();
    } catch (_) { return url; }
  }

  function offerLink(slug, company, product, url) {
    return '<a href="' + h(refUrl(url)) + '" target="_blank" rel="noopener nofollow" ' +
      'data-track="offer_click" data-company="' + h(company) + '" data-product="' + h(product) + '">' +
      h(product) + '</a>';
  }

  function runRules(facts) {
    const catOf = {};
    for (const doc of OFFERS) catOf[doc.slug] = doc.categories || [];
    const bySlug = {};
    for (const doc of OFFERS) bySlug[doc.slug] = doc;

    const covered = {};
    for (const rule of RULES.covered || []) {
      if (!signalHit(rule, facts)) continue;
      const targets = new Set(rule.companies || []);
      if (rule.category)
        for (const s in catOf) if (catOf[s].includes(rule.category)) targets.add(s);
      for (const s of targets) covered[s] = rule.tool;
    }

    const reasons = {};
    for (const sig of RULES.signals) {
      const match = signalHit(sig, facts);
      if (!match) continue;
      const reason = sig.reason.replace('{match}', match);
      const targets = new Set(sig.companies || []);
      if (sig.category)
        for (const s in catOf) if (catOf[s].includes(sig.category)) targets.add(s);
      for (const s of targets) {
        if (!bySlug[s]) continue;
        (reasons[s] = reasons[s] || []).includes(reason) || reasons[s].push(reason);
      }
    }

    const recommended = [], already = [], ineligible = [];
    const order = Object.keys(reasons).sort((a, b) => reasons[b].length - reasons[a].length);
    for (const slug of order) {
      const doc = bySlug[slug];
      for (const o of doc.offers) {
        if (o.status === 'discontinued') continue;
        const applies = (o.eligibility || {}).applies_to;
        if (applies === 'maintainer' || applies === 'contributors') continue;
        const { checks, bad } = eligibility(o, facts);
        const entry = { slug, company: doc.company, product: o.product,
          url: o.offer_url, what: o.what_you_get, reasons: reasons[slug], checks };
        if (covered[slug] && covered[slug] !== doc.company) {
          entry.tool = covered[slug]; already.push(entry);
        } else if (bad) ineligible.push(entry);
        else recommended.push(entry);
      }
    }
    return { recommended, already, ineligible };
  }

  function classifyTokens(facts) {
    const now = Date.now();
    document.querySelectorAll('.rowwrap .req').forEach(req => {
      const t = ((req.querySelector('.req-t') || req).textContent || '').toLowerCase();
      let v = 'unknown';
      if (t.includes('license')) v = facts.license ? 'met' : 'unknown';
      else if (t.includes('active')) v = (facts.pushedAt && (now - new Date(facts.pushedAt)) / 86400000 < 90) ? 'met' : 'unknown';
      else if (t.includes('day') || t.includes('month')) {
        const m = t.match(/(\d+)\s*(day|month)/);
        let ok = true;
        if (m && facts.createdAt) {
          const days = m[2][0] === 'm' ? (+m[1]) * 30 : (+m[1]);
          ok = (now - new Date(facts.createdAt)) / 86400000 >= days;
        }
        v = ok ? 'met' : 'unknown';
      } else if (t.includes('public')) v = 'met';
      req.dataset.verdict = v;
    });
  }

  function annotateRows(res) {
    const rec = new Set(res.recommended.map(e => e.slug));
    document.querySelectorAll('.rowwrap').forEach(w => {
      const name = w.querySelector('.co .name');
      if (rec.has(w.dataset.slug)) {
        w.dataset.elig = 'yes';
        if (name && !w.querySelector('.eligbadge')) {
          const b = document.createElement('span');
          b.className = 'eligbadge'; b.textContent = '✓ eligible';
          name.after(b);
        }
      } else { delete w.dataset.elig; }
    });
  }

  function resetAnnotations() {
    document.body.classList.remove('checked');
    document.querySelectorAll('.rowwrap').forEach(w => { delete w.dataset.elig; });
    document.querySelectorAll('.eligbadge').forEach(b => b.remove());
    document.querySelectorAll('.rowwrap .req').forEach(r => r.removeAttribute('data-verdict'));
    if (window.fosApply) window.fosApply();
  }

  function render(facts, res) {
    classifyTokens(facts);
    annotateRows(res);
    document.body.classList.add('checked');
    if (window.fosApply) window.fosApply();

    let out = '<p class="facts"><strong>' + h(facts.name) + '</strong> — ' +
      (facts.langs.join(', ') || 'n/a') + ' &middot; license: ' + (facts.license || 'not detected') +
      ' &middot; <strong>' + res.recommended.length + '</strong> offers matched ' +
      '<button id="match-clear">clear</button></p>';
    if (facts.truncated)
      out += '<p class="facts">note: repo tree was truncated; some signals may be missed</p>';

    out += '<h3>Recommended for this repo (' + res.recommended.length + ')</h3>';
    if (!res.recommended.length)
      out += '<p class="why">No signal-based matches — browse the full directory below; ' +
        'generic offers (IDEs, password managers, code signing) apply to most projects.</p>';

    const groups = new Map();
    for (const e of res.recommended) {
      const k = e.reasons.join('|');
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(e);
    }
    for (const [k, group] of groups) {
      if (group.length >= 4) {
        out += '<div class="report-offer"><p><strong>Alternatives — pick one (' +
          group.length + ')</strong></p>';
        for (const r of group[0].reasons) out += '<p class="why">why: ' + h(r) + '</p>';
        out += '<ul>' + group.map(e => '<li>' +
          offerLink(e.slug, e.company, e.product, e.url) +
          ' <a href="/company/' + h(e.slug) + '/">details</a></li>').join('') + '</ul></div>';
      } else {
        for (const e of group) {
          out += '<div class="report-offer"><p><strong>' + h(e.company) + '</strong> — ' +
            offerLink(e.slug, e.company, e.product, e.url) + '</p>';
          for (const r of e.reasons) out += '<p class="why">why: ' + h(r) + '</p>';
          for (const c of e.checks) out += '<p class="why">eligibility: ' + h(c) + '</p>';
          out += '<p class="why">' + h(e.what) + '</p></div>';
        }
      }
    }

    if (res.already.length) {
      out += '<h3>Already covered</h3><ul>' + res.already.map(e =>
        '<li>' + h(e.company) + ' — ' + h(e.product) +
        ' (you appear to use <strong>' + h(e.tool) + '</strong>)</li>').join('') + '</ul>';
    }
    if (res.ineligible.length) {
      out += '<h3>Matched but not (yet) eligible</h3><ul>' + res.ineligible.map(e =>
        '<li>' + h(e.company) + ' — ' + h(e.product) + ': ' +
        h(e.checks.join('; ')) + '</li>').join('') + '</ul>';
    }
    out += '<p class="facts">Requirement tokens in the directory below are now marked for ' +
      'this repo (✓ met / ? unknown). Eligible offers show a ✓ badge.</p>';
    report.innerHTML = out;
    document.getElementById('match-clear').addEventListener('click', () => {
      report.innerHTML = ''; status.textContent = ''; resetAnnotations();
      history.replaceState(null, '', location.pathname);
    });
  }

  async function match(repoText) {
    const repo = parseRepo(repoText);
    if (!repo) { status.textContent = 'Enter a GitHub repo URL or owner/name.'; return; }
    btn.disabled = true;
    report.innerHTML = '';
    try {
      if (!RULES) {
        status.textContent = 'Loading rules…';
        [RULES, OFFERS] = await Promise.all([
          fetch('/rules.json').then(r => r.json()),
          fetch('/offers.json').then(r => r.json()),
        ]);
      }
      const facts = await gatherFacts(repo);
      const res = runRules(facts);
      status.textContent = '';
      render(facts, res);
      history.replaceState(null, '', '#match=' + repo);
      if (typeof gtag === 'function')
        gtag('event', 'match_run', { repo: repo, matched: res.recommended.length });
    } catch (err) {
      status.textContent = err.message === 'notfound'
        ? 'Repository not found (is it public?).'
        : err.message === 'rate'
        ? 'GitHub API rate limit reached for your IP — try again in a few minutes.'
        : 'Could not analyze that repository. Try again?';
    } finally {
      btn.disabled = false;
    }
  }

  btn.addEventListener('click', () => match(input.value));
  input.addEventListener('keydown', e => { if (e.key === 'Enter') match(input.value); });
  document.querySelectorAll('.check-one').forEach(b => b.addEventListener('click', () => {
    const c = document.getElementById('check');
    if (c) c.scrollIntoView({ behavior: 'smooth', block: 'start' });
    if (input.value.trim()) match(input.value);
    else { status.textContent = 'Paste your repo above, then run the match.'; input.focus(); }
  }));
  const m = location.hash.match(/^#match=(.+)$/);
  if (m) { input.value = decodeURIComponent(m[1]); match(input.value); }
})();
"""


def json_ld_script(data: dict) -> str:
    return ('<script type="application/ld+json">'
            + json.dumps(data, ensure_ascii=False)
            + "</script>\n")


def offers_json_ld(doc: dict, discontinued: bool = False) -> str:
    """Organization + one Offer per free-for-open-source program.

    price 0 is the literal truth here: these are sponsorships, not trials.
    A discontinued record still emits its offers, marked Discontinued, so a
    consumer reading only the structured data does not read it as live.
    """
    company, slug = doc["company"], doc["slug"]
    org_id = f"{SITE_URL}/company/{slug}/#org"
    avail = ("https://schema.org/Discontinued" if discontinued
             else "https://schema.org/InStock")
    graph = [{
        "@type": "Organization",
        "@id": org_id,
        "name": company,
        "url": doc["website"],
    }]
    for o in doc["offers"]:
        elig = o.get("eligibility") or {}
        terms = [v for v in (elig.get("notes"), o.get("how_to_apply")) if v]
        offer = {
            "@type": "Offer",
            "name": o.get("product") or f"{company} for open source",
            "description": clamp(o.get("what_you_get", ""), 500),
            "url": o.get("offer_url") or doc["website"],
            "price": "0",
            "priceCurrency": "USD",
            "availability": avail,
            "offeredBy": {"@id": org_id},
            "category": ", ".join(cat_label(c) for c in doc.get("categories") or []),
            "itemOffered": {
                "@type": "Service",
                "name": o.get("product") or company,
                "provider": {"@id": org_id},
            },
        }
        if terms:
            offer["termsOfService"] = clamp(" ".join(terms), 500)
        graph.append(offer)
    return json_ld_script({"@context": "https://schema.org", "@graph": graph})


def breadcrumbs_json_ld(*crumbs: tuple[str, str]) -> str:
    """crumbs: (name, path) pairs, root first."""
    return json_ld_script({
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name,
             "item": f"{SITE_URL}{path}"}
            for i, (name, path) in enumerate(crumbs, 1)
        ],
    })


def page(*, title: str, description: str, canonical_path: str, body: str,
         extra_head: str = "", scripts: str = "", og_image: str = "/og.png",
         og_alt: str = "foropensource — free products and services for open source") -> str:
    """Shared page shell: head with GA + SEO tags, body, tracking JS."""
    return no_em_dash(f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{SITE_URL}{canonical_path}">
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>&#127873;</text></svg>">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{SITE_URL}{canonical_path}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="foropensource">
<meta property="og:image" content="{SITE_URL}{og_image}">
<meta property="og:image:width" content="2400">
<meta property="og:image:height" content="1260">
<meta property="og:image:alt" content="{esc(og_alt)}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{SITE_URL}{og_image}">
<script>
(function(){{
  // Analytics loads only for a visitor who is demonstrably present.
  // 1. Skip automated browsers: navigator.webdriver, headless user agents,
  //    and a stealth crawler (Singapore/China, 200+ direct "sessions" a
  //    month, 0 s on page) that reports a 1280x1200 screen no monitor has.
  // 2. Fetch gtag.js only after 2.5 s with the page visible, or the first
  //    scroll, pointer, key or touch event, whichever comes first. The
  //    crawler leaves in ~0.1 s and never sends a hit. Events fired before
  //    then queue in dataLayer and flush when the script arrives.
  var n = navigator, ua = n.userAgent || '', sc = window.screen || {{}};
  if (n.webdriver === true || /HeadlessChrome|Lighthouse|PhantomJS|Puppeteer|Playwright/i.test(ua)) return;
  if (sc.width === 1280 && sc.height === 1200) return;
  window.dataLayer = window.dataLayer || [];
  window.gtag = function(){{dataLayer.push(arguments);}};
  gtag('js', new Date());
  gtag('config', '{GA_MEASUREMENT_ID}');
  var done = false, timer = 0, i;
  var evs = ['scroll', 'wheel', 'pointerdown', 'keydown', 'touchstart'];
  function load(){{
    if (done) return;
    done = true;
    clearTimeout(timer);
    for (i = 0; i < evs.length; i++) removeEventListener(evs[i], load, true);
    document.removeEventListener('visibilitychange', arm);
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://www.googletagmanager.com/gtag/js?id={GA_MEASUREMENT_ID}';
    document.head.appendChild(s);
  }}
  function arm(){{
    clearTimeout(timer);
    if ((document.visibilityState || 'visible') === 'visible') timer = setTimeout(load, 2500);
  }}
  for (i = 0; i < evs.length; i++) addEventListener(evs[i], load, {{capture: true, passive: true}});
  document.addEventListener('visibilitychange', arm);
  arm();
}})();
</script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
{extra_head}<style>{CSS}</style>
</head>
<body>
{MASTHEAD}
{body}
<footer class="site-foot"><div class="wrap fg">
  <span>foropensource — offers data <a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a> · community-maintained · re-verified weekly</span>
  <span><a href="{REPO_URL}" target="_blank" rel="noopener">GitHub</a> &middot; <a href="{REPO_URL}/issues/new?template=suggest-offer.yml" target="_blank" rel="noopener">Suggest an offer</a> &middot; <a href="/offers.json">offers.json</a></span>
</div></footer>
<script>{TRACK_JS}</script>
{scripts}
</body>
</html>
""")


MASTHEAD = """<div class="mast"><div class="wrap in">
  <a class="bm" href="/">foropensource<span class="sub"> &middot; the open-source offer registry</span></a>
  <nav class="mnav">
    <a href="/#directory">Directory</a>
    <a href="/sponsors/">Sponsors</a><a href="{repo}" target="_blank" rel="noopener">GitHub</a>
  </nav>
</div></div>""".format(repo=REPO_URL)


def _chips_html(docs: list[dict], visible: int = 7) -> tuple[str, int]:
    """Category filter chips with counts; those past `visible` are marked .extra."""
    counts: dict[str, int] = defaultdict(int)
    for d in docs:
        for c in d.get("categories") or []:
            counts[c] += 1
    cats_sorted = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    chips = [f'<button class="chip on" data-cat="">all <span class="c">{len(docs)}</span></button>']
    for i, (c, n) in enumerate(cats_sorted):
        extra = " extra" if i >= visible else ""
        chips.append(f'<button class="chip{extra}" data-cat="{esc(c)}">'
                     f'{esc(cat_label(c))} <span class="c">{n}</span></button>')
    return "".join(chips), len(counts)


def build_index(docs: list[dict], n_offers: int, all_cats: list[str],
                last_verified: str) -> str:
    chips_html, _ = _chips_html(docs)
    rows_html = "\n".join(render_row(d) for d in docs)
    body = f"""<div class="wrap"><div class="hero" id="check">
  <h1>See what your open-source project can get &mdash; <em>free</em>.</h1>
  <p class="tagline">{len(docs)} companies offer free products, credits, and grants to open
  source. Paste your repo and we&rsquo;ll show you the ones it qualifies for. Every offer
  re-checked weekly.</p>
  <div class="hero-match">
    <input id="repo-input" type="text" placeholder="github.com/you/project" spellcheck="false">
    <button id="match-btn">See what it qualifies for &rarr;</button>
  </div>
  <p id="match-status"></p>
  <div id="match-report"></div>
  <a class="browse" href="#directory">or browse all {len(docs)} records &darr;</a>
</div></div>

<div class="wrap" id="directory">
  <div class="dir-top">
    <h2>The directory</h2>
    <input class="searchbar" id="search" type="search" placeholder="Search company, product, category&hellip;">
  </div>
  <div class="chips collapsed" id="chips">{chips_html}<button class="morechips" id="more">show all categories &rarr;</button></div>
  <div class="count" id="count"></div>
  <div class="idx">
    <div class="colhead"><span>ID</span><span>Company</span><span>What you get</span><span>Status</span><span>Verified</span><span></span></div>
    {rows_html}
  </div>
  <div class="empty" id="empty">No records match those filters.</div>
  <p class="pnote">Latest verification pass: {esc(last_verified)}. See also
  <a href="/sponsors/">which companies sponsor the most open source projects</a>.</p>
</div>"""

    json_ld = json_ld_script({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebSite",
                "@id": f"{SITE_URL}/#website",
                "url": f"{SITE_URL}/",
                "name": "foropensource",
                "description": "Verified free-for-open-source offers, re-checked weekly.",
                "potentialAction": {
                    "@type": "SearchAction",
                    "target": {
                        "@type": "EntryPoint",
                        "urlTemplate": f"{SITE_URL}/?q={{search_term_string}}",
                    },
                    "query-input": "required name=search_term_string",
                },
            },
            {
                "@type": "Dataset",
                "name": "foropensource offers dataset",
                "description": f"Verified free-for-open-source offers from {len(docs)} "
                "companies: what you get, eligibility, how to apply, and when each "
                "offer was last verified. Re-checked weekly.",
                "url": f"{SITE_URL}/",
                "keywords": ["open source", "free for open source", "developer tools",
                             "sponsorship", "OSS"],
                "creator": {"@type": "Organization", "name": "foropensource",
                            "url": f"{SITE_URL}/"},
                "license": "https://creativecommons.org/licenses/by/4.0/",
                "isAccessibleForFree": True,
                "dateModified": last_verified,
                "distribution": [
                    {"@type": "DataDownload", "encodingFormat": "text/csv",
                     "contentUrl": f"{SITE_URL}/offers.csv"},
                    {"@type": "DataDownload", "encodingFormat": "application/json",
                     "contentUrl": f"{SITE_URL}/offers.json"},
                ],
            },
        ],
    })
    return page(
        title="foropensource — free products and services for open source",
        description=clamp(
            f"{len(docs)} companies with {n_offers} verified free offers for open "
            "source projects: CI, hosting, monitoring, security, testing and more. "
            "Paste your repo to see what it qualifies for.", DESC_LIMIT),
        canonical_path="/",
        body=body,
        extra_head=json_ld,
        scripts=f"<script>{INDEX_JS}</script>\n<script>{MATCHER_JS}</script>",
    )


def build_company_page(doc: dict) -> str:
    md_alt = (f'<link rel="alternate" type="text/markdown" '
              f'href="{SITE_URL}/company/{doc["slug"]}/index.md">\n')
    company = doc["company"]
    cats = doc.get("categories") or []
    products = [o["product"] for o in doc["offers"]]
    n = len(doc["offers"])
    offers_word = "free offer" if n == 1 else "free offers"
    cat_links = ", ".join(
        f'<a href="/category/{esc(c)}/">{esc(cat_label(c))}</a>' for c in cats
    )
    verified = max((o.get("last_verified", "") for o in doc["offers"]), default="")
    body = f"""<div class="wrap">
<p class="crumbs"><a href="/">Directory</a> &rsaquo; {esc(company)}</p>
<div class="pagehead">
  <h1>{esc(company)} free for open source</h1>
  <div class="note">What {esc(short_name(company))} gives open source projects,
  who qualifies, and how to apply. {n} verified {"offer" if n == 1 else "offers"},
  last checked {esc(verified)}.</div>
</div>
{render_record(doc)}
<p class="pnote">Verified {esc(verified)}. Details changed?
<a href="{REPO_URL}/blob/main/data/offers/{esc(doc['slug'])}.yaml" target="_blank" rel="noopener">Fix it on GitHub</a>.
Not sure you qualify? <a href="/#check">Match your repo</a> against all
{esc(doc['total_offers'])} offers{f", or browse {cat_links}" if cat_links else ""}.</p>
{badge_box(doc)}
</div>"""
    return page(
        title=fit_title(
            f"{company} free for open source — what you get and how to apply",
            f"{short_name(company)} free for open source — how to apply",
            f"{short_name(company)} free for open source",
        ),
        # Ordered so the trim eats boilerplate, not the offer or the date.
        description=clamp(
            f"{possessive(short_name(company))} {offers_word} for open source: "
            f"{clamp('; '.join(products), 60)}. Verified {verified} — what you "
            f"get, who qualifies, and how to apply.", DESC_LIMIT),
        canonical_path=f"/company/{doc['slug']}/",
        body=body,
        extra_head=breadcrumbs_json_ld(
            ("All offers", "/"), (company, f"/company/{doc['slug']}/")
        ) + offers_json_ld(doc) + md_alt,
    )


def build_discontinued_page(doc: dict, active_docs: list[dict]) -> str:
    """Page for a company whose free-for-OSS offers have all been discontinued.

    These answer "is X still free for open source?" searches and point to
    live alternatives, so they stay in the sitemap but not in the directory.
    """
    md_alt = (f'<link rel="alternate" type="text/markdown" '
              f'href="{SITE_URL}/company/{doc["slug"]}/index.md">\n')
    company = doc["company"]
    cats = doc.get("categories") or []
    products = [o["product"] for o in doc["offers"]]
    verified = max((o.get("last_verified", "") for o in doc["offers"]), default="")

    alt_docs = [d for d in active_docs if set(d.get("categories") or []) & set(cats)]
    if alt_docs:
        items = "".join(render_row(d, with_check=False) for d in alt_docs[:8])
        cat_links = ", ".join(
            f'<a href="/category/{esc(c)}/">all free {esc(cat_label(c))} offers</a>'
            for c in cats
        )
        alt_html = f"""<div class="dir-top" style="border-top:none;padding-top:34px">
  <h2>Still-active alternatives</h2></div>
<div class="idx">{items}</div>
<p class="pnote">Browse {cat_links}, or <a href="/#check">match your repo</a> against every
current offer.</p>"""
    else:
        alt_html = ('<p class="pnote"><a href="/">Browse the directory</a> for current offers, '
                    'or <a href="/#check">match your repo</a>.</p>')

    body = f"""<div class="wrap">
<p class="crumbs"><a href="/">Directory</a> &rsaquo; {esc(company)}</p>
<div class="pagehead">
  <h1>Is {esc(company)} still free for open source? No.</h1>
  <div class="note">{esc(company)}&rsquo;s free-for-open-source
  {"offer has" if len(products) == 1 else "offers have"} been discontinued
  (last checked {esc(verified)}). The record below is kept for reference.</div>
</div>
{render_record(doc, discontinued=True)}
{alt_html}
<p class="pnote">Know of a new {esc(company)} offer for open source?
<a href="{REPO_URL}/blob/main/data/offers/{esc(doc['slug'])}.yaml" target="_blank" rel="noopener">Update it on GitHub</a>.</p>
</div>"""
    return page(
        title=fit_title(
            f"Is {company} still free for open source? Discontinued — and alternatives",
            f"Is {company} still free for open source? Discontinued",
            f"Is {short_name(company)} still free for open source?",
        ),
        description=clamp(
            f"{possessive(short_name(company))} free offer for open source has "
            f"been discontinued, last checked {verified}. What it was, and the "
            f"current alternatives.", DESC_LIMIT),
        canonical_path=f"/company/{doc['slug']}/",
        body=body,
        extra_head=breadcrumbs_json_ld(
            ("All offers", "/"), (company, f"/company/{doc['slug']}/")
        ) + offers_json_ld(doc, discontinued=True) + md_alt,
        scripts=f"<script>{INDEX_JS}</script>",
    )


def build_category_page(cat: str, docs: list[dict], total_companies: int,
                        dead_docs: list[dict] | None = None) -> str:
    label = cat_label(cat)
    n_offers = sum(len(d["offers"]) for d in docs)
    names = ", ".join(d["company"] for d in docs[:6])
    rows = "\n".join(render_row(d, with_check=False) for d in docs)
    title_label = label if label == "CI/CD" or label[0].isupper() else label.capitalize()
    # Graveyard records are kept out of the directory, so this is the only
    # internal link they get. Without it they are reachable by sitemap alone.
    dead = sorted(dead_docs or [], key=lambda d: d["company"].lower())
    dead_html = ""
    if dead:
        links = ", ".join(
            f'<a href="/company/{esc(d["slug"])}/">{esc(d["company"])}</a>' for d in dead
        )
        dead_html = (
            f'<div class="dir-top" style="border-top:none;padding-top:34px">'
            f'<h2>Discontinued {esc(label)}</h2></div>\n'
            f'<p class="pnote">{"This offer is" if len(dead) == 1 else "These offers are"} '
            f'gone. Kept on the record so you do not waste an application: {links}.</p>'
        )
    body = f"""<div class="wrap">
<p class="crumbs"><a href="/">Directory</a> &rsaquo; {esc(title_label)}</p>
<div class="pagehead">
  <h1>Free {esc(label)} for open source projects</h1>
  <p class="sub">{n_companies(len(docs))}, {n_offers} verified offers, re-checked weekly.
  Not sure which you qualify for? <a href="/#check">Match your repo</a>.</p>
</div>
<div class="dir-top" style="border-top:none;padding-top:8px">
  <h2>{esc(title_label)} &mdash; {len(docs)} companies</h2>
  <input class="searchbar" id="search" type="search" placeholder="Search within {esc(label)}&hellip;">
</div>
<div class="count" id="count"></div>
<div class="idx">
  <div class="colhead"><span>ID</span><span>Company</span><span>What you get</span><span>Status</span><span>Verified</span><span></span></div>
  {rows}
</div>
<div class="empty" id="empty">No records match.</div>
{dead_html}
<p class="pnote"><a href="/">Browse all {total_companies} companies</a> in the directory.</p>
</div>"""
    return page(
        title=fit_title(
            f"Free {label} for open source projects — {n_offers} verified offers",
            f"Free {label} for open source — {n_offers} verified offers",
            f"Free {label} for open source",
        ),
        description=clamp(
            f"{n_offers} verified free {label} offers for open source projects, "
            f"from {names} and more. What you get and how to apply.", DESC_LIMIT),
        canonical_path=f"/category/{cat}/",
        body=body,
        extra_head=breadcrumbs_json_ld(
            ("All offers", "/"), (title_label, f"/category/{cat}/")
        ) + json_ld_script({
            "@context": "https://schema.org",
            "@type": "ItemList",
            "name": f"Free {label} for open source projects",
            "numberOfItems": len(docs),
            "itemListElement": [
                {"@type": "ListItem", "position": i, "name": d["company"],
                 "url": f"{SITE_URL}/company/{d['slug']}/"}
                for i, d in enumerate(docs, 1)
            ],
        }),
        scripts=f"<script>{INDEX_JS}</script>",
    )


PLATFORM_LABELS = {
    "github_sponsors": "GitHub Sponsors",
    "open_collective": "Open Collective",
    "company_website": "company disclosure",
}


def load_sponsor_projects() -> list[dict]:
    """Projects with at least one company sponsor, joined on matched_repo_url.

    Each entry: {name, slug, repo_url, sponsors: [csv rows], stats: row|None}.
    Slug = repo basename; verified collision-free across the matched set.
    """
    if not SPONSORSHIPS_CSV.is_file() or not PROJECTS_CSV.is_file():
        return []
    with PROJECTS_CSV.open() as f:
        stats_by_repo = {p["repo_url"].lower().rstrip("/"): p for p in csv.DictReader(f)}
    by_repo: dict[str, dict] = {}
    with SPONSORSHIPS_CSV.open() as f:
        for row in csv.DictReader(f):
            url = row["matched_repo_url"].lower().rstrip("/")
            if not row["matched_catalogue_project"] or not url:
                continue
            proj = by_repo.setdefault(url, {
                "name": row["matched_catalogue_project"],
                "slug": url.rsplit("/", 1)[-1],
                "repo_url": row["matched_repo_url"],
                "sponsors": [],
                "stats": stats_by_repo.get(url),
            })
            proj["sponsors"].append(row)
    projects = sorted(by_repo.values(), key=lambda p: p["name"].lower())
    slugs = [p["slug"] for p in projects]
    dupes = {s for s in slugs if slugs.count(s) > 1}
    if dupes:  # two different repos sharing a basename: disambiguate with owner
        for p in projects:
            if p["slug"] in dupes:
                owner = p["repo_url"].rstrip("/").split("/")[-2].lower()
                p["slug"] = f"{owner}-{p['slug']}"
    return projects


def build_project_page(proj: dict, docs: list[dict], n_offers: int) -> str:
    """/sponsors/<slug>/ — who sponsors this project, with funding facts."""
    slug_by_name = {d["company"].lower(): d["slug"] for d in docs}
    name = proj["name"]
    repo_path = proj["repo_url"].split("github.com/")[-1].rstrip("/")
    sponsors = sorted(proj["sponsors"], key=lambda r: r["company"].lower())

    rows_html = []
    for r in sponsors:
        cslug = slug_by_name.get(r["company"].lower())
        cname = (f'<a class="name" href="/company/{esc(cslug)}/">{esc(r["company"])}</a>'
                 if cslug else f'<span class="name">{esc(r["company"])}</span>')
        via = PLATFORM_LABELS.get(r["platform"], r["platform"].replace("_", " "))
        detail = ""
        tname = r["target_name"] or r["target"]
        if tname and tname.lower() not in (name.lower(), repo_path.split("/")[0].lower()):
            detail = (f' &middot; through <a href="{esc(ref_url(r["target_url"]))}" target="_blank" '
                      f'rel="noopener nofollow">{esc(tname)}</a>')
        usd = ""
        if r["oc_total_donated_usd"]:
            try:
                usd = f' &middot; ${float(r["oc_total_donated_usd"]):,.0f} donated'
            except ValueError:
                pass
        rows_html.append(f'<li>{cname}<span class="via">via {esc(via)}{detail}{usd}</span></li>')

    facts = []
    st = proj["stats"]
    if st:
        if st["github_sponsors_count"]:
            facts.append(f'<b>{int(st["github_sponsors_count"]):,}</b> sponsors on '
                         f'<a href="{esc(ref_url("https://github.com/sponsors/" + st["owner"]))}" '
                         f'target="_blank" rel="noopener nofollow">GitHub Sponsors</a>')
        if st["oc_received_12mo_usd"]:
            oc_link = (f'<a href="{esc(ref_url("https://opencollective.com/" + st["oc_slug"]))}" '
                       f'target="_blank" rel="noopener nofollow">Open Collective</a>'
                       if st["oc_slug"] else "Open Collective")
            facts.append(f'<b>${int(float(st["oc_received_12mo_usd"])):,}</b> received '
                         f"in the last 12 months on {oc_link}")
    facts_html = (f'<p class="facts">{" &middot; ".join(facts)}</p>' if facts else "")

    n = len(sponsors)
    body = f"""<div class="wrap">
<p class="crumbs"><a href="/">Directory</a> &rsaquo; <a href="/sponsors/">Sponsors</a> &rsaquo; {esc(name)}</p>
<div class="pagehead">
  <h1>Who sponsors {esc(name)}?</h1>
  <p class="sub">{n_companies(n)} publicly sponsor
  <a href="{esc(ref_url(proj["repo_url"]))}" target="_blank" rel="noopener nofollow">{esc(repo_path)}</a>,
  counted from GitHub Sponsors, Open Collective, and companies&rsquo; own disclosures.</p>
</div>
{facts_html}
<div class="idx"><ul class="sponsor-list">{"".join(rows_html)}</ul></div>
<div class="note"><strong>What this counts:</strong> company sponsorships we can
see publicly and match to this project. Individual sponsors, private amounts, and
support outside these platforms are not included.</div>
<p class="pnote">Maintain {esc(name)}?
<a href="/#match={esc(repo_path and "github.com/" + repo_path)}">Match it against
all {n_offers} free-for-open-source offers</a>, or see
<a href="/sponsors/">which companies sponsor the most open source</a>.
Data: <a href="{REPO_URL}/blob/main/data/exports/company-sponsorships.csv"
target="_blank" rel="noopener">company-sponsorships.csv</a> (CC BY 4.0).</p>
</div>"""
    schema = breadcrumbs_json_ld(
        ("Directory", "/"), ("Sponsors", "/sponsors/"),
        (name, f"/sponsors/{proj['slug']}/"),
    ) + json_ld_script({
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": f"Companies sponsoring {name}",
        "numberOfItems": n,
        "about": {"@type": "SoftwareSourceCode", "name": name,
                  "codeRepository": proj["repo_url"]},
        "itemListElement": [
            {"@type": "ListItem", "position": i, "item": {
                "@type": "Organization", "name": r["company"],
                "url": (f"{SITE_URL}/company/{slug_by_name[r['company'].lower()]}/"
                        if r["company"].lower() in slug_by_name else r["target_url"]),
            }} for i, r in enumerate(sponsors, 1)
        ],
    })
    md_alt = (f'<link rel="alternate" type="text/markdown" '
              f'href="{SITE_URL}/sponsors/{proj["slug"]}/index.md">\n')
    return page(
        title=fit_title(
            f"Who sponsors {name}? {n_companies(n)} tracked",
            f"Who sponsors {name}?"),
        description=clamp(
            f"{n_companies(n)} publicly sponsor {name}: "
            + ", ".join(r["company"] for r in sponsors)
            + ". Counted from GitHub Sponsors, Open Collective, and company disclosures.",
            DESC_LIMIT),
        canonical_path=f"/sponsors/{proj['slug']}/",
        body=body,
        extra_head=schema + md_alt,
        og_image="/og-sponsors.png",
        og_alt=f"Who sponsors {name}? Corporate open source sponsorships tracked by foropensource",
    )


def build_project_page_md(proj: dict, docs: list[dict], n_offers: int) -> str:
    """Markdown mirror of the project sponsor page, for LLM/agent consumption."""
    slug_by_name = {d["company"].lower(): d["slug"] for d in docs}
    name = proj["name"]
    repo_path = proj["repo_url"].split("github.com/")[-1].rstrip("/")
    sponsors = sorted(proj["sponsors"], key=lambda r: r["company"].lower())
    lines = [
        f"# Who sponsors {name}?",
        "",
        f"{n_companies(len(sponsors))} publicly sponsor [{repo_path}]({proj['repo_url']}), "
        "counted from GitHub Sponsors, Open Collective, and companies' own disclosures.",
        "",
    ]
    for r in sponsors:
        cslug = slug_by_name.get(r["company"].lower())
        link = f"{SITE_URL}/company/{cslug}/" if cslug else r["target_url"]
        via = PLATFORM_LABELS.get(r["platform"], r["platform"].replace("_", " "))
        tname = r["target_name"] or r["target"]
        detail = (f", through {tname}" if tname and tname.lower()
                  not in (name.lower(), repo_path.split("/")[0].lower()) else "")
        usd = ""
        if r["oc_total_donated_usd"]:
            try:
                usd = f", ${float(r['oc_total_donated_usd']):,.0f} donated"
            except ValueError:
                pass
        lines.append(f"- [{r['company']}]({link}) via {via}{detail}{usd}")
    st = proj["stats"]
    if st and (st["github_sponsors_count"] or st["oc_received_12mo_usd"]):
        lines.append("")
        facts = []
        if st["github_sponsors_count"]:
            facts.append(f"{int(st['github_sponsors_count']):,} sponsors on GitHub Sponsors "
                         f"(https://github.com/sponsors/{st['owner']})")
        if st["oc_received_12mo_usd"]:
            oc = f"${int(float(st['oc_received_12mo_usd'])):,} received in the last 12 months on Open Collective"
            if st["oc_slug"]:
                oc += f" (https://opencollective.com/{st['oc_slug']})"
            facts.append(oc)
        lines.append("Funding facts: " + "; ".join(facts) + ".")
    lines += [
        "",
        "Scope: company sponsorships visible publicly and matched to this project. "
        "Individual sponsors, private amounts, and support outside these platforms "
        "are not included.",
        "",
        f"Maintain {name}? Match it against all {n_offers} free-for-open-source "
        f"offers: {SITE_URL}/#match=github.com/{repo_path}",
        "",
        f"HTML version: {SITE_URL}/sponsors/{proj['slug']}/ · "
        f"Data (CC BY-SA 4.0): {REPO_URL}/blob/main/data/exports/company-sponsorships.csv",
        "",
    ]
    return no_em_dash("\n".join(lines))


def build_company_page_md(doc: dict, n_offers: int, discontinued: bool = False) -> str:
    """Markdown mirror of a company page, for LLM/agent consumption."""
    company = doc["company"]
    cats = doc.get("categories") or []
    verified = max((o.get("last_verified", "") for o in doc["offers"]), default="")
    if discontinued:
        lines = [f"# Is {company} still free for open source? No.", "",
                 f"{possessive(short_name(company))} free-for-open-source "
                 f"{'offer has' if len(doc['offers']) == 1 else 'offers have'} been "
                 f"discontinued. Last checked {verified}. Kept on the record so you "
                 "do not waste an application.", ""]
    else:
        lines = [f"# {company} free for open source", "",
                 f"What {short_name(company)} gives open source projects, who "
                 f"qualifies, and how to apply. {len(doc['offers'])} verified "
                 f"{'offer' if len(doc['offers']) == 1 else 'offers'}, last checked "
                 f"{verified}.", ""]
    lines += [f"- Website: {doc['website']}",
              f"- Categories: {', '.join(cat_label(c) for c in cats) or 'n/a'}", ""]
    for o in doc["offers"]:
        elig = o.get("eligibility") or {}
        lines.append(f"## {o.get('product') or company}")
        lines.append("")
        if o.get("what_you_get"):
            lines.append(f"**What you get.** {o['what_you_get']}")
            lines.append("")
        bits = []
        if elig.get("applies_to"):
            bits.append(f"applies to the {elig['applies_to']}")
        if elig.get("osi_license_required"):
            bits.append("OSI-approved license required")
        if elig.get("min_project_age_months"):
            bits.append(f"project at least {elig['min_project_age_months']} month(s) old")
        if elig.get("active_development_required"):
            bits.append("active development required")
        if elig.get("non_commercial_only"):
            bits.append("non-commercial use only")
        if bits or elig.get("notes"):
            joined = "; ".join(bits)
            joined = joined[:1].upper() + joined[1:]
            lines.append("**Who qualifies.** " + joined
                         + (f". {elig['notes']}" if elig.get("notes") else "."))
            lines.append("")
        if o.get("how_to_apply"):
            lines.append(f"**How to apply.** {o['how_to_apply']}")
            lines.append("")
        if o.get("offer_url"):
            lines.append(f"Program page: {o['offer_url']}")
            lines.append("")
        if o.get("verification_source"):
            lines.append(f"Verified {o.get('last_verified', '')} - {o['verification_source']}")
            lines.append("")
    lines += [
        f"Match your repo against all {n_offers} offers: {SITE_URL}/#check",
        "",
        f"HTML version: {SITE_URL}/company/{doc['slug']}/ · "
        f"Data (CC BY 4.0): {SITE_URL}/offers.json",
        "",
    ]
    return no_em_dash("\n".join(lines))


def build_sponsors_page(docs: list[dict], proj_link_by_repo: dict[str, str] | None = None) -> str:
    """League table from company-sponsorships.csv."""
    proj_link_by_repo = proj_link_by_repo or {}
    slug_by_name = {d["company"].lower(): d["slug"] for d in docs}
    counts: dict[str, list[dict]] = defaultdict(list)
    dollars: dict[str, float] = defaultdict(float)
    with SPONSORSHIPS_CSV.open() as f:
        for row in csv.DictReader(f):
            counts[row["company"]].append(row)
            if row["oc_total_donated_usd"]:
                try:
                    dollars[row["company"]] += float(row["oc_total_donated_usd"])
                except ValueError:
                    pass

    ranked = sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0].lower()))
    n_total = sum(len(v) for v in counts.values())

    entries = []
    for rank, (company, rows) in enumerate(ranked, 1):
        slug = slug_by_name.get(company.lower())
        name_html = (
            f'<a href="/company/{esc(slug)}/">{esc(company)}</a>' if slug else esc(company)
        )
        usd = f" &middot; ${dollars[company]:,.0f} via Open Collective" if dollars[company] else ""
        def annot(r: dict) -> str:
            proj = r["matched_catalogue_project"]
            if not proj:
                return ""
            link = proj_link_by_repo.get(r["matched_repo_url"].lower().rstrip("/"))
            label = f'<a href="{link}">{esc(proj)}</a>' if link else esc(proj)
            return f" ({label})" if proj != (r["target_name"] or r["target"]) \
                else (f' &middot; <a href="{link}">who else sponsors it?</a>' if link else "")
        targets = "".join(
            f'<li><a href="{esc(ref_url(r["target_url"]))}" target="_blank" rel="noopener nofollow">'
            f"{esc(r['target_name'] or r['target'])}</a>" + annot(r) + "</li>"
            for r in rows
        )
        entries.append(f"""<details class="sp" id="{esc(company.lower().replace(' ', '-'))}">
  <summary>#{rank} {name_html} <span class="n">&mdash; {len(rows)} sponsored{esc(usd)}</span></summary>
  <ul>{targets}</ul>
</details>""")

    body = f"""<div class="wrap">
<p class="crumbs"><a href="/">Directory</a> &rsaquo; Sponsors</p>
<div class="pagehead">
  <h1>Which companies sponsor the most open source projects?</h1>
  <p class="sub">{len(ranked)} companies with {n_total} publicly visible sponsorships of
  open source projects and maintainers, counted from GitHub Sponsors, Open
  Collective, and companies&rsquo; own public disclosures. Expand a company to see
  who they sponsor.</p>
</div>
<div class="note"><strong>What this measures:</strong> breadth, not dollars.
GitHub Sponsors hides amounts, so a company sponsoring five projects at $10,000
each ranks below one sponsoring fifty at $10. It also misses support that
isn&rsquo;t publicly visible somewhere: undisclosed grants, foundation memberships,
employing maintainers, and free products
(<a href="/">tracked separately in the offers directory</a>).</div>
<div style="margin-top:20px">{''.join(entries)}</div>
<p class="pnote">Data: <a href="{REPO_URL}/blob/main/data/exports/company-sponsorships.csv" target="_blank" rel="noopener">company-sponsorships.csv</a>
(CC BY 4.0). Missing a company&rsquo;s sponsorships? <a href="{REPO_URL}" target="_blank" rel="noopener">Open a pull request</a>.</p>
</div>"""
    schema = breadcrumbs_json_ld(
        ("Directory", "/"), ("Sponsors", "/sponsors/"),
    ) + json_ld_script({
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": "Companies ranked by publicly visible open source sponsorships",
        "numberOfItems": len(ranked),
        "itemListElement": [
            {"@type": "ListItem", "position": rank, "item": {
                "@type": "Organization", "name": company,
                **({"url": f"{SITE_URL}/company/{slug_by_name[company.lower()]}/"}
                   if company.lower() in slug_by_name else {}),
            }} for rank, (company, _rows) in enumerate(ranked, 1)
        ],
    })
    return page(
        title="Which companies sponsor the most open source projects?",
        description=clamp(
            f"League table of {len(ranked)} companies by publicly visible open "
            f"source sponsorships on GitHub Sponsors and Open Collective — "
            f"{n_total} sponsorships counted.", DESC_LIMIT),
        canonical_path="/sponsors/",
        body=body,
        extra_head=schema,
        og_image="/og-sponsors.png",
        og_alt="Which companies sponsor the most open source projects? League table by foropensource",
    )


def build_404() -> str:
    body = f"""<div class="wrap">
<div class="pagehead">
  <h1>Page not found</h1>
  <p class="sub">Company records live at <code>/company/&lt;name&gt;/</code> and categories
  at <code>/category/&lt;name&gt;/</code>. <a href="/">Browse the directory</a> or
  <a href="/#check">match your repo</a> to see what it qualifies for.</p>
</div>
</div>
<script>
if (typeof gtag === 'function') gtag('event', 'page_not_found', {{
  missing_path: location.pathname + location.search,
  referrer: document.referrer || '(none)'
}});
</script>"""
    return page(
        title="Page not found — foropensource",
        description="Page not found.",
        canonical_path="/404.html",
        body=body,
        extra_head='<meta name="robots" content="noindex">\n',
    )


def write_offers_csv(all_docs: list[dict], out_path: Path) -> None:
    cols = ["company", "website", "categories", "product", "offer_url",
            "what_you_get", "eligibility", "how_to_apply", "status",
            "last_verified", "page_url"]
    with out_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for doc in all_docs:
            for o in doc.get("offers") or []:
                w.writerow([
                    doc["company"], doc.get("website", ""),
                    "|".join(doc.get("categories") or []),
                    o.get("product", ""), o.get("offer_url", ""),
                    o.get("what_you_get", "").strip(),
                    eligibility_line(o.get("eligibility") or {}),
                    o.get("how_to_apply", "").strip(),
                    o.get("status", "active"), o.get("last_verified", ""),
                    f"{SITE_URL}/company/{doc['slug']}/",
                ])


def build_llms_txt(docs: list[dict], dead_docs: list[dict], n_offers: int,
                   all_cats: list[str], last_verified: str,
                   projects: list[dict] | None = None) -> str:
    lines = [
        "# foropensource",
        "",
        f"> {len(docs)} companies with {n_offers} verified free offers for open "
        "source projects and maintainers: CI, hosting, monitoring, security, "
        "testing, IDEs, and more. Every offer is automatically re-verified weekly "
        f"(latest pass: {last_verified}). Data is CC BY 4.0.",
        "",
        f"Machine-readable data: [offers.csv]({SITE_URL}/offers.csv) and "
        f"[offers.json]({SITE_URL}/offers.json) (JSON includes discontinued "
        f"offers). Full offer text: [llms-full.txt]({SITE_URL}/llms-full.txt). "
        f"Every company page has a markdown mirror at index.md, e.g. "
        f"{SITE_URL}/company/{docs[0]['slug']}/index.md. "
        f"Source data (YAML): [{REPO_URL}]({REPO_URL}).",
        "",
        "## Categories",
        "",
    ]
    for c in all_cats:
        n = sum(1 for d in docs if c in (d.get("categories") or []))
        lines.append(f"- [Free {cat_label(c)} for open source]"
                     f"({SITE_URL}/category/{c}/): {n_companies(n)}")
    lines += ["", "## Companies", ""]
    for d in docs:
        products = "; ".join(o["product"] for o in d["offers"])
        lines.append(f"- [{d['company']}]({SITE_URL}/company/{d['slug']}/): {products}")
    if dead_docs:
        lines += ["", "## Discontinued offers", ""]
        for d in dead_docs:
            lines.append(f"- [{d['company']}]({SITE_URL}/company/{d['slug']}/): "
                         "discontinued; page lists current alternatives")
    lines += [
        "",
        "## Sponsorship data",
        "",
        f"- [Which companies sponsor the most open source projects?]"
        f"({SITE_URL}/sponsors/): league table from GitHub Sponsors, "
        "Open Collective, and company disclosures",
        "",
    ]
    if projects:
        lines += [
            f"Per-project sponsor pages ({len(projects)} projects; each also has a "
            "markdown mirror at index.md, e.g. "
            f"{SITE_URL}/sponsors/{projects[0]['slug']}/index.md):",
            "",
        ]
        for p in sorted(projects, key=lambda p: p["name"].lower()):
            companies = ", ".join(sorted({r["company"] for r in p["sponsors"]}))
            lines.append(f"- [Who sponsors {p['name']}?]"
                         f"({SITE_URL}/sponsors/{p['slug']}/): {companies}")
        lines.append("")
    return "\n".join(lines)


def build_llms_full_txt(docs: list[dict], n_offers: int, last_verified: str) -> str:
    lines = [
        "# foropensource — all verified free-for-open-source offers",
        "",
        f"> {len(docs)} companies, {n_offers} offers. Latest verification pass: "
        f"{last_verified}. Data CC BY 4.0, source: {REPO_URL}",
        "",
    ]
    for d in docs:
        cats = ", ".join(cat_label(c) for c in (d.get("categories") or []))
        lines += [f"## {d['company']}", "",
                  f"Website: {d.get('website', '')}",
                  f"Categories: {cats}",
                  f"Details: {SITE_URL}/company/{d['slug']}/", ""]
        for o in d["offers"]:
            lines += [f"### {o['product']}", "",
                      f"What you get: {o.get('what_you_get', '').strip()}"]
            elig = eligibility_line(o.get("eligibility") or {})
            if elig:
                lines.append(f"Eligibility: {elig}")
            lines += [f"How to apply: {o.get('how_to_apply', '').strip()}",
                      f"Offer URL: {o.get('offer_url', '')}",
                      f"Last verified: {o.get('last_verified', '')}", ""]
    return "\n".join(lines)


def main() -> int:
    docs, dead_docs = [], []
    for path in sorted(OFFERS_DIR.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text())
        if not doc:
            continue
        normalize_doc(doc)
        doc["slug"] = path.stem
        # Discontinued offers stay in the dataset; companies with at least one
        # active offer render normally, all-discontinued companies get a
        # "graveyard" page with alternatives.
        active = [o for o in doc["offers"] if o.get("status") != "discontinued"]
        if active:
            doc = dict(doc, offers=active)
            docs.append(doc)
        else:
            dead_docs.append(doc)
    docs.sort(key=lambda d: d["company"].lower())
    dead_docs.sort(key=lambda d: d["company"].lower())

    # Stable registry IDs across active + graveyard, by company name.
    for i, d in enumerate(sorted(docs + dead_docs, key=lambda d: d["company"].lower()), 1):
        d["fos_id"] = f"FOS-{i:04d}"

    n_offers = sum(len(d["offers"]) for d in docs)
    for d in docs:
        d["total_offers"] = n_offers
    all_cats = sorted({c for d in docs for c in (d.get("categories") or [])})
    last_verified = max(
        (o.get("last_verified", "") for d in docs for o in d["offers"]), default=""
    )

    def doc_lastmod(d: dict) -> str:
        return max((o.get("last_verified", "") for o in d["offers"]),
                   default="") or last_verified

    OUT_DIR.mkdir(exist_ok=True)
    (OUT_DIR / "index.html").write_text(build_index(docs, n_offers, all_cats, last_verified))

    urls = [("/", last_verified)]
    for d in docs:
        out = OUT_DIR / "company" / d["slug"]
        out.mkdir(parents=True, exist_ok=True)
        (out / "index.html").write_text(build_company_page(d))
        (out / "index.md").write_text(build_company_page_md(d, n_offers))
        urls.append((f"/company/{d['slug']}/", doc_lastmod(d)))
    for d in dead_docs:
        out = OUT_DIR / "company" / d["slug"]
        out.mkdir(parents=True, exist_ok=True)
        (out / "index.html").write_text(build_discontinued_page(d, docs))
        (out / "index.md").write_text(
            build_company_page_md(d, n_offers, discontinued=True))
        urls.append((f"/company/{d['slug']}/", doc_lastmod(d)))
    for cat in all_cats:
        cat_docs = [d for d in docs if cat in (d.get("categories") or [])]
        cat_dead = [d for d in dead_docs if cat in (d.get("categories") or [])]
        out = OUT_DIR / "category" / cat
        out.mkdir(parents=True, exist_ok=True)
        (out / "index.html").write_text(
            build_category_page(cat, cat_docs, len(docs), cat_dead))
        urls.append((f"/category/{cat}/",
                     max(doc_lastmod(d) for d in cat_docs)))
    if SPONSORSHIPS_CSV.is_file():
        projects = load_sponsor_projects()
        proj_link_by_repo = {
            p["repo_url"].lower().rstrip("/"): f"/sponsors/{p['slug']}/" for p in projects
        }
        out = OUT_DIR / "sponsors"
        out.mkdir(parents=True, exist_ok=True)
        (out / "index.html").write_text(build_sponsors_page(docs, proj_link_by_repo))
        urls.append(("/sponsors/", last_verified))
        for p in projects:
            pout = out / p["slug"]
            pout.mkdir(parents=True, exist_ok=True)
            (pout / "index.html").write_text(build_project_page(p, docs, n_offers))
            (pout / "index.md").write_text(build_project_page_md(p, docs, n_offers))
            urls.append((f"/sponsors/{p['slug']}/", last_verified))
    else:
        projects = []

    # Per-company badges: /badge/<slug>.svg (44 px) and -small.svg (20 px).
    # Lapsed companies get the plain "listed" mark, so an embedded badge never
    # breaks and never claims an offer that has ended.
    badge_out = OUT_DIR / "badge"
    badge_out.mkdir(exist_ok=True)
    for d, v in [(d, badge_variant(d)) for d in docs] + [(d, "listed") for d in dead_docs]:
        for suffix in ("", "-small"):
            (badge_out / f"{d['slug']}{suffix}.svg").write_bytes(
                (BADGES_DIR / f"{v}{suffix}.svg").read_bytes())

    (OUT_DIR / "CNAME").write_text("foropensource.com\n")
    (OUT_DIR / "404.html").write_text(build_404())
    for og_name in ("og.png", "og-sponsors.png"):
        og_src = ROOT / "assets" / og_name
        if og_src.is_file():
            (OUT_DIR / og_name).write_bytes(og_src.read_bytes())

    # Machine-readable exports. offers.json includes discontinued offers and slugs.
    all_docs = []
    for p in sorted(OFFERS_DIR.glob("*.yaml")):
        d = yaml.safe_load(p.read_text())
        if d:
            normalize_doc(d)
            d["slug"] = p.stem
            all_docs.append(d)
    (OUT_DIR / "offers.json").write_text(json.dumps(all_docs, indent=1))
    write_offers_csv(all_docs, OUT_DIR / "offers.csv")
    (OUT_DIR / "llms.txt").write_text(
        build_llms_txt(docs, dead_docs, n_offers, all_cats, last_verified, projects))
    (OUT_DIR / "llms-full.txt").write_text(
        build_llms_full_txt(docs, n_offers, last_verified))
    rules = yaml.safe_load(RULES_PATH.read_text())
    (OUT_DIR / "rules.json").write_text(json.dumps(rules, indent=1))
    (OUT_DIR / "robots.txt").write_text(
        f"# Machine-readable index for LLM agents: {SITE_URL}/llms.txt\n"
        f"# Full offer text: {SITE_URL}/llms-full.txt\n"
        f"# Structured data: {SITE_URL}/offers.json, {SITE_URL}/offers.csv\n"
        f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n"
    )
    url_entries = "\n".join(
        f"  <url><loc>{SITE_URL}{u}</loc><lastmod>{mod}</lastmod></url>"
        for u, mod in urls
    )
    (OUT_DIR / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{url_entries}\n</urlset>\n"
    )
    print(f"Wrote _site: {len(docs)} companies ({len(dead_docs)} discontinued), "
          f"{n_offers} offers, {len(urls)} pages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
