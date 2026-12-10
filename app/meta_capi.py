"""Meta Conversions API: tells Meta that a Direct conversation turned into a booking (feeds ad optimisation).
Does nothing unless META_DATASET_ID and META_CAPI_TOKEN are set. Never raises."""
import logging
import os
import time

import httpx

log = logging.getLogger("bot.capi")


async def send_booking_event(ig_user_id: str) -> bool:
    dataset_id, token = os.getenv("META_DATASET_ID", ""), os.getenv("META_CAPI_TOKEN", "")
    if not dataset_id or not token:
        return False
    payload = {"data": [{
        "event_name": "LeadSubmitted",
        "event_time": int(time.time()),
        "action_source": "business_messaging",
        "messaging_channel": "instagram",
        "user_data": {"ig_sid": ig_user_id},
    }]}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"https://graph.facebook.com/v21.0/{dataset_id}/events",
                                  params={"access_token": token}, json=payload)
        if r.status_code >= 400:
            log.error("CAPI rejected booking event: %s %s", r.status_code, r.text[:300])
            return False
        return True
    except Exception:
        log.exception("CAPI booking event failed")
        return False
