"""The one redaction function: prompts, delivery errors and the Stop hook use it.

Every credential here is made up. Half of the cases guard the other side:
ordinary text has to come through unchanged.
"""
from __future__ import annotations

import time

import pytest

from services.shared.redact import HIDDEN, redact

# Put together at run time, so that no scanner takes them for real ones.
OPAQUE = "q7Rk2_Zw8" + "vN9xTz4LpW8sYb3-HdF6mJc1GaE5uQ0oKi"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
BOT = "123456789:" + "AAF-abcdefghijklmnopqrstuvwxyz12345"
JWT = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "s5d-f6g7H8"
PEM = (
    "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7bq9Zx\nLEAKED1234567890abcd\n"
    "-----END RSA " + "PRIVATE KEY-----"
)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("curl -H 'Authorization: Bearer abc123def456' https://x", "abc123def456"),
        ("Authorization: Bearer abcdefgh", "abcdefgh"),
        ("authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ('{"Authorization": "Bearer synthetic-token-12345"}', "synthetic-token-12345"),
        (f"I used Bearer {OPAQUE} for the call", OPAQUE),
        (f"X-Api-Key: {OPAQUE}", OPAQUE),
        (f"here is the new one:\n{OPAQUE}", OPAQUE),
        (f"pushed with {GITHUB}.", GITHUB),
        (f"https://api.telegram.org/bot{BOT}/getMe", BOT),
        (f"session {JWT}", "eyJzdWIi"),
        ("key sk-" + "ant-api03-Ab1Cd2Ef3Gh4Ij5Kl6", "Ab1Cd2Ef3Gh4Ij5Kl6"),
        ("use AKIA" + "ABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
        (f"file:\n{PEM}\nend", "LEAKED1234567890abcd"),
        (PEM[:80], "MIIEpAIBAAKCAQEA7bq9Zx"),
        ("postgres://gbrain:S3cr3t!x@127.0.0.1/gbrain", "S3cr3t!x"),
        ("PG_PASSWORD=hunter", "hunter"),
        ("export API_KEY='plain words too 1'", "plain words too 1"),
        ("https://x.example/hook?token=abc123&id=7", "abc123"),
        ("Password: Winter2026!", "Winter2026"),
        ("the password is Winter2026", "Winter2026"),
        ("Пароль: зима2026", "зима2026"),
        ("пароль – qwerty123", "qwerty123"),
        ("токен: " + OPAQUE, OPAQUE),
        ('{"db": {"password": "only words"}}', "only words"),
        ('"{\\"client_secret\\": \\"only words\\"}"', "only words"),
        ("Пароль от базы: Winter2026!", "Winter2026"),
        ("password for the new server: hunter22", "hunter22"),
        ("token: abcdefghijklmnop", "abcdefghijklmnop"),
        ("?token=abcdefghijklmnop", "abcdefghijklmnop"),
        ("mysql --password hunter22 -u root", "hunter22"),
        ("Cookie: sid=abcdef; csrf=zzz", "abcdef"),
    ],
)
def test_credential_in_text_is_hidden(text: str, secret: str) -> None:
    shown = redact(text)

    assert secret not in shown
    assert HIDDEN in shown


@pytest.mark.parametrize(
    "text",
    [
        "Moved the backup to 03:00.",
        "Every call needs a Bearer token. Bearer authentication is described in security.md.",
        "Send 'Authorization: Bearer <token>' or Authorization: Bearer $AGENT_BEARER",
        "The Authorization: Bearer header was missing, authorization: required",
        "The token: it expires on 2027-01-02. Token is base64url-encoded, 43 characters.",
        "password: required, 8-16 characters. The password is stored hashed.",
        "max_tokens=4096, tokens: 1500, total tokens=12000",
        "client = Client(token=token, secret=webhook_secret, api_key=os.environ['API_KEY'])",
        "token = secrets.token_urlsafe(32); password=None; PG_PASSWORD=<generated-during-install>",
        "PG_PASSWORD=$PG_PASSWORD PG_PASSWORD=${PG_PASSWORD} AGENT_BEARER=",
        "secret: /opt/gbrain/secrets/admin2.token, postgres://user:password@host/db",
        "commit 5fc4ac2c6293fb3ed3dce363aaca8fc8f11fb2a9, task alice::bob::0123456789abcdef",
        "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "id 550e8400-e29b-41d4-a716-446655440000 at http://127.0.0.1:8765/memory/mcp",
        "scikit: sk-learn-tutorial-2024-part1, task-1234567890123456, risk-assessment-2027-final",
        "services/recall_mcp/Cross_Link-search-results-2027-final-v2.md",
        "Пароль: не менялся. Токен: выпущен заново. Ключ: простота, версия 0.2.0.",
        "A PEM file starts with -----BEGIN " "PRIVATE KEY----- and ends with a similar line.",
        "Cookie: how long do we keep them? The secret: tests first.",
        "Hermes sends `Authorization: Bearer ...`, Authorization: Bearer ИЛИ X-Hermes-Signature",
        "GROQ_API_KEY=\nGROQ_API_KEY_FILE=\nPG_PASSWORD=\nPG_USER=gbrain",
        "`sk-*` and `password=` are masked, `password=...` too; G2 identity/token: C007-C011",
        "Bearer CHANGE_ME, export BOT_TOKEN=\"your-token\", Authorization: Bearer YOUR_TOKEN",
        "Password rules for users: see page 12. Пароль от базы: не менялся, меняли 2027-01-01",
        "connect(token=webhook_secret_from_settings), token: authentication",
        "Password reset works; pass: 964, skipped: 24",
    ],
)
def test_ordinary_text_is_not_touched(text: str) -> None:
    assert redact(text) == text


def test_only_the_value_is_replaced() -> None:
    assert redact("run PG_PASSWORD=hunter22 psql, then check") == (
        f"run PG_PASSWORD={HIDDEN} psql, then check"
    )


def test_structures_are_cleaned_by_field_name_and_by_text() -> None:
    shown = redact({
        "api_key": "one word", "nested": [{"note": "Authorization: Bearer abc123def456"}],
        "tokens": 1500, "token": None, "author": "carol", "_route": "internal",
        "password=hunter22": 1,
    })

    assert shown["api_key"] == HIDDEN
    assert "abc123def456" not in str(shown) and "hunter22" not in str(shown)
    assert (shown["tokens"], shown["token"], shown["author"]) == (1500, None, "carol")
    assert shown["_route"] == "internal"
    assert "_route" not in redact({"_route": "internal"}, internal=False)


@pytest.mark.parametrize("piece", ["a", "a.", "eyJ", "sk-", "1", "token", "token=", "://", "-----BEGIN "])
def test_long_text_is_handled_quickly(piece: str) -> None:
    text = piece * (300_000 // len(piece))
    started = time.perf_counter()

    redact(text)

    assert time.perf_counter() - started < 3
