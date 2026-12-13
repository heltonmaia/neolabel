import pytest

from app.core.config import settings


@pytest.fixture
def admin_email(monkeypatch):
    monkeypatch.setattr(settings, "EMERGENCY_ADMIN_EMAIL", "owner@example.com")
    return "owner@example.com"


@pytest.fixture
def capture_code(monkeypatch):
    """Capture the code the service tries to email."""
    box = {}

    def fake_send(to, code):
        box["to"] = to
        box["code"] = code

    monkeypatch.setattr("app.services.emergency.email_service.send_emergency_code", fake_send)
    return box


def test_request_code_non_admin_is_noop(monkeypatch, capture_code):
    monkeypatch.setattr(settings, "EMERGENCY_ADMIN_EMAIL", "owner@example.com")
    from app.core import storage
    from app.services import emergency

    emergency.request_code("intruder@example.com")
    assert storage.load_emergency_code() is None
    assert "code" not in capture_code


def test_request_code_admin_stores_and_sends(admin_email, capture_code):
    from app.core import storage
    from app.services import emergency

    emergency.request_code("Owner@Example.com")  # case-insensitive
    stored = storage.load_emergency_code()
    assert stored is not None and stored["attempts"] == 0
    assert capture_code["to"] == admin_email
    assert len(capture_code["code"]) == 6 and capture_code["code"].isdigit()


def test_request_code_within_cooldown_does_not_resend(admin_email, capture_code):
    from app.services import emergency

    emergency.request_code(admin_email)
    capture_code.clear()
    emergency.request_code(admin_email)  # immediate second call
    assert "code" not in capture_code  # cooldown → no new send


def test_verify_success_returns_admin_and_burns(admin_email, capture_code):
    from app.core import storage
    from app.services import emergency

    emergency.request_code(admin_email)
    user = emergency.verify_code(admin_email, capture_code["code"])
    assert user is not None and user.role.value == "admin"
    assert storage.load_emergency_code() is None  # single-use burned


def test_verify_wrong_code_counts_attempt(admin_email, capture_code):
    from app.core import storage
    from app.services import emergency

    emergency.request_code(admin_email)
    assert emergency.verify_code(admin_email, "000000") is None
    assert storage.load_emergency_code()["attempts"] == 1


def test_verify_burns_after_max_attempts(admin_email, capture_code, monkeypatch):
    monkeypatch.setattr(settings, "EMERGENCY_CODE_MAX_ATTEMPTS", 2)
    from app.core import storage
    from app.services import emergency

    emergency.request_code(admin_email)
    emergency.verify_code(admin_email, "000000")
    emergency.verify_code(admin_email, "000000")  # hits max
    stored = storage.load_emergency_code()
    # record persists (so request_code's cooldown keeps withholding a fresh
    # code) — it is merely blocked, not deleted, once attempts are exhausted
    assert stored is not None
    assert stored["attempts"] >= settings.EMERGENCY_CODE_MAX_ATTEMPTS
    # even the real code now fails (blocked by the exhausted attempts guard)
    assert emergency.verify_code(admin_email, capture_code["code"]) is None


def test_cooldown_holds_after_burn(admin_email, capture_code, monkeypatch):
    """Burning a code via exhausted attempts must not let request_code skip
    the cooldown — otherwise an attacker can burn + immediately re-request
    a fresh code at network speed, bypassing the 60s throttle entirely."""
    monkeypatch.setattr(settings, "EMERGENCY_CODE_MAX_ATTEMPTS", 2)
    from app.services import emergency

    emergency.request_code(admin_email)
    emergency.verify_code(admin_email, "000000")
    emergency.verify_code(admin_email, "000000")  # exhausts attempts
    capture_code.clear()
    emergency.request_code(admin_email)  # immediate retry after burn
    assert "code" not in capture_code  # cooldown still holds — no regeneration


def test_request_code_swallows_send_failure(admin_email, monkeypatch):
    """A broken email transport must not raise out of request_code, and the
    code should still be stored (generation/storage happens before the send,
    which runs outside the lock and is best-effort)."""
    from app.core import storage
    from app.services import emergency

    def fake_send(to, code):
        raise RuntimeError("resend is down")

    monkeypatch.setattr("app.services.emergency.email_service.send_emergency_code", fake_send)

    emergency.request_code(admin_email)  # must not raise

    assert storage.load_emergency_code() is not None


def test_verify_expired_code_fails(admin_email, capture_code, monkeypatch):
    monkeypatch.setattr(settings, "EMERGENCY_CODE_TTL_MINUTES", 0)
    from app.core import storage
    from app.services import emergency

    emergency.request_code(admin_email)
    assert emergency.verify_code(admin_email, capture_code["code"]) is None
    assert storage.load_emergency_code() is None


def test_request_code_sanitizes_config_email_before_send(capture_code, monkeypatch):
    """Guard against passing raw config value to email service.
    If EMERGENCY_ADMIN_EMAIL has whitespace or mixed case, the send
    must receive the normalized (stripped + lowercased) version."""
    monkeypatch.setattr(settings, "EMERGENCY_ADMIN_EMAIL", "  Owner@Example.com  ")
    from app.services import emergency

    emergency.request_code("owner@example.com")
    # The email service must receive the normalized address
    assert capture_code["to"] == "owner@example.com"


# ---------- escalating cooldown: wrong guesses outlive the code ----------
#
# A 6-digit code allows 5 guesses, and a fresh code used to be available 60 s
# later with the count back at zero: 7,200 guesses a day against 10**6 codes,
# i.e. about a 0.7% chance per day of an attacker landing an admin session.


class _Clock:
    def __init__(self):
        from datetime import UTC, datetime

        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr("app.services.emergency._now", lambda: c.now)
    return c


def _issued(capture_code, admin_email) -> str | None:
    """Request a code; return it if one was actually generated and sent."""
    from app.services import emergency

    capture_code.clear()
    emergency.request_code(admin_email)
    return capture_code.get("code")


def _wrong_guesses(admin_email, n: int) -> None:
    from app.services import emergency

    for _ in range(n):
        assert emergency.verify_code(admin_email, "not-it") is None


def test_exhausting_a_code_doubles_the_wait_for_the_next_one(
    admin_email, capture_code, clock
):
    assert _issued(capture_code, admin_email) is not None
    _wrong_guesses(admin_email, 5)

    clock.advance(61)  # past the base cooldown of 60 s
    assert _issued(capture_code, admin_email) is None
    clock.advance(60)  # 121 s after the first code: past the doubled one
    assert _issued(capture_code, admin_email) is not None


def test_wrong_guesses_keep_accumulating_across_codes(admin_email, capture_code, clock):
    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)
    clock.advance(121)
    assert _issued(capture_code, admin_email) is not None
    _wrong_guesses(admin_email, 5)  # 10 wrong in total -> 60 s * 2**2 = 240 s

    clock.advance(239)
    assert _issued(capture_code, admin_email) is None
    clock.advance(2)
    assert _issued(capture_code, admin_email) is not None


def test_guessing_fewer_than_the_cap_per_code_still_escalates(
    admin_email, capture_code, clock
):
    """Stopping at 4 guesses never 'exhausts' a code, so the escalation has to
    count wrong guesses, not exhausted codes."""
    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 4)
    clock.advance(61)
    assert _issued(capture_code, admin_email) is not None  # 4 wrong: still 60 s
    _wrong_guesses(admin_email, 1)  # the 5th wrong guess overall

    clock.advance(61)
    assert _issued(capture_code, admin_email) is None
    clock.advance(60)
    assert _issued(capture_code, admin_email) is not None


def test_letting_a_code_expire_does_not_forget_the_wrong_guesses(
    admin_email, capture_code, clock
):
    from app.services import emergency

    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)
    clock.advance(11 * 60)  # past the 10-minute TTL
    assert emergency.verify_code(admin_email, "not-it") is None  # expired
    assert _issued(capture_code, admin_email) is not None
    _wrong_guesses(admin_email, 5)  # 10 wrong in total -> 240 s

    clock.advance(121)
    assert _issued(capture_code, admin_email) is None


def test_the_escalated_wait_is_capped(admin_email, capture_code, clock, monkeypatch):
    monkeypatch.setattr(settings, "EMERGENCY_CODE_MAX_COOLDOWN_SECONDS", 100)
    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)  # would be 120 s uncapped

    clock.advance(101)
    assert _issued(capture_code, admin_email) is not None


def test_a_successful_login_clears_the_wrong_guesses(admin_email, capture_code, clock):
    from app.services import emergency

    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)
    clock.advance(121)
    code = _issued(capture_code, admin_email)
    assert emergency.verify_code(admin_email, code) is not None

    assert _issued(capture_code, admin_email) is not None  # no wait at all
    _wrong_guesses(admin_email, 5)
    clock.advance(121)  # back to the first doubling, not the third
    assert _issued(capture_code, admin_email) is not None


def test_a_correct_code_still_works_after_earlier_wrong_guesses_on_older_codes(
    admin_email, capture_code, clock
):
    """The per-code attempt cap restarts with each code; only the wait grows.
    Otherwise 5 wrong guesses would lock the real admin out for good."""
    from app.services import emergency

    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)
    clock.advance(121)
    code = _issued(capture_code, admin_email)

    user = emergency.verify_code(admin_email, code)

    assert user is not None and user.role.value == "admin"


def test_a_request_withheld_by_the_longer_wait_leaves_a_warning_in_the_log(
    admin_email, capture_code, clock, caplog
):
    """The endpoint answers the same generic 200 whether or not a code went
    out, so the server log is the only place the admin can find out why no
    email arrived."""
    _issued(capture_code, admin_email)
    _wrong_guesses(admin_email, 5)
    clock.advance(61)

    with caplog.at_level("WARNING", logger="neolabel"):
        assert _issued(capture_code, admin_email) is None

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "5 wrong" in warnings[0]  # how many guesses caused it
    assert "59" in warnings[0]  # seconds still to wait: 120 - 61


def test_an_ordinary_repeat_request_is_not_logged_as_a_warning(
    admin_email, capture_code, clock, caplog
):
    _issued(capture_code, admin_email)

    with caplog.at_level("WARNING", logger="neolabel"):
        assert _issued(capture_code, admin_email) is None  # plain 60 s cooldown

    assert [r for r in caplog.records if r.levelname == "WARNING"] == []
