from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.exceptions import InvalidSignature

from androidapm_server.remote_config import (
    generate_signing_keypair,
    rollout_includes,
    sign_config,
    verify_envelope,
)


def test_signs_and_verifies_canonical_remote_config() -> None:
    private_key, public_key = generate_signing_keypair()
    issued = datetime(2026, 7, 16, tzinfo=UTC)
    signed = sign_config(
        private_key,
        1,
        issued,
        issued + timedelta(hours=1),
        2_500,
        {"modules": {"network": {"enabled": True}}, "samplingRate": 0.1},
        "key-1",
    )
    envelope = signed.envelope()
    verify_envelope(public_key, envelope)

    envelope["payload"]["samplingRate"] = 1.0
    with pytest.raises(InvalidSignature):
        verify_envelope(public_key, envelope)


def test_rollout_bucket_is_stable_and_bounded() -> None:
    salt = "01" * 32
    first = rollout_includes(salt, "installation-a", 5_000)
    assert rollout_includes(salt, "installation-a", 5_000) is first
    assert not rollout_includes(salt, "installation-a", 0)
    assert rollout_includes(salt, "installation-a", 10_000)


@pytest.mark.parametrize(
    ("revision", "hours", "rollout"),
    [(0, 1, 10_000), (1, 0, 10_000), (1, 1, -1), (1, 1, 10_001)],
)
def test_rejects_invalid_signed_envelope_bounds(revision: int, hours: int, rollout: int) -> None:
    private_key, _public_key = generate_signing_keypair()
    issued = datetime(2026, 7, 16, tzinfo=UTC)
    with pytest.raises(ValueError):
        sign_config(
            private_key,
            revision,
            issued,
            issued + timedelta(hours=hours),
            rollout,
            {},
            "key",
        )


def test_sign_config_accepts_naive_and_aware_timestamps() -> None:
    private_key, public_key = generate_signing_keypair()
    issued_naive = datetime(2026, 7, 16, 0, 0, 0)
    expires_aware = datetime(2026, 7, 16, 1, 0, 0, tzinfo=UTC)
    signed = sign_config(private_key, 1, issued_naive, expires_aware, 10_000, {}, "key-1")
    verify_envelope(public_key, signed.envelope())


def test_if_none_match_handles_weak_and_comma_separated_etags() -> None:
    from androidapm_server.api.remote_config import _if_none_match_matches

    etag = '"config-3"'
    assert _if_none_match_matches('"config-3"', etag)
    assert _if_none_match_matches('W/"config-3"', etag)
    assert _if_none_match_matches('"config-1", W/"config-3"', etag)
    assert _if_none_match_matches("*", etag)
    assert not _if_none_match_matches('"config-2"', etag)
    assert not _if_none_match_matches(None, etag)
