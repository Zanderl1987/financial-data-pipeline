"""Tests for institutional_pipeline (SEC 13F-HR holdings).

Each test names a real failure found 2026-12-14 in the live table:
prefixed XML namespaces parsed to nothing (Bridgewater), an upper-case .XML
info table was never found (Viking), shares/voting were always null (nested
elements), every value since 2023 was 1,000x too high (SEC switched 13F values
from thousands to dollars), six CIKs pointed at other filers (Duquesne's
holdings were stored as "Two Sigma"), and the pipeline still exited 0.
"""
import types

import pytest

import institutional_pipeline as ip

_ROW = """
 <{p}infoTable>
  <{p}nameOfIssuer>APPLE INC</{p}nameOfIssuer>
  <{p}titleOfClass>COM</{p}titleOfClass>
  <{p}cusip>037833100</{p}cusip>
  <{p}value>{value}</{p}value>
  <{p}shrsOrPrnAmt>
   <{p}sshPrnamt>10000</{p}sshPrnamt>
   <{p}sshPrnamtType>{stype}</{p}sshPrnamtType>
  </{p}shrsOrPrnAmt>
  <{p}investmentDiscretion>{disc}</{p}investmentDiscretion>
  <{p}votingAuthority>
   <{p}Sole>9000</{p}Sole><{p}Shared>1000</{p}Shared><{p}None>0</{p}None>
  </{p}votingAuthority>
 </{p}infoTable>"""

_NS = "http://www.sec.gov/edgar/document/thirteenf/informationtable"


def _xml(prefix="", value="2500000", lines=("SOLE",), stype="SH"):
    p = f"{prefix}:" if prefix else ""
    decl = f'xmlns:{prefix}="{_NS}"' if prefix else f'xmlns="{_NS}"'
    body = "".join(_ROW.format(p=p, value=value, disc=d, stype=stype) for d in lines)
    return (f'<?xml version="1.0" encoding="utf-8"?>\n'
            f"<{p}informationTable {decl}>{body}\n</{p}informationTable>")


def _parse(xml, filed="2026-11-16"):
    return ip.parse_13f_xml(xml, "Berkshire Hathaway", "0001067983", filed,
                            accession="0000950123-26-000001")


class TestParse:
    def test_default_namespace_parses(self):
        assert len(_parse(_xml())) == 1

    def test_prefixed_namespace_parses(self):
        # Bridgewater writes <ns1:infoTable>; this parsed to zero rows.
        rows = _parse(_xml(prefix="ns1"))
        assert len(rows) == 1
        assert rows[0]["cusip"] == "037833100"

    def test_nested_shares_and_voting_are_read(self):
        row = _parse(_xml(prefix="ns1"))[0]
        assert row["shares"] == 10000
        assert row["share_type"] == "SH"
        assert row["voting_authority_sole"] == "9000"
        assert row["voting_authority_shared"] == "1000"

    def test_value_filed_after_2023_switch_is_dollars(self):
        assert _parse(_xml(value="2500000"), filed="2026-11-16")[0]["value_usd"] == 2_500_000

    def test_value_filed_before_2023_switch_is_thousands(self):
        assert _parse(_xml(value="2500"), filed="2022-11-14")[0]["value_usd"] == 2_500_000

    def test_filer_still_reporting_thousands_after_2023_is_scaled(self):
        # Baupost's 2026 filings still report thousands: Alphabet 949,931 sh at
        # "323,679" is $340/share only in thousands. The date rule alone stored
        # its $5B portfolio as $5M.
        row = _parse(_xml(value="2500"), filed="2026-11-13")[0]
        assert row["value_usd"] == 2_500_000
        assert row["value_units"] == "thousands"

    def test_value_units_recorded_for_dollar_filings(self):
        assert _parse(_xml(value="2500000"), filed="2026-11-16")[0]["value_units"] == "dollars"

    def test_filing_without_share_lines_falls_back_to_filing_date(self):
        # Principal-amount (PRN) lines carry no price, so the date rule decides.
        old = _parse(_xml(value="2500", stype="PRN"), filed="2022-11-14")[0]
        new = _parse(_xml(value="2500", stype="PRN"), filed="2026-11-16")[0]
        assert (old["value_usd"], old["value_units"]) == (2_500_000, "thousands")
        assert (new["value_usd"], new["value_units"]) == (2_500, "dollars")

    def test_repeated_cusip_lines_are_all_kept_and_numbered(self):
        rows = _parse(_xml(lines=("SOLE", "DFND", "OTR")))
        assert [r["line_no"] for r in rows] == [0, 1, 2]
        assert {r["accession"] for r in rows} == {"0000950123-26-000001"}


class TestFindInfoTable:
    def test_upper_case_xml_extension_is_found(self, monkeypatch):
        # Viking names its info table Q3202613F.XML.
        monkeypatch.setattr(ip, "get_filing_doc_names",
                            lambda cik, acc: ["primary_doc.xml", "Q3202613F.XML"])
        seen = []

        def fake_get(url, headers=None):
            seen.append(url)
            return types.SimpleNamespace(text="<x/>")

        monkeypatch.setattr(ip, "get_with_backoff", fake_get)
        assert ip.fetch_info_table_xml("0001103804", "0001103804-26-000010") == "<x/>"
        assert seen[-1].endswith("/Q3202613F.XML")


class TestRetry:
    def test_server_error_is_retried(self, monkeypatch):
        # A single EDGAR 504 cost Tiger Global a quarter on 2026-12-14.
        codes = iter([504, 200])
        monkeypatch.setattr(ip.requests, "get",
                            lambda url, headers=None, timeout=None:
                            types.SimpleNamespace(status_code=next(codes), text="ok"))
        monkeypatch.setattr(ip.time, "sleep", lambda s: None)
        resp = ip.get_with_backoff("https://www.sec.gov/x")
        assert resp is not None and resp.status_code == 200


class TestOlderFilingPages:
    def test_older_pages_are_read_until_enough_filings(self, monkeypatch):
        # FMR files so many other forms that its "recent" block held only four
        # 13F-HRs; a 14-quarter rebuild silently got four.
        recent = {"name": "FMR LLC", "filings": {
            "recent": {"form": ["13F-HR", "SC 13G"], "accessionNumber": ["a-4", "x"],
                       "filingDate": ["2026-11-10", "2026-11-01"]},
            "files": [{"name": "CIK0000315066-submissions-001.json"}]}}
        page = {"form": ["13F-HR", "13F-HR/A", "13F-HR"], "accessionNumber": ["a-3", "y", "a-2"],
                "filingDate": ["2026-08-12", "2026-08-01", "2026-05-13"]}
        pages = {"CIK0000315066.json": recent, "CIK0000315066-submissions-001.json": page}
        monkeypatch.setattr(ip, "get_with_backoff", lambda url, headers=None:
                            types.SimpleNamespace(json=lambda: pages[url.rsplit("/", 1)[-1]]))
        name, filings = ip.get_filer("0000315066", want=3)
        assert name == "FMR LLC"
        assert [f["accession"] for f in filings] == ["a-4", "a-3", "a-2"]

    def test_older_pages_are_skipped_when_recent_suffices(self, monkeypatch):
        calls = []
        recent = {"name": "X", "filings": {
            "recent": {"form": ["13F-HR"], "accessionNumber": ["a-1"], "filingDate": ["2026-11-10"]},
            "files": [{"name": "CIKX-submissions-001.json"}]}}

        def fake(url, headers=None):
            calls.append(url)
            return types.SimpleNamespace(json=lambda: recent)

        monkeypatch.setattr(ip, "get_with_backoff", fake)
        ip.get_filer("0000000001", want=1)
        assert len(calls) == 1


class TestFilerGuard:
    def test_every_institution_names_the_filer_it_expects(self):
        for name, (cik, expect) in ip.INSTITUTIONS.items():
            assert cik.isdigit() and len(cik) == 10, name
            assert expect, name

    def test_wrong_filer_is_rejected(self):
        # CIK 0001536411 was stored as Two Sigma; SEC registers it to Duquesne.
        assert not ip.filer_matches("TWO SIGMA INVESTMENTS", "Duquesne Family Office LLC")
        assert ip.filer_matches("TWO SIGMA INVESTMENTS", "TWO SIGMA INVESTMENTS, LP")


class TestExitCode:
    """A healthy Berkshire runs alongside the filer under test, so rows always
    land and only the check being tested can turn the exit code to 1."""

    GOOD = ("BERKSHIRE HATHAWAY INC", [{"accession": "b-1", "filed_date": "2026-11-16"}])

    def _run(self, monkeypatch, tmp_path, filer_name, filings, xml):
        monkeypatch.setattr(ip, "INSTITUTIONS", {
            "Berkshire Hathaway": ("0001067983", "BERKSHIRE HATHAWAY"),
            "Two Sigma Investments": ("0001179392", "TWO SIGMA INVESTMENTS"),
        })
        filers = {"0001067983": self.GOOD, "0001179392": (filer_name, filings)}
        monkeypatch.setattr(ip, "get_filer", lambda cik, want=None: filers[cik])
        monkeypatch.setattr(ip, "fetch_info_table_xml",
                            lambda cik, acc: _xml() if cik == "0001067983" else xml)
        monkeypatch.setattr(ip, "BASE_DIR", str(tmp_path))
        monkeypatch.setattr(ip, "REQUEST_INTERVAL", 0)
        return ip.main([])

    @staticmethod
    def _institutions_written(tmp_path):
        import pandas as pd
        files = list(tmp_path.rglob("*.parquet"))
        return set(pd.concat(pd.read_parquet(f) for f in files)["institution"]) if files else set()

    def test_clean_run_exits_0(self, monkeypatch, tmp_path):
        filings = [{"accession": "a-1", "filed_date": "2026-11-16"}]
        assert self._run(monkeypatch, tmp_path, "TWO SIGMA INVESTMENTS, LP", filings, _xml()) == 0
        assert self._institutions_written(tmp_path) == {"Berkshire Hathaway", "Two Sigma Investments"}

    def test_wrong_filer_exits_1_and_writes_nothing_for_it(self, monkeypatch, tmp_path):
        filings = [{"accession": "a-1", "filed_date": "2026-11-16"}]
        code = self._run(monkeypatch, tmp_path, "Duquesne Family Office LLC", filings, _xml())
        assert code == 1
        assert self._institutions_written(tmp_path) == {"Berkshire Hathaway"}

    def test_no_filings_exits_1(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path, "TWO SIGMA INVESTMENTS, LP", [], _xml()) == 1

    def test_unfetchable_info_table_exits_1(self, monkeypatch, tmp_path):
        filings = [{"accession": "a-1", "filed_date": "2026-11-16"}]
        assert self._run(monkeypatch, tmp_path, "TWO SIGMA INVESTMENTS, LP", filings, None) == 1

    def test_unparsable_filing_exits_1(self, monkeypatch, tmp_path):
        filings = [{"accession": "a-1", "filed_date": "2026-11-16"}]
        assert self._run(monkeypatch, tmp_path, "TWO SIGMA INVESTMENTS, LP", filings,
                         "<informationTable/>") == 1
