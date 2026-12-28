import hashlib
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .errors import RelayError, require

SITES = {site: f"https://www.modelscope.{site}" for site in ("cn", "ai")}
MIB = 1 << 20


def parse_size(value):
    m = re.fullmatch(r"([0-9]{1,12})([KMG]i?B|B)?", value, re.IGNORECASE)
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
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)


@dataclass(frozen=True)
class SiteProfile:
    token: str = field(repr=False)
    source: str
    default_repo: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ResolvedSite:
    site: str
    token: str = field(repr=False)
    network: str
    default_repo: str | None = field(default=None, repr=False)
    source: str = ""


def _settings(raw):
    try:
        settings = tomllib.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise RelayError(2, "Cannot parse TOML configuration") from None
    require(
        settings.keys() <= {"endpoint", "network", "sites"},
        "Unknown configuration key. Put credentials and default_repo under [sites.cn] or [sites.ai]",
        2,
    )
    require(
        settings.get("endpoint", "auto") in ("auto", "cn", "ai")
        and settings.get("network", "direct") in ("direct", "env"),
        "Invalid configured endpoint or network",
        2,
    )
    sites = settings.get("sites", {})
    require(
        isinstance(sites, dict) and sites.keys() <= SITES.keys(),
        "Expected [sites.cn] or [sites.ai]",
        2,
    )
    for profile in sites.values():
        require(
            isinstance(profile, dict)
            and profile.keys() <= {"token_file", "token", "default_repo"}
            and all(isinstance(value, str) for value in profile.values()),
            "Site settings must be strings named token_file, token or default_repo",
            2,
        )
    return settings


@dataclass
class Config:
    endpoint: str
    network: str
    sites: dict[str, SiteProfile] = field(default_factory=dict, repr=False)
    credential_paths: set[Path] = field(default_factory=set, repr=False)
    token_hashes: set[str] = field(default_factory=set, repr=False)
    secret_values: set[str] = field(default_factory=set, repr=False)
    credential_bytes: set[bytes] = field(default_factory=set, repr=False)

    def resolve(self, site):
        require(site in SITES, "Choose --endpoint cn or --endpoint ai", 2)
        profile = self.sites.get(site)
        require(
            profile and profile.token and not re.search(r"\s", profile.token),
            f"Missing or invalid {site} credential. Set MODELSCOPE_API_TOKEN_{site.upper()} or --token-file-{site}",
            3,
        )
        return ResolvedSite(
            site, profile.token, self.network, profile.default_repo, profile.source
        )

    @classmethod
    def load(cls, a):
        home = Path.home() / ".config" / "ms-relay"
        default_config = home / "config.toml"
        try:
            path = Path(a.config).expanduser() if a.config else default_config
            raw = path.read_bytes() if a.config or path.exists() else b""
        except (ValueError, OSError, RuntimeError):
            raise RelayError(2, "Cannot load configuration") from None
        settings = _settings(raw)
        endpoint = (
            a.endpoint
            or os.getenv("MS_RELAY_ENDPOINT")
            or settings.get("endpoint", "auto")
        )
        network = (
            a.network
            or os.getenv("MS_RELAY_NETWORK")
            or settings.get("network", "direct")
        )
        require(
            endpoint in ("auto", "cn", "ai") and network in ("direct", "env"),
            "Invalid site or network",
            2,
        )
        legacy = os.getenv("MODELSCOPE_API_TOKEN") or None
        if a.endpoint not in SITES:
            require(
                a.token_file is None,
                "--token-file requires explicit --endpoint cn or --endpoint ai. Use --token-file-cn or --token-file-ai",
                2,
            )
            require(
                not legacy,
                "MODELSCOPE_API_TOKEN requires explicit --endpoint cn or --endpoint ai. Use MODELSCOPE_API_TOKEN_CN or MODELSCOPE_API_TOKEN_AI",
                3,
            )

        c = cls(endpoint, network)
        c.credential_paths.update((path, default_config))
        c._protect_bytes(raw)
        c._load_profiles(a, settings, home, path, legacy)
        return c

    def _protect_bytes(self, data):
        try:
            if not data.decode("utf-8-sig").strip():
                return
        except UnicodeDecodeError:
            pass  # Protect binary files verbatim, even an incomplete BOM.
        self.token_hashes.add(hashlib.sha256(data).hexdigest())
        self.credential_bytes.add(data)

    def _load_profiles(self, a, settings, home, path, legacy):
        default_config = home / "config.toml"

        def protect_value(value):
            value = value.strip()
            if value:
                self.secret_values.add(value)
                self.token_hashes.add(hashlib.sha256(value.encode()).hexdigest())
            return value

        def protect_file(value, *, base=None, optional=False, config=False):
            if value is None:
                return None
            try:
                p = Path(value).expanduser()
            except RuntimeError:
                raise RelayError(2, "Cannot expand token file path") from None
            if base is not None:
                p = base / p
            self.credential_paths.add(p)
            try:
                data = p.read_bytes()
                self._protect_bytes(data)
                if not config:
                    return data.decode("utf-8-sig")
            except FileNotFoundError:
                # An explicitly selected, missing file must not fall through.
                return None if optional else ""
            except (OSError, ValueError):
                require(
                    a.cmd not in ("push", "replicate"),
                    "Cannot inspect credential file",
                    3,
                )
                return ""

        if path != default_config:
            protect_file(default_config, config=True)
        # Legacy token.txt is protected as sensitive data but never authenticates.
        protect_value(protect_file(home / "token.txt"))
        discovered = {site: set() for site in SITES}
        for site in SITES:
            profile = settings.get("sites", {}).get(site, {})
            env = f"MODELSCOPE_API_TOKEN_{site.upper()}"
            default = home / f"token_{site}.txt"
            # Evaluate every candidate before choosing one. A shadowed token
            # still needs redaction and protection from accidental upload.
            candidates = [
                (
                    f"--token-file-{site}",
                    protect_file(getattr(a, f"token_file_{site}", None)),
                ),
                (
                    "--token-file",
                    protect_file(a.token_file) if site == a.endpoint else None,
                ),
                (env, os.getenv(env) or None),
                ("MODELSCOPE_API_TOKEN", legacy if site == a.endpoint else None),
                (
                    f"sites.{site}.token_file",
                    protect_file(profile.get("token_file"), base=path.parent),
                ),
                (f"sites.{site}.token", profile.get("token")),
                (default.name, protect_file(default, optional=True)),
            ]
            for source, value in candidates:
                if value is None:
                    continue
                token = protect_value(value)
                if token:
                    discovered[site].add(token)
                if site not in self.sites:
                    self.sites[site] = SiteProfile(
                        token, source, profile.get("default_repo")
                    )

        require(
            discovered["cn"].isdisjoint(discovered["ai"]),
            "Use different credentials for cn and ai",
        )
