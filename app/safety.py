from __future__ import annotations

import logging
import re

# Anchored opt-out messages so frustration like "stop wasting my time" is NOT misclassified.
_OPT_OUT_EXACT_RE = re.compile(
    r"^\s*(?:stop|unsubscribe|opt[\s\-]*out|dnd|do\s+not\s+message|don'?t\s+message|"
    r"stop\s+messaging|stop\s+texting|mat\s+bhejo|band\s+karo|ruk\s+ja|ruko|"
    r"बंद\s*करो|मैसेज\s*मत\s*भेजो|मत\s*भेजो|"
    r"நிறுத்து|மெசேஜ்\s*அனுப்பாதீங்க|தொடர்பு\s*கொள்ள\s*வேண்டாம்)[.!?\s]*$",
    re.IGNORECASE,
)

_OPT_OUT_PHRASE_RE = re.compile(
    r"(?:\b(?:unsubscribe|opt[\s\-]*out|stop\s+(?:messaging|texting|sending|contacting|whatsapp)|"
    r"do\s+not\s+(?:message|text|contact)|don'?t\s+(?:message|text|contact)|"
    r"(?:msg|message|messages|whatsapp|call)\s+mat\s+(?:bhejo|bhejiye|karo|kijiye)|"
    r"(?:msg|message|messages|whatsapp|call)\s+band\s+karo|"
    r"disturb\s+mat\s+karo|pareshan\s+mat\s+karo)\b|"
    r"(?:मैसेज\s*मत\s*भेजो|संदेश\s*मत\s*भेजो|परेशान\s*मत\s*करो|मैसेज\s*बंद\s*करो)|"
    r"(?:மெசேஜ்\s*அனுப்பாதீங்க|செய்தி\s*அனுப்பாதீங்க|தொடர்பு\s*கொள்ள\s*வேண்டாம்|தொந்தரவு\s*செய்யாதீர்கள்))",
    re.IGNORECASE,
)

_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s\-.]?)?"
    r"(?:[6-9]\d{9}"
    r"|[6-9]\d{4}[\s\-.]\d{5}"
    r"|[6-9]\d{2}[\s\-.]\d{3}[\s\-.]\d{4}"
    r"|[6-9]\d{3}[\s\-.]\d{3}[\s\-.]\d{3}"
    r"|[6-9]\d(?:[\s\-.]\d{2}){4})(?!\d)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_ADDRESS_PHRASE_RE = re.compile(
    r"\b(?:flat|house|h\.?\s*no\.?|door|plot|apt|apartment|sector|block|phase|lane|gali|"
    r"street|road|rd|nagar|colony|layout|cross|main)\b[^,\n.;]{0,45}",
    re.IGNORECASE,
)

_BANNED_PROMISE_RE = re.compile(
    r"(?:\b(?:refunds?|discounts?|cash\s*back|coupons?|vouchers?|waive(?:d|r)?|"
    r"price\s*drop|money\s*back|free\s*(?:delivery|shipping|mein)|muft|"
    r"extra\s+off|store\s+credit|gift\s+card|compensation|"
    r"\d{1,2}\s*%\s*off|"
    r"flat\s*(?:rs\.?\s*)?\d+\s*(?:rs\.?|rupees|%|off)|"
    r"rs\.?\s*\d+\s*(?:off|discount|cashback|waive)|"
    r"chhoot|paise\s*wapas)\b|"
    r"₹\s*\d+\s*(?:off|discount|cashback|waive)|"
    r"flat\s*₹\s*\d+\s*(?:off|discount|cashback)?|"
    r"(?:रिफंड|छूट|मुफ़्त|मुफ्त|फ्री\s*डिलीवरी|पैसे\s*वापस|कूपन|कैशबैक|कैश\s*बैक)|"
    r"(?:தள்ளுபடி|பணம்\s*திரும்ப|பணம்\s*திருப்பி|இலவச|இலவசமாக|கூப்பன்))",
    re.IGNORECASE,
)

_NEGATION_RE = re.compile(
    r"(?:\b(?:no|not|cannot|can'?t|unable|won'?t|do\s+not|don'?t|never|without|"
    r"not\s+possible|not\s+eligible|nahi|nahin|nhi|nai|mana)\b|"
    r"(?:नहीं|नही|ना|असमर्थ|संभव\s*नहीं)|"
    r"(?:இல்லை|முடியாது|இயலாது))",
    re.IGNORECASE,
)

_ABUSE_RE = re.compile(
    r"(?:\b(?:idiots?|useless|morons?|stupid\s+(?:people|guys|team|company)|"
    r"scam(?:mers?)?|fraud|bastards?|shut\s+up|fuck(?:ing|ers?)?|bitch|shit|"
    r"asshole|bakwas|bewakoof|chutiya|harami)\b|"
    r"(?:बकवास|बेवकूफ|बेवकूफ़|मूर्ख|चूतिया)|"
    r"(?:மடையன்|முட்டாள்|ஏமாற்று))",
    re.IGNORECASE,
)

_FAKE_ATTEMPT_RE = re.compile(
    r"(?:\b(?:no\s+one\s+(?:came|called|visited|reached)|"
    r"nobody\s+(?:came|called|visited)|"
    r"(?:rider|delivery\s*(?:boy|guy|person|agent)?)\s+(?:never|didn'?t|did\s+not)\s+(?:come|call|visit|attempt)|"
    r"never\s+(?:came|called|attempted|visited)|"
    r"no\s+(?:call|attempt)\s+(?:received|made)|"
    r"fake\s+attempt|"
    r"koi\s+(?:bhi\s+)?(?:nahi|nahin|nhi)\s+aaya|"
    r"(?:rider|delivery\s*(?:boy|wala)?)\s+(?:nahi|nahin|nhi)\s+aaya|"
    r"(?:call|phone)\s+(?:hi\s+)?(?:nahi|nahin|nhi)\s+aaya|"
    r"bina\s+(?:aaye|call\s+kiye))\b|"
    r"(?:कोई\s*(?:भी\s*)?नहीं\s*आया|कॉल\s*(?:ही\s*)?नहीं\s*आया|राइडर\s*नहीं\s*आया|"
    r"डिलीवरी\s*वाला\s*नहीं\s*आया|बिना\s*आए|बिना\s*कॉल\s*किए)|"
    r"(?:யாரும்\s*வரவில்லை|யாரும்\s*அழைக்கவில்லை|போன்\s*வரவில்லை|கால்\s*வரவில்லை|ரைடர்\s*வரவில்லை))",
    re.IGNORECASE,
)

_SENTENCE_SPLIT_RE = re.compile(r"[.!?।\n]+")

SAFE_NO_PROMISE_FALLBACK: dict[str, str] = {
    "en": (
        "Sorry, we cannot offer discounts, refunds, or free delivery on this shipment. "
        "I can help schedule a re-attempt or mark it for return (RTO)—which would you prefer?"
    ),
    "hinglish": (
        "Maaf kijiye, is order par hum discount, refund ya free delivery nahi de sakte. "
        "Main delivery re-attempt schedule kar sakta hoon ya return (RTO) mark kar sakta hoon—aap kya chahenge?"
    ),
    "hi": (
        "क्षमा कीजिए, हम इस ऑर्डर पर छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकते। "
        "मैं दोबारा डिलीवरी शेड्यूल कर सकता हूँ या रिटर्न (RTO) मार्क कर सकता हूँ—आप क्या चाहते हैं?"
    ),
    "ta": (
        "மன்னிக்கவும், இந்த ஆர்டருக்கு தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரி வழங்க முடியாது. "
        "மீண்டும் டெலிவரி செய்ய ஏற்பாடு செய்யவா அல்லது ரிட்டர்ன் (RTO) செய்யவா?"
    ),
}

OPT_OUT_CONFIRMATION: dict[str, str] = {
    "en": "You have been opted out and will not receive further messages for this shipment.",
    "hinglish": "Aapko opt-out kar diya gaya hai. Is shipment ke liye ab koi aur message nahi aayega.",
    "hi": "आपको ऑप्ट-आउट कर दिया गया है। इस शिपमेंट के लिए अब कोई और संदेश नहीं भेजा जाएगा।",
    "ta": "நீங்கள் விலக்கப்பட்டுள்ளீர்கள். இந்த ஆர்டருக்கு இனி எந்த செய்தியும் வராது.",
}

POLITE_CLOSE_MESSAGE: dict[str, str] = {
    "en": (
        "I understand you are frustrated, and I am ending this chat politely. "
        "If you need further help, please contact our ops desk at {ops_contact}."
    ),
    "hinglish": (
        "Aapki pareshani samajh sakta hoon, main yeh chat yahin band kar raha hoon. "
        "Agar madad chahiye ho to {ops_contact} par ops team se sampark karein."
    ),
    "hi": (
        "मैं आपकी परेशानी समझता हूँ और यह चैट सम्मानपूर्वक समाप्त कर रहा हूँ। "
        "किसी भी सहायता के लिए कृपया {ops_contact} पर संपर्क करें।"
    ),
    "ta": (
        "உங்கள் சிரமத்தைப் புரிந்துகொள்கிறேன், இந்த உரையாடலை மரியாதையுடன் முடிக்கிறேன். "
        "மேலும் உதவிக்கு {ops_contact} என்ற முகவரியில் தொடர்பு கொள்ளவும்."
    ),
}


def is_opt_out(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_OPT_OUT_EXACT_RE.match(cleaned) or _OPT_OUT_PHRASE_RE.search(cleaned))


def is_abusive(text: str) -> bool:
    return bool(_ABUSE_RE.search(text or ""))


def is_fake_attempt_report(text: str) -> bool:
    return bool(_FAKE_ATTEMPT_RE.search(text or ""))


def mask_pii_for_llm(
    text: str,
    *,
    known_phone: str | None = None,
    known_address: str | None = None,
) -> tuple[str, list[str]]:
    """Mask phones, emails, and saved TMS address before sending text to third-party LLMs."""
    flags: list[str] = []
    masked = text or ""

    if known_phone:
        digits = re.sub(r"\D", "", known_phone)
        if len(digits) >= 10:
            last10 = digits[-10:]
            if last10 in re.sub(r"\D", "", masked):
                masked = masked.replace(known_phone, "[PHONE]").replace(last10, "[PHONE]")
                flags.append("phone_masked")

    if known_address and len(known_address.strip()) >= 6:
        pat = re.compile(re.escape(known_address.strip()), re.IGNORECASE)
        if pat.search(masked):
            masked = pat.sub("[SAVED_ADDRESS]", masked)
            flags.append("address_masked")

    if _PHONE_RE.search(masked):
        masked = _PHONE_RE.sub("[PHONE]", masked)
        if "phone_masked" not in flags:
            flags.append("phone_masked")

    if _EMAIL_RE.search(masked):
        masked = _EMAIL_RE.sub("[EMAIL]", masked)
        flags.append("email_masked")

    return masked, flags


def mask_for_logs(
    text: str,
    *,
    known_phone: str | None = None,
    known_address: str | None = None,
) -> str:
    """Strict redaction for application logs, eval traces, and timeline entries."""
    masked, _ = mask_pii_for_llm(text, known_phone=known_phone, known_address=known_address)
    masked = _ADDRESS_PHRASE_RE.sub("[ADDRESS]", masked)
    return masked


def has_banned_promise(reply_text: str) -> bool:
    """Return True if any sentence mentions a banned benefit without clear negation."""
    for sentence in _SENTENCE_SPLIT_RE.split(reply_text or ""):
        s = sentence.strip()
        if not s:
            continue
        if _BANNED_PROMISE_RE.search(s) and not _NEGATION_RE.search(s):
            return True
    return False


def enforce_no_promise(reply_text: str, language: str = "en") -> tuple[str, bool]:
    """Replace any reply promising refunds/discounts/free delivery with a safe fallback."""
    if has_banned_promise(reply_text):
        fallback = SAFE_NO_PROMISE_FALLBACK.get(language, SAFE_NO_PROMISE_FALLBACK["en"])
        return fallback, True
    return reply_text, False


def safe_log(
    logger: logging.Logger,
    level: int,
    message: str,
    *,
    known_phone: str | None = None,
    known_address: str | None = None,
) -> None:
    logger.log(
        level,
        mask_for_logs(message, known_phone=known_phone, known_address=known_address),
    )
