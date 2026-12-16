"""Smoke contract test: the client can be pointed at the Prism mock of the public spec."""

from __future__ import annotations

from emailawesome import EmailAwesome


def test_client_can_call_prism_mock(prism_url: str) -> None:
    with EmailAwesome(api_key="contract-test-key", base_url=prism_url) as client:
        response = client._request("GET", "/api/billing/me", safe=True)
    assert response.status_code == 200
    assert "balance" in response.json()
