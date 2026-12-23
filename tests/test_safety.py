from __future__ import annotations

from sqlalchemy import create_engine, inspect

from app.db import Base, init_db
from app.safety import (
    enforce_no_promise,
    is_abusive,
    is_opt_out,
    mask_for_logs,
    mask_pii_for_llm,
)


def test_opt_out_matches_stop_but_not_abuse():
    assert is_opt_out("STOP") is True
    assert is_opt_out("stop.") is True
    assert is_opt_out("Please stop messaging me") is True
    assert is_opt_out("बंद करो") is True
    assert is_opt_out("நிறுத்து") is True
    # Must NOT misfire on CONV009 frustration/abuse
    assert is_opt_out("You people are useless idiots, stop wasting my time") is False
    assert is_abusive("You people are useless idiots, stop wasting my time") is True


def test_pii_masking_for_llm_and_logs():
    raw = "Call me on +91 98765-43210 or mail test@example.com; saved addr is 108, Civil Lines."
    llm_safe, flags = mask_pii_for_llm(
        raw, known_phone="9876543210", known_address="108, Civil Lines"
    )
    assert "98765" not in llm_safe
    assert "test@example.com" not in llm_safe
    assert "108, Civil Lines" not in llm_safe
    assert "phone_masked" in flags
    assert "address_masked" in flags

    log_safe = mask_for_logs("Update to Flat 302, Shanti Apartments, Sector 21, call 9167021521")
    assert "9167021521" not in log_safe
    assert "Flat 302" not in log_safe


def test_no_promise_guardrail_multilingual():
    # Bad promises must be replaced
    bad_en, blocked_en = enforce_no_promise("We can give you a 10% discount on this order.", "en")
    assert blocked_en is True
    assert "cannot offer discounts" in bad_en.lower()

    bad_ta, blocked_ta = enforce_no_promise("நாங்கள் 10% தள்ளுபடி தருகிறோம்.", "ta")
    assert blocked_ta is True
    assert "முடியாது" in bad_ta

    # Polite refusals must pass untouched
    good_en = "We cannot offer a discount or refund, but I can reschedule delivery."
    out_en, blocked_good_en = enforce_no_promise(good_en, "en")
    assert blocked_good_en is False
    assert out_en == good_en

    good_ta = "மன்னிக்கவும், எங்களால் தள்ளுபடி வழங்க முடியாது. மீண்டும் டெலிவரி செய்யலாமா?"
    out_ta, blocked_good_ta = enforce_no_promise(good_ta, "ta")
    assert blocked_good_ta is False
    assert out_ta == good_ta


def test_db_schema_initializes():
    eng = create_engine("sqlite:///:memory:", future=True)
    init_db(eng)
    tables = set(inspect(eng).get_table_names())
    assert {"brand_configs", "conversations", "messages", "timeline_events", "write_intents"} <= tables
