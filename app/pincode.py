from __future__ import annotations

import re
from dataclasses import dataclass

from app.tms_client import DelliveryTMSClient, TMSError

_PINCODE_RE = re.compile(r"^\d{6}$")


@dataclass(frozen=True)
class PincodeCheckResult:
    pincode: str
    valid: bool
    serviceable: bool
    reason: str = ""
    checked_via_tms: bool = False


def normalize_pincode(raw: str) -> str:
    return re.sub(r"\s+", "", raw or "")


async def check_pincode_serviceability(
    tms: DelliveryTMSClient,
    api_key: str,
    raw_pincode: str,
) -> PincodeCheckResult:
    pincode = normalize_pincode(raw_pincode)
    if not _PINCODE_RE.match(pincode):
        return PincodeCheckResult(
            pincode=pincode,
            valid=False,
            serviceable=False,
            reason="Pincode must be exactly 6 digits.",
            checked_via_tms=False,
        )

    try:
        resp = await tms.check_pincode(api_key, pincode)
    except TMSError as exc:
        return PincodeCheckResult(
            pincode=pincode,
            valid=True,
            serviceable=False,
            reason=f"Unable to verify pincode right now ({exc.status_code or 'network'}).",
            checked_via_tms=False,
        )

    valid = bool(resp.get("valid", False))
    serviceable = bool(resp.get("serviceable", False))
    reason = ""
    if not valid:
        reason = "Pincode is invalid."
    elif not serviceable:
        reason = "Pincode is currently not serviceable for delivery."
    return PincodeCheckResult(
        pincode=pincode,
        valid=valid,
        serviceable=serviceable,
        reason=reason,
        checked_via_tms=True,
    )
