from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import main
from app.config import Settings
from app.models import LoginThrottle


def _request(*, peer: str = "172.18.0.5", headers: dict[str, str] | None = None):
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers or {})


def _use_settings(monkeypatch: pytest.MonkeyPatch, **overrides) -> Settings:
    settings = Settings(_env_file=None, **overrides)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    return settings


def test_client_supplied_forwarded_for_is_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust_cloudflare_client_ip=True)
    request = _request(headers={"x-forwarded-for": "1.2.3.4", "cf-connecting-ip": "203.0.113.9"})

    assert main._client_ip(request) == "203.0.113.9"


def test_cloudflare_header_is_ignored_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust_cloudflare_client_ip=False)
    request = _request(headers={"cf-connecting-ip": "203.0.113.9"})

    assert main._client_ip(request) == "172.18.0.5"


@pytest.mark.parametrize("header_value", ["", "not-an-ip", "1.2.3.4, 5.6.7.8", "x" * 300])
def test_invalid_cloudflare_header_falls_back_to_peer(
    monkeypatch: pytest.MonkeyPatch, header_value: str
) -> None:
    _use_settings(monkeypatch, trust_cloudflare_client_ip=True)
    request = _request(headers={"cf-connecting-ip": header_value})

    assert main._client_ip(request) == "172.18.0.5"


def test_ipv6_cloudflare_header_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, trust_cloudflare_client_ip=True)
    request = _request(headers={"cf-connecting-ip": "2001:DB8:0:0::1"})

    assert main._client_ip(request) == "2001:db8::1"


class _ThrottleStore:
    """Minimal session that keeps login throttles in memory and finds no users."""

    def __init__(self) -> None:
        self.throttles: dict[str, LoginThrottle] = {}

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def get(self, _model, key):
        return self.throttles.get(key)

    def add(self, item) -> None:
        if isinstance(item, LoginThrottle):
            self.throttles[item.key_hash] = item

    def delete(self, item) -> None:
        self.throttles.pop(item.key_hash, None)

    def scalar(self, _statement):
        return None

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        return None


def test_account_is_locked_even_when_every_attempt_comes_from_a_new_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_settings(
        monkeypatch,
        trust_cloudflare_client_ip=True,
        auth_login_max_failures=5,
        auth_account_max_failures=5,
    )
    store = _ThrottleStore()
    monkeypatch.setattr(main, "SessionLocal", store)
    monkeypatch.setattr("app.security.verify_password_or_dummy", lambda *_args: False)
    payload = main.LoginRequest(username="admin", password="wrong-password")

    for attempt in range(5):
        request = _request(headers={"cf-connecting-ip": f"198.51.100.{attempt + 1}"})
        with pytest.raises(HTTPException) as denied:
            main.login(request, payload, SimpleNamespace())
        assert denied.value.status_code == 401

    fresh_ip = _request(headers={"cf-connecting-ip": "198.51.100.200"})
    with pytest.raises(HTTPException) as blocked:
        main.login(fresh_ip, payload, SimpleNamespace())

    assert blocked.value.status_code == 429
    assert int(blocked.value.headers["Retry-After"]) > 0
