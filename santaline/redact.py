"""PII redaction for the public turn mirror."""
import re

PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
CODE_RE = re.compile(r"\bSANTA-[A-Z0-9]{3,}\b", re.I)


def letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def redact(text: str, names: dict | None = None) -> str:
    """names: {real_name: alias}. Longest names replaced first."""
    out = EMAIL_RE.sub("[email]", text)
    out = PHONE_RE.sub("[phone]", out)
    out = CODE_RE.sub("SANTA-•••", out)
    for real, alias in sorted((names or {}).items(), key=lambda kv: -len(kv[0])):
        if real and len(real) >= 2:
            out = re.sub(r"\b" + re.escape(real) + r"\b", alias, out, flags=re.I)
    return out
