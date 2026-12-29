"""Bounded, cookie-free capture of public product-detail HTML.

The module is intentionally independent from PostgreSQL, the scheduler and
supplier registration.  It stores a sanitised evidence copy only; response
bytes and response headers are never persisted verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import codecs
from enum import StrEnum
import hashlib
import http.client
from pathlib import Path
import re
import time
from typing import Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlsplit, urlunsplit, quote
from urllib.request import HTTPRedirectHandler, HTTPSHandler, HTTPHandler, ProxyHandler, Request, build_opener

from .commercial_persistence import HttpCapture


_SECRET_NAME_RE = re.compile(r"(?:sessid|bitrix_sessid|cookie|authorization|access_token|api[_-]?key|token)", re.I)
_CAPTCHA_RE = re.compile(r"(?:captcha|recaptcha|hcaptcha|cf-chl|challenge-platform)", re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)\s*>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCKING_INTERSTITIAL_RE = re.compile(
    r"(?:checking (?:your|the) browser|verify (?:you are|that you are) human|attention required|unusual traffic|security check)",
    re.I,
)
_PRODUCT_MARKER_RE = re.compile(
    r"(?:\bid=[\"']elPrice[\"']|\bclass=[\"'][^\"']*prices_block|itemprop=[\"'](?:price|availability|additionalProperty)[\"']|\belTabProp\b)",
    re.I,
)
_MANUFACTURER_CARD_RE = re.compile(
    r'<h1\b[^>]*class=["\'][^"\']*pagetitle__heading[^"\']*["\'][^>]*>.*?</h1\s*>',
    re.I | re.S,
)
_MODEL_IN_TITLE_RE = re.compile(
    r"\b(?:BMSY|BMSO|BMS|BMDO|BMH)[-\s]?\d+(?:[-\s]?[A-Z0-9]+)+\b", re.I,
)
_SENSITIVE_INPUT_RE = re.compile(
    r"(<input\b[^>]*\bname\s*=\s*['\"]?[^'\"\s>]*(?:sessid|token|cookie)[^'\"\s>]*[^>]*\bvalue\s*=\s*)(['\"])[^'\"]*\2",
    re.I,
)
_SENSITIVE_INPUT_VALUE_FIRST_RE = re.compile(
    r"(<input\b[^>]*\bvalue\s*=\s*)(['\"])[^'\"]*\2(?=[^>]*\bname\s*=\s*['\"]?[^'\"\s>]*(?:sessid|token|cookie)[^'\"\s>]*[^>]*>)",
    re.I,
)
_JS_SECRET_RE = re.compile(
    r"((?:['\"](?:sessid|bitrix_sessid|access_token|api[_-]?key|token|cookie)['\"]|(?:sessid|bitrix_sessid|access_token|api[_-]?key|token|cookie))\s*[:=]\s*['\"])[^'\"]*(['\"])",
    re.I,
)
_QUERY_SECRET_RE = re.compile(r"([?&](?:sessid|bitrix_sessid|access_token|api[_-]?key|token|cookie)=)[^&#\"'\s<]+", re.I)


# Same ceiling as the sitemap size check in full_supplier_collection.
MAX_RESPONSE_BYTES = 20_000_000


class ResponseTooLargeError(OSError):
    """The response body exceeds MAX_RESPONSE_BYTES; it is never buffered whole."""


def _read_bounded(stream) -> bytes:  # type: ignore[no-untyped-def]
    body = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ResponseTooLargeError(f"response body exceeds {MAX_RESPONSE_BYTES} bytes")
    return body


def _charset(content_type: str | None) -> str:
    """Return the Content-Type charset when it is a known codec, else utf-8."""
    match = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", content_type or "", re.I)
    if match:
        try:
            return codecs.lookup(match.group(1)).name
        except LookupError:
            pass
    return "utf-8"


class CaptureStatus(StrEnum):
    SUCCESS = "SUCCESS"
    PARSE_ERROR = "PARSE_ERROR"
    HTTP_STATUS = "HTTP_STATUS"
    NON_HTML = "NON_HTML"
    BLOCKED = "BLOCKED"
    NETWORK_ERROR = "NETWORK_ERROR"
    UNSAFE_URL = "UNSAFE_URL"
    AMBIGUOUS = "AMBIGUOUS"
    NON_PRODUCT_CATEGORY_PAGE = "NON_PRODUCT_CATEGORY_PAGE"
    NON_PRODUCT_EDITORIAL_PAGE = "NON_PRODUCT_EDITORIAL_PAGE"


@dataclass(frozen=True)
class HttpResponse:
    final_url: str
    status_code: int
    content_type: str | None
    body: bytes
    redirects: tuple[str, ...] = ()
    transport_url: str | None = None
    headers: dict[str, str] | None = None
    redirect_statuses: tuple[int, ...] = ()


def public_transport_url(url: str) -> str:
    """UTF8 wire representation; never an identity/canonical normalizer.

    Callers retain their original URI separately and apply their existing URL
    allowlist to it before this conversion. Query delimiters/plus signs and valid
    percent escapes are preserved. Fragments never enter an HTTP request target.
    """
    parts = urlsplit(url)
    if parts.scheme not in {'http','https'} or not parts.hostname:
        raise ValueError('only absolute public HTTP(S) URLs are transportable')
    if parts.username is not None or parts.password is not None:
        raise ValueError('userinfo is forbidden')
    # Accessing port also rejects malformed ports before any network operation.
    port = parts.port
    netloc = parts.netloc
    if not netloc.isascii():
        host = parts.hostname.encode('idna').decode('ascii')
        netloc = ('['+host+']' if ':' in host else host) + (':'+str(port) if port is not None else '')
    def encode(value, safe):
        value = re.sub(r'%(?![0-9a-fA-F]{2})','%25',value)
        return quote(value,safe=safe,encoding='utf-8',errors='strict')
    return urlunsplit((parts.scheme,netloc,encode(parts.path,"/:@!$&'()*+,;=-._~%"),
                       encode(parts.query,"/?:@!$&'()*+,;=-._~%"),''))


class PublicHttpClient(Protocol):
    def get(self, url: str, *, timeout_seconds: float) -> HttpResponse: ...


class EvidenceStore(Protocol):
    def save(self, *, evidence_dir: Path, final_url: str, evidence_sha256: str, body: bytes) -> str: ...


class FilesystemEvidenceStore:
    """Stores only the sanitised byte sequence, never the original response."""

    def save(self, *, evidence_dir: Path, final_url: str, evidence_sha256: str, body: bytes) -> str:
        host = urlparse(final_url).hostname or "unknown"
        path = evidence_dir / host / f"{evidence_sha256}.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(body)
        return f"capture://{host}/{evidence_sha256}.html"


class ProductTargetOutsideBatch(ValueError):
    """A safe, unlisted target. It is never eligible for a second GET here."""


class UnfollowedProductRedirect(ValueError):
    """A real redirect was refused before dispatching its target."""

    def __init__(self, status: int, target: str, *, reason: str | None = None, hops=(), location: str = '') -> None:
        super().__init__(reason or 'PRODUCT_REDIRECT_OUTSIDE_BATCH')
        self.status = status
        self.target_sha256 = hashlib.sha256(target.encode()).hexdigest()
        # Only a job with frozen redirect rules (ADR-040) fills these fields.
        self.reason = reason
        self.hops = tuple(hops)
        self.location = location


class _BoundedRedirectHandler(HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, validator: Callable[[str], None] | None = None,
                 before_request: Callable[[str], None] | None = None, chain=None) -> None:
        super().__init__()
        self.chain = chain
        if chain is not None:
            # The chain owns the limit; urllib's own counter must not cut it short.
            self.max_redirections = chain.max_hops + 1
        self.redirects: list[str] = []
        self.validator = validator or _validate_public_url
        self.before_request = before_request

    def redirect_request(self, request, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if self.chain is not None:
            return self._follow_chain(request, fp, code, msg, headers, newurl)
        if len(self.redirects) >= self.max_redirections:
            raise URLError("redirect limit exceeded")
        try:
            self.validator(newurl)
        except ProductTargetOutsideBatch as error:
            raise UnfollowedProductRedirect(code, newurl) from error
        self.redirects.append(newurl)
        wire = public_transport_url(newurl)
        self.validator(wire)
        redirected = super().redirect_request(request, fp, code, msg, headers, wire)
        if redirected is not None and self.before_request:
            self.before_request(newurl)
        return redirected

    def _follow_chain(self, request, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        """Next hop of the same logical request: decided, validated and paced before it is sent."""
        from .source_access import RedirectRefused, safe_location
        try:
            self.chain.admit(code, newurl)
        except RedirectRefused as error:
            raise UnfollowedProductRedirect(code, newurl, reason=error.reason, hops=self.chain.hops,
                                            location=safe_location(newurl)) from error
        try:
            wire = public_transport_url(newurl)
            self.chain.approved.add(wire)
            self.validator(newurl)
            self.validator(wire)
            redirected = super().redirect_request(request, fp, code, msg, headers, wire)
            if self.before_request:
                self.before_request(newurl)
        except BaseException:
            self.chain.hops.pop()  # The hop was not sent.
            raise
        self.redirects.append(newurl)
        return redirected


class UrllibPublicHttpClient:
    """No cookie jar, no proxy environment and no authentication headers."""

    def __init__(self, before_request: Callable[[str], None] | None = None) -> None:
        self.before_request = before_request
        self.redirect_chain = None

    def _get(self, url: str, *, timeout_seconds: float, validator: Callable[[str], None]) -> HttpResponse:
        from .url_safety import validate_public_http_url
        from .public_connection import PublicHTTPHandler,PublicHTTPSHandler
        source_validator=validator
        def validator(target):
            validate_public_http_url(target)
            source_validator(target)
        validator(url)
        wire_url = public_transport_url(url)
        validator(wire_url)
        redirects = _BoundedRedirectHandler(validator, self.before_request, self.redirect_chain)
        opener = build_opener(ProxyHandler({}), redirects, PublicHTTPHandler(), PublicHTTPSHandler())
        request = Request(wire_url, headers={
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": "UniversalSupplierReadOnly/1.0 (+https://sterbrust.com)",
        })
        try:
            if self.before_request:
                self.before_request(url)
            with opener.open(request, timeout=timeout_seconds) as response:
                return HttpResponse(
                    final_url=url if not redirects.redirects and response.geturl()==wire_url else response.geturl(),
                    status_code=response.status,
                    content_type=response.headers.get("Content-Type"),
                    body=_read_bounded(response),
                    redirects=tuple(redirects.redirects),
                    transport_url=response.geturl(),
                    headers={k:response.headers[k] for k in ("Retry-After","Date") if response.headers.get(k)} or None,
                    redirect_statuses=self.redirect_chain.statuses if self.redirect_chain else (),
                )
        except HTTPError as error:
            if self.redirect_chain is not None and error.code in (301, 302, 303, 307, 308):
                # A redirect without a usable Location: urllib gives it back as an error.
                error.close()
                raise UnfollowedProductRedirect(error.code, '', reason='REDIRECT_TARGET_UNSAFE',
                                                hops=self.redirect_chain.hops) from error
            try:
                body = _read_bounded(error)
            except (TimeoutError, ConnectionError, http.client.IncompleteRead):
                if error.code not in (403, 429, 503):
                    raise
                # The status and headers are already known. Keep the host's
                # refusal even if its error body was interrupted.
                body = b""
            finally:
                error.close()
            return HttpResponse(
                final_url=url if not redirects.redirects and error.geturl()==wire_url else error.geturl() or url,
                status_code=error.code,
                content_type=error.headers.get("Content-Type") if error.headers else None,
                body=body,
                redirects=tuple(redirects.redirects),
                transport_url=error.geturl() or wire_url,
                headers={k:error.headers[k] for k in ("Retry-After","Date") if error.headers and error.headers.get(k)} or None,
                redirect_statuses=self.redirect_chain.statuses if self.redirect_chain else (),
            )

    def get(self, url: str, *, timeout_seconds: float) -> HttpResponse:
        return self._get(url, timeout_seconds=timeout_seconds, validator=_validate_public_url)

    def get_validated(self, url: str, *, timeout_seconds: float,
                      validator: Callable[[str], None]) -> HttpResponse:
        """Fetch a separately validated public page, e.g. a pagination URL.

        Product captures still use :meth:`get` and remain query-free.  The
        caller supplies the narrow URL policy for a non-product page.
        """
        return self._get(url, timeout_seconds=timeout_seconds, validator=validator)


def _validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("only absolute HTTP(S) URLs are permitted")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("URL must not contain credentials, query parameters or fragments")
    if _SECRET_NAME_RE.search(url):
        raise ValueError("URL must not contain credential or session material")


def sanitise_html(body: bytes, content_type: str | None = None) -> bytes:
    """Redact known session-bearing input/query values without retaining raw bytes."""
    text = body.decode(_charset(content_type), errors="replace")
    text = _SENSITIVE_INPUT_RE.sub(r"\1\2[REDACTED]\2", text)
    text = _SENSITIVE_INPUT_VALUE_FIRST_RE.sub(r"\1\2[REDACTED]\2", text)
    text = _JS_SECRET_RE.sub(r"\1[REDACTED]\2", text)
    text = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)
    return text.encode("utf-8")


def has_blocking_interstitial(body: bytes) -> bool:
    """Detect a visible challenge page without treating CAPTCHA scripts as one."""
    html = body.decode("utf-8", errors="ignore")
    visible = _TAG_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html))
    return bool(_BLOCKING_INTERSTITIAL_RE.search(visible))


def inspect_html_page(body: bytes, *, expected_model: str | None = None) -> tuple[CaptureStatus, tuple[str, ...]]:
    """Classify a page by visible interstitial and product-card evidence.

    CAPTCHA scripts and UI dictionary keys are normal on product pages.  They
    become blocking evidence only when the document lacks a product card and
    exposes an interstitial message to the user.
    """
    html = body.decode("utf-8", errors="ignore")
    visible = _TAG_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html))
    has_h1 = bool(re.search(r"<h1\b[^>]*>.*?</h1\s*>", html, re.I | re.S))
    has_product_markers = bool(_PRODUCT_MARKER_RE.search(html))
    manufacturer_card = bool(_MANUFACTURER_CARD_RE.search(html)) and bool(re.search(r'<table\b[^>]*class=["\'][^"\']*table', html, re.I))
    has_product_card = has_h1 and (has_product_markers or manufacturer_card)
    if has_product_card and expected_model:
        normalised_expected = re.sub(r"[\s-]+", "", expected_model).upper()
        title = re.search(r"<h1\b[^>]*>(.*?)</h1\s*>", html, re.I | re.S)
        title_text = _TAG_RE.sub(" ", title.group(1) if title else "")
        title_models = ({re.sub(r"[\s-]+", "", title_text).upper()} if manufacturer_card else {
            re.sub(r"[\s-]+", "", candidate).upper() for candidate in _MODEL_IN_TITLE_RE.findall(title_text)
        })
        if normalised_expected not in title_models:
            return CaptureStatus.AMBIGUOUS, ("expected_model_not_in_primary_product_title",)
    if has_product_card:
        return CaptureStatus.SUCCESS, ()
    if _BLOCKING_INTERSTITIAL_RE.search(visible):
        return CaptureStatus.BLOCKED, ("blocking_interstitial_detected",)
    if _CAPTCHA_RE.search(html):
        return CaptureStatus.AMBIGUOUS, ("captcha_marker_without_confirmed_product_card",)
    return CaptureStatus.AMBIGUOUS, ("product_card_not_confirmed",)


@dataclass(frozen=True)
class CaptureResult:
    status: CaptureStatus
    requested_url: str
    final_url: str | None
    http_status: int | None
    content_type: str | None
    observed_at: datetime
    redirects: tuple[str, ...]
    response_sha256: str | None
    evidence_sha256: str | None
    evidence_ref: str | None
    diagnostics: tuple[str, ...]
    capture: HttpCapture | None = None
    evidence_body: bytes | None = None


def capture_public_html(
    url: str,
    *,
    evidence_dir: Path,
    client: PublicHttpClient | None = None,
    timeout_seconds: float = 15.0,
    max_attempts: int = 2,
    retry_delay_seconds: float = 0.0,
    evidence_store: EvidenceStore | None = None,
    expected_model: str | None = None,
) -> CaptureResult:
    """Capture one public detail page, retrying only transient network/5xx errors."""
    observed_at = datetime.now(timezone.utc)
    try:
        _validate_public_url(url)
    except ValueError as error:
        return CaptureResult(CaptureStatus.UNSAFE_URL, url, None, None, None, observed_at, (), None, None, None, (str(error),))
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    client = client or UrllibPublicHttpClient()
    evidence_store = evidence_store or FilesystemEvidenceStore()
    errors: list[str] = []
    for attempt in range(max_attempts):
        observed_at = datetime.now(timezone.utc)
        try:
            response = client.get(url, timeout_seconds=timeout_seconds)
        except ValueError:
            return CaptureResult(CaptureStatus.UNSAFE_URL, url, None, None, None, observed_at, (), None, None, None,
                                 ("redirect_or_final_url_rejected",))
        except ResponseTooLargeError:
            # Retrying cannot shrink the page; fail this URL only.
            return CaptureResult(CaptureStatus.NETWORK_ERROR, url, None, None, None, observed_at, (), None, None, None,
                                 tuple(errors + ["response_too_large"]))
        except (URLError, OSError, TimeoutError, http.client.HTTPException) as error:
            errors.append(f"network_error:{type(error).__name__}")
            if attempt + 1 < max_attempts:
                if retry_delay_seconds:
                    time.sleep(retry_delay_seconds)
                continue
            return CaptureResult(CaptureStatus.NETWORK_ERROR, url, None, None, None, observed_at, (), None, None, None, tuple(errors))
        try:
            _validate_public_url(response.final_url)
            for redirect in response.redirects:
                _validate_public_url(redirect)
        except ValueError as error:
            return CaptureResult(CaptureStatus.UNSAFE_URL, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, None, None, None, (str(error),))
        if response.status_code in {403, 429}:
            return CaptureResult(CaptureStatus.BLOCKED, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, None, None, None, (f"http_{response.status_code}",))
        if response.status_code >= 500 and attempt + 1 < max_attempts:
            errors.append(f"http_{response.status_code}")
            if retry_delay_seconds:
                time.sleep(retry_delay_seconds)
            continue
        if response.status_code != 200:
            return CaptureResult(CaptureStatus.HTTP_STATUS, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, None, None, None, tuple(errors + [f"http_{response.status_code}"]))
        if not response.content_type or not response.content_type.lower().startswith("text/html"):
            return CaptureResult(CaptureStatus.NON_HTML, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, None, None, None, ("non_html_content_type",))
        page_status, page_diagnostics = inspect_html_page(response.body, expected_model=expected_model)
        if page_status is not CaptureStatus.SUCCESS:
            # An ambiguous 200 HTML response is not persistable commercial
            # data, but its sanitised evidence is required for local REVIEW.
            # Blocked/non-HTML/status responses remain evidence-free.
            if page_status is CaptureStatus.AMBIGUOUS:
                response_sha256 = hashlib.sha256(response.body).hexdigest()
                evidence = sanitise_html(response.body, response.content_type)
                evidence_sha256 = hashlib.sha256(evidence).hexdigest()
                evidence_ref = evidence_store.save(
                    evidence_dir=evidence_dir, final_url=response.final_url,
                    evidence_sha256=evidence_sha256, body=evidence,
                )
                return CaptureResult(page_status, url, response.final_url, response.status_code, response.content_type,
                                     observed_at, response.redirects, response_sha256, evidence_sha256, evidence_ref,
                                     page_diagnostics, evidence_body=evidence)
            return CaptureResult(page_status, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, None, None, None, page_diagnostics)
        response_sha256 = hashlib.sha256(response.body).hexdigest()
        evidence = sanitise_html(response.body, response.content_type)
        evidence_sha256 = hashlib.sha256(evidence).hexdigest()
        evidence_ref = evidence_store.save(
            evidence_dir=evidence_dir, final_url=response.final_url,
            evidence_sha256=evidence_sha256, body=evidence,
        )
        capture = HttpCapture(
            url, response.final_url, response.status_code, response.content_type, observed_at,
            response_sha256, evidence_sha256, evidence_ref, redirects=response.redirects,
        )
        return CaptureResult(CaptureStatus.SUCCESS, url, response.final_url, response.status_code, response.content_type, observed_at, response.redirects, response_sha256, evidence_sha256, evidence_ref, tuple(errors), capture, evidence)
    raise AssertionError("unreachable")
