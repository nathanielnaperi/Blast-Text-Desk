"""Background delivery for a blast. Demo mode never leaves this computer."""

from __future__ import annotations

import os
import threading
import time

import httpx

from . import db, sms


def launch(campaign_id: int) -> None:
    threading.Thread(target=_run, args=(campaign_id,), name=f"blast-{campaign_id}", daemon=True).start()


def _run(campaign_id: int) -> None:
    try:
        _send_all(campaign_id)
        db.finish_campaign(campaign_id)
    except Exception as exc:
        db.fail_campaign(campaign_id, str(exc))


def _send_all(campaign_id: int) -> None:
    messages = db.queued_messages(campaign_id)
    settings = db.settings_for_send()
    if settings["mode"] == "live":
        _send_live(campaign_id, messages, settings)
        return
    delay = 0 if os.environ.get("HAIL_FAST") == "1" else (0.22 if len(messages) <= 20 else 0.04)
    for message in messages:
        if db.cancelled(campaign_id):
            db.cancel_remaining(campaign_id)
            break
        if db.contact_opted_out(message["contact_id"]):
            db.mark_message(message["id"], "skipped", error="Opted out")
            continue
        if delay:
            time.sleep(delay)
        db.mark_message(message["id"], "sent", provider_id=f"demo_{message['id']}")


def _send_live(campaign_id: int, messages: list[dict], settings: dict) -> None:
    client = httpx.Client(timeout=30.0)
    batch: list[dict] = []
    try:
        for message in messages:
            if db.cancelled(campaign_id):
                db.cancel_remaining(campaign_id)
                return
            if db.contact_opted_out(message["contact_id"]):
                db.mark_message(message["id"], "skipped", error="Opted out")
                continue
            batch.append(message)
            if len(batch) == 50:
                _flush(client, settings, batch)
                batch = []
        if batch and not db.cancelled(campaign_id):
            _flush(client, settings, batch)
        elif db.cancelled(campaign_id):
            db.cancel_remaining(campaign_id)
    finally:
        client.close()


def _flush(client: httpx.Client, settings: dict, batch: list[dict]) -> None:
    groups: dict[str, list[dict]] = {"1": [], "2": []}
    for message in batch:
        groups[sms.message_type(message["body"])].append(message)
    for kind, items in groups.items():
        if not items:
            continue
        try:
            results = sms.send_batch(
                client,
                settings["username"],
                settings["password"],
                settings["sender"],
                items,
                kind,
            )
        except Exception as exc:
            for message in items:
                db.mark_message(message["id"], "failed", error=str(exc))
            continue
        for message in items:
            outcome = sms.match_result(results, message["phone"])
            if outcome and outcome["ok"]:
                db.mark_message(message["id"], "sent", provider_id=outcome["provider_id"])
            else:
                error = outcome["error"] if outcome else "BulkSMS did not return a result for this number."
                db.mark_message(message["id"], "failed", error=error)
