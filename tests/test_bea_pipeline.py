"""bea_pipeline: a brief outage is retried, and a table that never arrives fails the run."""

import sys
from types import SimpleNamespace

import pytest

import bea_pipeline as bea


def _reply(status, results=None):
    return SimpleNamespace(status_code=status, text="", json=lambda: {"BEAAPI": {"Results": results}})


def test_a_503_is_retried(monkeypatch):
    replies = [_reply(503), _reply(200, {"Data": [1]})]
    monkeypatch.setattr(bea.requests, "get", lambda *a, **k: replies.pop(0))
    monkeypatch.setattr(bea.time, "sleep", lambda s: None)
    assert bea._get({}) == {"Data": [1]}


@pytest.mark.parametrize("missing, code", [([], None), (["T61600D"], 1)])
def test_missing_table_fails_the_run(monkeypatch, missing, code):
    monkeypatch.setattr(bea, "BEA_API_KEY", "x")
    monkeypatch.setattr(sys, "argv", ["bea_pipeline.py"])
    monkeypatch.setattr(bea, "run_group", lambda tables, subdir, *a: missing if subdir == "profits" else [])
    if code is None:
        bea.main()
    else:
        with pytest.raises(SystemExit) as e:
            bea.main()
        assert e.value.code == code
