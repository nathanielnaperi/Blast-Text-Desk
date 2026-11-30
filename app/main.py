"""Blast, a local web desk for texting people who asked to hear from you."""

from __future__ import annotations

import os
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import sys

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Vercel loads this file by path, not as part of the package, so a relative
# import crashes the function before any page can render.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import db, sender, sms


class FreshStatic(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response

STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    if os.environ.get("HAIL_OPEN") == "1":
        threading.Thread(target=_open_browser, daemon=True).start()
    yield


app = FastAPI(title="Blast", docs_url=None, redoc_url=None, lifespan=lifespan)


def _open_browser() -> None:
    time.sleep(0.8)
    webbrowser.open("http://127.0.0.1:8741")


class ContactIn(BaseModel):
    name: str = ""
    phone: str
    notes: str = ""
    list_ids: list[int] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    opted_out: bool = False


class ContactPatch(BaseModel):
    name: str | None = None
    phone: str | None = None
    notes: str | None = None
    list_ids: list[int] | None = None
    tags: list[str] | None = None
    opted_out: bool | None = None


class ListIn(BaseModel):
    name: str


class MembersIn(BaseModel):
    contact_ids: list[int] = Field(default_factory=list)


class PreviewIn(BaseModel):
    body: str = ""
    audience: str = "all"
    list_id: int | None = None
    paste: str = ""


class CampaignIn(BaseModel):
    name: str = ""
    body: str = ""
    audience: str = "all"
    list_id: int | None = None
    paste: str = ""
    consent: bool = False
    send: bool = True


class SendIn(BaseModel):
    consent: bool = False


class SettingsIn(BaseModel):
    mode: str = "demo"
    username: str = ""
    password: str = ""
    sender: str = ""
    clear_password: bool = False


class BalanceIn(BaseModel):
    username: str = ""
    password: str = ""


class TestIn(BaseModel):
    to: str


def _guard(fn):
    try:
        return fn()
    except db.DbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sms.SmsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "app": "Blast"}


@app.get("/api/stats")
def get_stats() -> dict:
    return db.stats()


@app.get("/api/credits")
def get_credits() -> dict:
    stored = db.settings_for_send()
    if not (stored["username"] and stored["password"]):
        return {
            "configured": False,
            "balance": None,
            "detail": "Add your BulkSMS login in Settings to see credits.",
        }
    try:
        data = sms.check_balance(stored["username"], stored["password"])
    except sms.SmsError as exc:
        return {"configured": True, "balance": None, "detail": str(exc)}
    return {"configured": True, "balance": data["balance"], "detail": ""}


@app.get("/api/contacts")
def get_contacts() -> dict:
    return {"contacts": db.list_contacts()}


@app.post("/api/contacts")
def post_contact(payload: ContactIn) -> dict:
    return _guard(
        lambda: db.create_contact(
            payload.name, payload.phone, payload.notes, payload.list_ids, payload.opted_out, payload.tags
        )
    )


@app.patch("/api/contacts/{contact_id}")
def patch_contact(contact_id: int, payload: ContactPatch) -> dict:
    return _guard(lambda: db.update_contact(contact_id, payload.model_dump(exclude_unset=True)))


@app.delete("/api/contacts/{contact_id}")
def remove_contact(contact_id: int) -> dict:
    _guard(lambda: db.delete_contact(contact_id))
    return {"ok": True}


@app.post("/api/contacts/import")
async def import_contacts(file: UploadFile = File(...), list_id: str = Form("")) -> dict:
    raw = await file.read()
    if len(raw) > 2_000_000:
        raise HTTPException(status_code=400, detail="That file is too large. Keep imports under 2 MB.")
    text = _decode(raw)
    chosen: int | None = None
    if list_id.strip():
        try:
            chosen = int(list_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Choose a real list.") from exc
    return _guard(lambda: db.import_contacts(text, chosen))


@app.get("/api/lists")
def get_lists() -> dict:
    return {"lists": db.list_lists()}


@app.post("/api/lists")
def post_list(payload: ListIn) -> dict:
    return _guard(lambda: db.create_list(payload.name))


@app.delete("/api/lists/{list_id}")
def remove_list(list_id: int) -> dict:
    _guard(lambda: db.delete_list(list_id))
    return {"ok": True}


@app.post("/api/lists/{list_id}/members")
def post_members(list_id: int, payload: MembersIn) -> dict:
    _guard(lambda: db.add_members(list_id, payload.contact_ids))
    return {"ok": True}


@app.delete("/api/lists/{list_id}/members/{contact_id}")
def remove_member(list_id: int, contact_id: int) -> dict:
    db.remove_member(list_id, contact_id)
    return {"ok": True}


@app.post("/api/preview")
def post_preview(payload: PreviewIn) -> dict:
    return _guard(lambda: db.preview(payload.audience, payload.list_id, payload.paste, payload.body))


@app.get("/api/campaigns")
def get_campaigns() -> dict:
    return {"campaigns": db.list_campaigns()}


@app.get("/api/campaigns/{campaign_id}")
def get_campaign(campaign_id: int) -> dict:
    campaign = db.get_campaign(campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="That blast is gone.")
    return campaign


@app.post("/api/campaigns")
def post_campaign(payload: CampaignIn) -> dict:
    def run():
        campaign, should_launch = db.create_campaign(
            payload.name,
            payload.body,
            payload.audience,
            payload.list_id,
            payload.paste,
            payload.consent,
            payload.send,
        )
        if should_launch:
            sender.launch(campaign["id"])
        return campaign

    return _guard(run)


@app.post("/api/campaigns/{campaign_id}/send")
def post_send(campaign_id: int, payload: SendIn) -> dict:
    def run():
        campaign, should_launch = db.send_campaign(campaign_id, payload.consent)
        if should_launch:
            sender.launch(campaign["id"])
        return campaign

    return _guard(run)


@app.post("/api/campaigns/{campaign_id}/cancel")
def post_cancel(campaign_id: int) -> dict:
    return _guard(lambda: db.request_cancel(campaign_id))


@app.delete("/api/campaigns/{campaign_id}")
def remove_campaign(campaign_id: int) -> dict:
    _guard(lambda: db.delete_campaign(campaign_id))
    return {"ok": True}


@app.get("/api/settings")
def get_settings() -> dict:
    return db.get_settings()


@app.put("/api/settings")
def put_settings(payload: SettingsIn) -> dict:
    return _guard(
        lambda: db.save_settings(
            payload.mode,
            payload.username,
            payload.password,
            payload.sender,
            payload.clear_password,
        )
    )


@app.post("/api/settings/balance")
def post_balance(payload: BalanceIn) -> dict:
    def run():
        stored = db.settings_for_send()
        username = payload.username.strip() or stored["username"]
        password = payload.password or stored["password"]
        if not username or not password:
            raise db.DbError("Enter your BulkSMS username and password first.")
        return sms.check_balance(username, password)

    return _guard(run)


@app.post("/api/settings/test")
def post_test(payload: TestIn) -> dict:
    def run():
        phone = sms.normalize_phone(payload.to)
        if not phone:
            raise db.DbError("Enter a Philippine mobile like 09171234567, or a full number starting with +.")
        settings = db.settings_for_send()
        if settings["mode"] != "live":
            return {"ok": True, "demo": True, "to": phone, "detail": "Demo mode is on, so no text left this computer."}
        if not (settings["username"] and settings["password"]):
            raise db.DbError("Save your BulkSMS username and password first.")
        with httpx_client() as client:
            results = sms.send_batch(
                client,
                settings["username"],
                settings["password"],
                settings["sender"],
                [{"phone": phone, "body": "Blast test. If you got this, live sending is working. Reply STOP to opt out."}],
                "1",
            )
        outcome = sms.match_result(results, phone)
        if not outcome or not outcome["ok"]:
            raise sms.SmsError(outcome["error"] if outcome else "BulkSMS did not accept the test.")
        return {"ok": True, "demo": False, "to": phone, "provider_id": outcome["provider_id"]}

    return _guard(run)


def httpx_client():
    import httpx

    return httpx.Client(timeout=30.0)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


app.mount("/static", FreshStatic(directory=STATIC), name="static")


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")
