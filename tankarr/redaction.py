"""Keep credentials out of messages that reach logs, job rows or the browser.

Some services take their key in the query string (SABnzbd ``apikey``, Kavita
``apiKey``) and HTTP client errors quote the whole URL, so an ordinary
"403 Forbidden" would otherwise carry the key into the Activity page, the log
and any screenshot of either.
"""

from __future__ import annotations

import re

_SECRET_NAMES = (
    r"api[_-]?key|apikey|key|token|access[_-]?token|password|passwd|pass|secret|auth"
)
_QUERY_SECRET = re.compile(
    rf"(?i)((?:[?&;])(?:{_SECRET_NAMES})(?:=|%3D))[^&#;\s'\"<>]+"
)
# In an encoded URL, encoded separators end the value; in an ordinary URL
# they belong to the credential itself and must also be masked.
_ENCODED_QUERY_SECRET = re.compile(
    rf"(?i)((?:%3F|%26|%3B)(?:{_SECRET_NAMES})(?:=|%3D))"
    r"(?:(?!%26|%3B|%23)[^&#;\s'\"<>])+"
)
_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+@")
# A user's limited key (``api_keys.py``), wherever it was typed.
_LIMITED_KEY = re.compile(r"(?i)\btk_[a-z2-7]{32}\b")
# The line about the generated login in log files of earlier versions.
_GENERATED_LOGIN = re.compile(r"(Tankarr created one\. Username: .*?Password: )\S+")
# A line of a printed configuration, like ``"authPassword" : "..."``.
_PRINTED_PASSWORD = re.compile(r"(?i)(password\"?\s*[:=]\s*)\"(?:[^\"\\\n]|\\.)+\"")
# The same value printed without quotes.
_PRINTED_LOGIN = re.compile(r"(authPassword\"?\s*[:=]\s*)[^\s\",}\[]+")
# The name in sign-in lines of earlier versions; lines written now say "account".
_SIGN_IN_NAME = re.compile(
    r"((?:Sign-in failed|Local sign-in rejected|Authentication failed) for user )"
    r"(?:'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\")"
)
REDACTED = "[redacted]"


def redact_secrets(text: str) -> str:
    """Mask query-string credentials and ``user:password@`` in any URL, and
    limited keys anywhere."""

    text = _QUERY_SECRET.sub(rf"\1{REDACTED}", text)
    text = _ENCODED_QUERY_SECRET.sub(rf"\1{REDACTED}", text)
    text = _LIMITED_KEY.sub(REDACTED, text)
    return _URL_USERINFO.sub(rf"\1{REDACTED}@", text)


def redact_log(text: str) -> str:
    """Log text as it may be shown: also without the passwords older versions
    and the programs Tankarr runs have written."""

    text = _GENERATED_LOGIN.sub(rf"\1{REDACTED}", text)
    text = _PRINTED_PASSWORD.sub(rf'\1"{REDACTED}"', text)
    text = _PRINTED_LOGIN.sub(rf"\1{REDACTED}", text)
    text = _SIGN_IN_NAME.sub(rf"\1{REDACTED}", text)
    return redact_secrets(text)
