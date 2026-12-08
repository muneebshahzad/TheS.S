import asyncio
import html
import os
import re
import ssl
import time
from datetime import datetime
from html.parser import HTMLParser

import certifi
from aiohttp import ClientTimeout
import requests


_token = ""
_token_created_at = 0.0
_status_cache = {}
_inflight = {}
_payments_cache = {}
_settlements_cache = None
_settlements_cache_expires_at = 0.0
_shipper_advice_cache = None
_shipper_advice_cache_expires_at = 0.0
_TOKEN_TTL_SECONDS = 6 * 60 * 60
_ACTIVE_CACHE_SECONDS = 5 * 60
_TERMINAL_CACHE_SECONDS = 24 * 60 * 60
_PAYMENTS_CACHE_SECONDS = 5 * 60
_OPERATIONS_REFRESH_SECONDS = 6 * 60 * 60
_TERMINAL_STATUSES = {"delivered", "returned", "return delivered", "cancelled"}
_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


class _DigiDokaanPageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.csrf = ""

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "meta" and values.get("name") == "csrf-token":
            self.csrf = html.unescape(values.get("content") or "")


def _web_login_session(config):
    session = requests.Session()
    login_page = session.get(config["web_url"] + "/", timeout=30)
    login_page.raise_for_status()
    parser = _DigiDokaanPageParser()
    parser.feed(login_page.text)
    if not parser.csrf:
        raise RuntimeError("DigiDokaan login token was not found")
    digits = re.sub(r"\D", "", config["phone"])
    number = digits[2:] if digits.startswith("92") else digits.lstrip("0")
    headers = {"Accept": "application/json", "X-CSRF-TOKEN": parser.csrf, "X-Requested-With": "XMLHttpRequest"}
    send = session.post(
        config["web_url"] + "/user/send-otp",
        data={"country_code": "+92", "number": number}, headers=headers, timeout=30,
    )
    send.raise_for_status()
    login = session.post(
        config["web_url"] + "/user/login-new-password",
        data={"password": config["password"], "number": "+92" + number}, headers=headers, timeout=30,
    )
    result = login.json()
    if login.status_code != 200 or str(result.get("code")) != "200":
        raise RuntimeError("DigiDokaan web login failed")
    session.get(config["web_url"] + "/", timeout=30).raise_for_status()
    return session


def generate_trax_load_sheet(tracking_numbers):
    """Generate one DigiDokaan/Trax load sheet for scanned shipments."""
    config = configuration()
    if not config:
        raise RuntimeError("DigiDokaan booking credentials are not configured")
    normalized = []
    for value in tracking_numbers or []:
        tracking_no = re.sub(r"\D", "", str(value or ""))
        if tracking_no and tracking_no not in normalized:
            normalized.append(tracking_no)
    if not normalized:
        raise ValueError("Scan at least one DigiDokaan shipment")
    if len(normalized) > 100:
        raise ValueError("A load sheet can contain at most 100 shipments")

    api_session = requests.Session()
    token_response = api_session.post(
        config["base_url"] + "/api/auth/login",
        json={"phone": config["phone"], "password": config["password"]},
        headers={"Accept": "application/json"}, timeout=30,
    )
    token_response.raise_for_status()
    token = str(token_response.json().get("token") or "")
    if not token:
        raise RuntimeError("DigiDokaan authentication failed")
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    order_numbers = []
    unresolved = []
    for tracking_no in normalized:
        lookup = api_session.post(
            config["base_url"] + "/api/orders/search-courier-order",
            json={"phone": config["phone"], "search_value": tracking_no, "gateway_id": config["gateway_id"]},
            headers=headers, timeout=30,
        )
        try:
            body = lookup.json()
        except ValueError:
            body = {}
        rows = body.get("data") if isinstance(body, dict) else None
        exact = next(
            (row for row in (rows or []) if re.sub(r"\D", "", str(row.get("tracking_no") or "")) == tracking_no),
            None,
        )
        order_no = str((exact or {}).get("order_id") or "").strip()
        if lookup.status_code != 200 or not order_no:
            unresolved.append(tracking_no)
        else:
            order_numbers.append(order_no)
    if unresolved:
        preview = ", ".join(unresolved[:5])
        raise ValueError(f"DigiDokaan could not find: {preview}{'…' if len(unresolved) > 5 else ''}")

    session = _web_login_session(config)
    page = session.get(config["web_url"] + f"/orders/order-detail/{order_numbers[0]}", timeout=30)
    page.raise_for_status()
    parser = _DigiDokaanPageParser()
    parser.feed(page.text)
    if not parser.csrf:
        raise RuntimeError("DigiDokaan load-sheet token was not found")
    form = [
        *(("orders[]", value) for value in order_numbers),
        *(("tracking_numbers[]", value) for value in normalized),
        ("gateway_id", config["gateway_id"]), ("order_type_download", "load_sheet"),
        ("order_type", "2"), ("phone", config["phone"]),
    ]
    response = session.post(
        config["web_url"] + "/orders/generate-load-sheet", data=form,
        headers={"Accept": "application/json", "X-CSRF-TOKEN": parser.csrf, "X-Requested-With": "XMLHttpRequest"}, timeout=90,
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or str(body.get("code")) != "200":
        raise RuntimeError(body.get("error") or body.get("message") or "DigiDokaan could not generate the load sheet")
    result = body.get("data") if isinstance(body.get("data"), dict) else body
    link = result.get("link") or result.get("pdf_link") or result.get("url")
    if not link:
        raise RuntimeError("DigiDokaan returned no load-sheet PDF")
    return {"link": str(link), "tracking_numbers": normalized, "shipment_count": len(normalized)}


def _clean_status(value):
    raw = str(value or "").strip()
    return re.sub(r"^shipment\s*[-–—:]\s*", "", raw, flags=re.IGNORECASE).strip()


def _event_timestamp(event):
    raw = str((event or {}).get("date_time") or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, pattern).timestamp()
        except ValueError:
            continue
    return None


def _latest_tracking_event(events):
    valid = [event for event in (events or []) if isinstance(event, dict) and str(event.get("status") or "").strip()]
    if not valid:
        return None
    dated = [(timestamp, event) for event in valid if (timestamp := _event_timestamp(event)) is not None]
    # DigiDokaan currently sends newest-first. Keep that as the fallback if a
    # future courier payload contains an unrecognised date format.
    return max(dated, key=lambda item: item[0])[1] if dated else valid[0]


def _money(value):
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _normalise_date(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat(timespec="seconds")
    except ValueError:
        pass
    for pattern in ("%d-%m-%Y %I:%M %p", "%d/%m/%Y %I:%M %p", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(raw, pattern).isoformat(timespec="seconds")
        except ValueError:
            continue
    return raw


def _payment_record(order, detail_body):
    data = detail_body.get("data") if isinstance(detail_body, dict) else None
    detail = data.get("order_detail") if isinstance(data, dict) else None
    tracking = data.get("tracking_response") if isinstance(data, dict) else None
    detail = detail if isinstance(detail, dict) else {}
    tracking = tracking if isinstance(tracking, dict) else {}
    latest = _latest_tracking_event(tracking.get("data"))
    shipment_status = _clean_status(
        (latest or {}).get("status")
        or order.get("courier_status")
        or order.get("status")
        or "Unknown"
    )
    upper_status = shipment_status.upper()
    order_amount = _money(detail.get("amount") if detail else order.get("price"))
    delivery_charges = _money(tracking.get("delivery_charges"))
    other_charges = _money(tracking.get("other_charges"))
    reserve_amount = _money(tracking.get("reserve_amount"))
    net_cod = _money(tracking.get("total_cod_amount"))
    if not net_cod and order_amount:
        net_cod = max(round(order_amount - delivery_charges - other_charges - reserve_amount, 2), 0)
    # DigiDokaan uses negative values here for charges on unpaid shipments.
    # They are not payments received and must not inflate outstanding COD.
    amount_paid = max(_money(tracking.get("amount_paid")), 0)
    settlement_id = str(tracking.get("settlement_id") or "").strip()
    raw_payment_status = str(detail.get("payment_status") or "").strip()
    final_returns = (
        "RETURNED TO SHIPPER", "RETURNED TO SENDER", "RETURN SUBMITTED",
        "RETURN COMPLETED", "RETURN DELIVERED", "RTO DELIVERED",
        "RTO COMPLETED", "CANCELLED", "CANCELED",
    )
    is_delivered = "UNDELIVERED" not in upper_status and (
        upper_status == "DELIVERED"
        or upper_status.endswith(" - DELIVERED")
        or upper_status.startswith("DELIVERED ")
    )
    is_not_payable = any(value in upper_status for value in final_returns)
    raw_paid = raw_payment_status.casefold() in {"1", "paid", "settled", "completed"}
    if settlement_id or raw_paid or (net_cod > 0 and amount_paid >= net_cod):
        payment_status = "Settled"
    elif amount_paid > 0:
        payment_status = "Partially paid"
    elif is_not_payable:
        payment_status = "Not payable"
    elif is_delivered:
        payment_status = "Pending settlement"
    else:
        payment_status = "Awaiting delivery"
    outstanding = max(round(net_cod - amount_paid, 2), 0)
    return {
        "order_id": str(order.get("external_reference_no") or order.get("order_id") or "").strip(),
        "digidokaan_order_id": str(order.get("order_id") or "").strip(),
        "tracking_number": str(order.get("tracking_no") or "").strip(),
        "created_at": _normalise_date(order.get("created_at")),
        "shipment_status": shipment_status,
        "payment_mode": str(detail.get("payment_mode") or order.get("payment_mode") or "COD").strip(),
        "payment_status": payment_status,
        "raw_payment_status": raw_payment_status,
        "order_amount": order_amount,
        "delivery_charges": delivery_charges,
        "other_charges": other_charges,
        "reserve_amount": reserve_amount,
        "net_cod": net_cod,
        "amount_paid": amount_paid,
        "outstanding": outstanding,
        "settlement_id": settlement_id,
    }


def summarize_payment_records(records):
    summary = {
        "shipments": len(records),
        "gross_cod": 0.0,
        "deductions": 0.0,
        "expected_net_cod": 0.0,
        "amount_paid": 0.0,
        "pending_settlement": 0.0,
        "awaiting_delivery": 0.0,
        "settled_shipments": 0,
    }
    for record in records:
        summary["gross_cod"] += _money(record.get("order_amount"))
        summary["deductions"] += sum(
            _money(record.get(field)) for field in ("delivery_charges", "other_charges", "reserve_amount")
        )
        summary["expected_net_cod"] += _money(record.get("net_cod"))
        summary["amount_paid"] += _money(record.get("amount_paid"))
        if record.get("payment_status") in {"Pending settlement", "Partially paid"}:
            summary["pending_settlement"] += _money(record.get("outstanding"))
        if record.get("payment_status") == "Awaiting delivery":
            summary["awaiting_delivery"] += _money(record.get("net_cod"))
        if record.get("payment_status") == "Settled":
            summary["settled_shipments"] += 1
    for key, value in list(summary.items()):
        if isinstance(value, float):
            summary[key] = round(value, 2)
    return summary


def configuration():
    values = {
        "base_url": (os.getenv("DIGIDOKAAN_API_URL") or "https://digidokaan.pk").rstrip("/"),
        "phone": (os.getenv("DIGIDOKAAN_PHONE") or "").strip(),
        "password": os.getenv("DIGIDOKAAN_PASSWORD") or "",
        "gateway_id": str(os.getenv("DIGIDOKAAN_GATEWAY_ID") or "5").strip(),
        "web_url": (os.getenv("DIGIDOKAAN_WEB_URL") or "https://web.digidokaan.pk").rstrip("/"),
    }
    if not values["phone"] or not values["password"]:
        return None
    return values


def _tcs_gateway_candidates(config):
    configured = str(config.get("gateway_id") or "").strip()
    raw = os.getenv("DIGIDOKAAN_TCS_GATEWAY_IDS") or "1,2,3,4,6,7,8,9,10,11,12"
    candidates = []
    for value in raw.split(","):
        gateway_id = value.strip()
        if gateway_id and gateway_id != configured and gateway_id not in candidates:
            candidates.append(gateway_id)
    return candidates


def _looks_like_tcs_tracking(tracking_number):
    digits = re.sub(r"\D", "", str(tracking_number or ""))
    return len(digits) == 12 and digits.startswith("17")


def display_status_from_detail(body, fallback=None):
    """Return the actionable latest status shown by DigiDokaan.

    Exception events carry the useful courier reason separately from the
    account's lagging summary status.  Surface that reason so the dashboard
    routes these orders to Need Attention.
    """
    data = body.get("data") if isinstance(body, dict) else None
    tracking = data.get("tracking_response") if isinstance(data, dict) else None
    events = tracking.get("data") if isinstance(tracking, dict) else None
    latest = _latest_tracking_event(events)
    if isinstance(latest, dict):
        event_status = _clean_status(latest.get("status"))
        reason = str(latest.get("status_reason") or "").strip()
        if reason and any(
            marker in event_status.casefold()
            for marker in ("delivery unsuccessful", "reason validation", "shipper advise", "undelivered")
        ):
            return f"Undelivered - {reason}"
        if event_status:
            return event_status
    current = _clean_status(tracking.get("courier_status")) if isinstance(tracking, dict) else ""
    return current or fallback


async def _access_token(session, config):
    global _token, _token_created_at
    if _token and time.monotonic() - _token_created_at < _TOKEN_TTL_SECONDS:
        return _token

    loop = asyncio.get_running_loop()
    lock = getattr(loop, "digidokaan_auth_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        loop.digidokaan_auth_lock = lock

    async with lock:
        if _token and time.monotonic() - _token_created_at < _TOKEN_TTL_SECONDS:
            return _token
        async with session.post(
            config["base_url"] + "/api/auth/login",
            json={"phone": config["phone"], "password": config["password"]},
            headers={"Accept": "application/json"},
            timeout=ClientTimeout(total=20),
            ssl=_SSL_CONTEXT,
        ) as response:
            payload = await response.json(content_type=None)
        token = str(payload.get("token") or "").strip() if isinstance(payload, dict) else ""
        if response.status != 200 or not token:
            raise RuntimeError("DigiDokaan authentication failed")
        _token = token
        _token_created_at = time.monotonic()
        return token


def _cached_status(tracking_number):
    cached = _status_cache.get(tracking_number)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    if cached:
        _status_cache.pop(tracking_number, None)
    return None


async def _fetch_status(session, tracking_number, config):
    global _token, _token_created_at
    token = await _access_token(session, config)
    payload = {
        "phone": config["phone"],
        "search_value": tracking_number,
        "gateway_id": config["gateway_id"],
    }
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    async with session.post(
        config["base_url"] + "/api/orders/search-courier-order",
        json=payload,
        headers=headers,
        timeout=ClientTimeout(total=20),
        ssl=_SSL_CONTEXT,
    ) as response:
        body = await response.json(content_type=None)

    if response.status == 401 or (isinstance(body, dict) and body.get("code") == 401):
        _token = ""
        _token_created_at = 0.0
        headers["Authorization"] = "Bearer " + await _access_token(session, config)
        async with session.post(
            config["base_url"] + "/api/orders/search-courier-order",
            json=payload,
            headers=headers,
            timeout=ClientTimeout(total=20),
            ssl=_SSL_CONTEXT,
        ) as response:
            body = await response.json(content_type=None)

    rows = body.get("data") if isinstance(body, dict) else None
    if response.status == 200 and (not isinstance(rows, list) or not rows):
        # TCS and other secondary couriers can belong to a different gateway
        # than the account default. DigiDokaan's unscoped search resolves the
        # gateway from the CN and keeps existing configured-gateway behavior as
        # the fast first attempt.
        fallback_payload = {"phone": config["phone"], "search_value": tracking_number}
        async with session.post(
            config["base_url"] + "/api/orders/search-courier-order",
            json=fallback_payload,
            headers=headers,
            timeout=ClientTimeout(total=20),
            ssl=_SSL_CONTEXT,
        ) as response:
            body = await response.json(content_type=None)
        rows = body.get("data") if isinstance(body, dict) else None
    if response.status == 200 and (not isinstance(rows, list) or not rows) and _looks_like_tcs_tracking(tracking_number):
        for gateway_id in _tcs_gateway_candidates(config):
            async with session.post(
                config["base_url"] + "/api/orders/search-courier-order",
                json={"phone": config["phone"], "search_value": tracking_number, "gateway_id": gateway_id},
                headers=headers,
                timeout=ClientTimeout(total=20),
                ssl=_SSL_CONTEXT,
            ) as response:
                body = await response.json(content_type=None)
            rows = body.get("data") if isinstance(body, dict) else None
            if response.status == 200 and isinstance(rows, list) and rows:
                break
    if response.status != 200 or not isinstance(rows, list) or not rows:
        if _looks_like_tcs_tracking(tracking_number):
            try:
                async with session.post(
                    config["base_url"] + "/api/seller/order/get_single_order_detail",
                    json={"phone": config["phone"], "order_no": tracking_number},
                    headers=headers,
                    timeout=ClientTimeout(total=20),
                    ssl=_SSL_CONTEXT,
                ) as detail_response:
                    detail_body = await detail_response.json(content_type=None)
                if detail_response.status == 200:
                    return display_status_from_detail(detail_body)
            except Exception:
                pass
        return None
    exact = next(
        (row for row in rows if str(row.get("tracking_no") or "").strip() == tracking_number),
        rows[0],
    )
    summary_status = _clean_status(exact.get("courier_status") or exact.get("status")) or None
    order_id = str(exact.get("order_id") or "").strip()
    if not order_id:
        return summary_status

    # The search endpoint's courier_status can lag behind the shipment
    # timeline. The order detail endpoint is the authoritative source for the
    # latest tracking event shown in DigiDokaan itself.
    try:
        async with session.post(
            config["base_url"] + "/api/seller/order/get_single_order_detail",
            json={"phone": config["phone"], "order_no": order_id},
            headers=headers,
            timeout=ClientTimeout(total=20),
            ssl=_SSL_CONTEXT,
        ) as detail_response:
            detail_body = await detail_response.json(content_type=None)
        data = detail_body.get("data") if isinstance(detail_body, dict) else None
        tracking = data.get("tracking_response") if isinstance(data, dict) else None
        if detail_response.status == 200:
            return display_status_from_detail(detail_body, summary_status) or summary_status
    except Exception:
        # Preserve the usable search result if the detail endpoint is
        # temporarily unavailable.
        pass
    return summary_status


async def fetch_tracking_status(session, tracking_number):
    """Return a DigiDokaan status while deduplicating concurrent lookups."""
    normalized = "".join(character for character in str(tracking_number or "") if character.isdigit())
    if not normalized:
        return None
    cached = _cached_status(normalized)
    if cached:
        return cached
    config = configuration()
    if not config:
        return None

    task = _inflight.get(normalized)
    if task is None:
        task = asyncio.create_task(_fetch_status(session, normalized, config))
        _inflight[normalized] = task
    try:
        status = await task
        if status:
            ttl = _TERMINAL_CACHE_SECONDS if status.casefold() in _TERMINAL_STATUSES else _ACTIVE_CACHE_SECONDS
            _status_cache[normalized] = (status, time.monotonic() + ttl)
        return status
    except Exception as error:
        print(f"DigiDokaan tracking unavailable for {normalized}: {error}")
        return None
    finally:
        if _inflight.get(normalized) is task:
            _inflight.pop(normalized, None)


async def fetch_tracking_history(session, tracking_number):
    """Return DigiDokaan events in the portal's existing tracking-history shape."""
    normalized = "".join(character for character in str(tracking_number or "") if character.isdigit())
    config = configuration()
    if not normalized or not config:
        return []
    try:
        token = await _access_token(session, config)
        headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
        timeout = ClientTimeout(total=20)
        async with session.post(
            config["base_url"] + "/api/orders/search-courier-order",
            json={"phone": config["phone"], "search_value": normalized, "gateway_id": config["gateway_id"]},
            headers=headers,
            timeout=timeout,
            ssl=_SSL_CONTEXT,
        ) as response:
            search_body = await response.json(content_type=None)
        rows = search_body.get("data") if isinstance(search_body, dict) else None
        if response.status == 200 and (not isinstance(rows, list) or not rows):
            async with session.post(
                config["base_url"] + "/api/orders/search-courier-order",
                json={"phone": config["phone"], "search_value": normalized},
                headers=headers,
                timeout=timeout,
                ssl=_SSL_CONTEXT,
            ) as response:
                search_body = await response.json(content_type=None)
            rows = search_body.get("data") if isinstance(search_body, dict) else None
        if response.status == 200 and (not isinstance(rows, list) or not rows) and _looks_like_tcs_tracking(normalized):
            for gateway_id in _tcs_gateway_candidates(config):
                async with session.post(
                    config["base_url"] + "/api/orders/search-courier-order",
                    json={"phone": config["phone"], "search_value": normalized, "gateway_id": gateway_id},
                    headers=headers,
                    timeout=timeout,
                    ssl=_SSL_CONTEXT,
                ) as response:
                    search_body = await response.json(content_type=None)
                rows = search_body.get("data") if isinstance(search_body, dict) else None
                if response.status == 200 and isinstance(rows, list) and rows:
                    break
        if response.status != 200 or not isinstance(rows, list) or not rows:
            if not _looks_like_tcs_tracking(normalized):
                return []
            async with session.post(
                config["base_url"] + "/api/seller/order/get_single_order_detail",
                json={"phone": config["phone"], "order_no": normalized},
                headers=headers,
                timeout=timeout,
                ssl=_SSL_CONTEXT,
            ) as response:
                detail_body = await response.json(content_type=None)
            if response.status != 200:
                return []
            data = detail_body.get("data") if isinstance(detail_body, dict) else None
            detail = data.get("order_detail") if isinstance(data, dict) else None
            tracking = data.get("tracking_response") if isinstance(data, dict) else None
            events = tracking.get("data") if isinstance(tracking, dict) else None
            if not isinstance(events, list):
                return []
            detail = detail if isinstance(detail, dict) else {}
            return [{
                "ConsignmentNo": normalized,
                "TransactionDate": event.get("date_time") or "",
                "ProcessDescForPortal": _clean_status(event.get("status")),
                "ReasonDesc": event.get("status_reason") or "",
                "ConsigneeName": detail.get("customer_name") or "",
                "ConsigneeCity": detail.get("customer_city") or "",
            } for event in reversed(events) if isinstance(event, dict) and str(event.get("status") or "").strip()]
        order = next(
            (row for row in rows if str(row.get("tracking_no") or "").strip() == normalized),
            rows[0],
        )
        order_id = str(order.get("order_id") or "").strip()
        if not order_id:
            return []
        async with session.post(
            config["base_url"] + "/api/seller/order/get_single_order_detail",
            json={"phone": config["phone"], "order_no": order_id},
            headers=headers,
            timeout=timeout,
            ssl=_SSL_CONTEXT,
        ) as response:
            detail_body = await response.json(content_type=None)
        data = detail_body.get("data") if isinstance(detail_body, dict) else None
        detail = data.get("order_detail") if isinstance(data, dict) else None
        tracking = data.get("tracking_response") if isinstance(data, dict) else None
        events = tracking.get("data") if isinstance(tracking, dict) else None
        if response.status != 200 or not isinstance(detail, dict) or not isinstance(events, list):
            return []
        history = []
        for event in reversed(events):
            if not isinstance(event, dict) or not str(event.get("status") or "").strip():
                continue
            history.append(
                {
                    "ConsignmentNo": normalized,
                    "TransactionDate": event.get("date_time") or "",
                    "ProcessDescForPortal": _clean_status(event.get("status")),
                    "ReasonDesc": event.get("status_reason") or "",
                    "ConsigneeName": detail.get("customer_name") or "",
                    "ConsigneeCity": detail.get("customer_city") or "",
                }
            )
        return history
    except Exception as error:
        print(f"DigiDokaan tracking history unavailable for {normalized}: {error}")
        return []


async def fetch_payment_records(session, search_value=None, force=False):
    """Return non-customer DigiDokaan COD and settlement fields for the account."""
    configured_queries = str(os.getenv("DIGIDOKAAN_TRACKING_SEARCH_PREFIX") or "223,173")
    queries = [str(search_value).strip()] if search_value is not None else [
        value.strip() for value in configured_queries.split(",") if value.strip()
    ]
    query = ",".join(queries)
    cached = _payments_cache.get(query)
    if not force and cached and cached[1] > time.monotonic():
        return cached[0]
    config = configuration()
    if not config or not query:
        return []
    try:
        token = await _access_token(session, config)
        headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
        timeout = ClientTimeout(total=30)
        async def search(prefix, gateway_id=None):
            payload = {"phone": config["phone"], "search_value": prefix}
            if gateway_id:
                payload["gateway_id"] = gateway_id
            async with session.post(
                config["base_url"] + "/api/orders/search-courier-order",
                json=payload,
                headers=headers,
                timeout=timeout,
                ssl=_SSL_CONTEXT,
            ) as response:
                body = await response.json(content_type=None)
            data = body.get("data") if isinstance(body, dict) else None
            return data if response.status == 200 and isinstance(data, list) else []

        searches = []
        for prefix in queries:
            searches.append(search(prefix, config["gateway_id"]))
            prefix_digits = re.sub(r"\D", "", str(prefix))
            if prefix_digits.startswith("17"):
                searches.append(search(prefix))
                searches.extend(search(prefix, gateway_id) for gateway_id in _tcs_gateway_candidates(config))
        search_results = await asyncio.gather(*searches)
        rows = []
        seen_orders = set()
        for result in search_results:
            for row in result:
                identity = str(row.get("order_id") or row.get("tracking_no") or "").strip()
                if identity and identity in seen_orders:
                    continue
                if identity:
                    seen_orders.add(identity)
                rows.append(row)

        semaphore = asyncio.Semaphore(6)

        async def fetch_one(order):
            order_id = str(order.get("order_id") or "").strip()
            detail_body = {}
            if order_id:
                try:
                    async with semaphore:
                        async with session.post(
                            config["base_url"] + "/api/seller/order/get_single_order_detail",
                            json={"phone": config["phone"], "order_no": order_id},
                            headers=headers,
                            timeout=timeout,
                            ssl=_SSL_CONTEXT,
                        ) as detail_response:
                            if detail_response.status == 200:
                                detail_body = await detail_response.json(content_type=None)
                except Exception:
                    detail_body = {}
            return _payment_record(order, detail_body)

        records = await asyncio.gather(*(fetch_one(order) for order in rows if isinstance(order, dict)))
        records.sort(key=lambda record: record.get("created_at") or "", reverse=True)
        _payments_cache[query] = (records, time.monotonic() + _PAYMENTS_CACHE_SECONDS)
        return records
    except Exception as error:
        print(f"DigiDokaan payments unavailable: {error}")
        return []


def _digidokaan_response_ok(response_status, body):
    return response_status == 200 and isinstance(body, dict) and body.get("code") in {None, 200}


async def fetch_payments(session, force=False):
    """Return the official settlement ledger and paid-cheque history."""
    global _settlements_cache, _settlements_cache_expires_at
    if not force and _settlements_cache is not None and _settlements_cache_expires_at > time.monotonic():
        return _settlements_cache
    config = configuration()
    if not config:
        raise RuntimeError("DigiDokaan payment credentials are not configured")
    token = await _access_token(session, config)
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    payload = {"phone": config["phone"]}
    timeout = ClientTimeout(total=30)

    async def post(path):
        async with session.post(
            config["base_url"] + "/api/" + path,
            json=payload,
            headers=headers,
            timeout=timeout,
            ssl=_SSL_CONTEXT,
        ) as response:
            body = await response.json(content_type=None)
        if not _digidokaan_response_ok(response.status, body):
            raise RuntimeError("DigiDokaan payments are temporarily unavailable")
        return body

    balance, ready, ledger = await asyncio.gather(
        post("settlements/ledger_ready_for_payment_balance"),
        post("settlements/ledger_ready_for_payments"),
        post("settlements/ledger_single_cheque_detail"),
    )
    try:
        cheques = await _fetch_cheque_history(session, config, headers)
    except Exception as error:
        print(f"DigiDokaan cheque history unavailable: {error}")
        cheques = []
    result = {"balance": balance, "ready": ready, "ledger": ledger, "cheques": cheques}
    _settlements_cache = result
    _settlements_cache_expires_at = time.monotonic() + _OPERATIONS_REFRESH_SECONDS
    return result


def _money_from_text(value):
    matches = re.findall(r"-?\d[\d,]*(?:\.\d+)?", str(value or ""))
    cleaned = matches[-1].replace(",", "") if matches else ""
    try:
        return round(float(cleaned or 0), 2)
    except ValueError:
        return 0.0


def _plain_html(value):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


async def _fetch_cheque_history(session, config, api_headers):
    """Discover cheque IDs from the merchant page, then load their shipments."""
    timeout = ClientTimeout(total=30)
    async with session.get(config["web_url"] + "/", timeout=timeout, ssl=_SSL_CONTEXT) as response:
        login_html = await response.text()
    csrf_match = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)', login_html, re.I)
    if not csrf_match:
        csrf_match = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']', login_html, re.I)
    if not csrf_match:
        raise RuntimeError("DigiDokaan web login token was not found")
    csrf = html.unescape(csrf_match.group(1))
    digits = re.sub(r"\D", "", config["phone"])
    number = digits[2:] if digits.startswith("92") else digits.lstrip("0")
    web_headers = {"Accept": "application/json", "X-CSRF-TOKEN": csrf, "X-Requested-With": "XMLHttpRequest"}
    async with session.post(
        config["web_url"] + "/user/send-otp",
        data={"country_code": "+92", "number": number},
        headers=web_headers,
        timeout=timeout,
        ssl=_SSL_CONTEXT,
    ) as response:
        login_step = await response.json(content_type=None)
    if login_step.get("code") != 201:
        raise RuntimeError("DigiDokaan web account requires an interactive login")
    async with session.post(
        config["web_url"] + "/user/login-new-password",
        data={"password": config["password"], "number": "+92" + number},
        headers=web_headers,
        timeout=timeout,
        ssl=_SSL_CONTEXT,
    ) as response:
        login_result = await response.json(content_type=None)
    if login_result.get("code") != 200:
        raise RuntimeError("DigiDokaan web payment login failed")
    async with session.get(config["web_url"] + "/", timeout=timeout, ssl=_SSL_CONTEXT) as response:
        await response.read()
    async with session.get(config["web_url"] + "/manage/merchant-payment-ledger", timeout=timeout, ssl=_SSL_CONTEXT) as response:
        ledger_html = await response.text()

    cheques = []
    row_pattern = re.compile(r"<tr[^>]*class=[\"'][^\"']*\bcheque\b[^\"']*[\"'][^>]*>(.*?)</tr>", re.I | re.S)
    for row_html in row_pattern.findall(ledger_html):
        cells = [_plain_html(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.I | re.S)]
        id_match = re.search(r"merchant-ledger/(\d+|[0-9a-f-]{20,})(?=[/?#\"'\s<]|$)", row_html, re.I)
        if not id_match and len(cells) > 1:
            id_match = re.fullmatch(r"Cheque\s*[-–—:]\s*(\d+)", cells[1], re.I)
        if not id_match:
            continue
        cheque_no = id_match.group(1)
        cheque = {
            "cheque_no": cheque_no,
            "cheque_date": cells[0] if cells else "",
            "bank": cells[2] if len(cells) > 2 else "",
            "amount": _money_from_text(cells[3] if len(cells) > 3 else ""),
            "balance": _money_from_text(cells[4] if len(cells) > 4 else ""),
            "status": "Paid",
        }
        async with session.post(
            config["base_url"] + "/api/settlements/ledger_single_cheque_detail",
            json={"phone": config["phone"], "cheque_no": cheque_no},
            headers=api_headers,
            timeout=timeout,
            ssl=_SSL_CONTEXT,
        ) as response:
            detail = await response.json(content_type=None)
        cheque["shipments"] = detail if _digidokaan_response_ok(response.status, detail) and isinstance(detail.get("data"), list) else {"data": []}
        cheques.append(cheque)
    return cheques


async def fetch_pending_shipper_advice(session, force=False):
    """Return pending DigiDokaan shipper-advice requests."""
    global _shipper_advice_cache, _shipper_advice_cache_expires_at
    if not force and _shipper_advice_cache is not None and _shipper_advice_cache_expires_at > time.monotonic():
        return _shipper_advice_cache
    config = configuration()
    if not config:
        return []
    token = await _access_token(session, config)
    timeout = ClientTimeout(total=20)
    async with session.post(
        config["base_url"] + "/api/courier/get_shipper_advice_order",
        json={"phone": config["phone"]},
        headers={"Accept": "application/json", "Authorization": "Bearer " + token},
        timeout=timeout,
        ssl=_SSL_CONTEXT,
    ) as response:
        body = await response.json(content_type=None)
    rows = body.get("data") if isinstance(body, dict) else None
    if response.status != 200 or not isinstance(rows, list):
        raise RuntimeError("DigiDokaan shipper advice is temporarily unavailable")
    _shipper_advice_cache = rows
    _shipper_advice_cache_expires_at = time.monotonic() + _OPERATIONS_REFRESH_SECONDS
    return rows


async def submit_shipper_advice(session, tracking_number, gateway_id, advice_status, remarks):
    """Submit a reattempt or return instruction for one pending shipment."""
    global _shipper_advice_cache, _shipper_advice_cache_expires_at
    normalized_tracking = "".join(ch for ch in str(tracking_number or "") if ch.isdigit())
    normalized_status = str(advice_status or "").strip().casefold()
    if not normalized_tracking or normalized_status not in {"reattempt", "return"}:
        raise ValueError("Choose Reattempt or Return")
    clean_remarks = str(remarks or "").strip()
    if not clean_remarks:
        raise ValueError("Remarks are required")
    config = configuration()
    if not config:
        raise RuntimeError("DigiDokaan is not configured")
    token = await _access_token(session, config)
    timeout = ClientTimeout(total=25)
    async with session.post(
        config["base_url"] + "/api/courier/shipper_advice_action",
        json={
            "phone": config["phone"],
            "gateway_id": str(gateway_id or config["gateway_id"]),
            "tracking_no": normalized_tracking,
            "shipper_advice_status": normalized_status,
            "shipper_advice_remarks": clean_remarks,
        },
        headers={"Accept": "application/json", "Authorization": "Bearer " + token},
        timeout=timeout,
        ssl=_SSL_CONTEXT,
    ) as response:
        body = await response.json(content_type=None)
    if response.status != 200 or not isinstance(body, dict) or body.get("code") != 200:
        message = (body.get("error") or body.get("message")) if isinstance(body, dict) else ""
        raise RuntimeError(message or "DigiDokaan did not accept the shipper advice")
    _shipper_advice_cache = None
    _shipper_advice_cache_expires_at = 0.0
    return body
