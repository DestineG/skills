import re


def redact(value: str) -> str:
    value = re.sub(
        r"(?i)((?:SID|SrcAppSID|token|cookie|authorization)\s*[=:]\s*)[^\s&\"<>]+",
        r"\1[REDACTED]",
        value,
    )
    return value[:1500]


class WosError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = redact(message)
        super().__init__(self.message)

    def as_dict(self) -> dict:
        return {"status": "error", "error": {"code": self.code, "message": self.message}}


def api_error(payload: object) -> WosError:
    text = str(payload)
    lowered = text.lower()
    if any(x in lowered for x in ("verification", "captcha", "challenge")):
        return WosError("verification_required", "WoS requires manual verification in Chrome.")
    if any(x in lowered for x in ("session", "invalidsid", "sidexpired", "login")):
        return WosError("session_expired", "Reopen WoS in Chrome and run a manual search.")
    if any(x in lowered for x in ("entitlement", "permission", "unauthorized", "subscription")):
        return WosError("access_denied", "The WoS session lacks access to this operation/database.")
    return WosError("wos_api_error", redact(text))
