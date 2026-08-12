"""Availability First handoff back to the 3D Guild site.

A guest can pick convenient Battle start times on the site before having a
profile here. The site stores that choice, sends the person to us with a
ONE-TIME token in the ``/start`` deep link, and waits for us to say "this token
belongs to player_code N" once the questionnaire is submitted. Only then can it
turn the saved choice into real applications, so the person never has to return
to the site and pick the same times again.

Design notes:

* The token is opaque to us. We never parse it, never store it beyond the
  sign-up funnel, and never log its value.
* We send ``player_code``, never a site profile id: the canonical person is
  resolved on the site, from data it already owns.
* ``urllib`` in a worker thread rather than a new HTTP dependency: this is one
  short POST per completed registration, and requirements.txt is deliberately a
  pinned list of direct dependencies.
* Failure NEVER breaks registration. The applicant has already been accepted
  into the queue by the time we get here; a site outage must not undo that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from app.core.config import get_settings

logger = logging.getLogger(__name__)

INTAKE_PATH = "/api/availability/bot-intake"
BATTLES_PATH = "/battles"
DEFAULT_BATTLES_URL = "https://3d-guild.com/battles"


@dataclass(frozen=True)
class SessionChoice:
    """One Battle Session the person picked on the site.

    ``starts_at`` is the ISO instant the site sent; ``timezone`` is the
    Session's IANA zone. Both are echoed back to the person in the private
    confirmation, so they see WHICH dates were fixed.
    """

    starts_at: str
    timezone: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class HandoffResult:
    """Outcome of one callback attempt. ``ok`` means the site accepted the token."""

    ok: bool
    status: int | None
    detail: str
    # The Sessions the site fixed for this person. Decoration only: an older
    # site that does not send them still yields a perfectly valid result.
    sessions: tuple[SessionChoice, ...] = field(default=())


def _site_endpoint(base_url: str) -> str | None:
    """Absolute intake URL, or None when the configured base is unusable."""
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return urljoin(base_url if base_url.endswith("/") else base_url + "/", INTAKE_PATH.lstrip("/"))


def handoff_enabled() -> bool:
    settings = get_settings()
    return bool(
        settings.availability_site_url
        and settings.availability_intake_secret
        and _site_endpoint(settings.availability_site_url)
    )


def _parse_sessions(raw: bytes) -> tuple[SessionChoice, ...]:
    """The ``sessions`` list from a successful intake response.

    Purely defensive: the claim already succeeded by the time this runs, so a
    missing, truncated or oddly-shaped body degrades to "no list" rather than
    an error.
    """
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ()
    entries = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return ()

    sessions: list[SessionChoice] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        starts_at = entry.get("startsAt")
        if not isinstance(starts_at, str) or not starts_at:
            continue
        timezone = entry.get("timezone")
        title = entry.get("title")
        sessions.append(
            SessionChoice(
                starts_at=starts_at,
                timezone=timezone if isinstance(timezone, str) else None,
                title=title if isinstance(title, str) and title.strip() else None,
            )
        )
    return tuple(sessions)


def _post(url: str, secret: str, payload: dict[str, str], timeout: float) -> HandoffResult:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "content-type": "application/json",
            "x-bot-intake-secret": secret,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            # 200 = converted immediately, 202 = accepted and waiting for the
            # site's participant sync. Both mean the token was consumed.
            return HandoffResult(
                True, response.status, "accepted", _parse_sessions(response.read())
            )
    except urllib.error.HTTPError as exc:
        # 410 = token already used or expired, 403 = wrong secret, 503 = the
        # site has no intake secret configured. None of these are retried here:
        # the token is single-use and a retry loop would not help.
        return HandoffResult(False, exc.code, f"http_{exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HandoffResult(False, None, f"unreachable: {exc.__class__.__name__}")


def battles_url() -> str:
    """Public /battles page of the configured site, for the confirmation link."""
    base_url = get_settings().availability_site_url
    if base_url and _site_endpoint(base_url):
        return urljoin(
            base_url if base_url.endswith("/") else base_url + "/",
            BATTLES_PATH.lstrip("/"),
        )
    return DEFAULT_BATTLES_URL


def format_session_lines(sessions: tuple[SessionChoice, ...]) -> str:
    """Bullet list of fixed dates, in each Session's own timezone.

    An unparseable instant falls back to the raw string: showing something
    honest beats hiding the date the site did fix.
    """
    lines: list[str] = []
    for session in sessions:
        text = session.starts_at
        try:
            instant = datetime.fromisoformat(session.starts_at.replace("Z", "+00:00"))
            zone = session.timezone
            if zone:
                try:
                    instant = instant.astimezone(ZoneInfo(zone))
                except (KeyError, ValueError):
                    zone = None
            stamp = instant.strftime("%d.%m.%Y %H:%M")
            text = f"{stamp} ({zone})" if zone else stamp
        except ValueError:
            pass
        if session.title:
            text = f"{text} — {session.title}"
        lines.append(f"• {text}")
    return "\n".join(lines)


async def notify_availability_intake(token: str, player_code: object) -> HandoffResult:
    """Tell the site that ``token`` now belongs to ``player_code``.

    Never raises: the caller has already committed the application.
    """
    settings = get_settings()
    base_url = settings.availability_site_url
    secret = settings.availability_intake_secret

    if not token or not base_url or not secret:
        return HandoffResult(False, None, "disabled")

    endpoint = _site_endpoint(base_url)
    if not endpoint:
        logger.warning(
            "availability handoff skipped: AVAILABILITY_SITE_URL is not an http(s) URL"
        )
        return HandoffResult(False, None, "bad_site_url")

    if player_code is None:
        return HandoffResult(False, None, "no_player_code")

    payload = {"token": token, "playerCode": str(player_code)}

    try:
        result = await asyncio.to_thread(
            _post, endpoint, secret, payload, settings.availability_timeout_seconds
        )
    except Exception:  # pragma: no cover - defensive, thread failure
        logger.exception("availability handoff crashed")
        return HandoffResult(False, None, "crashed")

    # player_code is not PII; the token is never logged.
    logger.info(
        "availability handoff",
        extra={"extra_fields": {
            "ok": result.ok,
            "status": result.status,
            "detail": result.detail,
            "player_code": str(player_code),
        }},
    )
    return result
