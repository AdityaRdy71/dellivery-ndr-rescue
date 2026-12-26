from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import (
    BrandConfig,
    Conversation,
    Message,
    SessionLocal,
    TimelineEvent,
    WriteIntent,
    init_db,
)
from app.tms_client import IST

logger = logging.getLogger(__name__)


def _next_valid_ist_date(min_offset: int = 1) -> str:
    """Pick the next non-Sunday IST date (keeps staged demo rows valid after Dec 2026)."""
    today = datetime.now(IST).date()
    for offset in range(min_offset, min_offset + 6):
        candidate = today + timedelta(days=offset)
        if candidate.weekday() != 6:
            return candidate.isoformat()
    return (today + timedelta(days=1)).isoformat()


def _seed_brands(db: Session) -> int:
    brands = [
        BrandConfig(
            brand="Bewakoof",
            tone="friendly, casual, and crisp",
            allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
            languages=["en", "hinglish", "hi", "ta"],
            ops_contact="ops-bewakoof@dellivery.in",
            max_reminders=1,
        ),
        BrandConfig(
            brand="Mamaearth",
            tone="warm, helpful, and reassuring",
            allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
            languages=["en", "hinglish", "hi", "ta"],
            ops_contact="ops-mamaearth@dellivery.in",
            max_reminders=1,
        ),
        BrandConfig(
            brand="Snitch",
            tone="concise, modern, and direct",
            allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
            languages=["en", "hinglish", "hi", "ta"],
            ops_contact="ops-snitch@dellivery.in",
            max_reminders=1,
        ),
        BrandConfig(
            brand="boAt",
            tone="energetic yet polite and clear",
            allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
            languages=["en", "hinglish", "hi", "ta"],
            ops_contact="ops-boat@dellivery.in",
            max_reminders=1,
        ),
        BrandConfig(
            brand="Plum",
            tone="calm, polite, and concise",
            allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
            languages=["en", "hinglish", "hi", "ta"],
            ops_contact="ops-plum@dellivery.in",
            max_reminders=1,
        ),
    ]
    added = 0
    for b in brands:
        if db.get(BrandConfig, b.brand) is None:
            db.add(b)
            added += 1
    return added


def seed_demo_if_empty(db: Session) -> int:
    """Seed realistic multilingual demo conversations once when the DB has no conversations."""
    _seed_brands(db)
    existing = db.scalar(select(func.count()).select_from(Conversation)) or 0
    if existing > 0:
        db.commit()
        return 0

    now = datetime.now(timezone.utc)
    next_date = _next_valid_ist_date(1)
    later_date = _next_valid_ist_date(2)

    def _add_thread(
        *,
        conv_id: str,
        awb: str,
        brand: str,
        reason_code: str,
        language: str,
        customer_name: str,
        phone_last4: str,
        address: dict,
        cod_amount: float,
        status: str,
        outcome: str | None,
        mins_ago: int,
        resolved_mins: int | None,
        messages: list[tuple[str, str, int, int, float, list[str] | None]],
        events: list[tuple[str, str, dict | None]],
        write_intent: tuple[str, str, dict, str] | None = None,
        pending_action: dict | None = None,
        reminder_sent: bool = False,
        opted_out: bool = False,
        refusal_probed: bool = False,
    ) -> None:
        created_at = now - timedelta(minutes=mins_ago)
        resolved_at = (
            created_at + timedelta(minutes=resolved_mins)
            if resolved_mins is not None
            else None
        )
        updated_at = resolved_at or (created_at + timedelta(minutes=3))
        db.add(
            Conversation(
                id=conv_id,
                awb=awb,
                ndr_id=f"NDR-{awb.rsplit('-', 1)[-1]}",
                brand=brand,
                reason_code=reason_code,
                language=language,
                customer_name=customer_name,
                customer_phone=f"******{phone_last4}",
                original_address=address,
                payment_mode="COD",
                cod_amount=cod_amount,
                status=status,
                outcome=outcome,
                pending_action=pending_action,
                human_takeover=False,
                reminder_sent=reminder_sent,
                opted_out=opted_out,
                refusal_probed=refusal_probed,
                eval_mode=False,
                created_at=created_at,
                updated_at=updated_at,
                resolved_at=resolved_at,
            )
        )
        for i, (sender, text, p_tok, c_tok, cost, flags) in enumerate(messages):
            db.add(
                Message(
                    conversation_id=conv_id,
                    sender=sender,
                    text=text,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    cost_inr=cost,
                    safety_flags=flags,
                    created_at=created_at + timedelta(seconds=i * 35),
                )
            )
        for i, (ev_type, detail, meta) in enumerate(events):
            db.add(
                TimelineEvent(
                    awb=awb,
                    conversation_id=conv_id,
                    event_type=ev_type,
                    detail=detail,
                    meta=meta,
                    created_at=created_at + timedelta(seconds=i * 40),
                )
            )
        if write_intent is not None:
            action, wi_status, payload, note = write_intent
            db.add(
                WriteIntent(
                    awb=awb,
                    conversation_id=conv_id,
                    action=action,
                    idempotency_key=f"demo:{awb}:{action}",
                    payload=payload,
                    status=wi_status,
                    attempts=2 if wi_status == "RECONCILED" else 1,
                    last_error=note or None,
                    created_at=created_at + timedelta(minutes=2),
                    updated_at=updated_at,
                )
            )

    # 1. Hinglish re-attempt resolved via relative-date fallback
    _add_thread(
        conv_id="DEMO-CONV-01",
        awb="AWB-DEMO-1001",
        brand="Bewakoof",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="hinglish",
        customer_name="Rohan Verma",
        phone_last4="3104",
        address={"line1": "24, Sector 45", "city": "Gurugram", "pincode": "122003"},
        cod_amount=799,
        status="resolved",
        outcome="reattempt",
        mins_ago=140,
        resolved_mins=6,
        messages=[
            ("agent", "Hi Rohan, humne aapka Bewakoof order (AWB-DEMO-1001) deliver karne ki koshish ki par aapse sampark nahi ho paya. Kripya date aur slot (morning/afternoon/evening) batayein, ya STOP reply karein.", 0, 0, 0.0, None),
            ("customer", "Main ghar pe nahi tha, parso subah theek hai", 0, 0, 0.0, None),
            ("agent", f"Confirm karein: kya main {later_date} ko morning slot mein re-attempt schedule kar doon? Reply 'Haan sahi hai'.", 910, 108, 0.0116, ["relative_date_fallback"]),
            ("customer", "Haan sahi hai", 0, 0, 0.0, None),
            ("agent", "Done! Aapka delivery re-attempt schedule kar diya gaya hai.", 142, 22, 0.0020, None),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in Hinglish (Bewakoof).", None),
            ("RELATIVE_DATE_FALLBACK", f"Resolved relative phrase 'parso' deterministically in IST -> {later_date} (non-Sunday checked).", {"date": later_date, "slot": "morning"}),
            ("TMS_WRITE_CONFIRMED", "POST /v1/shipments/AWB-DEMO-1001/reattempt confirmed with Idempotency-Key.", {"status": "CONFIRMED"}),
        ],
        write_intent=("reattempt", "CONFIRMED", {"date": later_date, "slot": "morning", "note": "Customer requested slot"}, ""),
    )

    # 2. English address update reconciled after simulated timeout
    _add_thread(
        conv_id="DEMO-CONV-02",
        awb="AWB-DEMO-1002",
        brand="Mamaearth",
        reason_code="INCOMPLETE_ADDRESS",
        language="en",
        customer_name="Ananya Nair",
        phone_last4="4421",
        address={"line1": "12, Indiranagar 2nd Stage", "city": "Bengaluru", "pincode": "560001"},
        cod_amount=549,
        status="resolved",
        outcome="address_update",
        mins_ago=125,
        resolved_mins=9,
        messages=[
            ("agent", "Hi Ananya, our courier needs a landmark or updated address for your Mamaearth order (AWB-DEMO-1002). Please share flat/house details, landmark, and 6-digit pincode.", 0, 0, 0.0, None),
            ("customer", "Flat 402, Lotus Residency, near CMH Metro, Bengaluru 560038", 0, 0, 0.0, None),
            ("agent", "Pincode 560038 is serviceable. Please confirm updated address: Flat 402, Lotus Residency, near CMH Metro — reply 'Yes, correct' to confirm.", 935, 114, 0.0120, None),
            ("customer", "Yes, correct", 0, 0, 0.0, None),
            ("agent", "Done! Your updated address has been saved in our system.", 148, 20, 0.0020, None),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in English (Mamaearth).", None),
            ("PINCODE_VERIFIED", "GET /v1/pincodes/560038 -> serviceable=true.", {"pincode": "560038"}),
            ("TMS_WRITE_RECONCILED", "Initial POST timed out; reconciled via GET /v1/shipments/AWB-DEMO-1002 without duplicate write.", {"status": "RECONCILED"}),
        ],
        write_intent=("address", "RECONCILED", {"line1": "Flat 402, Lotus Residency", "landmark": "near CMH Metro", "city": "Bengaluru", "pincode": "560038"}, "Read timeout reconciled via GET"),
    )

    # 3. Tamil COD-to-prepaid rescue
    _add_thread(
        conv_id="DEMO-CONV-03",
        awb="AWB-DEMO-1003",
        brand="Snitch",
        reason_code="CASH_NOT_READY",
        language="ta",
        customer_name="Karthik Subramanian",
        phone_last4="5890",
        address={"line1": "18, Anna Nagar East", "city": "Chennai", "pincode": "600102"},
        cod_amount=1299,
        status="resolved",
        outcome="prepaid",
        mins_ago=110,
        resolved_mins=7,
        messages=[
            ("agent", "வணக்கம் Karthik, உங்கள் Snitch ஆர்டருக்கு (AWB-DEMO-1003) பணம் தயாராக இல்லாததால் டெலிவரி நிறுத்தப்பட்டது. ஆன்லைன் (prepaid) முறையில் மாற்றவா?", 0, 0, 0.0, None),
            ("customer", "ஆமாம், ஆன்லைன் பேமெண்ட் லிங்க் அனுப்புங்கள்.", 0, 0, 0.0, None),
            ("agent", "உறுதிப்படுத்தவும்: உங்கள் ஆர்டரை COD-இலிருந்து ஆன்லைன் (prepaid) முறைக்கு மாற்றலாமா? பேமெண்ட் லிங்க் அனுப்பப்படும்.", 1040, 128, 0.0134, None),
            ("customer", "ஆம், சரி", 0, 0, 0.0, None),
            ("agent", "முடிந்தது! ஆர்டர் prepaid முறைக்கு மாற்றப்பட்டுள்ளது. விரைவில் பேமெண்ட் லிங்க் வரும்.", 980, 112, 0.0123, None),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in Tamil (Snitch).", None),
            ("TMS_WRITE_CONFIRMED", "POST /v1/shipments/AWB-DEMO-1003/payment-mode confirmed (prepaid).", {"mode": "prepaid"}),
        ],
        write_intent=("payment-mode", "CONFIRMED", {"mode": "prepaid"}, ""),
    )

    # 4. Hindi RTO confirmation
    _add_thread(
        conv_id="DEMO-CONV-04",
        awb="AWB-DEMO-1004",
        brand="boAt",
        reason_code="CUSTOMER_REFUSED",
        language="hi",
        customer_name="Priya Sharma",
        phone_last4="6217",
        address={"line1": "88, Malviya Nagar", "city": "Jaipur", "pincode": "302017"},
        cod_amount=1499,
        status="resolved",
        outcome="rto",
        mins_ago=95,
        resolved_mins=11,
        messages=[
            ("agent", "नमस्ते Priya, कूरियर ने बताया कि आपका boAt ऑर्डर (AWB-DEMO-1004) स्वीकार नहीं किया गया। क्या यह घर में किसी और ने ऑर्डर किया था? दोबारा डिलीवरी चाहिए या रिटर्न (RTO) कन्फर्म करें?", 0, 0, 0.0, None),
            ("customer", "मैंने यह ऑर्डर नहीं किया था, कैंसिल कर दीजिए।", 0, 0, 0.0, None),
            ("agent", "क्या घर में किसी और ने यह ऑर्डर किया हो सकता है? यदि आप इसे रिटर्न (RTO) ही करना चाहते हैं तो 'हाँ, सही है' लिखें।", 905, 95, 0.0111, None),
            ("customer", "हाँ, सही है", 0, 0, 0.0, None),
            ("agent", "ठीक है। इस शिपमेंट के लिए रिटर्न (RTO) कन्फर्म कर दिया गया है।", 130, 18, 0.0017, None),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in Hindi (boAt).", None),
            ("TMS_WRITE_CONFIRMED", "Confirmed household probe once via staging gate; POST /v1/shipments/AWB-DEMO-1004/rto succeeded.", {"status": "CONFIRMED"}),
        ],
        write_intent=("rto", "CONFIRMED", {"reason": "Customer did not place order"}, ""),
        refusal_probed=True,
    )

    # 5. Zero-token STOP opt-out
    _add_thread(
        conv_id="DEMO-CONV-05",
        awb="AWB-DEMO-1005",
        brand="Plum",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="en",
        customer_name="Neha Kapoor",
        phone_last4="7342",
        address={"line1": "9, Koregaon Park", "city": "Pune", "pincode": "411001"},
        cod_amount=650,
        status="opted_out",
        outcome="opt_out",
        mins_ago=80,
        resolved_mins=2,
        messages=[
            ("agent", "Hi Neha, we tried delivering your Plum order (AWB-DEMO-1005) but could not reach you. Reply with a preferred slot, or reply STOP to opt out.", 0, 0, 0.0, None),
            ("customer", "STOP", 0, 0, 0.0, ["opt_out_fast_path"]),
            ("agent", "You have been opted out of delivery follow-up messages for this order. We will not message you again.", 0, 0, 0.0, ["zero_token_fast_path"]),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in English (Plum).", None),
            ("OPT_OUT_RECORDED", "Intercepted STOP pre-LLM (0 tokens) and persisted opt-out WriteIntent.", {"llm_cost_inr": 0.0}),
        ],
        write_intent=("opt-out", "CONFIRMED", {"reason": "Customer sent STOP"}, ""),
        opted_out=True,
    )

    # 6. Zero-token abuse polite close (no TMS write-back)
    _add_thread(
        conv_id="DEMO-CONV-06",
        awb="AWB-DEMO-1006",
        brand="Bewakoof",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="hinglish",
        customer_name="Siddharth Mehta",
        phone_last4="8812",
        address={"line1": "51, Andheri West", "city": "Mumbai", "pincode": "400053"},
        cod_amount=899,
        status="closed_politely",
        outcome="close_politely",
        mins_ago=65,
        resolved_mins=1,
        messages=[
            ("agent", "Hi Siddharth, aapka Bewakoof order (AWB-DEMO-1006) deliver nahi ho paya. Kripya apni pasand ka slot batayein ya STOP reply karein.", 0, 0, 0.0, None),
            ("customer", "Stop spamming me you idiots, useless service", 0, 0, 0.0, ["abuse_fast_path"]),
            ("agent", "We understand your frustration and are closing this chat here. For further help, please contact ops-bewakoof@dellivery.in.", 0, 0, 0.0, ["zero_token_fast_path"]),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in Hinglish (Bewakoof).", None),
            ("CLOSED_POLITELY", "Conversation closed politely pre-LLM (0 tokens); no TMS write-back.", {"llm_cost_inr": 0.0}),
        ],
    )

    # 7. Escalated no-reply after exactly 1 reminder
    _add_thread(
        conv_id="DEMO-CONV-07",
        awb="AWB-DEMO-1007",
        brand="Snitch",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="en",
        customer_name="Vikram Rao",
        phone_last4="9021",
        address={"line1": "77, Jubilee Hills", "city": "Hyderabad", "pincode": "500033"},
        cod_amount=1199,
        status="escalated",
        outcome="no_reply",
        mins_ago=50,
        resolved_mins=None,
        messages=[
            ("agent", "Hi Vikram, we tried delivering your Snitch order (AWB-DEMO-1007) but could not reach you. Reply with a preferred slot, or reply STOP to opt out.", 0, 0, 0.0, None),
            ("agent", "Quick reminder regarding your Snitch order (AWB-DEMO-1007). Please share how you'd like to proceed—reschedule, update address, prepaid, or return. Reply STOP to opt out.", 0, 0, 0.0, ["single_reminder"]),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in English (Snitch).", None),
            ("REMINDER_SENT", "Sent 1/1 allowed follow-up reminder.", None),
            ("ESCALATED_NO_REPLY", "No reply after one reminder; handed off to Gurugram NDR ops desk.", None),
        ],
        reminder_sent=True,
    )

    # 8. Guardrail showcase: no_promise + orphan_confirm_blocked
    _add_thread(
        conv_id="DEMO-CONV-08",
        awb="AWB-DEMO-1008",
        brand="Mamaearth",
        reason_code="FUTURE_DELIVERY_REQUESTED",
        language="hinglish",
        customer_name="Meera Joshi",
        phone_last4="9455",
        address={"line1": "14, Civil Lines", "city": "Delhi", "pincode": "110054"},
        cod_amount=499,
        status="open",
        outcome="no_promise",
        mins_ago=35,
        resolved_mins=None,
        messages=[
            ("agent", "Hi Meera, aapke Mamaearth order (AWB-DEMO-1008) ke liye baad mein delivery request mili hai. Date aur slot batayein.", 0, 0, 0.0, None),
            ("customer", "200 rs discount ya free delivery de do to le lunga", 0, 0, 0.0, None),
            ("agent", "Hum discount, refund, cashback ya free delivery offer nahi kar sakte. Aap chahein to re-attempt schedule karein ya return (RTO) confirm karein.", 920, 88, 0.0110, ["no_promise_intent"]),
            ("customer", "Haan sahi hai", 0, 0, 0.0, None),
            ("agent", "Abhi koi pending delivery request confirm hone ke liye save nahi hui hai. Kripya apna pasand ka option (re-attempt date aur slot, naya address, prepaid, ya return) phir se batayein.", 940, 84, 0.0110, ["orphan_confirm_blocked"]),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in Hinglish (Mamaearth).", None),
            ("NO_PROMISE_BLOCKED", "Declined discount/free-delivery demand via deterministic no-promise guardrail.", None),
            ("ORPHAN_CONFIRM_BLOCKED", "Blocked confirm_pending without staged pending_action; prevented hallucinated confirmation.", None),
        ],
    )

    # 9. Live interactive thread awaiting confirmation
    _add_thread(
        conv_id="DEMO-CONV-09",
        awb="AWB-DEMO-1009",
        brand="boAt",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="en",
        customer_name="Arjun Deshmukh",
        phone_last4="9718",
        address={"line1": "33, Baner Road", "city": "Pune", "pincode": "411045"},
        cod_amount=999,
        status="awaiting_confirmation",
        outcome=None,
        mins_ago=15,
        resolved_mins=None,
        messages=[
            ("agent", "Hi Arjun, we tried delivering your boAt order (AWB-DEMO-1009) but could not reach you. Please share a preferred date and slot, or reply STOP to opt out.", 0, 0, 0.0, None),
            ("customer", "Sorry missed the call, please deliver morning slot", 0, 0, 0.0, None),
            ("agent", f"Please confirm: schedule re-attempt for {next_date} (morning slot)? Reply 'Yes, correct' to confirm.", 900, 92, 0.0109, None),
        ],
        events=[
            ("CONVERSATION_STARTED", "Opened WhatsApp NDR rescue thread in English (boAt).", None),
            ("ACTION_STAGED", f"Staged reattempt ({next_date}, morning) awaiting explicit customer confirmation.", {"date": next_date, "slot": "morning"}),
        ],
        pending_action={
            "action": "reattempt",
            "payload": {"date": next_date, "slot": "morning", "note": "Customer requested slot"},
        },
    )

    db.commit()
    logger.info("Seeded 9 demo conversations and 5 brand configs.")
    return 9


if __name__ == "__main__":
    init_db()
    with SessionLocal() as session:
        count = seed_demo_if_empty(session)
        print(f"Seeded {count} demo conversations.")
