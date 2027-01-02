"""Hide keys, tokens and passwords in text that may be shown, sent or logged.

One function for the prompts and the delivery errors of the swarm worker and for
the Stop hook of an agent. ``agent-template/install.sh`` copies this file next
to the hook, so it uses the standard library only.

It looks at the shape of a value and at the name in front of it. A password
written as ordinary words with no such name cannot be recognised. Ordinary text
must come through unchanged: hiding it by mistake loses a part of a task.
"""
from __future__ import annotations

import re
from collections.abc import Callable

HIDDEN = "[hidden: looks like a credential]"

# Deeper levels are cut: nobody reads them, and they exhaust the call stack.
MAX_DEPTH = 20

# --- names of fields ---------------------------------------------------------

# Compared with the end of the name in lower case without punctuation.
_CREDENTIAL_NAME_ENDINGS = (
    "token", "apikey", "secret", "secrets", "password", "passwords", "passwd",
    "authorization", "cookie", "cookies", "privatekey", "accesskey",
    "credential", "credentials", "bearer",
)


def _is_credential(key: object, value: object) -> bool:
    """Whether the field looks like a key or password sent by mistake."""
    if value is None or value == "" or isinstance(value, bool):
        return False
    name = "".join(ch for ch in str(key).lower() if ch.isalnum())
    if name == "auth" or name.endswith(_CREDENTIAL_NAME_ENDINGS):
        return True
    # "max_tokens": 4096 is a count, "tokens": "..." is not.
    return name.endswith("tokens") and isinstance(value, (str, list, dict))


# --- what a value looks like -------------------------------------------------

_LETTER_AND_DIGIT = re.compile(r"(?=.*[^\W\d_])(?=.*\d)", re.DOTALL)
_DATE = re.compile(r"\d{4}-\d\d-\d\d")
# A word, a word with a number, a number: "base64url", "part1", "2027".
_WORDLIKE = re.compile(r"[^\W\d_]?[^\W\d_A-Z]*\d{0,4}[^\W\d_A-Z]{0,8}|[A-Z]+\d{0,4}|\d+")
_PLACEHOLDER = re.compile(
    r"[$<{%\[].*|[*.xX…-]+|none|null|nil|true|false|yes|no|pass|password|passwd|secret|token"
    r"|change_?me|your[-_ ].*|required|optional|empty|redacted|hidden",
    re.IGNORECASE | re.DOTALL,
)
# A link or a path to a file, not a value.
_ADDRESS = re.compile(r"https?://|~?/[\w.-]+/|\./")
# token=settings.token, secret=load(...), api_key=os.environ[...]
_CODE = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)*[(\[].*|[^\W\d]\w*(?:\.[^\W\d]\w*)+", re.DOTALL)
_TRAILING = ".,;:!?)]}…"


def _could_be_secret(value: str) -> bool:
    return bool(value) and not (_PLACEHOLDER.fullmatch(value) or _ADDRESS.match(value) or _DATE.match(value))


def _mixed(value: str) -> bool:
    """Letters and digits together, or longer than words are."""
    if len(value) < 8 or not _could_be_secret(value):
        return False
    if _LETTER_AND_DIGIT.match(value):
        return True
    if len(value) >= 16 and re.fullmatch(r"[A-Za-z]+", value):
        return True
    return len(value) >= 20 and len(re.findall(r"[a-z][A-Z]", value)) >= 3


def _random(value: str) -> bool:
    """``_mixed``, and not made of words, numbers and the signs between them."""
    return _mixed(value) and not all(
        _WORDLIKE.fullmatch(part) for part in re.split(r"[\W_]+", value) if part
    )


def _password(value: str) -> bool:
    """What people choose as a password: "Winter2026!", "123456"."""
    if len(value) < 6 or not _could_be_secret(value):
        return False
    return bool(
        _LETTER_AND_DIGIT.match(value)
        or value.isdigit()
        or re.search(r"[!@#$%^&*?+=~].*[^\W_]", value)
    )


def _assigned(value: str, is_password: bool) -> bool:
    """The right side of ``NAME=value`` in a settings file, a command or a link."""
    if not _could_be_secret(value) or _CODE.fullmatch(value):
        return False
    if is_password:
        return True
    if value.isdigit():
        return False  # a count or an id
    if len(value) >= 4 and _LETTER_AND_DIGIT.match(value):
        return True
    # A long value, unless it is the name of a variable.
    return len(value) >= 16 and not re.fullmatch(r"[a-z]+(?:_[a-z]+)+", value)


# --- where credentials appear in text ----------------------------------------

_PASSWORD_NAME = r"pass(?:word|wd|phrase)|парол[ьяею]м?"
_OTHER_NAME = (
    r"tokens?|токен\w{0,2}|api[_ -]?key|access[_-]?key|private[_-]?key|secrets?|credentials?|bearer"
)
_NAME = rf"(?P<name>{_PASSWORD_NAME}|{_OTHER_NAME})"
_QUOTE = r"(?:\\?[\"'])"
_VALUE = r"[^\s\"'`\\<>&,;]+"


def _value(match: re.Match[str]) -> str:
    return match["value"].rstrip(_TRAILING)


def _is_password_name(match: re.Match[str]) -> bool:
    return re.fullmatch(_PASSWORD_NAME, match["name"], re.IGNORECASE) is not None


def _always(_match: re.Match[str]) -> bool:
    return True


def _after_header(match: re.Match[str]) -> bool:
    value = _value(match)
    if match["scheme"] is None:
        return _random(value)
    if not value.isascii():
        return False
    words = r"(?:token|key|header|auth|authentication|authorization|scheme|is|was|and|or)s?"
    return _could_be_secret(value) and not re.fullmatch(words, value, re.IGNORECASE)


def _after_equals(match: re.Match[str]) -> bool:
    value = _value(match)
    if match["quote"]:
        return _could_be_secret(value) and (len(value) >= 4 or _is_password_name(match))
    if match["space"] and re.fullmatch(r"[^\W\d]+", value):
        return False  # a line of code or a sentence, not a settings file
    return _assigned(value, _is_password_name(match))


def _after_colon(match: re.Match[str]) -> bool:
    value = _value(match)
    if _is_password_name(match):
        return _password(value)
    # A short "C007-C011" is a number of something.
    return _mixed(value) if len(value) >= 12 else _random(value)


def _in_sentence(match: re.Match[str]) -> bool:
    return _password(_value(match)) if _is_password_name(match) else _random(_value(match))


def _key_with_prefix(match: re.Match[str]) -> bool:
    """sk-..., unlike the name "sk-learn-tutorial-2024"."""
    value = match["value"]
    runs = re.findall(r"[A-Za-z0-9]{10,}", value)
    return any(_LETTER_AND_DIGIT.match(run) for run in runs) or bool(
        re.search(r"[A-Z]", value) and re.search(r"\d", value)
    )


def _opaque(match: re.Match[str]) -> bool:
    """A token of this project: 43 random characters without any name."""
    value = match["value"]
    return (
        all(re.search(kind, value) for kind in ("[a-z]", "[A-Z]", "[0-9]"))
        and not re.search(r"[a-z]{10}", value)
        and _random(value)
    )


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# In this order; only the group "value" is replaced. Patterns start at a fixed
# word or at the edge of one: a start anywhere would be slow on long text.
_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], bool]], ...] = (
    (re.compile(
        r"-----BEGIN [A-Z0-9 ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
        r"(?=(?:\s|\\[nr])*(?:Proc-Type|Version|[A-Za-z0-9+/=]{16}))"
        r"(?P<value>.*?)(?=-----END |\Z)", re.DOTALL), _always),
    (re.compile(
        r"(?<![A-Za-z0-9])(?P<value>gh[opsur]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}"
        r"|xox[abeprs]-[\w-]{10,}|AKIA[A-Z0-9]{16}|AIza[\w-]{30,}|gsk_[A-Za-z0-9]{20,}"
        r"|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{30,}|pplx-[A-Za-z0-9]{20,}"
        r"|[sr]k_(?:live|test)_[A-Za-z0-9]{10,}|whsec_[A-Za-z0-9+/=]{16,})"), _always),
    (re.compile(r"(?<![\w-])(?P<value>sk-[\w-]{12,})"), _key_with_prefix),
    (re.compile(r"(?<![\w-])(?P<value>eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*)"), _always),
    (re.compile(r"(?<!\d)(?P<value>\d{6,12}:[\w-]{30,})"), _always),
    # scheme://user:password@host
    (re.compile(r"://[^\s:/@]{0,100}:(?P<value>[^\s/@]{1,200})(?=@)"),
     lambda match: _could_be_secret(match["value"])),
    (_compile(
        rf"\bauthorization{_QUOTE}?\s{{0,5}}[:=][ \t]{{0,5}}{_QUOTE}?"
        rf"(?:(?P<scheme>bearer|basic|token|digest|apikey)\s{{1,5}})?(?P<value>{_VALUE})"),
     _after_header),
    (_compile(rf"\bbearer\s{{1,5}}(?P<value>{_VALUE})"), lambda match: _mixed(_value(match))),
    (_compile(rf"\bcookie{_QUOTE}?:\s{{0,5}}{_QUOTE}?(?P<value>[\w.-]{{1,100}}=[^\r\n\"']+)"),
     _always),
    # {"password": "..."}, also inside a string (\"password\": \"...\")
    (_compile(
        rf"{_NAME}(?P<quote>{_QUOTE})\s{{0,5}}:\s{{0,5}}"
        rf"(?P=quote)(?P<value>[^\"'\\\r\n]+)(?=(?P=quote))"),
     lambda match: _could_be_secret(match["value"])),
    (_compile(
        rf"{_NAME}(?P<space>[ \t]{{0,5}})=[ \t]{{0,5}}"
        rf"(?:(?P<quote>[\"'])(?=[^\"'\r\n]+[\"']))?(?P<value>(?(quote)[^\"'\r\n]+|{_VALUE}))"),
     _after_equals),
    (_compile(rf"(?P<name>{_PASSWORD_NAME}|{_OTHER_NAME}|ключ):[ \t]{{0,5}}{_QUOTE}?(?P<value>{_VALUE})"),
     _after_colon),
    # "Password for the database: ..."
    (_compile(
        rf"(?P<name>{_PASSWORD_NAME})(?:[ \t]\w{{1,20}}){{1,4}}:[ \t]{{0,5}}{_QUOTE}?(?P<value>{_VALUE})"),
     _after_colon),
    (_compile(rf"--[\w-]{{0,30}}?{_NAME}[ \t]{{1,5}}{_QUOTE}?(?P<value>{_VALUE})"), _after_colon),
    (_compile(rf"{_NAME}\s{{1,5}}(?:is|это|[-–—])\s{{1,5}}{_QUOTE}?(?P<value>{_VALUE})"),
     _in_sentence),
    (re.compile(r"(?<![\w/.+-])(?P<value>[\w-]{43})(?![\w/+-])", re.ASCII), _opaque),
)


def _redact_text(text: str) -> str:
    for pattern, is_secret in _RULES:
        def replace(match: re.Match[str], is_secret: Callable[[re.Match[str]], bool] = is_secret) -> str:
            value = match["value"]
            if not is_secret(match):
                return match[0]
            # Punctuation after the value belongs to the sentence.
            kept = value[len(value.rstrip(_TRAILING)):]
            start = match.start("value") - match.start()
            end = match.end("value") - match.start()
            return match[0][:start] + HIDDEN + kept + match[0][end:]

        text = pattern.sub(replace, text)
    return text


def redact(value: object, *, internal: bool = True, _depth: int = 0) -> object:
    """Copy ``value`` with everything that looks like a credential replaced.

    Args:
        value: Text, or a structure of dicts and lists with text in it.
        internal: Keep dict keys that start with ``_`` (routing metadata).

    Returns:
        Text for text; a copy for a dict or a list, cut below ``MAX_DEPTH``
        levels; anything else as it is.
    """
    if isinstance(value, str):
        return _redact_text(value)
    if not isinstance(value, (dict, list)):
        return value
    if _depth >= MAX_DEPTH:
        return "…"
    if isinstance(value, dict):
        return {
            (_redact_text(k) if isinstance(k, str) else k): (
                HIDDEN if _is_credential(k, v)
                else redact(v, internal=internal, _depth=_depth + 1)
            )
            for k, v in value.items()
            if internal or not str(k).startswith("_")
        }
    return [redact(v, internal=internal, _depth=_depth + 1) for v in value]
