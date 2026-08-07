"""Availability First handoff to the 3D Guild site.

Covers the parts that can go wrong silently: a malformed deep-link payload, a
misconfigured site URL, and — most importantly — that a site outage never turns
a successful registration into a failure.
"""

import json

import pytest

from app.core.config import get_settings
from app.handlers.registration import _availability_token
from app.services import availability


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _configure(monkeypatch, *, url="https://3d-guild.com", secret="s3cret"):
    if url is None:
        monkeypatch.delenv("AVAILABILITY_SITE_URL", raising=False)
    else:
        monkeypatch.setenv("AVAILABILITY_SITE_URL", url)
    if secret is None:
        monkeypatch.delenv("AVAILABILITY_BOT_INTAKE_SECRET", raising=False)
    else:
        monkeypatch.setenv("AVAILABILITY_BOT_INTAKE_SECRET", secret)
    get_settings.cache_clear()


# --- deep link payload ------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["abc123", "a-b_c", "A" * 128],
)
def test_valid_start_payload_is_accepted(raw):
    assert _availability_token(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [None, "", "   ", "A" * 129, "has space", "semi;colon", "sla/sh", "../etc"],
)
def test_malformed_start_payload_is_ignored(raw):
    # A hand-crafted link must not be able to push arbitrary text at the site.
    assert _availability_token(raw) is None


def test_payload_is_trimmed():
    assert _availability_token("  token  ") == "token"


# --- endpoint resolution ----------------------------------------------------


def test_endpoint_is_built_from_the_site_root():
    assert (
        availability._site_endpoint("https://3d-guild.com")
        == "https://3d-guild.com/api/availability/bot-intake"
    )
    assert (
        availability._site_endpoint("https://3d-guild.com/")
        == "https://3d-guild.com/api/availability/bot-intake"
    )


@pytest.mark.parametrize("bad", ["", "not-a-url", "ftp://host/x", "javascript:alert(1)"])
def test_non_http_site_url_is_refused(bad):
    assert availability._site_endpoint(bad) is None


def test_handoff_disabled_without_configuration(monkeypatch):
    _configure(monkeypatch, url=None, secret=None)
    assert availability.handoff_enabled() is False

    _configure(monkeypatch, url="https://3d-guild.com", secret=None)
    assert availability.handoff_enabled() is False

    _configure(monkeypatch, url="https://3d-guild.com", secret="s3cret")
    assert availability.handoff_enabled() is True


# --- the callback itself ----------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_configuration_is_a_no_op(monkeypatch):
    _configure(monkeypatch, url=None, secret=None)
    result = await availability.notify_availability_intake("token", 10001)
    assert result.ok is False
    assert result.detail == "disabled"


@pytest.mark.asyncio
async def test_missing_player_code_is_not_sent(monkeypatch):
    _configure(monkeypatch)
    called = False

    def _never(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("must not post without a player_code")

    monkeypatch.setattr(availability, "_post", _never)
    result = await availability.notify_availability_intake("token", None)
    assert result.ok is False
    assert result.detail == "no_player_code"
    assert called is False


@pytest.mark.asyncio
async def test_player_code_is_sent_as_string(monkeypatch):
    _configure(monkeypatch)
    seen = {}

    def _capture(url, secret, payload, timeout):
        seen.update(url=url, secret=secret, payload=payload, timeout=timeout)
        return availability.HandoffResult(True, 202, "accepted")

    monkeypatch.setattr(availability, "_post", _capture)
    result = await availability.notify_availability_intake("tok-123", 10042)

    assert result.ok is True
    assert seen["url"] == "https://3d-guild.com/api/availability/bot-intake"
    assert seen["secret"] == "s3cret"
    # The site stores player_code as text; an int here would never match.
    assert seen["payload"] == {"token": "tok-123", "playerCode": "10042"}
    assert json.dumps(seen["payload"])  # payload must be JSON-serialisable


@pytest.mark.asyncio
async def test_site_outage_never_raises(monkeypatch):
    _configure(monkeypatch)

    def _explode(*args, **kwargs):
        raise RuntimeError("site is down")

    monkeypatch.setattr(availability, "_post", _explode)
    # Registration is already committed by this point: this must degrade, never
    # bubble up to the applicant.
    result = await availability.notify_availability_intake("tok", 10001)
    assert result.ok is False
    assert result.detail == "crashed"


@pytest.mark.asyncio
async def test_used_or_expired_token_is_reported_not_retried(monkeypatch):
    _configure(monkeypatch)
    calls = []

    def _gone(url, secret, payload, timeout):
        calls.append(payload)
        return availability.HandoffResult(False, 410, "http_410")

    monkeypatch.setattr(availability, "_post", _gone)
    result = await availability.notify_availability_intake("tok", 10001)

    assert result.ok is False
    assert result.status == 410
    assert len(calls) == 1  # single-use token: no retry loop
