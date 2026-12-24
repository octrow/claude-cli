"""OmniRoute HTTP route: tool-less calls skip the `claude` subprocess.

``POST /v1/chat/completions`` (OpenAI format) on the local gateway. No ``temperature``
is ever sent: that would switch on OmniRoute's own semantic cache, whose key ignores
system prompt and tools. No API key -> the route is silently off.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .errors import ClaudeCliError
from .parsing import clean_cli_text
from .runner import BACKENDS, ClaudeResult, _raise_classified

log = logging.getLogger(__name__)

# alias -> combo, the same mapping the gateway applies to `--model` for the CLI;
# any other value (a bare combo name) passes through unchanged
COMBOS = {"haiku": "free-stack", "sonnet": "free-stack", "opus": "hard"}
COOLDOWN_SECS = 600
#: Statuses that reject this one request (malformed, too large, unknown model): the next
#: call may pass, so they fall back to the CLI without parking HTTP at all.
#: Any other status means the gateway is alive and the requested combo is not (quota, expired
#: provider login, no target, failing upstream): it parks that combo only. The exceptions are
#: about the gateway and park every combo, as no answer does: see ``_is_gateway_wide``.
PER_REQUEST_STATUSES = frozenset({400, 413, 422})
ENV_FILE = Path.home() / ".omniroute" / ".env"
DEFAULT_URL = "http://localhost:20128"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # a chat completion is KBs; a bigger body is a broken gateway
MAX_ERROR_BODY_BYTES = 64 * 1024  # enough for the gateway's error JSON, never a whole page
_CHUNK = 64 * 1024

_down_until = 0.0  # every combo: a dead gateway costs one timeout per window, not one per model
_combo_down_until: dict[str, float] = {}  # one combo; aliases of a combo share the entry


class HttpLlmError(ClaudeCliError):
    """The HTTP route failed (transport, status, body); run_claude falls back to the CLI.

    ``status`` is the HTTP status when the gateway answered, else None; ``stdout`` holds
    the error body (capped) so a failed call can be classified and archived like a CLI run.
    ``per_request`` marks a failure of this one reply (empty, cut off): no cooldown.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        stdout: str = "",
        per_request: bool = False,
    ) -> None:
        super().__init__(message, stdout=stdout)
        self.status = status
        self.per_request = per_request


def _status_error(exc: urllib.error.HTTPError, url: str) -> HttpLlmError:
    """The gateway answered with an error status: keep the status and the (capped) body."""
    body = _error_body(exc)
    detail = clean_cli_text(body).strip()[:300]
    return HttpLlmError(
        f"HTTP {exc.code} from {url}" + (f": {detail}" if detail else ""),
        status=exc.code,
        stdout=body,
    )


def _error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
    except http.client.HTTPException:  # IncompleteRead: a cut-off chunked error body
        return ""
    except OSError:  # the connection dropped mid-body: the status alone still tells a lot
        return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx surfaces as HTTPError: urllib would resend the bearer key to the new location."""

    def redirect_request(self, *_args, **_kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def gateway_url() -> str:
    """OMNIROUTE_URL, refused when the key would cross a network in cleartext.

    https anywhere, plain http only on loopback, never credentials inside the URL
    (they would end up in error messages and logs). The URL is never echoed back.
    """
    raw = os.environ.get("OMNIROUTE_URL", DEFAULT_URL)
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError as exc:  # e.g. an unbalanced IPv6 bracket
        raise HttpLlmError("OMNIROUTE_URL is not a valid URL") from exc
    if parts.username or parts.password:
        raise HttpLlmError("OMNIROUTE_URL must not embed credentials; the key goes in a header")
    if parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(parts.hostname)):
        return raw.rstrip("/")  # the path is appended: `…20128/` must not become `//v1`
    raise HttpLlmError(
        f"OMNIROUTE_URL needs https for host {parts.hostname!r} (http: loopback only)"
    )


def _read_capped(resp, deadline: float) -> bytes:
    """The body, refusing one over MAX_RESPONSE_BYTES or still dripping past the deadline.

    ponytail: each read1 still waits up to the socket timeout, so a stall costs up to 2x
    timeout; a hard wall clock would need a watchdog thread.
    """
    body = bytearray()
    while chunk := resp.read1(_CHUNK):
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES:
            raise HttpLlmError(f"response larger than {MAX_RESPONSE_BYTES} bytes")
        if time.monotonic() > deadline:
            raise HttpLlmError("response still arriving after the timeout")
    return bytes(body)


def api_key() -> str | None:
    """OMNIROUTE_API_KEY from the env, else from ~/.omniroute/.env (never logged)."""
    if key := os.environ.get("OMNIROUTE_API_KEY"):
        return key
    try:
        for line in ENV_FILE.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip().removeprefix("export ").strip() == "OMNIROUTE_API_KEY":
                return value.strip().strip("\"'") or None
    except (OSError, UnicodeDecodeError):  # unreadable file: the route is simply off
        pass
    return None


def omniroute_chat(
    prompt: str,
    *,
    model: str = "sonnet",
    timeout: float = 300,
    system_prompt: str | None = None,
    tier: str | None = None,
    effort: str | None = None,
    **_ignored,
) -> ClaudeResult:
    """One chat completion, ClaudeResult-shaped. CLI-only knobs (effort, cwd...) are ignored
    (a non-default ``effort`` is logged); ``tier`` only labels the result, as on the CLI path.
    A reply cut off (``finish_reason`` length / content_filter) or empty is an error."""
    key = api_key()
    if not key:
        raise HttpLlmError("no OMNIROUTE_API_KEY")
    url = gateway_url() + "/v1/chat/completions"
    messages = [{"role": "user", "content": prompt}]
    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})
    combo = COMBOS.get(model, model)
    if effort not in (None, "medium"):
        log.info("effort=%s ignored over http", effort)
    body = json.dumps({"model": combo, "messages": messages}).encode()
    req = urllib.request.Request(
        url, body, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    )
    t0 = time.monotonic()
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            data = json.loads(_read_capped(resp, t0 + timeout))
        text = data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:  # 401 key, 422 body, 429/503 busy
        raise _status_error(exc, url) from exc
    except (
        OSError,
        http.client.HTTPException,  # BadStatusLine / IncompleteRead are not OSError
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as exc:
        raise HttpLlmError(f"{type(exc).__name__}: {exc}") from exc
    finish = data["choices"][0].get("finish_reason")
    if finish in ("length", "content_filter"):
        raise HttpLlmError(f"incomplete completion: finish_reason={finish}", per_request=True)
    if not isinstance(text, str) or not text.strip():
        raise HttpLlmError("empty completion", per_request=True)
    # raw keeps the OpenAI body, but `usage` in the CLI envelope's keys so meters read it
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}  # a gateway's "n/a" must not crash
    raw = {
        **data,
        "usage": {
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
        },
    }
    duration_ms = int((time.monotonic() - t0) * 1000)
    log.info("claude ok via http: model=%s combo=%s %dms", model, combo, duration_ms)
    return ClaudeResult(text=text, cost_usd=0.0, raw=raw, duration_ms=duration_ms, tier=tier)


def _raise_status_error(exc: HttpLlmError) -> None:
    """For ``backend="api"``: raise what the CLI path would for the same failure, if anything.

    The gateway's status plus error body go through the CLI's classifier, so a 429 is a
    :class:`UsageLimitError` (``session_wide=False``: one upstream of a combo) and
    ``ALL_TARGETS_SKIPPED`` is a gateway error with its hint. Returns when nothing matches,
    or when there was no HTTP answer at all (transport error).
    """
    if exc.status is None:
        return
    combined = clean_cli_text(f"HTTP {exc.status}\n{exc.stdout}")
    _raise_classified(combined, str(exc), exc.stdout, tier=None, via_gateway=True)


def resolve_backend(backend: str) -> str:
    """The backend in force: ``CLAUDE_CLI_BACKEND`` over the kwarg, never over an explicit "cli".

    An explicit "cli" is a requirement (``ping`` must prove the CLI itself), not a default the
    env may flip. Any value outside :data:`BACKENDS` is refused: a typo (``CLI``) used to run
    as "auto" and quietly reach the gateway the caller meant to switch off.
    """
    source, value = "backend", backend
    if backend != "cli" and (env := os.environ.get("CLAUDE_CLI_BACKEND")):
        source, value = "CLAUDE_CLI_BACKEND", env
    if value not in BACKENDS:
        raise ValueError(f"{source}={value!r}: expected one of {', '.join(BACKENDS)}")
    return value


def try_http(prompt: str, *, backend: str, cli_only: bool, **kw) -> ClaudeResult | None:
    """The HTTP answer, or None when run_claude should use the CLI.

    ``backend``: "cli" never, "api" always (errors propagate, no cooldown), "auto" when
    a key exists, the gateway is not cooling down and the call needs nothing CLI-only.
    The value is resolved by :func:`resolve_backend`; "api" with a CLI-only call is refused.
    """
    backend = resolve_backend(backend)
    if backend == "api" and cli_only:
        raise ValueError(
            "backend='api' is HTTP only, but this call needs the CLI (tools, a project cwd, "
            "slash commands, remote options, stream-json or a claude-* model id)"
        )
    if backend == "cli" or cli_only:
        return None
    if backend == "api":
        try:
            return omniroute_chat(prompt, **kw)
        except HttpLlmError as exc:
            _raise_status_error(exc)
            raise
    model = kw.get("model", "sonnet")
    combo = COMBOS.get(model, model)
    down_until = max(_down_until, _combo_down_until.get(combo, 0.0))
    if time.monotonic() < down_until or not api_key():
        return None
    try:
        return omniroute_chat(prompt, **kw)
    except HttpLlmError as exc:
        _note_auto_failure(exc, combo)
        return None


def _is_gateway_wide(exc: HttpLlmError) -> bool:
    """No answer, our own key refused, or a wrong URL. OmniRoute also sends 401 for a combo whose
    provider logins expired and 404 ``model_not_found`` for a combo without targets."""
    if exc.status == 401:
        return "AUTH_002" in exc.stdout or "Invalid API key" in exc.stdout
    if exc.status == 404:
        return "model_not_found" not in exc.stdout
    return exc.status is None


def _note_auto_failure(exc: HttpLlmError, combo: str) -> None:
    """Log an ``auto`` HTTP failure and park what it is about: the combo, the gateway or nothing."""
    global _down_until
    if exc.per_request or exc.status in PER_REQUEST_STATUSES:
        log.warning("omniroute http rejected this request (%s); CLI fallback", exc)
        return
    until = time.monotonic() + COOLDOWN_SECS
    if _is_gateway_wide(exc):
        _down_until = until
        scope = "all models"
    else:
        _combo_down_until[combo] = until
        scope = f"combo {combo}"
    log.warning(
        "omniroute http failed (%s); CLI fallback, http off for %s for %ds",
        exc,
        scope,
        COOLDOWN_SECS,
    )
