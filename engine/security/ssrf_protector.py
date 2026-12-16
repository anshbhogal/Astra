import ipaddress
import os
import re
import socket
from typing import List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig


class SSRFValidationError(Exception):
    """Raised when a target URL fails SSRF security validation."""
    pass


_CANONICAL_IPV4_RE = re.compile(r"^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$")
_METADATA_V4_NET = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6_NET = ipaddress.ip_network("fe80::/10")
_NAT64_WK_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_SITE_LOCAL_V6_NET = ipaddress.ip_network("fec0::/10")
_ALWAYS_BLOCKED_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "169.254.169.254",
})


class SSRFProtector:
    """Protects against Server-Side Request Forgery (SSRF) and DNS rebinding attacks."""

    BLOCKED_NETWORKS = [
        ipaddress.ip_network("127.0.0.0/8"),      # Loopback
        ipaddress.ip_network("10.0.0.0/8"),       # Private IPv4 Class A
        ipaddress.ip_network("172.16.0.0/12"),    # Private IPv4 Class B
        ipaddress.ip_network("192.168.0.0/16"),   # Private IPv4 Class C
        ipaddress.ip_network("169.254.0.0/16"),   # Link-local / Cloud Metadata (AWS IMDS)
        ipaddress.ip_network("100.64.0.0/10"),    # Carrier-grade NAT (RFC 6598)
        ipaddress.ip_network("0.0.0.0/8"),        # Broadcast / Unspecified
        ipaddress.ip_network("192.0.0.0/24"),     # IETF Protocol Assignments
        ipaddress.ip_network("198.18.0.0/15"),    # Benchmarking
        ipaddress.ip_network("240.0.0.0/4"),      # Reserved for future use
        ipaddress.ip_network("::1/128"),          # IPv6 Loopback
        ipaddress.ip_network("fc00::/7"),         # IPv6 Private
        ipaddress.ip_network("fe80::/10"),        # IPv6 Link-local
        ipaddress.ip_network("fec0::/10"),        # IPv6 Deprecated Site-local
        ipaddress.ip_network("64:ff9b:1::/48"),   # NAT64 Local-Use Prefix
    ]

    _DEFAULT_SANDBOX_EXACT_HOSTS = frozenset({"localhost", "127.0.0.1", "host.docker.internal"})

    @staticmethod
    def _unwrap_ip_forms(ip_obj: ipaddress._BaseAddress) -> List[ipaddress._BaseAddress]:
        forms: List[ipaddress._BaseAddress] = [ip_obj]
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.ipv4_mapped is not None:
                forms.append(ip_obj.ipv4_mapped)
            if ip_obj.sixtofour is not None:
                forms.append(ip_obj.sixtofour)
            if ip_obj.teredo is not None:
                forms.extend([ip_obj.teredo[0], ip_obj.teredo[1]])
            if ip_obj in _NAT64_WK_NET or ip_obj in _NAT64_LOCAL_NET:
                embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
                forms = [embedded_v4, ip_obj] if ip_obj in _NAT64_WK_NET else [ip_obj, embedded_v4]
        return forms

    @classmethod
    def _check_resolved_ip(
        cls,
        ip_str: str,
        *,
        allow_configured_cidr_list: Optional[List[ipaddress._BaseNetwork]] = None,
        allow_private_loopback: bool = False,
        enforce_global: bool = False,
    ) -> None:
        if "%" in ip_str:
            raise SSRFValidationError(f"Zone-scoped IP address '{ip_str}' is forbidden.")
        try:
            raw_ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise SSRFValidationError(f"Invalid resolved IP address '{ip_str}'.") from exc

        for ip_obj in cls._unwrap_ip_forms(raw_ip):
            # Metadata & link-local/multicast/unspecified are strictly forbidden in ALL modes.
            if (
                (ip_obj.version == 4 and ip_obj in _METADATA_V4_NET)
                or (ip_obj.version == 6 and (ip_obj in _LINK_LOCAL_V6_NET or ip_obj in _SITE_LOCAL_V6_NET))
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_unspecified
            ):
                raise SSRFValidationError(
                    f"Access to cloud metadata or link-local IP address '{ip_str}' is strictly forbidden."
                )

            for blocked in cls.BLOCKED_NETWORKS:
                if ip_obj.version == blocked.version and ip_obj in blocked:
                    if allow_private_loopback:
                        continue
                    if allow_configured_cidr_list and any(
                        ip_obj.version == net.version and ip_obj in net
                        for net in allow_configured_cidr_list
                    ):
                        continue
                    raise SSRFValidationError(
                        f"Access to blocked internal/private IP address '{ip_str}' is forbidden."
                    )

            if enforce_global and not allow_private_loopback and not ip_obj.is_global:
                if not (
                    allow_configured_cidr_list
                    and any(ip_obj.version == net.version and ip_obj in net for net in allow_configured_cidr_list)
                ):
                    raise SSRFValidationError(
                        f"Access to non-global IP address '{ip_str}' is forbidden."
                    )

    @staticmethod
    def _parse_host_port_entry(entry: str) -> Optional[Tuple[str, Optional[int]]]:
        """Parse allowlist host entry supporting optional exact port (e.g., host.docker.internal:8500 or [::1]:8500)."""
        raw = entry.strip().lower()
        if not raw:
            return None
        if raw.startswith("["):
            if "]" in raw:
                host_part, rest = raw[1:].split("]", 1)
                if rest.startswith(":") and rest[1:].isdigit():
                    return host_part.rstrip("."), int(rest[1:])
                if not rest:
                    return host_part.rstrip("."), None
            return None
        # Distinguish IPv6 literals from host:port cleanly
        if raw.count(":") == 1:
            host_part, port_str = raw.split(":", 1)
            if host_part and port_str.isdigit():
                return host_part.rstrip("."), int(port_str)
        return raw.rstrip("."), None

    @classmethod
    def _split_sandbox_allowlist(
        cls, config: TargetEnvironmentConfig
    ) -> Tuple[set[str], set[Tuple[str, int]], List[ipaddress._BaseNetwork]]:
        strict_only = bool((config.metadata or {}).get("strict_allowlist_only"))
        exact_hosts: set[str] = set()
        exact_host_ports: set[Tuple[str, int]] = set()
        allowed_nets: List[ipaddress._BaseNetwork] = []

        if not strict_only:
            has_explicit_port = any(
                cls._parse_host_port_entry(str(e)) and cls._parse_host_port_entry(str(e))[1] is not None
                for e in (config.allowed_networks or [])
            )
            if not has_explicit_port:
                exact_hosts.update(cls._DEFAULT_SANDBOX_EXACT_HOSTS)
            extra_env_hosts = os.environ.get("LOCAL_SANDBOX_ALLOWED_HOSTS", "")
            for item in extra_env_hosts.split(","):
                hp = cls._parse_host_port_entry(item)
                if hp:
                    h, p = hp
                    if p is not None:
                        exact_host_ports.add((h, p))
                    else:
                        exact_hosts.add(h)

        for entry in (config.allowed_networks or []):
            raw = str(entry).strip().lower()
            if not raw:
                continue
            try:
                net = ipaddress.ip_network(raw.rstrip("."), strict=False)
                # Never permit link-local or metadata networks even if misconfigured
                if (net.version == 4 and net.overlaps(_METADATA_V4_NET)) or (
                    net.version == 6 and net.overlaps(_LINK_LOCAL_V6_NET)
                ):
                    continue
                if not strict_only:
                    allowed_nets.append(net)
                else:
                    # In strict sandbox mode, CIDRs must not grant wildcard access unless bare IP matches host
                    allowed_nets.append(net)
                continue
            except ValueError:
                pass

            hp = cls._parse_host_port_entry(raw)
            if hp:
                h, p = hp
                if p is not None:
                    exact_host_ports.add((h, p))
                else:
                    exact_hosts.add(h)
        return exact_hosts, exact_host_ports, allowed_nets

    @staticmethod
    def _parse_ip_literal(hostname: str) -> Optional[ipaddress._BaseAddress]:
        # Standard canonical IPv4 or IPv6
        try:
            ip_obj = ipaddress.ip_address(hostname)
            if ip_obj.version == 4 and not _CANONICAL_IPV4_RE.match(hostname):
                raise SSRFValidationError(f"Non-canonical IPv4 literal '{hostname}' is forbidden.")
            return ip_obj
        except ValueError:
            pass

        # Catch obfuscated IPv4 encodings (hex 0x7f000001, integer 2130706433, octal 0177.0.0.1, shorthand 127.1)
        try:
            socket.inet_aton(hostname)
            raise SSRFValidationError(
                f"Non-canonical or obfuscated IPv4 address encoding '{hostname}' is forbidden."
            )
        except OSError:
            pass
        return None

    @classmethod
    def resolve_and_validate(
        cls, url: str, config: TargetEnvironmentConfig
    ) -> Tuple[str, List[str]]:
        """
        Validate URL and return (original_hostname, validated_ips) from a single DNS lookup
        so HTTP clients can pin the validated IP and prevent DNS rebinding.
        """
        if not url or not isinstance(url, str):
            raise SSRFValidationError("Target URL must be a non-empty string.")

        parsed = urlparse(url.strip())
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise SSRFValidationError(
                f"Disallowed URL scheme '{parsed.scheme}'. Only http and https are permitted."
            )

        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            raise SSRFValidationError("Credentials in target URLs are strictly forbidden.")

        hostname = (parsed.hostname or "").strip().rstrip(".")
        if not hostname:
            raise SSRFValidationError("Invalid target URL format: missing hostname.")

        host_lower = hostname.lower()
        if host_lower in _ALWAYS_BLOCKED_HOSTNAMES:
            raise SSRFValidationError(
                f"Access to cloud metadata hostname '{hostname}' is strictly forbidden."
            )

        effective_port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
        literal_ip = cls._parse_ip_literal(hostname)
        is_local_sandbox = config.environment_type == EnvironmentType.LOCAL_SANDBOX
        allowed_hosts, allowed_host_ports, allowed_nets = (
            cls._split_sandbox_allowlist(config) if is_local_sandbox else (set(), set(), [])
        )
        exact_host_allowed = is_local_sandbox and (
            (host_lower, effective_port) in allowed_host_ports or host_lower in allowed_hosts
        )
        enforce_global = not is_local_sandbox

        # Literal IP validation
        if literal_ip is not None:
            cls._check_resolved_ip(
                str(literal_ip),
                allow_configured_cidr_list=allowed_nets if is_local_sandbox else None,
                allow_private_loopback=exact_host_allowed,
                enforce_global=enforce_global,
            )
            if bool((config.metadata or {}).get("strict_allowlist_only")) and not exact_host_allowed:
                raise SSRFValidationError(
                    f"Target host '{hostname}:{effective_port}' is not in the sandbox allowlist."
                )
            return hostname, [str(literal_ip)]

        if bool((config.metadata or {}).get("strict_allowlist_only")) and not exact_host_allowed:
            raise SSRFValidationError(
                f"Target host '{hostname}:{effective_port}' is not in the sandbox allowlist."
            )

        # DNS resolution (performed once)
        try:
            addr_info = socket.getaddrinfo(hostname, None)
            ip_addresses = list(dict.fromkeys(item[4][0] for item in addr_info))
        except socket.gaierror as err:
            raise SSRFValidationError(
                f"Could not resolve IP address for hostname '{hostname}': {err}"
            )

        if not ip_addresses:
            raise SSRFValidationError(f"No IP addresses resolved for hostname '{hostname}'.")

        for ip_str in ip_addresses:
            cls._check_resolved_ip(
                ip_str,
                allow_configured_cidr_list=allowed_nets if exact_host_allowed else None,
                allow_private_loopback=exact_host_allowed,
                enforce_global=enforce_global,
            )

        ip_addresses.sort(key=lambda s: 0 if ":" not in s else 1)
        return hostname, ip_addresses

    @classmethod
    def validate_url(cls, url: str, config: TargetEnvironmentConfig) -> Tuple[bool, str]:
        """Validate target URL against scheme, host allowlists, and IP blocklists."""
        hostname, _ = cls.resolve_and_validate(url, config)
        return True, hostname

    @staticmethod
    def pin_url_to_ip(url: str, pinned_ip: str) -> Tuple[str, str]:
        """Rewrite URL authority to connect directly to pinned_ip, returning (pinned_url, host_header)."""
        parsed = urlparse(url.strip())
        host_header = parsed.hostname or ""
        if ":" in host_header and not host_header.startswith("["):
            host_header = f"[{host_header}]"
        if parsed.port is not None:
            host_header = f"{host_header}:{parsed.port}"

        formatted_ip = f"[{pinned_ip}]" if ":" in pinned_ip and not pinned_ip.startswith("[") else pinned_ip
        pinned_netloc = f"{formatted_ip}:{parsed.port}" if parsed.port is not None else formatted_ip
        pinned_url = urlunparse((parsed.scheme, pinned_netloc, parsed.path, parsed.params, parsed.query, ""))
        return pinned_url, host_header
