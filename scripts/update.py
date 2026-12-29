#!/usr/bin/env python3
"""Fetch live open EU, UK, and US government IT, software, cloud, and
cybersecurity tenders from bidsdato.com and regenerate data/*.csv, data/*.json,
TENDERS.md, and README.md.

Zero third-party dependencies (Python 3.11+ standard library only).
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

BASE_URL = "https://bidsdato.com"
REPO_URL = "https://github.com/urbanodx/eu-us-gov-it-tenders-2027"
RAW_BASE = "https://raw.githubusercontent.com/urbanodx/eu-us-gov-it-tenders-2027/pro"
UTM_QUERY = "utm_source=github&utm_medium=repo&utm_campaign=eu-us-gov-it-tenders-2027"
USER_AGENT = f"urbanodx-eu-us-gov-it-tenders/1.0 (+{REPO_URL})"

REQUEST_TIMEOUT = 25
DELAY_SECONDS = 0.22
MIN_TOTAL_TENDERS = 100
MIN_COUNTRIES = 8

COUNTRY_HUBS: list[tuple[str, str, str, str]] = [
    ("us", "United States", "/us/category/it-software", "SAM.gov"),
    ("uk", "United Kingdom", "/uk/category/it-software", "Find a Tender & Contracts Finder (OGL v3.0)"),
    ("de", "Germany", "/de/branche/it-software", "TED & Datenservice Oeffentlicher Einkauf"),
    ("fr", "France", "/fr/categorie/it-software", "TED & BOAMP"),
    ("es", "Spain", "/es/categoria/it-software", "TED & PLACSP"),
    ("it", "Italy", "/it/settore/it-software", "TED & ANAC"),
    ("nl", "Netherlands", "/nl/sector/it-software", "TED & TenderNed (CC0)"),
    ("ie", "Ireland", "/ie/category/it-software", "TED"),
    ("be", "Belgium", "/be/categorie/it-software", "TED"),
    ("at", "Austria", "/at/branche/it-software", "TED"),
    ("pt", "Portugal", "/pt/categoria/it-software", "TED"),
    ("ch", "Switzerland", "/ch/branche/it-software", "TED"),
]

US_IT_NAICS: list[tuple[str, str]] = [
    ("541511", "Custom Computer Programming Services"),
    ("541512", "Computer Systems Design Services"),
    ("541519", "Other Computer Related Services"),
    ("518210", "Computing Infrastructure, Data Processing & Cloud"),
]

ROW_LI_RE = re.compile(r'<li class="row">(.*?)</li>', re.S)
TITLE_LINK_RE = re.compile(
    r'<h3 class="row-title">\s*<a href="([^"]+)">(.*?)</a>\s*</h3>', re.S
)
META_P_RE = re.compile(r'<p class="row-meta">(.*?)</p>', re.S)
WHO_RE = re.compile(r'<span class="who">(.*?)</span>', re.S)
VAL_RE = re.compile(r'<span class="value">(.*?)</span>', re.S)
TIME_RE = re.compile(r'<time datetime="([^"]+)"', re.S)
SPAN_RE = re.compile(r"<span(?:\s+class=\"([^\"]*)\"[^>]*)?>(.*?)</span>", re.S)
JSON_LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
HUB_STATS_RE = re.compile(r'<ul class="stats hub-stats">(.*?)</ul>', re.S)
LI_RE = re.compile(r"<li>(.*?)</li>", re.S)
B_RE = re.compile(r"<b>(.*?)</b>", re.S)
TAG_STRIP_RE = re.compile(r"<[^>]+>")


def clean_text(value: str) -> str:
    text = TAG_STRIP_RE.sub("", value or "")
    text = html.unescape(text)
    text = text.replace("\u2014", " - ").replace("\u2013", "-").replace("\xa0", " ").replace("\u202f", " ")
    return re.sub(r"\s+", " ", text).strip()


def truncate_words(value: str, limit: int) -> str:
    text = clean_text(value)
    if len(text) <= limit:
        return text
    cut = text[: limit - 3].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or text[: limit - 3]) + "..."


def md_escape(value: str) -> str:
    return clean_text(value).replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def with_utm(path_or_url: str) -> str:
    url = path_or_url if path_or_url.startswith("http") else f"{BASE_URL}{path_or_url}"
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{UTM_QUERY}"


def fetch_text(url: str, retries: int = 2) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,text/csv,application/json;q=0.9,*/*;q=0.8",
        },
    )
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                raise
            time.sleep(0.6 * (attempt + 1))
    assert last_err is not None
    raise last_err


def parse_value_eur_approx(raw: str) -> float:
    """Convert localized money strings (€298.507, £83,333, 1,2 Mio. €, $450,000) into rough EUR for sorting."""
    if not raw:
        return 0.0
    s = clean_text(raw)
    rate = 1.0
    if "£" in s or "GBP" in s.upper():
        rate = 1.18
    elif "$" in s or "USD" in s.upper():
        rate = 0.92
    elif "CHF" in s.upper():
        rate = 1.05

    mult = 1.0
    low = s.lower()
    if any(k in low for k in ("bn", "mrd", "milliard", "billion", "mil milhões")):
        mult = 1_000_000_000.0
    elif any(k in low for k in ("mio", "million", "millones", "milioni", "mln", " m ", "m€", "m£", "m$")):
        mult = 1_000_000.0
    elif re.search(r"\d\s*k\b", low):
        mult = 1_000.0

    m = re.search(r"\d[\d.,'\s]*\d|\d", s)
    if not m:
        return 0.0
    num = m.group(0).replace(" ", "").replace("'", "")
    if mult > 1.0:
        num = num.replace(",", ".")
        if num.count(".") > 1:
            parts = num.split(".")
            num = "".join(parts[:-1]) + "." + parts[-1]
    else:
        # Handle 298.507 vs 83,333 vs 120.000,50 vs 120,000.50
        if "." in num and "," in num:
            if num.rfind(",") > num.rfind("."):
                num = num.replace(".", "").replace(",", ".")
            else:
                num = num.replace(",", "")
        elif "." in num:
            parts = num.split(".")
            if all(len(p) == 3 for p in parts[1:]):
                num = "".join(parts)
        elif "," in num:
            parts = num.split(",")
            if all(len(p) == 3 for p in parts[1:]):
                num = "".join(parts)
            else:
                num = num.replace(",", ".")
    try:
        return float(num) * mult * rate
    except ValueError:
        return 0.0


def extract_itemlist_count(body: str, fallback: int) -> int:
    for block in JSON_LD_RE.findall(body):
        try:
            obj = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("@type") == "ItemList":
            n = obj.get("numberOfItems")
            if isinstance(n, int):
                return n
    return fallback


def extract_hub_stats(body: str, open_fallback: int) -> dict[str, Any]:
    open_count = extract_itemlist_count(body, open_fallback)
    closing_7d = 0
    stated_total = ""
    m = HUB_STATS_RE.search(body)
    if m:
        lis = LI_RE.findall(m.group(1))
        for idx, li in enumerate(lis):
            txt = clean_text(li)
            bolds = [clean_text(b) for b in B_RE.findall(li)]
            if idx == 0 and bolds and open_count == open_fallback:
                digits = re.sub(r"[^\d]", "", bolds[0])
                if digits:
                    open_count = int(digits)
            elif idx == 1 and bolds:
                digits = re.sub(r"[^\d]", "", bolds[0])
                if digits:
                    closing_7d = int(digits)
            elif bolds and any(sym in bolds[0] for sym in ("€", "£", "$", "CHF")):
                stated_total = bolds[0]
    return {
        "open_count": open_count,
        "closing_7d": closing_7d,
        "stated_total": stated_total,
    }


def parse_tender_rows(
    body: str,
    *,
    country_code: str,
    country_name: str,
    source_name: str,
    naics_code: str = "",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for li in ROW_LI_RE.findall(body):
        m_title = TITLE_LINK_RE.search(li)
        if not m_title:
            continue
        href = m_title.group(1).strip()
        title = clean_text(m_title.group(2))
        if not href.startswith("/") or not title:
            continue

        buyer = ""
        m_who = WHO_RE.search(li)
        if m_who:
            buyer = clean_text(m_who.group(1))

        value_str = ""
        m_val = VAL_RE.search(li)
        if m_val:
            value_str = clean_text(m_val.group(1))

        deadline_iso = ""
        m_time = TIME_RE.search(li)
        if m_time:
            deadline_iso = m_time.group(1).strip()

        location = ""
        m_meta = META_P_RE.search(li)
        if m_meta:
            cleaned_meta = WHO_RE.sub("", VAL_RE.sub("", m_meta.group(1)))
            for cls, inner in SPAN_RE.findall(cleaned_meta):
                val = clean_text(inner)
                if val and not cls:
                    location = val
                    break

        slug_part = href.rstrip("/").rsplit("/", 1)[-1]
        tender_id = f"{country_code}:{slug_part.split('-', 1)[0]}"
        rows.append(
            {
                "id": tender_id,
                "country_code": country_code.upper(),
                "country": country_name,
                "title": title,
                "buyer": buyer,
                "location": location,
                "estimated_value": value_str,
                "value_eur_approx": round(parse_value_eur_approx(value_str), 2),
                "deadline_iso": deadline_iso,
                "deadline_date": deadline_iso[:10] if len(deadline_iso) >= 10 else "",
                "naics": naics_code,
                "source": source_name,
                "url": with_utm(href),
                "canonical_url": f"{BASE_URL}{href}",
            }
        )
    return rows


def fetch_thresholds() -> list[dict[str, str]]:
    try:
        raw = fetch_text(f"{BASE_URL}/data/public-procurement-statistics.csv")
    except Exception as exc:
        print(f"WARN thresholds csv: {exc}", file=sys.stderr)
        return []
    reader = csv.DictReader(io.StringIO(raw))
    out: list[dict[str, str]] = []
    for row in reader:
        if row.get("kind") == "threshold" and row.get("country") in (
            "European Union",
            "United Kingdom",
            "United States",
        ):
            out.append(
                {
                    "country": clean_text(row.get("country", "")),
                    "portal": clean_text(row.get("portal", "")),
                    "metric": clean_text(row.get("metric", "")),
                    "value": clean_text(row.get("value", "")),
                    "unit": clean_text(row.get("unit", "")),
                    "period": clean_text(row.get("period", "")),
                }
            )
    return out


def write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def build_tenders_md(generated_at: str, tenders: list[dict[str, Any]]) -> str:
    lines = [
        "# Open EU, UK and US Government IT & Software Tenders",
        "",
        f"Snapshot refreshed: `{generated_at}` | Deduplicated open tenders sampled: **{len(tenders):,}** across 12 European & US markets | Powered by [BidFinder (bidsdato.com)]({with_utm('/')}).",
        "",
        "| Country | Title | Buyer | Estimated Value | Deadline | Link |",
        "|---|---|---|---|---|---|",
    ]
    for t in tenders:
        val = md_escape(t["estimated_value"]) if t["estimated_value"] else "-"
        lines.append(
            f"| {t['country_code']} | {md_escape(truncate_words(t['title'], 110))} | {md_escape(truncate_words(t['buyer'], 70)) or '-'} | {val} | {t['deadline_date'] or '-'} | [View]({t['url']}) |"
        )
    lines.append("")
    return "\n".join(lines)


def build_readme(
    generated_at: str,
    country_rows: list[dict[str, Any]],
    naics_rows: list[dict[str, Any]],
    tenders: list[dict[str, Any]],
    thresholds: list[dict[str, str]],
) -> str:
    total_open = sum(c["open_it_tenders"] for c in country_rows)
    total_closing_7d = sum(c["closing_7d"] for c in country_rows)
    with_val = sum(1 for t in tenders if t["estimated_value"])

    # Prioritize tenders with stated contract value (largest first), then soonest valid deadlines
    valued = sorted(
        [t for t in tenders if t["value_eur_approx"] > 0],
        key=lambda x: (-x["value_eur_approx"], x["deadline_date"] or "9999-99-99"),
    )
    unvalued = sorted(
        [t for t in tenders if t["value_eur_approx"] <= 0],
        key=lambda x: (x["deadline_date"] or "9999-99-99", x["country_code"]),
    )
    top_100 = (valued + unvalued)[:100]

    lines = [
        "# EU, UK & US Government IT and Software Tenders 2027 (Weekly Open Dataset)",
        "",
        f"A weekly-updated open dataset of live public-sector **IT, software, cloud, and cybersecurity tenders** across **10 EU countries, the United Kingdom, and the United States (SAM.gov)**, aggregated from official government procurement portals by [BidFinder (bidsdato.com)]({with_utm('/')}).",
        "",
        "## Live Snapshot",
        "",
        f"- **Dataset refreshed (UTC):** `{generated_at}`",
        f"- **Live open IT & software tenders across 12 tracked markets:** {total_open:,} ({total_closing_7d:,} closing within 7 days)",
        f"- **Sampled open tenders in this repo:** {len(tenders):,} ({with_val:,} with stated estimated contract value)",
        f"- **Browse all 17 countries, email alerts & AI MCP connector:** [bidsdato.com]({with_utm('/')}) | [Tender PDF checker]({with_utm('/check-tender')}) | [Claude / ChatGPT MCP]({with_utm('/connect')})",
        "",
        "## Files in This Repository",
        "",
        "- [TENDERS.md](TENDERS.md): Complete Markdown table of all sampled open EU, UK, and US IT tenders",
        "- [data/countries.csv](data/countries.csv): Country-level live open IT tender counts, 7-day deadlines, and official portal sources",
        "- [data/tenders.csv](data/tenders.csv): UTF-8 CSV for spreadsheets, pandas, DuckDB, and CRM/pipeline imports",
        "- [data/tenders.json](data/tenders.json): Structured JSON with country summaries, NAICS breakdowns, and tender records",
        "",
        "## Open IT & Software Tenders by Country",
        "",
        "| Country | Open IT Tenders | Closing in 7d | Stated Hub Total | Official Portal(s) | Browse Live |",
        "|---|---:|---:|---|---|---|",
    ]
    for c in country_rows:
        lines.append(
            f"| {md_escape(c['country'])} (`{c['country_code']}`) | {c['open_it_tenders']:,} | {c['closing_7d']:,} | {md_escape(c['stated_total']) or '-'} | {md_escape(c['source'])} | [Browse]({c['url']}) |"
        )

    if naics_rows:
        lines.extend(
            [
                "",
                "## US Federal IT NAICS Snapshot (SAM.gov)",
                "",
                "| NAICS | Description | Open Federal Bids | Browse Live |",
                "|---|---|---:|---|",
            ]
        )
        for n in naics_rows:
            lines.append(
                f"| `{n['naics']}` | {md_escape(n['description'])} | {n['open_bids']:,} | [Browse]({n['url']}) |"
            )

    lines.extend(
        [
            "",
            "## Top 100 Highlighted Open IT & Software Tenders",
            "",
            f"Sorted by stated estimated contract value first, then upcoming submission deadline. See [TENDERS.md](TENDERS.md) for all {len(tenders):,} sampled rows, or search across 17 countries at [bidsdato.com]({with_utm('/')}).",
            "",
            "| Country | Tender | Public Buyer | Stated Value | Deadline | Link |",
            "|---|---|---|---|---|---|",
        ]
    )
    for t in top_100:
        val = md_escape(t["estimated_value"]) if t["estimated_value"] else "-"
        lines.append(
            f"| {t['country_code']} | {md_escape(truncate_words(t['title'], 105))} | {md_escape(truncate_words(t['buyer'], 65)) or '-'} | {val} | {t['deadline_date'] or '-'} | [View]({t['url']}) |"
        )

    if thresholds:
        lines.extend(
            [
                "",
                "## Official 2026-2027 Public Procurement Thresholds",
                "",
                f"Source: [BidFinder Public Procurement Statistics]({with_utm('/data/public-procurement-statistics')}) (official EU Commission, UK PPN 023, and US FAR rules).",
                "",
                "| Jurisdiction | Portal | Threshold Scope | Amount | Period |",
                "|---|---|---|---:|---|",
            ]
        )
        for th in thresholds[:12]:
            amt = f"{th['value']} {th['unit']}".strip()
            lines.append(
                f"| {md_escape(th['country'])} | {md_escape(th['portal'])} | {md_escape(th['metric'])} | {md_escape(amt)} | {md_escape(th['period'])} |"
            )

    lines.extend(
        [
            "",
            "## Quickstart: Load in Python or CLI",
            "",
            "### Download CSV / JSON",
            "",
            "```bash",
            f"curl -sSLO {RAW_BASE}/data/tenders.csv",
            f"curl -sSLO {RAW_BASE}/data/countries.csv",
            f"curl -sSLO {RAW_BASE}/data/tenders.json",
            "```",
            "",
            "### Query with Python (stdlib only)",
            "",
            "```python",
            "import csv, urllib.request",
            "",
            f'url = "{RAW_BASE}/data/tenders.csv"',
            'rows = list(csv.DictReader(urllib.request.urlopen(url).read().decode("utf-8").splitlines()))',
            'big = [r for r in rows if float(r["value_eur_approx"] or 0) >= 250000]',
            'for r in big[:10]:',
            '    print(f"{r[\'country_code\']} | {r[\'estimated_value\']} | {r[\'deadline_date\']} | {r[\'title\'][:70]} | {r[\'canonical_url\']}")',
            "```",
            "",
            "### Query with jq",
            "",
            "```bash",
            f"curl -sS {RAW_BASE}/data/tenders.json | \\",
            "  jq -r '.tenders[] | select(.country_code == \"UK\" or .country_code == \"US\") | \"\\(.country_code)\\t\\(.deadline_date)\\t\\(.estimated_value)\\t\\(.title)\\t\\(.canonical_url)\"' | head -n 20",
            "```",
            "",
            "## Connect Live From Claude, ChatGPT or via RSS / Data API",
            "",
            f"BidFinder exposes a live remote MCP server (`https://bidsdato.com/mcp`, see [setup guide]({with_utm('/connect')})), a [Public Tender Data API]({with_utm('/api-docs')}), and per-country RSS feeds (`/us/feed.xml`, `/uk/feed.xml`, `/de/feed.xml`, `/fr/feed.xml`, `/es/feed.xml`).",
            "",
            "## Attribution & License",
            "",
            "- **Official government data sources:** EU Tenders Electronic Daily (TED), US SAM.gov, UK Find a Tender & Contracts Finder ([Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/)), Germany Datenservice Oeffentlicher Einkauf, France BOAMP, Spain PLACSP, Italy ANAC, and Netherlands TenderNed (CC0 1.0). Always confirm final deadlines and bid documents on the official portal linked from each BidFinder page.",
            f"- **Update cadence:** Automatically refreshed every Monday at `08:15 UTC` from live open notices on [BidFinder]({with_utm('/')}).",
            "- **License:** Scripts and tooling are released under the [MIT License](LICENSE). Underlying government tender notices remain under their respective official open-data licences.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    generated_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    country_rows: list[dict[str, Any]] = []
    tenders_by_id: dict[str, dict[str, Any]] = {}

    # 1. Fetch all 12 EU + UK + US IT/software category hubs
    for cc, country_name, path, source_name in COUNTRY_HUBS:
        try:
            body = fetch_text(f"{BASE_URL}{path}")
            rows = parse_tender_rows(
                body,
                country_code=cc,
                country_name=country_name,
                source_name=source_name,
            )
            stats = extract_hub_stats(body, len(rows))
            country_rows.append(
                {
                    "country_code": cc.upper(),
                    "country": country_name,
                    "open_it_tenders": stats["open_count"],
                    "closing_7d": stats["closing_7d"],
                    "stated_total": stats["stated_total"],
                    "sampled_rows": len(rows),
                    "source": source_name,
                    "url": with_utm(path),
                    "canonical_url": f"{BASE_URL}{path}",
                }
            )
            for r in rows:
                if r["id"] not in tenders_by_id:
                    tenders_by_id[r["id"]] = r
        except Exception as exc:
            print(f"WARN country {cc}: {exc}", file=sys.stderr)
        time.sleep(DELAY_SECONDS)

    # 2. Enrich US IT coverage with 4 core SAM.gov IT NAICS hubs
    naics_rows: list[dict[str, Any]] = []
    for code, desc in US_IT_NAICS:
        path = f"/us/naics/{code}"
        try:
            body = fetch_text(f"{BASE_URL}{path}")
            rows = parse_tender_rows(
                body,
                country_code="us",
                country_name="United States",
                source_name="SAM.gov",
                naics_code=code,
            )
            open_n = extract_itemlist_count(body, len(rows))
            naics_rows.append(
                {
                    "naics": code,
                    "description": desc,
                    "open_bids": open_n,
                    "sampled_rows": len(rows),
                    "url": with_utm(path),
                    "canonical_url": f"{BASE_URL}{path}",
                }
            )
            for r in rows:
                if r["id"] not in tenders_by_id:
                    tenders_by_id[r["id"]] = r
                elif not tenders_by_id[r["id"]]["naics"]:
                    tenders_by_id[r["id"]]["naics"] = code
        except Exception as exc:
            print(f"WARN naics {code}: {exc}", file=sys.stderr)
        time.sleep(DELAY_SECONDS)

    country_rows.sort(key=lambda x: (-x["open_it_tenders"], x["country"]))
    tenders = sorted(
        tenders_by_id.values(),
        key=lambda x: (
            -x["value_eur_approx"],
            x["deadline_date"] or "9999-99-99",
            x["country_code"],
        ),
    )

    if len(tenders) < MIN_TOTAL_TENDERS or len(country_rows) < MIN_COUNTRIES:
        print(
            f"ERROR: sampled {len(tenders)} tenders across {len(country_rows)} countries "
            f"(floor: {MIN_TOTAL_TENDERS} tenders, {MIN_COUNTRIES} countries); refusing overwrite.",
            file=sys.stderr,
        )
        return 1

    thresholds = fetch_thresholds()

    write_csv(
        DATA_DIR / "countries.csv",
        [
            "country_code",
            "country",
            "open_it_tenders",
            "closing_7d",
            "stated_total",
            "sampled_rows",
            "source",
            "canonical_url",
        ],
        country_rows,
    )
    tender_fields = [
        "id",
        "country_code",
        "country",
        "title",
        "buyer",
        "location",
        "estimated_value",
        "value_eur_approx",
        "deadline_date",
        "deadline_iso",
        "naics",
        "source",
        "canonical_url",
    ]
    write_csv(DATA_DIR / "tenders.csv", tender_fields, tenders)

    (DATA_DIR / "tenders.json").write_text(
        json.dumps(
            {
                "refreshed_at": generated_at,
                "source": BASE_URL,
                "countries": country_rows,
                "us_it_naics": naics_rows,
                "count": len(tenders),
                "tenders": [{k: r[k] for k in tender_fields} for r in tenders],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    (ROOT / "TENDERS.md").write_text(build_tenders_md(generated_at, tenders), encoding="utf-8")
    (ROOT / "README.md").write_text(
        build_readme(generated_at, country_rows, naics_rows, tenders, thresholds),
        encoding="utf-8",
    )

    print(
        f"OK: {len(country_rows)} countries, {len(tenders)} unique open IT tenders "
        f"({sum(1 for t in tenders if t['estimated_value'])} with stated value)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
