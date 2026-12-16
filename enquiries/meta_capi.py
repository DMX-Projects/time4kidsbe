"""Meta Conversions API — CRM / Conversion Leads events.

Sends Instant Form lead stage changes from TIME Kids CRM back to the dataset
so Events Manager can optimize for qualified leads.

Payload: https://developers.facebook.com/docs/marketing-api/conversions-api/conversion-leads-integration/payload-specification/
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

DEFAULT_DATASET_ID = "1502626011898766"
DEFAULT_API_VERSION = "v26.0"
LEAD_EVENT_SOURCE = "TIME Kids CRM"
ACTION_SOURCE = "system_generated"
EVENT_SOURCE = "crm"

# Untouched / first CRM row = Meta's initial raw-lead stage.
_INITIAL_STATUSES = frozenset({"", "untouched", "new"})

# Every CRM stage after Untouched is a qualified lead and is sent to Meta,
# EXCEPT these (not answering / not interested / wrong enquiry).
# A new Instant Form still sends "Lead" on import so Meta lead coverage stays high.
NON_QUALIFIED_CRM_STATUSES = frozenset(
    {
        "not_answering_calls",
        "not_answering",
        "not_interested",
        "wrong_enquiry",
    }
)

# Campaign landing-page sources (Timekids-lp-* / Timekids-meta-* forms).
LANDING_PAGE_SOURCES = frozenset({"july_lp", "july_meta", "lp_wb"})


def meta_capi_dataset_id() -> str:
    return (
        getattr(settings, "META_CAPI_DATASET_ID", "")
        or os.getenv("META_CAPI_DATASET_ID")
        or DEFAULT_DATASET_ID
    ).strip() or DEFAULT_DATASET_ID


def meta_capi_api_version() -> str:
    raw = (
        getattr(settings, "META_CAPI_API_VERSION", "")
        or os.getenv("META_CAPI_API_VERSION")
        or DEFAULT_API_VERSION
    ).strip()
    if raw and not raw.startswith("v"):
        raw = f"v{raw}"
    return raw or DEFAULT_API_VERSION


def meta_capi_access_token() -> str:
    return (
        getattr(settings, "META_CAPI_ACCESS_TOKEN", "")
        or os.getenv("META_CAPI_ACCESS_TOKEN")
        or ""
    ).strip()


def meta_capi_lead_event_source() -> str:
    return (
        getattr(settings, "META_CAPI_LEAD_EVENT_SOURCE", "")
        or os.getenv("META_CAPI_LEAD_EVENT_SOURCE")
        or LEAD_EVENT_SOURCE
    ).strip() or LEAD_EVENT_SOURCE


def meta_capi_test_event_code() -> str:
    return (
        getattr(settings, "META_CAPI_TEST_EVENT_CODE", "")
        or os.getenv("META_CAPI_TEST_EVENT_CODE")
        or ""
    ).strip()


def meta_capi_is_configured() -> bool:
    return bool(meta_capi_access_token() and meta_capi_dataset_id())


def hash_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_email(raw: str) -> str:
    return str(raw or "").strip().lower()


def normalize_phone_e164_digits(raw: str, *, country_code: str = "91") -> str:
    """Digits-only phone with country code (India default). Do not hash yet."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        return ""
    cc = re.sub(r"\D", "", country_code) or "91"
    if digits.startswith(cc) and len(digits) >= 10 + len(cc):
        return digits
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{cc}{digits}"
    return digits


def _strip_for_name(raw: str) -> str:
    text = str(raw or "").strip().lower()
    text = re.sub(r"[^\w\s]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _strip_for_place(raw: str) -> str:
    text = str(raw or "").strip().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def split_name(full_name: str) -> tuple[str, str]:
    parts = [p for p in _strip_for_name(full_name).split(" ") if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[-1]


def is_qualified_capi_status(status: str) -> bool:
    """Any stage after Untouched, except not answering / not interested / wrong enquiry."""
    key = str(status or "").strip().lower()
    return bool(key) and key not in _INITIAL_STATUSES and key not in NON_QUALIFIED_CRM_STATUSES


def should_upload_capi_event(status: str, *, event_name: str | None = None) -> bool:
    """Allow qualified stages, plus the initial Lead event for new Instant Forms."""
    if is_qualified_capi_status(status):
        return True
    name = (event_name or "").strip()
    status_key = str(status or "").strip().lower()
    return name == "Lead" and status_key in _INITIAL_STATUSES


def is_landing_page_lead(lead: Any) -> bool:
    """CRM row submitted from a campaign landing page (not a Meta Instant Form)."""
    if meta_leadgen_id_from_lead(lead):
        return False
    source = str(getattr(lead, "source", "") or "").strip().lower()
    return source in LANDING_PAGE_SOURCES and bool(str(getattr(lead, "landing_page_url", "") or "").strip())


def is_capi_eligible_lead(lead: Any) -> bool:
    """Meta Instant Form leads and campaign landing-page leads are sent to Meta."""
    return bool(meta_leadgen_id_from_lead(lead)) or is_landing_page_lead(lead)


def should_upload_lead_event(lead: Any, status: str, *, event_name: str | None = None) -> bool:
    """
    Per-lead upload rule.

    Landing-page leads: the thank-you page Meta Pixel already fires ``Lead`` from
    the browser, so the server sends only qualified CRM stages (no duplicate Lead).
    Instant Form leads: initial ``Lead`` + qualified stages.
    """
    if is_landing_page_lead(lead):
        return is_qualified_capi_status(status)
    return should_upload_capi_event(status, event_name=event_name)


def event_name_for_status(status: str) -> str:
    """Free-form CRM stage name. Initial raw lead is always 'Lead'."""
    value = str(status or "").strip()
    if value.lower() in _INITIAL_STATUSES:
        return "Lead"
    from .models import CrmLeadStatus

    for choice in CrmLeadStatus:
        if choice.value == value:
            return str(choice.label)
    return value or "Lead"


def meta_leadgen_id_from_lead(lead: Any) -> str:
    payload = getattr(lead, "raw_payload", None)
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("meta_leadgen_id") or "").strip()


def _parse_lead_id(raw: str) -> int | None:
    digits = re.sub(r"\D", "", str(raw or ""))
    if 15 <= len(digits) <= 17:
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def _fbclid_from_lead(lead: Any) -> str:
    payload = getattr(lead, "raw_payload", None)
    if not isinstance(payload, dict):
        payload = {}
    for key in ("fbclid", "meta_fbclid", "fbc"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    url = str(getattr(lead, "landing_page_url", "") or "").strip()
    if not url or "fbclid=" not in url.lower():
        return ""
    try:
        return str((parse_qs(urlparse(url).query).get("fbclid") or [""])[0] or "").strip()
    except Exception:
        return ""


_FBP_RE = re.compile(r"^fb\.\d\.\d+\.\d+$")
_FBC_RE = re.compile(r"^fb\.\d\.\d+\.\S+$")


def _client_ip_from_request(request: Any) -> str:
    meta = getattr(request, "META", {}) or {}
    forwarded = str(meta.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
    for candidate in (forwarded, meta.get("HTTP_X_REAL_IP"), meta.get("REMOTE_ADDR")):
        value = str(candidate or "").strip()
        if value and value not in ("127.0.0.1", "::1"):
            return value[:64]
    return ""


def meta_match_fields_from_request(request: Any, data: dict | None = None) -> dict[str, str]:
    """
    Website match keys for Conversions API (stored in CrmLead.raw_payload).

    ``fbp`` / ``fbc`` come from the form body (landing form.js reads the Pixel
    cookies) or the same-origin request cookies; IP and user agent from headers.
    """
    data = data or {}
    cookies = getattr(request, "COOKIES", {}) or {}
    out: dict[str, str] = {}

    for key, cookie, pattern, limit in (("fbp", "_fbp", _FBP_RE, 255), ("fbc", "_fbc", _FBC_RE, 500)):
        # Invalid values are blanked so a bad body value never reaches Meta.
        out[key] = ""
        for candidate in (data.get(key), cookies.get(cookie)):
            value = str(candidate or "").strip()
            if pattern.match(value):
                out[key] = value[:limit]
                break

    ip = _client_ip_from_request(request)
    if ip:
        out["client_ip_address"] = ip
    ua = str((getattr(request, "META", {}) or {}).get("HTTP_USER_AGENT") or "").strip()
    if ua:
        out["client_user_agent"] = ua[:500]
    return out


def _fbc_value(fbclid: str, event_time: int) -> str:
    raw = str(fbclid or "").strip()
    if not raw:
        return ""
    if raw.startswith("fb."):
        return raw
    return f"fb.1.{int(event_time)}.{raw}"


def _unix_ts(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = int(value)
        if ts > 10_000_000_000:
            ts //= 1000
        return ts if ts > 0 else None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _unix_ts(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except ValueError:
        return None


def _lead_generated_time(lead: Any) -> int | None:
    payload = getattr(lead, "raw_payload", None)
    if isinstance(payload, dict):
        ts = _unix_ts(payload.get("meta_created_time"))
        if ts:
            return ts
    return _unix_ts(getattr(lead, "created_at", None))


def build_user_data(lead: Any, *, event_time: int) -> dict[str, Any]:
    user_data: dict[str, Any] = {}
    lead_id = _parse_lead_id(meta_leadgen_id_from_lead(lead))
    if lead_id is not None:
        user_data["lead_id"] = lead_id

    # fbc creation time = when the ad click landed (lead created), not the stage change.
    fbc = _fbc_value(_fbclid_from_lead(lead), _lead_generated_time(lead) or event_time)
    if fbc:
        user_data["fbc"] = fbc

    email = normalize_email(getattr(lead, "email", "") or "")
    if email and "@" in email:
        user_data["em"] = [hash_sha256(email)]

    phone = normalize_phone_e164_digits(getattr(lead, "mobile", "") or "")
    if phone:
        user_data["ph"] = [hash_sha256(phone)]

    first, last = split_name(getattr(lead, "full_name", "") or "")
    if first:
        user_data["fn"] = [hash_sha256(first)]
    if last:
        user_data["ln"] = [hash_sha256(last)]

    city = _strip_for_place(getattr(lead, "city", "") or "")
    if city:
        user_data["ct"] = [hash_sha256(city)]

    state = _strip_for_place(getattr(lead, "state", "") or "")
    if state:
        user_data["st"] = [hash_sha256(state)]

    user_data["country"] = [hash_sha256("in")]

    payload = getattr(lead, "raw_payload", None)
    if isinstance(payload, dict):
        pin = re.sub(r"\D", "", str(payload.get("meta_post_code") or ""))
        if len(pin) >= 5:
            user_data["zp"] = [hash_sha256(pin)]

        # Website landing-page leads: browser id + IP / UA (sent unhashed, per Meta spec).
        fbp = str(payload.get("fbp") or "").strip()
        if fbp:
            user_data["fbp"] = fbp
        for key in ("client_ip_address", "client_user_agent"):
            value = str(payload.get(key) or "").strip()
            if value:
                user_data[key] = value

    return user_data


def build_crm_event(
    lead: Any,
    *,
    event_name: str | None = None,
    event_time: int | None = None,
) -> dict[str, Any] | None:
    """Return one Conversions API event, or None if matching data is too thin."""
    name = (event_name or event_name_for_status(getattr(lead, "status", "") or "")).strip() or "Lead"
    now = int(time.time())
    generated = _lead_generated_time(lead) or 0
    ts = int(event_time) if event_time else now
    # Meta discards CRM events timestamped before the Instant Form lead was created.
    if generated and ts < generated:
        ts = generated + 1
    if ts > now:
        ts = now

    user_data = build_user_data(lead, event_time=ts)
    if not user_data:
        return None
    if "lead_id" not in user_data and "em" not in user_data and "ph" not in user_data and "fbc" not in user_data:
        return None

    event_id = f"tkcrm:{meta_leadgen_id_from_lead(lead) or getattr(lead, 'pk', '')}:{name}:{ts}"
    return {
        "event_name": name,
        "event_time": ts,
        "event_id": event_id[:100],
        "action_source": ACTION_SOURCE,
        "user_data": user_data,
        "custom_data": {
            "event_source": EVENT_SOURCE,
            "lead_event_source": meta_capi_lead_event_source(),
        },
    }


def build_payload(
    events: list[dict[str, Any]],
    *,
    test_event_code: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {"data": events}
    code = (test_event_code or "").strip()
    if code:
        body["test_event_code"] = code
    return body


def _events_url(dataset_id: str = "") -> str:
    return f"https://graph.facebook.com/{meta_capi_api_version()}/{dataset_id or meta_capi_dataset_id()}/events"


def post_crm_events(
    events: list[dict[str, Any]],
    *,
    test_event_code: str = "",
    timeout: int = 15,
    dataset_id: str = "",
    access_token: str = "",
) -> dict[str, Any]:
    if not events:
        return {"ok": False, "skipped": True, "reason": "empty_events"}
    token = access_token or meta_capi_access_token()
    if not token:
        return {"ok": False, "skipped": True, "reason": "not_configured"}

    body = build_payload(events, test_event_code=test_event_code)
    body["access_token"] = token
    encoded = json.dumps(body).encode("utf-8")
    req = Request(
        _events_url(dataset_id),
        data=encoded,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw) if raw else {}
            return {"ok": True, "response": data}
    except HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        logger.warning("Meta CAPI HTTP %s: %s", exc.code, err_body or exc.reason)
        return {"ok": False, "error": f"HTTP {exc.code}", "detail": err_body or str(exc.reason)}
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logger.warning("Meta CAPI request failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def send_crm_stage_event(
    lead: Any,
    *,
    event_name: str | None = None,
    event_time: int | None = None,
    test_event_code: str = "",
) -> dict[str, Any]:
    """Build and POST one CRM stage event for a campaign lead."""
    if not meta_capi_is_configured():
        return {"ok": False, "skipped": True, "reason": "not_configured"}
    if not is_capi_eligible_lead(lead):
        return {"ok": False, "skipped": True, "reason": "not_meta_or_landing_page_lead"}
    status = getattr(lead, "status", "") or ""
    name = (event_name or event_name_for_status(status)).strip() or "Lead"
    if not should_upload_lead_event(lead, status, event_name=name):
        return {"ok": False, "skipped": True, "reason": "not_qualified_status"}

    event = build_crm_event(lead, event_name=name, event_time=event_time)
    if not event:
        return {"ok": False, "skipped": True, "reason": "insufficient_user_data"}

    code = (test_event_code or meta_capi_test_event_code()).strip()
    result = post_crm_events([event], test_event_code=code)
    if result.get("ok"):
        logger.info(
            "Meta CAPI sent event_name=%s crm_id=%s lead_id=%s events_received=%s",
            event.get("event_name"),
            getattr(lead, "pk", None),
            (event.get("user_data") or {}).get("lead_id"),
            (result.get("response") or {}).get("events_received"),
        )
    return {**result, "event_name": event.get("event_name"), "crm_lead_id": getattr(lead, "pk", None)}


def _send_async(lead_pk: int, event_name: str, event_time: int) -> None:
    try:
        from .models import CrmLead

        lead = CrmLead.objects.filter(pk=lead_pk).first()
        if not lead:
            return
        send_crm_stage_event(lead, event_name=event_name, event_time=event_time)
    except Exception:
        logger.exception("Meta CAPI background send failed crm_id=%s event_name=%s", lead_pk, event_name)


def _run_in_thread(lead_pk: int, event_name: str, event_time: int) -> None:
    thread = threading.Thread(
        target=_send_async,
        args=(lead_pk, event_name, event_time),
        daemon=True,
        name=f"meta-capi-{lead_pk}",
    )
    thread.start()


def schedule_crm_stage_event(lead: Any, *, event_name: str | None = None) -> None:
    """Fire a CAPI upload after the CRM row commits. Never raises to the request."""
    try:
        if not meta_capi_is_configured():
            return
        if not is_capi_eligible_lead(lead):
            return
        status = getattr(lead, "status", "") or ""
        name = (event_name or event_name_for_status(status)).strip() or "Lead"
        if not should_upload_lead_event(lead, status, event_name=name):
            return
        pk = getattr(lead, "pk", None)
        if not pk:
            return
        event_time = int(time.time())

        def _after_commit() -> None:
            _run_in_thread(int(pk), name, event_time)

        try:
            transaction.on_commit(_after_commit)
        except Exception:
            _after_commit()
    except Exception:
        logger.exception(
            "Meta CAPI schedule failed crm_id=%s",
            getattr(lead, "pk", None),
        )


# ---------------------------------------------------------------------------
# Admission landing pages (timekids-2g → kids_enquiry) → same dataset as all
# other CRM events (META_CAPI_DATASET_ID / META_CAPI_ACCESS_TOKEN).
# ---------------------------------------------------------------------------
# The thank-you pages already fire the browser Pixel "Lead", so the server
# sends only qualified CRM stages (same rule as franchise leads).


def admission_capi_dataset_id() -> str:
    return meta_capi_dataset_id()


def admission_capi_access_token() -> str:
    return meta_capi_access_token()


def admission_capi_is_configured() -> bool:
    return meta_capi_is_configured()


def admission_landing_status(row: Any) -> str:
    payload = getattr(row, "raw_payload", None)
    if not isinstance(payload, dict):
        return "untouched"
    return str(payload.get("crm_status") or "").strip() or "untouched"


def is_admission_landing_lead(row: Any) -> bool:
    return "admission" in str(getattr(row, "enquiry_type", "") or "").lower()


def _admission_row_as_lead(row: Any) -> Any:
    """Adapt a KidsEnquiry row to the fields build_crm_event() reads."""
    from types import SimpleNamespace

    return SimpleNamespace(
        pk=f"adm{getattr(row, 'pk', '')}",
        full_name=getattr(row, "name", "") or "",
        email=getattr(row, "email", "") or "",
        mobile=getattr(row, "mobileno", "") or getattr(row, "mobile", "") or "",
        city=getattr(row, "city", "") or "",
        state=getattr(row, "state", "") or "",
        status=admission_landing_status(row),
        landing_page_url="",
        created_at=getattr(row, "created_date", None),
        raw_payload={},
    )


def send_admission_landing_stage_event(
    row: Any,
    *,
    event_name: str | None = None,
    test_event_code: str = "",
) -> dict[str, Any]:
    """POST one qualified CRM stage for an admission landing-page lead."""
    if not admission_capi_is_configured():
        return {"ok": False, "skipped": True, "reason": "not_configured"}
    if not is_admission_landing_lead(row):
        return {"ok": False, "skipped": True, "reason": "not_admission_landing_lead"}
    status = admission_landing_status(row)
    if not is_qualified_capi_status(status):
        return {"ok": False, "skipped": True, "reason": "not_qualified_status"}

    lead = _admission_row_as_lead(row)
    name = (event_name or event_name_for_status(status)).strip()
    event = build_crm_event(lead, event_name=name)
    if not event:
        return {"ok": False, "skipped": True, "reason": "insufficient_user_data"}

    result = post_crm_events(
        [event],
        test_event_code=(test_event_code or meta_capi_test_event_code()).strip(),
        dataset_id=admission_capi_dataset_id(),
        access_token=admission_capi_access_token(),
    )
    if result.get("ok"):
        logger.info(
            "Meta CAPI (admission) sent event_name=%s kids_enquiry_id=%s events_received=%s",
            event.get("event_name"),
            getattr(row, "pk", None),
            (result.get("response") or {}).get("events_received"),
        )
    return {**result, "event_name": event.get("event_name"), "kids_enquiry_id": getattr(row, "pk", None)}


def _send_admission_async(row_pk: int) -> None:
    try:
        from .models import KidsEnquiry

        row = KidsEnquiry.objects.filter(pk=row_pk).first()
        if row:
            send_admission_landing_stage_event(row)
    except Exception:
        logger.exception("Meta CAPI (admission) background send failed kids_enquiry_id=%s", row_pk)


def schedule_admission_landing_stage_event(row: Any) -> None:
    """Fire after commit when an admission landing lead moves to a qualified stage."""
    try:
        if not admission_capi_is_configured() or not is_admission_landing_lead(row):
            return
        if not is_qualified_capi_status(admission_landing_status(row)):
            return
        pk = getattr(row, "pk", None)
        if not pk:
            return

        def _after_commit() -> None:
            threading.Thread(
                target=_send_admission_async,
                args=(int(pk),),
                daemon=True,
                name=f"meta-capi-adm-{pk}",
            ).start()

        try:
            transaction.on_commit(_after_commit)
        except Exception:
            _after_commit()
    except Exception:
        logger.exception("Meta CAPI (admission) schedule failed kids_enquiry_id=%s", getattr(row, "pk", None))
