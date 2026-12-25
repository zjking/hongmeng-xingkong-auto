"""自动更新检测模块（仅依赖 Python 标准库，4 层顺延检测 + 严格 URL/版本安全校验）。"""
from __future__ import annotations

import ipaddress
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass

GITHUB_REPO = "zjking/hongmeng-xingkong-auto"
GITHUB_API_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_WEB_LATEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
JSDELIVR_INIT_URL = f"https://cdn.jsdelivr.net/gh/{GITHUB_REPO}@main/xingkong/__init__.py"
DEFAULT_DOWNLOAD_URL = "https://go.wangzhijie.com/xingkongauto"
DEFAULT_VERSION_JSON_URL = "https://www.wangzhijie.com/soft_update/hongmengxingkong_version.json"

MAX_RESPONSE_BYTES = 256 * 1024
MAX_URL_LENGTH = 2048
MAX_NOTES_LENGTH = 200
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 30.0
USER_AGENT = "HongmengXingkongAuto-Updater/1.0 (+https://github.com/zjking/hongmeng-xingkong-auto)"

_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$",
    re.ASCII,
)
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$", re.ASCII)
_FORBIDDEN_URL_CHARS = frozenset('"\'<>\\`|;{}^')
_TAG_IN_PATH_RE = re.compile(
    r"/releases/tag/([vV]?(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?)(?:[/?#]|$)",
    re.ASCII,
)
_INIT_VERSION_RE = re.compile(
    r"""(?m)^[ \t]*__version__[ \t]*=[ \t]*(?P<q>["'])(?P<ver>[^"'\r\n]+)(?P=q)[ \t]*(?:#[^\r\n]*)?\r?$""",
    re.ASCII,
)


@dataclass(frozen=True)
class ParsedVersion:
    """严格语义化版本解析结果。"""

    major: int
    minor: int
    patch: int
    prerelease: str = ""

    @property
    def core(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    @property
    def normalized(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base


@dataclass(frozen=True)
class UpdateCheckResult:
    """更新检测结构化结果。"""

    has_update: bool
    local_version: str
    latest_version: str = ""
    download_url: str = DEFAULT_DOWNLOAD_URL
    notes: str = ""
    source: str = ""
    errors: tuple[str, ...] = ()


def parse_version(raw: object) -> ParsedVersion | None:
    """解析语义化版本号，兼容 v 前缀与 prerelease，严格拒绝非字符串/非 ASCII/控制字符/非法格式。"""
    if not isinstance(raw, str):
        return None
    if not raw or len(raw) > 64:
        return None
    if not raw.isascii():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _SEMVER_RE.match(cleaned)
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4) or ""
    return ParsedVersion(major=major, minor=minor, patch=patch, prerelease=prerelease)


def is_newer_version(remote_ver: object, local_ver: object) -> bool:
    """仅当远端为正式版（非 prerelease）且严格大于本地版本时返回 True。"""
    remote = parse_version(remote_ver)
    local = parse_version(local_ver)
    if remote is None or local is None:
        return False
    if remote.is_prerelease:
        return False
    if remote.core > local.core:
        return True
    if remote.core == local.core and local.is_prerelease:
        return True
    return False


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """仅允许公网可路由 IP，严格拒绝回环、链路本地、私网、未指定、多播、保留及映射特殊地址。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if not _is_public_ip(ip.ipv4_mapped):
            return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253 or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    if not host.isascii():
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return _is_public_ip(ip)
    labels = host.split(".")
    if all(lbl.isdigit() for lbl in labels):
        return False
    if len(labels) < 2 or labels[-1].isdigit():
        return False
    return all(_HOST_LABEL_RE.match(lbl) is not None for lbl in labels)


def validate_download_url(url: object) -> bool:
    """严格校验安全 HTTPS URL，防范非 https 协议、userinfo 欺骗、特殊用途 IP、空端口及命令注入。"""
    if not isinstance(url, str):
        return False
    if not url or len(url) > MAX_URL_LENGTH or url != url.strip():
        return False
    if not url.isascii():
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _FORBIDDEN_URL_CHARS for ch in url):
        return False
    if "$(" in url:
        return False
    if not url[:8].lower() == "https://":
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if not parsed.netloc or "@" in parsed.netloc or parsed.netloc.endswith(":"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = parsed.hostname or ""
    return _is_valid_hostname(host)


def resolve_download_url(url: object, fallback: str = DEFAULT_DOWNLOAD_URL) -> str:
    """若 url 为合法安全 HTTPS URL 则返回之，否则回退到安全默认下载地址。"""
    if validate_download_url(url):
        return str(url)
    if validate_download_url(fallback):
        return str(fallback)
    return DEFAULT_DOWNLOAD_URL


def _parse_positive_finite_timeout(value: object) -> float | None:
    """解析有限正数超时值并钳制上限 MAX_TIMEOUT，非法返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        val = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return min(val, MAX_TIMEOUT)


def coerce_timeout(timeout: object, default: float = DEFAULT_TIMEOUT) -> float:
    """校验并钳制网络超时参数：合法正数上限 MAX_TIMEOUT，非法值回退经校验的 default。"""
    parsed = _parse_positive_finite_timeout(timeout)
    if parsed is not None:
        return parsed
    safe_default = _parse_positive_finite_timeout(default)
    return safe_default if safe_default is not None else DEFAULT_TIMEOUT


def _sanitize_notes(raw: object, max_len: int = MAX_NOTES_LENGTH) -> str:
    if not isinstance(raw, str):
        return ""
    for line in raw.splitlines():
        cleaned = re.sub(r"^[#>*\-\s]+", "", line).strip()
        if cleaned:
            cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned).strip()
            if len(cleaned) > max_len:
                return cleaned[: max_len - 1].rstrip() + "…"
            return cleaned
    return ""


def _read_limited(resp, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"response body exceeds {max_bytes} bytes limit")
    return data


def _extract_tag_from_github_url(url: str) -> ParsedVersion | None:
    if not validate_download_url(url):
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "github.com":
        return None
    if parsed.port not in (None, 443):
        return None
    match = _TAG_IN_PATH_RE.search(parsed.path or "")
    if match is None:
        return None
    ver = parse_version(match.group(1))
    if ver is None or ver.is_prerelease:
        return None
    return ver


class _UnsafeRedirectError(Exception):
    """拦截到不安全重定向（非 https、非法端口、超次、特殊 IP 或跨非法域）时抛出。"""


class _CrossDomainRedirectError(_UnsafeRedirectError):
    """拦截到非允许域名跳转时抛出。"""


class _GitHubTagRedirectCaptured(Exception):
    """捕获到 GitHub releases/tag 同域重定向目标时提前终止，避免下载完整 HTML。"""

    def __init__(self, target_url: str) -> None:
        super().__init__(target_url)
        self.target_url = target_url


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """严格受限 HTTPS 重定向处理器：上限 3 次，禁止降级、禁止非公网 IP 与跨非法域跳转。"""

    max_redirections = 3

    def __init__(
        self,
        allowed_hosts: Iterable[str] | None = None,
        *,
        allowed_ports: tuple[int | None, ...] = (None, 443),
    ) -> None:
        super().__init__()
        self.allowed_hosts: frozenset[str] = (
            frozenset(h.strip().lower() for h in allowed_hosts if isinstance(h, str) and h.strip())
            if allowed_hosts is not None
            else frozenset()
        )
        self.allowed_ports = allowed_ports

    @staticmethod
    def _close_fp_quietly(fp) -> None:
        try:
            fp.close()
        except Exception:
            pass

    def _validate_redirect_target(
        self,
        req,
        fp,
        newurl: object,
    ) -> tuple[str, urllib.parse.SplitResult, int]:
        next_count = int(getattr(req, "_safe_redirect_count", 0)) + 1
        if next_count > self.max_redirections:
            self._close_fp_quietly(fp)
            raise _UnsafeRedirectError(f"blocked excessive redirects (max {self.max_redirections})")
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        if not validate_download_url(target):
            self._close_fp_quietly(fp)
            raise _UnsafeRedirectError(f"blocked unsafe redirect: {target!r}")
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme.lower() != "https":
            self._close_fp_quietly(fp)
            raise _UnsafeRedirectError(f"blocked non-https redirect: {target!r}")
        if parsed.port not in self.allowed_ports:
            self._close_fp_quietly(fp)
            raise _UnsafeRedirectError(f"blocked redirect to disallowed port: {parsed.port!r}")
        host = (parsed.hostname or "").lower()
        if self.allowed_hosts and host not in self.allowed_hosts:
            self._close_fp_quietly(fp)
            raise _CrossDomainRedirectError(f"blocked cross-domain redirect to {host!r}")
        return target, parsed, next_count

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        target, _parsed, next_count = self._validate_redirect_target(req, fp, newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, target)
        if new_req is not None:
            setattr(new_req, "_safe_redirect_count", next_count)
        return new_req


class _GitHubSameOriginRedirectHandler(_SafeHttpsRedirectHandler):
    """仅允许跳转至 https://github.com（443 端口）同域，捕获 /releases/tag/ 后提前返回。"""

    def __init__(self) -> None:
        super().__init__(allowed_hosts=("github.com",), allowed_ports=(None, 443))

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        target, parsed, next_count = self._validate_redirect_target(req, fp, newurl)
        if _TAG_IN_PATH_RE.search(parsed.path or ""):
            self._close_fp_quietly(fp)
            raise _GitHubTagRedirectCaptured(target)
        new_req = urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, target)
        if new_req is not None:
            setattr(new_req, "_safe_redirect_count", next_count)
        return new_req


def _build_safe_https_opener(
    redirect_handler: urllib.request.HTTPRedirectHandler,
) -> urllib.request.OpenerDirector:
    """构造最小安全 HTTPS OpenerDirector，移除 HTTP/FTP/File/Data 等危险处理器。"""
    https_proxies = {
        scheme: proxy
        for scheme, proxy in urllib.request.getproxies().items()
        if scheme.lower() == "https"
    }
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(https_proxies),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPSHandler(),
        redirect_handler,
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _check_layer1_github_api(
    timeout: float,
    default_download_url: str,
) -> tuple[ParsedVersion, str, str]:
    req = urllib.request.Request(
        GITHUB_API_LATEST_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    opener = _build_safe_https_opener(_SafeHttpsRedirectHandler(allowed_hosts=("api.github.com",)))
    with opener.open(req, timeout=timeout) as resp:
        raw = _read_limited(resp)
    payload = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("unexpected GitHub API JSON structure")
    if payload.get("draft") is True or payload.get("prerelease") is True:
        raise ValueError("latest release is draft or prerelease")
    ver = parse_version(payload.get("tag_name"))
    if ver is None or ver.is_prerelease:
        raise ValueError(f"invalid or prerelease tag_name: {payload.get('tag_name')!r}")
    notes = _sanitize_notes(payload.get("body"))
    return ver, default_download_url, notes


def _check_layer2_github_redirect(
    timeout: float,
    default_download_url: str,
) -> tuple[ParsedVersion, str, str]:
    req = urllib.request.Request(
        GITHUB_WEB_LATEST_URL,
        headers={"User-Agent": USER_AGENT},
        method="GET",
    )
    opener = _build_safe_https_opener(_GitHubSameOriginRedirectHandler())
    final_url = ""
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = str(resp.geturl() or "")
    except _GitHubTagRedirectCaptured as captured:
        final_url = captured.target_url
    ver = _extract_tag_from_github_url(final_url)
    if ver is None:
        raise ValueError(f"no stable release tag found in URL: {final_url!r}")
    return ver, default_download_url, ""


def _check_layer3_jsdelivr(
    timeout: float,
    default_download_url: str,
) -> tuple[ParsedVersion, str, str]:
    req = urllib.request.Request(
        JSDELIVR_INIT_URL,
        headers={"User-Agent": USER_AGENT},
        method="GET",
    )
    opener = _build_safe_https_opener(_SafeHttpsRedirectHandler(allowed_hosts=("cdn.jsdelivr.net",)))
    with opener.open(req, timeout=timeout) as resp:
        raw = _read_limited(resp)
    text = raw.decode("utf-8-sig")
    match = _INIT_VERSION_RE.search(text)
    if match is None:
        raise ValueError("__version__ not found in __init__.py")
    ver = parse_version(match.group("ver"))
    if ver is None or ver.is_prerelease:
        raise ValueError(f"invalid or prerelease __version__: {match.group('ver')!r}")
    return ver, default_download_url, ""


def _check_layer4_custom_json(
    manifest_url: str,
    timeout: float,
    default_download_url: str,
) -> tuple[ParsedVersion, str, str]:
    if not validate_download_url(manifest_url):
        raise ValueError("invalid or non-https manifest url")
    manifest_parsed = urllib.parse.urlsplit(manifest_url)
    manifest_host = (manifest_parsed.hostname or "").lower()
    manifest_port = manifest_parsed.port
    allowed_ports = (None, 443) if manifest_port in (None, 443) else (manifest_port,)
    req = urllib.request.Request(
        manifest_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    opener = _build_safe_https_opener(
        _SafeHttpsRedirectHandler(allowed_hosts=(manifest_host,), allowed_ports=allowed_ports)
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = _read_limited(resp)
    payload = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("unexpected manifest JSON structure")
    ver = parse_version(payload.get("version"))
    if ver is None or ver.is_prerelease:
        raise ValueError(f"invalid or prerelease version: {payload.get('version')!r}")
    dl_url = resolve_download_url(payload.get("download_url"), default_download_url)
    notes = _sanitize_notes(payload.get("notes"))
    return ver, dl_url, notes


def check_for_update(
    local_version: object,
    custom_manifest_url: str = DEFAULT_VERSION_JSON_URL,
    default_download_url: str = DEFAULT_DOWNLOAD_URL,
    timeout: float = DEFAULT_TIMEOUT,
) -> UpdateCheckResult:
    """4 层顺延检测最新版本，全部异常静默捕获且永不抛出异常。"""
    safe_default_dl = resolve_download_url(default_download_url, DEFAULT_DOWNLOAD_URL)
    parsed_local = parse_version(local_version)
    local_display = parsed_local.normalized if parsed_local is not None else str(local_version or "")
    errors: list[str] = []

    if parsed_local is None:
        return UpdateCheckResult(
            has_update=False,
            local_version=local_display,
            download_url=safe_default_dl,
            errors=("invalid local_version",),
        )

    if _parse_positive_finite_timeout(timeout) is None:
        return UpdateCheckResult(
            has_update=False,
            local_version=local_display,
            download_url=safe_default_dl,
            errors=(f"invalid timeout: {timeout!r}",),
        )
    eff_timeout = coerce_timeout(timeout)

    manifest_url = (
        DEFAULT_VERSION_JSON_URL
        if (custom_manifest_url is None or custom_manifest_url == "")
        else custom_manifest_url
    )

    layers = (
        ("github_api", lambda: _check_layer1_github_api(eff_timeout, safe_default_dl)),
        ("github_redirect", lambda: _check_layer2_github_redirect(eff_timeout, safe_default_dl)),
        ("jsdelivr", lambda: _check_layer3_jsdelivr(eff_timeout, safe_default_dl)),
        ("custom_json", lambda: _check_layer4_custom_json(manifest_url, eff_timeout, safe_default_dl)),
    )

    for source_name, probe in layers:
        try:
            remote_ver, dl_url, notes = probe()
        except Exception as exc:
            errors.append(f"{source_name}: {type(exc).__name__}: {exc}")
            continue
        has_update = is_newer_version(remote_ver.normalized, parsed_local.normalized)
        return UpdateCheckResult(
            has_update=has_update,
            local_version=parsed_local.normalized,
            latest_version=remote_ver.normalized,
            download_url=resolve_download_url(dl_url, safe_default_dl),
            notes=notes,
            source=source_name,
            errors=tuple(errors),
        )

    return UpdateCheckResult(
        has_update=False,
        local_version=parsed_local.normalized,
        latest_version="",
        download_url=safe_default_dl,
        notes="",
        source="",
        errors=tuple(errors),
    )
