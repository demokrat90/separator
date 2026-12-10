"""manage.py waq_warmup_dryrun / waq_warmup_load on the real fixtures."""

import json
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from separator.waq.models import WaqDialogue, WaqEvent, WaqFlow, WaqLead, WaqMessage

from .conftest import make_flow

pytestmark = pytest.mark.django_db

FIXTURES = Path(__file__).parent / "fixtures"


def dryrun(tmp_path, *extra):
    out = StringIO()
    call_command(
        "waq_warmup_dryrun",
        "--campaign", "24553754792",
        "--payload", str(FIXTURES / "warmup_leads.json"),
        "--script", str(FIXTURES / "warmup_script.json"),
        "--homes", str(FIXTURES / "warmup_homes.json"),
        "--out", str(tmp_path),
        *extra,
        stdout=out,
    )
    return out.getvalue()


def test_dryrun_on_the_four_real_leads(tmp_path, monkeypatch):
    import requests

    from separator.waba import utils as waba_utils

    monkeypatch.setattr(waba_utils, "call_api", lambda **kw: pytest.fail("Graph called"))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("HTTP called"))
    text = dryrun(tmp_path, "--today", "2026-12-09")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["1353.json", "1361.json", "1365.json", "1367.json", "summary.md"]
    assert "Script problems: 0; stock problems: 0" in text
    counts = {}
    for deal_id in (1353, 1361, 1365, 1367):
        result = json.loads((tmp_path / f"{deal_id}.json").read_text(encoding="utf-8"))
        assert result["problems"] == []
        cards = result["carousel"]["cards"]
        counts[deal_id] = len(cards)
        assert result["carousel"]["kind"] == ("single" if len(cards) == 1 else "carousel")
        assert all(card["length"] <= 160 and card["line_breaks"] <= 2 for card in cards)
        kind = "button" if len(cards) == 1 else "carousel"
        assert result["carousel"]["message"]["payload"]["interactive"]["type"] == kind
        assert result["bridge"]["message"]["payload"]["interactive"]["action"]["buttons"]
        assert all(node["message"] for node in result["nodes"].values())
        assert all(b["length"] <= 20 for node in result["nodes"].values() for b in node["buttons"])
        assert "{" not in result["booked_on_sample_form"]["message"]["readable"]
    # 10.12: one card per home type; Sifah "Villa" is Raya only (one home).
    assert counts == {1353: 6, 1361: 5, 1365: 3, 1367: 1}
    # Nothing written.
    assert not WaqFlow.objects.exists() and not WaqLead.objects.exists()
    assert not WaqDialogue.objects.exists() and not WaqEvent.objects.exists() and not WaqMessage.objects.exists()


def test_dryrun_reports_a_stale_price_as_fallback(tmp_path):
    dryrun(tmp_path, "--today", "2027-02-01")
    result = json.loads((tmp_path / "1365.json").read_text(encoding="utf-8"))
    assert result["carousel"]["kind"] == "fallback" and result["carousel"]["reason"] == "прайс старый"


def test_load_shows_then_applies(tmp_path):
    flow = make_flow(campaign_id="24553754792")
    facts = tmp_path / "facts.md"
    facts.write_text("private facts", encoding="utf-8")
    args = [
        "waq_warmup_load",
        "--campaign", "24553754792",
        "--script", str(FIXTURES / "warmup_script.json"),
        "--homes", str(FIXTURES / "warmup_homes.json"),
        "--facts", str(facts),
    ]
    out = StringIO()
    call_command(*args, stdout=out)
    assert "dry: nothing saved" in out.getvalue() and "private facts" not in out.getvalue()
    flow.refresh_from_db()
    assert flow.warmup_script == {} and flow.warmup_facts == ""
    out = StringIO()
    call_command(*args, "--apply", stdout=out)
    flow.refresh_from_db()
    assert flow.warmup_script == json.loads((FIXTURES / "warmup_script.json").read_text(encoding="utf-8"))
    assert flow.warmup_homes["price_date"] == "2026-12-07" and flow.warmup_facts == "private facts"
    assert flow.warmup_enabled is False  # never switched on by the loader
    out = StringIO()
    call_command(*args, stdout=out)
    assert "nothing to change" in out.getvalue()


def test_load_refuses_an_invalid_script(tmp_path):
    make_flow(campaign_id="24553754792")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nodes": {}}), encoding="utf-8")
    with pytest.raises(CommandError, match="invalid"):
        call_command("waq_warmup_load", "--campaign", "24553754792", "--script", str(bad), "--apply")
    assert WaqFlow.objects.get().warmup_script == {}


def test_dryrun_shows_a_typed_time_after_choose_call_time(tmp_path):
    dryrun(tmp_path, "--today", "2026-12-09")
    result = json.loads((tmp_path / "1365.json").read_text(encoding="utf-8"))
    for key, asked in (("typed_after_call", "call_fallback"), ("typed_after_card_call", "card_call_fallback")):
        typed = result[key]
        assert typed["asked_node"] == asked and typed["slot_wanted"] and not typed["llm_enabled"]
        kinds = {entry["text"]: entry["kind"] for entry in typed["answers"]}
        assert kinds["Thursday 3pm"] == "slot" and kinds["Tomorrow morning"] == "button"
        assert kinds["What is the payment plan?"] == "text" and kinds["STOP"] == "stop"
        first = typed["answers"][0]
        assert "Thursday 3pm" in first["message"]["readable"] and "{" not in first["message"]["readable"]
        nodes = {entry["text"]: entry.get("node") for entry in typed["answers"]}
        assert nodes["Thursday 3pm"] == "booked_slot"
        assert nodes["Thursday 3pm Dubai time"] == "booked_slot_own_tz"
        assert [n for t, n in nodes.items() if t.startswith("Any time on Friday")] == ["booked_slot_long"]
        assert all(len(e.get("slot", "")) <= 80 for e in typed["answers"])
    assert result["problems"] == []
    assert "typed after «Choose call time» (call_fallback, model off, day and time read: yes)" in (
        tmp_path / "summary.md"
    ).read_text(encoding="utf-8")


def test_dryrun_takes_client_timezone_from_the_payload(tmp_path):
    """10.12: a lead's client_timezone (the browser's zone) beats its number;
    the summary shows the zone and where it came from."""
    leads = json.loads((FIXTURES / "warmup_leads.json").read_text(encoding="utf-8"))["leads"]
    first = {**leads[0], "deal_id": 9101, "payload": {**leads[0]["payload"], "phone_cc": "+44", "client_timezone": "Asia/Tokyo"}}
    blank = {**leads[0], "deal_id": 9102, "payload": {**leads[0]["payload"], "phone_cc": "+44", "client_timezone": "UTC"}}
    payload_file = tmp_path / "leads.json"
    payload_file.write_text(json.dumps({"leads": [first, blank]}), encoding="utf-8")
    out = tmp_path / "out"
    call_command(
        "waq_warmup_dryrun",
        "--campaign", "24553754792",
        "--payload", str(payload_file),
        "--script", str(FIXTURES / "warmup_script.json"),
        "--homes", str(FIXTURES / "warmup_homes.json"),
        "--out", str(out),
        "--today", "2026-12-09",
        stdout=StringIO(),
    )
    tokyo = json.loads((out / "9101.json").read_text(encoding="utf-8"))
    assert (tokyo["tz"], tokyo["tz_zone"], tokyo["tz_source"]) == ("Tokyo TZ", "Asia/Tokyo", "browser")
    assert "(Tokyo TZ)" in tokyo["booked_on_sample_form"]["message"]["readable"]
    slot = next(e for e in tokyo["typed_after_call"]["answers"] if e["text"] == "Thursday 3pm")
    assert "Tokyo TZ" in slot["message"]["readable"]
    london = json.loads((out / "9102.json").read_text(encoding="utf-8"))
    assert (london["tz"], london["tz_zone"], london["tz_source"]) == ("London TZ", "Europe/London", "phone")
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "tz Tokyo TZ (Asia/Tokyo, by browser)" in summary
    assert "tz London TZ (Europe/London, by phone)" in summary
