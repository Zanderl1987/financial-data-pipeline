#!/usr/bin/env python3
"""
Institutional Holdings Pipeline — SEC 13F Filings.

Parses 13F-HR quarterly filings from SEC EDGAR for a curated list of
major institutional investors. Shows what each institution holds, at what
value, and how their positions change quarter over quarter.

Uses the SEC EDGAR EFTS (Electronic Full-Text Search) API directly.
No API key required. Please include a user-agent in requests per SEC policy
(set EDGAR_USER_AGENT in .env, e.g. "YourName your@email.com").

Institutions tracked: see INSTITUTIONS (20 filers, each CIK checked against
its SEC-registered name on every run).

Exit code: 1 when a filer is wrong or unreachable, has no 13F-HR filings, or
has a filing that could not be fetched or parsed (rows that did land are still
written), so run_all shows FAIL instead of a silent partial PASS.

CLI:
  python institutional_pipeline.py             # last 4 quarters
  python institutional_pipeline.py --backfill  # last 12 quarters (~3 years)
  python institutional_pipeline.py --quarters 8

Output:
  storage/raw/institutional/institutional_holdings_{mode}_{YYYYMMDD}.parquet
"""

import argparse
import datetime
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

import pandas as pd
import requests
from dotenv import load_dotenv
from storage_utils import write_partitioned

load_dotenv()

EDGAR_USER_AGENT = os.environ.get("EDGAR_USER_AGENT", "financial-data-pipeline contact@example.com")
BASE_URL = "https://data.sec.gov"
EFTS_URL = "https://efts.sec.gov"
BASE_DIR = os.path.join("storage", "raw", "institutional")
REQUEST_INTERVAL = 0.15  # SEC asks for max ~10 req/sec
MAX_RETRIES = 3

# Major 13F filers: label -> (CIK, text the SEC-registered filer name must contain).
# The name check is load-bearing. Until 2026-12-14 six of these CIKs belonged to
# other entities (ARK ETF Trust, DFJ Athena, GeoEye, a private person, Enterprise
# Products) and "Two Sigma" was really Duquesne Family Office, whose holdings were
# stored under the wrong label for three years. main() refuses a filer whose
# registered name does not match. Successor filers (verified 2026-12-14):
#   BlackRock   -> BlackRock, Inc. 2012383 (old 1364742 is BlackRock Finance, no 13F since 2024-08)
#   Greenlight  -> DME Capital Management 1489933 (Greenlight Capital Inc's last 13F was
#                  2024-02; DME's next one shares 36 of its 40 CUSIPs)
#   Pershing    -> Pershing Square Inc. 2026053 (the L.P. files 13F-NT naming it, since 2026-08)
#   Vanguard    -> Vanguard Group files 13F-NT since 2026-05; its holdings are split
#                  across six managers, the two largest tracked here.
INSTITUTIONS = {
    "Berkshire Hathaway":      ("0001067983", "BERKSHIRE HATHAWAY"),
    "Vanguard Group":          ("0000102909", "VANGUARD GROUP"),
    "Vanguard Capital Mgmt":   ("0002100119", "VANGUARD CAPITAL MANAGEMENT"),
    "Vanguard Portfolio Mgmt": ("0002100121", "VANGUARD PORTFOLIO MANAGEMENT"),
    "BlackRock":               ("0002012383", "BLACKROCK, INC."),
    "FMR LLC (Fidelity)":      ("0000315066", "FMR LLC"),
    "State Street":            ("0000093751", "STATE STREET CORP"),
    "ARK Investment Mgmt":     ("0001697748", "ARK INVESTMENT MANAGEMENT"),
    "Bridgewater Associates":  ("0001350694", "BRIDGEWATER ASSOCIATES"),
    "Citadel Advisors":        ("0001423053", "CITADEL ADVISORS"),
    "D.E. Shaw":               ("0001009207", "D. E. SHAW"),
    "Two Sigma Investments":   ("0001179392", "TWO SIGMA INVESTMENTS"),
    "Third Point LLC":         ("0001040273", "THIRD POINT"),
    "Pershing Square Capital": ("0002026053", "PERSHING SQUARE"),
    "Coatue Management":       ("0001135730", "COATUE MANAGEMENT"),
    "Tiger Global Mgmt":       ("0001167483", "TIGER GLOBAL MANAGEMENT"),
    "Viking Global Investors": ("0001103804", "VIKING GLOBAL INVESTORS"),
    "Greenlight Capital":      ("0001489933", "DME CAPITAL MANAGEMENT"),
    "Baupost Group":           ("0001061768", "BAUPOST GROUP"),
    "Point72 Asset Mgmt":      ("0001603466", "POINT72 ASSET MANAGEMENT"),
}

# Form 13F reported <value> in thousands of dollars until the SEC's amended form took
# effect on 2023-01-03; filings from then on report whole dollars. Verified on
# Berkshire's AAPL lines: filed 2022-11-14 -> $0.1382/share raw (thousands), filed
# 2023-02-14 -> $129.93/share raw (dollars).
DOLLAR_VALUES_FROM = "2023-01-03"
# Not every filer switched: Baupost's 2026 filings still report thousands (Alphabet
# 949,931 sh at "323,679"). So each filing's units are read from its own share
# lines: in dollars, the median value per share is a real price ($10+ for any
# portfolio); in thousands it is price/1000 (Baupost: 0.34). The date rule only
# decides a filing with no share lines.
THOUSANDS_BELOW_PER_SHARE = 1.0


def _value_units(rows, filed_date):
    """'thousands' or 'dollars' for one filing's raw <value> figures."""
    ratios = sorted(r["value_usd"] / r["shares"] for r in rows
                    if r["share_type"] == "SH" and r["value_usd"] and r["shares"])
    if ratios:
        return "thousands" if ratios[len(ratios) // 2] < THOUSANDS_BELOW_PER_SHARE else "dollars"
    return "dollars" if (filed_date or "") >= DOLLAR_VALUES_FROM else "thousands"


def filer_matches(expected, sec_name):
    """True when the SEC-registered filer name contains the expected text."""
    return expected.upper() in (sec_name or "").upper()


def make_headers(host=None):
    return {
        "User-Agent": EDGAR_USER_AGENT,
        "Accept-Encoding": "gzip, deflate",
        **({"Host": host} if host else {}),
    }


def get_with_backoff(url, headers=None):
    h = headers if headers is not None else make_headers()
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, headers=h, timeout=30)
            if resp.status_code == 200:
                return resp
            if resp.status_code == 429:
                wait = 30 * attempt
                print(f"    429 rate limit. Waiting {wait}s.")
                time.sleep(wait)
            elif resp.status_code >= 500:
                # EDGAR's archive throws occasional 502/504s; one cost Tiger Global a
                # quarter on 2026-12-14. Retry before giving up.
                print(f"    HTTP {resp.status_code} (attempt {attempt}): {url}")
                time.sleep(5 * attempt)
            elif resp.status_code == 404:
                return None
            else:
                print(f"    HTTP {resp.status_code}: {url}")
                return None
        except requests.RequestException as exc:
            print(f"    Request error (attempt {attempt}): {exc}")
            time.sleep(10 * attempt)
    return None


def cik_int(cik_str):
    """Return integer CIK (strips leading zeros) for use in www.sec.gov URLs."""
    return str(int(cik_str))


def _13f_hr(block):
    """13F-HR filings, in the given order, from one columnar submissions block."""
    return [{"accession": accession, "filed_date": filed}
            for form, accession, filed in zip(block.get("form", []),
                                              block.get("accessionNumber", []),
                                              block.get("filingDate", []))
            if form == "13F-HR"]


def get_filer(cik, want=None):
    """Return (SEC-registered name, 13F-HR filings newest first) for a CIK.
    Name is None when the submissions file could not be fetched.

    The submissions file's "recent" block holds only the latest ~1,000 filings of
    any form. Busy filers fall out of it fast (FMR: four 13F-HRs, so a 14-quarter
    rebuild on 2026-12-14 silently got four), so older pages are read while
    fewer than `want` filings have been found."""
    headers = make_headers("data.sec.gov")
    resp = get_with_backoff(f"{BASE_URL}/submissions/CIK{cik}.json", headers=headers)
    if not resp:
        return None, []

    data = resp.json()
    filings = _13f_hr(data.get("filings", {}).get("recent", {}))
    for page in data.get("filings", {}).get("files", []):
        if want is None or len(filings) >= want:
            break
        time.sleep(REQUEST_INTERVAL)
        older = get_with_backoff(f"{BASE_URL}/submissions/{page['name']}", headers=headers)
        if older:
            filings.extend(_13f_hr(older.json()))
    return data.get("name"), filings


def get_filing_doc_names(cik, accession):
    """
    Get filenames in a filing directory by parsing the HTML directory listing.
    Returns list of filename strings (e.g. ['53405.xml', 'primary_doc.xml']).
    EDGAR doesn't provide an index JSON — parse the directory HTML instead.
    """
    acc_nodash = accession.replace("-", "")
    cik_url = cik_int(cik)
    url = (f"https://www.sec.gov/Archives/edgar/data/{cik_url}/{acc_nodash}/")
    resp = get_with_backoff(url, headers=make_headers())
    if not resp:
        return []
    # Extract href filenames from directory listing HTML
    hrefs = re.findall(r'href="[^"]*?/([^/"]+\.[a-zA-Z0-9]+)"', resp.text)
    return list(dict.fromkeys(hrefs))  # deduplicate preserving order


def fetch_info_table_xml(cik, accession):
    """
    Find and fetch the 13F info table XML.
    Strategy: list the filing directory; the info table is any .xml file
    that is NOT primary_doc.xml (which is the cover page).
    In EDGAR 13F filings the info table has a numeric filename like '53405.xml'.
    """
    filenames = get_filing_doc_names(cik, accession)
    if not filenames:
        return None

    # Prefer files with 'infotable' in name; fallback to any .xml not primary_doc.xml.
    # Case-insensitive: Viking names its info table Q3202613F.XML.
    info_doc = None
    for name in filenames:
        lname = name.lower()
        if lname.endswith(".xml") and "infotable" in lname:
            info_doc = name
            break
    if not info_doc:
        for name in filenames:
            lname = name.lower()
            if lname.endswith(".xml") and "primary_doc" not in lname and "index" not in lname:
                info_doc = name
                break

    if not info_doc:
        return None

    acc_nodash = accession.replace("-", "")
    cik_url = cik_int(cik)
    xml_url = (f"https://www.sec.gov/Archives/edgar/data/{cik_url}"
               f"/{acc_nodash}/{info_doc}")
    resp = get_with_backoff(xml_url, headers=make_headers())
    return resp.text if resp else None


def _local(tag):
    """Tag name without its namespace: '{http://...}infoTable' -> 'infoTable'."""
    return tag.rsplit("}", 1)[-1]


def parse_13f_xml(xml_content, institution_name, cik, filed_date, accession=None):
    """Parse 13F-HR XML and return list of holding dicts, one per info-table line.

    Matches tags by local name, so any namespace form parses: default
    (xmlns="..."), or prefixed (<ns1:infoTable>, Bridgewater's form, which the
    old default-namespace strip turned into zero rows). Fields are searched among
    all descendants because shares and voting authority are nested
    (shrsOrPrnAmt/sshPrnamt, votingAuthority/Sole). A filing can list one CUSIP
    on many lines (Berkshire's AAPL: 12), so every line is kept with its line_no.
    """
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as exc:
        print(f"    XML parse error: {exc}")
        return []

    rows = []
    for line_no, info in enumerate(el for el in root.iter() if _local(el.tag) == "infoTable"):
        fields = {}
        for el in info.iter():
            name = _local(el.tag)
            if name not in fields and el.text and el.text.strip():
                fields[name] = el.text.strip()

        def txt(tag):
            return fields.get(tag)

        value_raw = txt("value")
        shares_raw = txt("sshPrnamt")
        try:
            value = float(value_raw) if value_raw else None  # raw; scaled below
        except (ValueError, TypeError):
            value = None
        try:
            shares = float(shares_raw) if shares_raw else None
        except (ValueError, TypeError):
            shares = None

        rows.append({
            "institution":   institution_name,
            "cik":           cik,
            "filed_date":    filed_date,
            "accession":     accession,
            "line_no":       line_no,
            "company_name":  txt("nameOfIssuer"),
            "cusip":         txt("cusip"),
            "value_usd":     value,
            "shares":        shares,
            "share_type":    txt("sshPrnamtType"),
            "put_call":      txt("putCall"),
            "investment_discretion": txt("investmentDiscretion"),
            "voting_authority_sole": txt("Sole"),
            "voting_authority_shared": txt("Shared"),
            "voting_authority_none": txt("None"),
        })

    units = _value_units(rows, filed_date)
    if units == "thousands" and (filed_date or "") >= DOLLAR_VALUES_FROM:
        print(f"    {filed_date}: values reported in thousands despite the 2023 rule -- scaled")
    for r in rows:
        r["value_units"] = units
        if units == "thousands" and r["value_usd"] is not None:
            r["value_usd"] *= 1000
    return rows




def main(argv=None):
    """Run the pipeline. Returns 1 when any filer is wrong or unreachable, has no
    13F-HR filings, or has a filing that could not be fetched or parsed; the rows
    that did land are still written."""
    parser = argparse.ArgumentParser(description="SEC 13F institutional holdings pipeline")
    parser.add_argument("--backfill", action="store_true",
                        help="Fetch last 12 quarters (~3 years)")
    parser.add_argument("--quarters", type=int, default=4,
                        help="Number of most recent quarters to fetch (default: 4)")
    args = parser.parse_args(argv)

    now = datetime.datetime.utcnow()
    today_str = now.strftime("%Y%m%d")
    mode = "backfill" if args.backfill else "incremental"
    max_filings = 12 if args.backfill else args.quarters

    print(f"Institutional Holdings Pipeline  mode={mode}  quarters_per_institution={max_filings}")
    print(f"  User-Agent: {EDGAR_USER_AGENT}")
    print(f"  Tracking {len(INSTITUTIONS)} institutions\n")

    os.makedirs(BASE_DIR, exist_ok=True)

    all_rows = []
    problems = []
    total = len(INSTITUTIONS)

    for i, (name, (cik, expected)) in enumerate(INSTITUTIONS.items(), 1):
        print(f"[{i}/{total}] {name} (CIK {cik})...")
        sec_name, filings = get_filer(cik, want=max_filings)
        time.sleep(REQUEST_INTERVAL)
        if sec_name is None:
            problems.append(f"{name}: SEC submissions not fetched")
            continue
        if not filer_matches(expected, sec_name):
            print(f"  ! WRONG FILER: SEC registers CIK {cik} to {sec_name!r}, "
                  f"expected {expected!r} -- skipped")
            problems.append(f"{name}: CIK {cik} is {sec_name!r}")
            continue
        filings = filings[:max_filings]
        print(f"  Found {len(filings)} 13F-HR filings.")
        if not filings:
            problems.append(f"{name}: no 13F-HR filings")

        for filing in filings:
            acc = filing["accession"]
            filed = filing["filed_date"]

            xml_content = fetch_info_table_xml(cik, acc)
            if not xml_content:
                print(f"    Skipping {acc} -- could not fetch info table")
                problems.append(f"{name} {filed}: info table not fetched")
                time.sleep(REQUEST_INTERVAL)
                continue

            rows = parse_13f_xml(xml_content, name, cik, filed, accession=acc)
            if rows:
                all_rows.extend(rows)
                print(f"    {filed}: {len(rows):,} holdings")
            else:
                print(f"    {filed}: no holdings parsed (check XML format)")
                problems.append(f"{name} {filed}: no holdings parsed")
            time.sleep(REQUEST_INTERVAL)

    if not all_rows:
        print("No institutional holding data fetched.")
        for p in problems:
            print(f"! FAIL: {p}")
        return 1

    df = pd.DataFrame(all_rows)
    df["value_usd"] = pd.to_numeric(df["value_usd"], errors="coerce")
    df["shares"] = pd.to_numeric(df["shares"], errors="coerce")
    df["filed_date"] = pd.to_datetime(df["filed_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    df["fetched_at"] = now.isoformat()

    path = write_partitioned(
        df, BASE_DIR,
        f"institutional_holdings_{mode}_{today_str}.parquet",
    )
    print(f"\n-> {path}")
    print(f"   {len(df):,} holding records  |  {df['institution'].nunique()} institutions  "
          f"|  {df['filed_date'].nunique()} filing dates")
    if problems:
        print(f"\n! FAIL: {len(problems)} problem(s):")
        for p in problems:
            print(f"!   {p}")
        return 1
    print("\n--- INSTITUTIONAL HOLDINGS PIPELINE COMPLETE ---")
    return 0


if __name__ == "__main__":
    sys.exit(main())
