"""
title: SciLifeLab Questionnaire Data Cleanup
oi_type: event
function_id: questionnaire_data_cleanup
description: Delete a user's registration questionnaire answers from whale-auth-tools when the Open WebUI account is deleted.
author: SciLifeLab
version: 0.1.0
requirements: httpx==0.28.1

Deployment: WHALE_AUTH_URL, WHALE_AUTH_API_TOKEN (the same settings as the
registration_questionnaire Function). The Function stays inactive until both
are set. Requires whale-auth-tools 0.5.0 or later.

On user.deleted (admin deletion or SCIM), calls
DELETE /api/v1/questionnaire/submissions?openWebUIUserId=<id>, which removes
every submission the registration_questionnaire Function stored for that account.
The event fires after the account is gone, so submissions are found by the
account ID that registration_questionnaire 0.3.0+ sends; older submissions
without it are not deleted and must be removed by hand.

Events are not retried by Open WebUI. Connection errors and server errors are
retried a few times in the background; a deletion that still fails is logged
with the user ID so an administrator can repeat it. No routes; no restart needed.
"""

import asyncio
import logging
import os
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

log = logging.getLogger(__name__)

REQUIRED = ("WHALE_AUTH_URL", "WHALE_AUTH_API_TOKEN")
PATH = "/api/v1/questionnaire/submissions"
# Delays before the second and later attempts, in seconds.
RETRY_DELAYS = (1, 5, 15)


class Event:
    class Valves(BaseModel):
        pass

    def __init__(self):
        self.valves = self.Valves()
        self._warned = False

    async def event(self, event: dict, __event_name__: str | None = None):
        if __event_name__ != "user.deleted":
            return
        missing = [key for key in REQUIRED if not os.getenv(key, "").strip()]
        if missing:
            if not self._warned:
                log.warning("Questionnaire data cleanup inactive; missing: %s", ", ".join(missing))
                self._warned = True
            return
        subject = event.get("subject") or {}
        user_id = str(subject.get("id") or "").strip()
        if subject.get("type") != "user" or not user_id:
            return
        await self.delete_submissions(user_id)

    async def delete_submissions(self, user_id: str) -> bool:
        service = os.environ["WHALE_AUTH_URL"].strip().rstrip("/")
        parsed = urlsplit(service)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username \
                or parsed.password or parsed.query or parsed.fragment:
            log.error("Invalid WHALE_AUTH_URL; questionnaire data of user id %s not deleted", user_id)
            return False
        headers = {"Authorization": f"Bearer {os.environ['WHALE_AUTH_API_TOKEN'].strip()}"}

        last_status = None
        for attempt, delay in enumerate((0, *RETRY_DELAYS), start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
                    response = await client.delete(f"{service}{PATH}", params={"openWebUIUserId": user_id},
                                                   headers=headers)
            except httpx.HTTPError as error:
                last_status = type(error).__name__
                log.warning("Questionnaire data cleanup attempt %d for user id %s failed: %s",
                            attempt, user_id, last_status)
                continue
            last_status = f"HTTP {response.status_code}"
            if response.status_code == 200:
                try:
                    deleted = int(response.json().get("deleted", 0))
                except (ValueError, TypeError, AttributeError):
                    deleted = 0
                log.info("Deleted %d questionnaire submission(s) of deleted user id %s", deleted, user_id)
                return True
            if response.status_code < 500:
                # Authentication or contract errors do not improve on retry.
                break
            log.warning("Questionnaire data cleanup attempt %d for user id %s returned HTTP %s",
                        attempt, user_id, response.status_code)

        log.error("Questionnaire data of deleted user id %s was not deleted (%s)", user_id, last_status)
        return False
