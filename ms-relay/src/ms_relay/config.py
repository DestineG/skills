import hashlib
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .errors import RelayError, require

SITES = {site: f"https://www.modelscope.{site}" for site in ("cn", "ai")}
MIB = 1 << 20


def parse_size(value):
    m = re.fullmatch(r"([0-9]{1,12})([KMG]i?B|B)?", value, re.I)
    require(m, "Expected size such as 2GiB", 2)
    unit = (m[2] or "B").upper()
    size = int(m[1]) * (1024 if "I" in unit else 1000) ** "BKMG".index(unit[0])
    require(MIB <= size <= 50 * 1024 * MIB, "Part size must be 1MiB..50GiB", 2)
    return size


def portable_component(item):
    return bool(
        item
        and not item.endswith((" ", "."))
        and not re.fullmatch(
            r"(?i)con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]",
            item.split(".")[0].rstrip(),
        )
    )


def validate_transfer_id(value, code=2, *, legacy=False):
    require(
        isinstance(value, str)
        and re.fullmatch(r"[a-z0-9][a-z0-9._-]{3,63}", value)
        and (legacy or portable_component(value)),
        "Invalid transfer ID",
        code,
    )
    return value


def new_id():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)


@dataclass
class Config:
    endpoint: str
    network: str
    default_repo: str | None
    token: str = field(default="", repr=False)
    source: str = ""
    credential_paths: list = field(default_factory=list, repr=False)
    token_hashes: set = field(default_factory=set, repr=False)

    @classmethod
    def load(cls, a):
        home = Path.home() / ".config" / "ms-relay"
        path = Path(a.config).expanduser() if a.config else home / "config.toml"
        try:
            settings = (
                tomllib.loads(path.read_text("utf-8-sig"))
                if a.config or path.exists()
                else {}
            )
        except (ValueError, OSError):
            raise RelayError(2, "Cannot load configuration") from None
        require(
            all(isinstance(v, str) for v in settings.values()),
            "Expected string configuration values",
            2,
        )
        if a.cmd == "ls":
            require(
                a.repo or settings.get("default_repo"),
                "Specify --repo or default_repo",
                2,
            )
        site = (
            a.endpoint
            or os.getenv("MS_RELAY_ENDPOINT")
            or settings.get("endpoint", "auto")
        )
        net = (
            a.network
            or os.getenv("MS_RELAY_NETWORK")
            or settings.get("network", "direct")
        )
        require(
            site in ("auto", "cn", "ai") and net in ("direct", "env"),
            "Invalid site or network",
            2,
        )
        c = cls(site, net, settings.get("default_repo"))
        c.credential_paths = [path, home / "token.txt"]
        env = os.getenv("MODELSCOPE_API_TOKEN")
        if settings.get("token_file"):
            configured = Path(settings["token_file"]).expanduser()
            c.credential_paths.append(
                configured if configured.is_absolute() else path.parent / configured
            )
        if a.cmd == "recipe":
            c.token = env or settings.get("token", "")
            return c
        if a.token_file:
            choice, source = a.token_file, "--token-file"
        elif env:
            choice, source = None, "MODELSCOPE_API_TOKEN"
        elif settings.get("token_file"):
            choice, source = settings["token_file"], "config.token_file"
        elif settings.get("token"):
            choice, source = None, "config.token"
        else:
            choice, source = home / "token.txt", "token.txt"
        if choice is not None:
            p = Path(choice).expanduser()
            if source == "config.token_file" and not p.is_absolute():
                p = path.parent / p
            c.credential_paths.append(p)
            try:
                raw = p.read_bytes()
                c.token_hashes.add(hashlib.sha256(raw).hexdigest())
                c.token = raw.decode("utf-8-sig").strip()
            except (OSError, UnicodeError):
                raise RelayError(3, "Cannot read token file") from None
        else:
            c.token = (env or settings["token"]).strip()
        require(
            c.token and not re.search(r"\s", c.token), "Missing or invalid token", 3
        )
        c.token_hashes.add(hashlib.sha256(c.token.encode()).hexdigest())
        c.source = source
        return c
