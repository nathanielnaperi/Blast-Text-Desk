"""Phone cleanup, message merge fields, and BulkSMS Philippines sends."""

from __future__ import annotations

import re

import httpx

GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM_EXT = set("^{}\\[~]|€\f")
TOKEN = re.compile(r"\{(name|first_name|firstname|phone)\}", re.I)
MAX_BODY = 1600


class SmsError(Exception):
    pass


def normalize_phone(raw: str) -> str | None:
    """Return E.164. Numbers without a country code are treated as Philippine mobiles."""
    text = (raw or "").strip()
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        if 8 <= len(digits) <= 15:
            return "+" + digits
        return None
    if digits.startswith("0") and len(digits) == 11:
        return "+63" + digits[1:]
    if len(digits) == 10 and digits.startswith("9"):
        return "+63" + digits
    if len(digits) == 12 and digits.startswith("63"):
        return "+" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if 8 <= len(digits) <= 15:
        return "+" + digits
    return None


def personalize(body: str, name: str, phone: str) -> str:
    full = (name or "").strip()
    first = full.split()[0] if full else ""
    values = {
        "name": full or "there",
        "first_name": first or "there",
        "firstname": first or "there",
        "phone": phone or "",
    }

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1).lower(), match.group(0))

    return TOKEN.sub(replace, body)


def segments(text: str) -> dict:
    """SMS segment estimate. Extension characters count as two in GSM-7."""
    if any(ch not in GSM_BASIC and ch not in GSM_EXT for ch in text):
        units = len(text)
        single, multi = 70, 67
        encoding = "UCS-2"
    else:
        units = sum(2 if ch in GSM_EXT else 1 for ch in text)
        single, multi = 160, 153
        encoding = "GSM-7"
    if units <= 0:
        count = 0
    elif units <= single:
        count = 1
    else:
        count = (units + multi - 1) // multi
    return {"encoding": encoding, "units": units, "segments": count, "limit": MAX_BODY}


def parse_people_blob(text: str) -> tuple[list[dict], int]:
    """Parse pasted lines. Each line is a phone, or a phone plus a name."""
    people: list[dict] = []
    invalid = 0
    seen: set[str] = set()
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in re.split(r"[,;\t|]", line) if part.strip()]
        phone = None
        name = ""
        if len(parts) == 1:
            phone = normalize_phone(parts[0])
        else:
            left = normalize_phone(parts[0])
            right = normalize_phone(parts[-1])
            if left and not right:
                phone = left
                name = " ".join(parts[1:])
            elif right and not left:
                phone = right
                name = " ".join(parts[:-1])
            elif left and right:
                phone = left
                name = " ".join(parts[1:])
        if not phone or phone in seen:
            if not phone:
                invalid += 1
            continue
        seen.add(phone)
        people.append({"name": name, "phone": phone})
    return people, invalid


SEND_URLS = (
    "https://www.isms.com.my/isms_send_json.php",
    "https://ww3.isms.com.my/isms_send_json.php",
    "https://smtpapi.vocotext.com/isms_send_json.php",
    "https://smtpapi2.vocotext.com/isms_send_json.php",
)
BALANCE_URLS = (
    "https://www.isms.com.my/isms_balance_json.php",
    "https://ww3.isms.com.my/isms_balance_json.php",
)
_CODES = {
    -1000: "BulkSMS hit an unknown error.",
    -1001: "BulkSMS rejected the username or password.",
    -1002: "The BulkSMS account is suspended or expired.",
    -1003: "This computer's IP is not whitelisted on bulksms.com.ph.",
    -1004: "The BulkSMS account does not have enough credits.",
    -1005: "BulkSMS rejected the message encoding.",
    -1006: "That message is too long for BulkSMS.",
    -1008: "BulkSMS rejected a phone number or a required field.",
    -1010: "BulkSMS allows at most 50 numbers in one request.",
    -1012: "That message has characters BulkSMS cannot send with this encoding.",
    -1013: "BulkSMS requires the API terms to be accepted.",
    -1014: "BulkSMS could not read the request.",
}


def message_type(body: str) -> str:
    """BulkSMS type 1 is ASCII. Anything else has to go as Unicode."""
    return "1" if body.isascii() else "2"


def gateway_number(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def send_batch(
    client: httpx.Client,
    username: str,
    password: str,
    sender: str,
    messages: list[dict],
    kind: str,
) -> dict[str, dict]:
    if len(messages) > 50:
        raise SmsError("BulkSMS allows at most 50 numbers in one request.")
    payload = {
        "un": username,
        "pwd": password,
        "type": kind,
        "agreedterm": "YES",
        "messages": [
            {"dstno": gateway_number(message["phone"]), "msg": message["body"]}
            for message in messages
        ],
    }
    if sender:
        payload["sendid"] = sender
    return interpret_send(_post_json(client, SEND_URLS, payload))


def check_balance(username: str, password: str) -> dict:
    with httpx.Client(timeout=20.0) as client:
        data = _post_json(client, BALANCE_URLS, {"un": username, "pwd": password})
    if str(data.get("status") or "") != "success":
        raise SmsError(_explain(data))
    return {"balance": str(data.get("balance") or "0"), "username": str(data.get("username") or username)}


def interpret_send(data: dict) -> dict[str, dict]:
    results = data.get("results")
    status = str(data.get("status") or "")
    if status == "error" or not isinstance(results, list):
        raise SmsError(_explain(data))
    parsed: dict[str, dict] = {}
    for item in results:
        if not isinstance(item, dict):
            continue
        key = re.sub(r"\D", "", str(item.get("dstno") or ""))
        if not key:
            continue
        ok = _as_int(item.get("code")) == 2000
        parsed[key] = {
            "ok": ok,
            "provider_id": str(item.get("sms_id") or ""),
            "error": "" if ok else _explain(item),
        }
    return parsed


def match_result(parsed: dict[str, dict], phone: str) -> dict | None:
    digits = gateway_number(phone)
    if digits in parsed:
        return parsed[digits]
    for key, value in parsed.items():
        if key and (digits.endswith(key) or key.endswith(digits)):
            return value
    return None


def _post_json(client: httpx.Client, urls: tuple[str, ...], payload: dict) -> dict:
    last_error = SmsError("Could not reach bulksms.com.ph.")
    for url in urls:
        try:
            response = client.post(url, json=payload)
        except httpx.HTTPError:
            last_error = SmsError("Could not reach bulksms.com.ph.")
            continue
        if response.status_code >= 500:
            last_error = SmsError(f"BulkSMS returned HTTP {response.status_code}.")
            continue
        try:
            data = response.json()
        except Exception:
            last_error = SmsError("BulkSMS returned a response that was not JSON.")
            continue
        if isinstance(data, dict):
            return data
        last_error = SmsError("BulkSMS returned a response that was not JSON.")
    raise last_error


def _explain(data: dict) -> str:
    code = _as_int(data.get("code"))
    if code in _CODES:
        return _CODES[code]
    text = str(data.get("message") or data.get("status") or "").strip()
    return text or "BulkSMS rejected the send."


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
