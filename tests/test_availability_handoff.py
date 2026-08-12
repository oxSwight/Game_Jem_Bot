"""Availability First handoff to the 3D Guild site.

Covers the parts that can go wrong silently: a malformed deep-link payload, a
misconfigured site URL, that a site outage never turns a successful registration
into a failure, and that an ALREADY registered person is not dead-ended (the
failure that stranded a real applicant between /battles and this chat).
"""

import json
from types import SimpleNamespace

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.core.config import get_settings
from app.handlers import registration as reg_h
from app.handlers.registration import _availability_token
from app.services import availability
from tests.conftest import make_payload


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


# --- the deep link in the hands of a person who already registered ----------


class FakeMessage:
    def __init__(self, user_id: int = 111):
        self.text = "/start"
        self.html_text = self.text
        self.from_user = SimpleNamespace(id=user_id, username="u", language_code="ru")
        self.chat = SimpleNamespace(id=user_id)
        self.answers: list[str] = []

    async def answer(self, text, **kw):
        self.answers.append(text)


def _state(user_id: int = 111) -> FSMContext:
    return FSMContext(
        storage=MemoryStorage(),
        key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id),
    )


# confirm_submit tests below use the same shape under its pre-merge name.
_seeded_state = _state


def _capture_handoff(monkeypatch, *, ok: bool = True) -> list[tuple]:
    seen: list[tuple] = []

    async def _fake(token, player_code):
        seen.append((token, player_code))
        return availability.HandoffResult(ok, 202 if ok else 500, "test")

    monkeypatch.setattr(reg_h, "notify_availability_intake", _fake)
    return seen


async def _register(services, session, telegram_id: int):
    read = await services.applications.submit_registration(
        make_payload(telegram_id=telegram_id, nickname="Known", email="known@x.com")
    )
    await session.commit()
    return read


@pytest.mark.asyncio
async def test_registered_person_completes_the_handoff_from_start(
    monkeypatch, services, session
):
    # The real failure: the site says "one step left", the bot says "already
    # registered", and the token dies in FSM. It must be delivered instead.
    read = await _register(services, session, 111)
    seen = _capture_handoff(monkeypatch)

    message, state = FakeMessage(111), _state(111)
    await reg_h.cmd_start(
        message, state, services, command=SimpleNamespace(args="tok-abc")
    )

    assert seen == [("tok-abc", read.player_code)]
    assert "принято" in message.answers[0]
    # The dead-end status text must not be what they get back.
    assert not any("уже зарегистрирована" in text for text in message.answers)


@pytest.mark.asyncio
async def test_failed_handoff_tells_the_person_to_retry(monkeypatch, services, session):
    await _register(services, session, 111)
    _capture_handoff(monkeypatch, ok=False)

    message, state = FakeMessage(111), _state(111)
    await reg_h.cmd_start(
        message, state, services, command=SimpleNamespace(args="tok-abc")
    )

    assert "Не удалось" in message.answers[0]


@pytest.mark.asyncio
async def test_new_person_still_carries_the_token_into_the_funnel(
    monkeypatch, services
):
    # Unchanged behaviour for CASE B: nothing is sent until they submit.
    seen = _capture_handoff(monkeypatch)

    message, state = FakeMessage(222), _state(222)
    await reg_h.cmd_start(
        message, state, services, command=SimpleNamespace(args="tok-new")
    )

    assert seen == []
    assert (await state.get_data()).get("availability_token") == "tok-new"


@pytest.mark.asyncio
async def test_register_command_delivers_a_carried_token(
    monkeypatch, services, session
):
    # /start stashed the token, then they tapped /register — which used to
    # answer "you already have an application" and drop the token.
    read = await _register(services, session, 111)
    seen = _capture_handoff(monkeypatch)

    state = _state(111)
    await state.update_data(availability_token="tok-carried")
    message = FakeMessage(111)
    await reg_h.cmd_register(message, state, services)

    assert seen == [("tok-carried", read.player_code)]
    assert "принято" in message.answers[0]


# --- user-facing confirmation in confirm_submit ------------------------------
#
# notify_availability_intake() itself only logs its outcome - nothing above
# told the applicant anything, silently or otherwise. These cover the message
# confirm_submit now shows based on the HandoffResult it gets back.


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 202])
async def test_confirm_submit_shows_confirmation_on_accepted_handoff(
    services, session, monkeypatch, status
):
    from app.handlers import registration as reg_h
    from tests.test_handlers_fsm import FakeCallback, _seed_confirm_state

    async def fake_notify(token, player_code):
        assert token == "tok-abc"
        return availability.HandoffResult(True, status, "accepted")

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    state = _seeded_state(111)
    await _seed_confirm_state(state, nickname="Alex", email="alex@x.com")
    await state.update_data(availability_token="tok-abc")
    cb = FakeCallback("confirm:submit", user_id=111)
    await reg_h.confirm_submit(cb, state, services)

    confirmations = [a for a in cb.message.answers if "даты зафиксированы" in a]
    assert len(confirmations) == 1
    # The private confirmation must carry the /battles link.
    assert "/battles" in confirmations[0]


@pytest.mark.asyncio
async def test_confirm_submit_shows_expired_notice_on_410(services, session, monkeypatch):
    from app.handlers import registration as reg_h
    from tests.test_handlers_fsm import FakeCallback, _seed_confirm_state

    async def fake_notify(token, player_code):
        return availability.HandoffResult(False, 410, "http_410")

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    state = _seeded_state(111)
    await _seed_confirm_state(state, nickname="Alex", email="alex@x.com")
    await state.update_data(availability_token="tok-abc")
    cb = FakeCallback("confirm:submit", user_id=111)
    await reg_h.confirm_submit(cb, state, services)

    assert cb.message.answers.count("Ссылка устарела. Выбери время заново.") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (None, "disabled"),
        (None, "unreachable: TimeoutError"),
        (None, "unreachable: URLError"),
        (401, "http_401"),
        (403, "http_403"),
        (500, "http_500"),
        (503, "http_503"),
    ],
)
async def test_confirm_submit_stays_silent_on_other_failures(
    services, session, monkeypatch, status, detail
):
    """A wrong secret, a down site, or the feature being off are ops problems,
    not this applicant's - notify_availability_intake already logs them."""
    from app.handlers import registration as reg_h
    from tests.test_handlers_fsm import FakeCallback, _seed_confirm_state

    async def fake_notify(token, player_code):
        return availability.HandoffResult(False, status, detail)

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    state = _seeded_state(111)
    await _seed_confirm_state(state, nickname="Alex", email="alex@x.com")
    await state.update_data(availability_token="tok-abc")
    cb = FakeCallback("confirm:submit", user_id=111)
    await reg_h.confirm_submit(cb, state, services)

    assert not any("даты зафиксированы" in a for a in cb.message.answers)
    assert "Ссылка устарела. Выбери время заново." not in cb.message.answers


# --- the fixed dates in the private confirmation -----------------------------


def test_parse_sessions_reads_the_site_response():
    body = json.dumps(
        {
            "ok": True,
            "sessions": [
                {"startsAt": "2027-01-15T12:00:00.000Z", "timezone": "Europe/Warsaw", "title": "Energy Ball"},
                {"startsAt": "2027-01-16T18:00:00.000Z", "timezone": None, "title": "  "},
            ],
        }
    ).encode()
    sessions = availability._parse_sessions(body)
    assert len(sessions) == 2
    assert sessions[0].title == "Energy Ball"
    assert sessions[0].timezone == "Europe/Warsaw"
    # Blank titles and missing zones degrade to None, never to garbage.
    assert sessions[1].title is None
    assert sessions[1].timezone is None


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b'{"sessions": "nope"}', b'{"sessions": [{"startsAt": 5}]}'],
)
def test_parse_sessions_degrades_to_empty_on_odd_bodies(body):
    assert availability._parse_sessions(body) == ()


def test_format_session_lines_shows_date_and_title():
    lines = availability.format_session_lines(
        (
            availability.SessionChoice(
                starts_at="2027-01-15T12:00:00.000Z",
                timezone="Europe/Warsaw",
                title="Energy Ball",
            ),
        )
    )
    # Zone conversion needs tzdata (absent on some dev machines) - the date and
    # the title must survive either way.
    assert lines.startswith("• 15.01.2027 ")
    assert lines.endswith("— Energy Ball")


def test_format_session_lines_keeps_raw_value_for_unparseable_dates():
    lines = availability.format_session_lines(
        (availability.SessionChoice(starts_at="скоро"),)
    )
    assert lines == "• скоро"


def test_battles_url_follows_the_configured_site(monkeypatch):
    _configure(monkeypatch, url="https://example.org")
    assert availability.battles_url() == "https://example.org/battles"

    _configure(monkeypatch, url=None, secret=None)
    assert availability.battles_url() == "https://3d-guild.com/battles"


@pytest.mark.asyncio
async def test_confirm_submit_lists_the_fixed_dates(services, session, monkeypatch):
    from app.handlers import registration as reg_h
    from tests.test_handlers_fsm import FakeCallback, _seed_confirm_state

    async def fake_notify(token, player_code):
        return availability.HandoffResult(
            True,
            202,
            "accepted",
            (
                availability.SessionChoice(
                    starts_at="2027-01-15T12:00:00.000Z",
                    timezone="Europe/Warsaw",
                    title="Energy Ball",
                ),
            ),
        )

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    state = _seeded_state(111)
    await _seed_confirm_state(state, nickname="Alex", email="alex@x.com")
    await state.update_data(availability_token="tok-abc")
    cb = FakeCallback("confirm:submit", user_id=111)
    await reg_h.confirm_submit(cb, state, services)

    confirmation = next(a for a in cb.message.answers if "даты зафиксированы" in a)
    assert "Выбранные даты:" in confirmation
    assert "15.01.2027" in confirmation
    assert "Energy Ball" in confirmation
    assert "/battles" in confirmation


@pytest.mark.asyncio
async def test_registered_person_sees_dates_and_link_from_start(
    monkeypatch, services, session
):
    read = await _register(services, session, 111)

    async def fake_notify(token, player_code):
        assert (token, player_code) == ("tok-abc", read.player_code)
        return availability.HandoffResult(
            True,
            200,
            "accepted",
            (
                availability.SessionChoice(
                    starts_at="2027-01-15T12:00:00.000Z",
                    timezone="Europe/Warsaw",
                    title="Energy Ball",
                ),
            ),
        )

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    message, state = FakeMessage(111), _state(111)
    await reg_h.cmd_start(
        message, state, services, command=SimpleNamespace(args="tok-abc")
    )

    assert "даты зафиксированы" in message.answers[0]
    assert "15.01.2027" in message.answers[0]
    assert "/battles" in message.answers[0]


@pytest.mark.asyncio
async def test_confirm_submit_without_token_never_calls_intake(services, session, monkeypatch):
    """The overwhelming majority of registrations (plain /register, Path 1
    direct sign-up) never carried a token - notify must not even be called."""
    from app.handlers import registration as reg_h
    from tests.test_handlers_fsm import FakeCallback, _seed_confirm_state

    called = False

    async def fake_notify(token, player_code):
        nonlocal called
        called = True
        return availability.HandoffResult(True, 200, "accepted")

    monkeypatch.setattr(reg_h, "notify_availability_intake", fake_notify)

    state = _seeded_state(111)
    await _seed_confirm_state(state, nickname="Alex", email="alex@x.com")
    cb = FakeCallback("confirm:submit", user_id=111)
    await reg_h.confirm_submit(cb, state, services)

    assert called is False
    assert not any("даты зафиксированы" in a for a in cb.message.answers)
