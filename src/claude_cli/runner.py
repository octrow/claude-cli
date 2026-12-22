"""The one place a ``claude -p`` subprocess is spawned through OmniRoute.

Invariants (learned the hard way, previously duplicated as comments in six
repos — change them here and nowhere else):

* **Always launch through ``omniroute run claude``.** This routes every Claude
  Code request through the local OmniRoute gateway.
* **NEVER pass ``--bare``.** It forces ``ANTHROPIC_API_KEY``-only mode and
  breaks the Claude Code *subscription* auth every consumer relies on. The flag
  is intentionally absent from :func:`build_args`.
* **Isolate the surface.** An empty temp mcp-config plus ``--strict-mcp-config``,
  ``--setting-sources user``, ``--disable-slash-commands`` and
  ``--no-session-persistence``: no project MCP servers, no project settings, no
  slash commands, no session files left behind.
* **Run from a throwaway cwd** so no project ``CLAUDE.md`` is auto-discovered.
* **Project mode is opt-in and reverses the two above.** ``cwd=`` plus
  ``slash_commands=True`` / ``setting_sources="user,project"`` /
  ``permission_mode=`` runs a project's own slash command (``/apply <file>``) with
  its ``CLAUDE.md`` and settings loaded. That is a different trust posture — the
  run reads project config and may write files — so nothing about it is a default.
* ``--tools ""`` by default (no tool use at all). A non-empty ``tools`` value is
  passed to BOTH ``--tools`` and ``--allowed-tools``: headless ``-p`` mode
  auto-denies any call not on the allow-list, so an enabled-but-not-allowed tool
  would stall or fail silently mid-run.
* "Not logged in" and usage-limit signatures are classified before the exit code
  so callers get an actionable, fail-fast error instead of a generic non-zero.
* **A gateway failure is not a Claude failure.** OmniRoute answers 503 both when a
  provider quota is spent and when no provider matched at all
  (``ALL_TARGETS_SKIPPED`` — a restricted API key, a combo resolving to nothing).
  The second is a config bug that waiting never fixes, so it is deliberately kept
  out of :data:`_USAGE_LIMIT_RE` and instead earns a pointer to OmniRoute's own
  docs and issues. See ``docs/OMNIROUTE.md`` for the diagnosis order.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .errors import ClaudeCliError, NotLoggedInError, UsageLimitError
from .parsing import (
    clean_cli_text,
    error_detail,
    parse_envelope,
    parse_stream,
    strip_omniroute_noise,
)
from .preflight import TIERS

log = logging.getLogger(__name__)

#: Model aliases the CLI accepts (cheap/fast → deep). Passed through verbatim.
#:
#: Claude Code expands these to ``claude-haiku-*`` / ``claude-sonnet-*`` /
#: ``claude-opus-*``, and OmniRoute's model→combo glob mappings turn that into a
#: combo (dashboard: Settings → Routing, or ``/api/model-combo-mappings``):
#:
#: * ``opus``   → combo ``hard``       — Claude subscription first (opus-5.5, sonnet-5.5),
#:   then grok-cli, a kilocode free model and codex.
#: * ``sonnet`` and ``haiku`` → combo ``free-stack`` — free ladder of kilocode free
#:   models, gemini (API key) and codex; no Claude subscription target at all.
#: * any other ``claude-*`` id → combo ``sub-first``.
#:
#: No combo routes through Antigravity (``agy``/``antigravity``) or Gemini web: calling
#: a Google subscription from a third-party tool breaks its ToS and got the account
#: flagged once (2026-10-16); a second flag is a permanent ban. Google goes through
#: the official Gemini API key only (``gemini/…``).
#:
#: So ``sonnet`` is now the "bulk work, spare the $20 plan" lever: it costs nothing
#: and does NOT touch the Claude subscription. ``opus`` is the one that spends it —
#: and the one where prompt caching actually pays off (``hard`` runs with
#: context_cache_protection on, so the combo is pinned per conversation).
#: To pick a combo explicitly, pass its bare name as the model (``model="sub-first"``):
#: it reaches the gateway as-is. Never send ``combo/<name>``: Claude Code rejects
#: that id locally (``claude-code:unrecognized_model``) before the request leaves.
MODELS = ("haiku", "sonnet", "opus")

#: Narrow on purpose: a bare "limit" would false-positive on batch-local errors
#: ("context limit exceeded") and abort a whole run for one oversized prompt.
_USAGE_LIMIT_RE = re.compile(
    r"usage limit|session limit|rate.?limit|quota exceeded|too many requests|\b429\b",
    re.IGNORECASE,
)

#: No valid login behind the route, in Claude Code's own words for a 401 (its own, or the
#: gateway's relayed one). Like "Not logged in": every later call fails the same way.
_AUTH_RE = re.compile(
    r"Failed to authenticate|API Error: 401|authentication expired", re.IGNORECASE
)

#: Where to look when the gateway itself is the problem. Named here rather than in a comment
#: because they belong in the *error text* a caller sees at 3am, not in a file nobody opens.
OMNIROUTE_DOCS = "https://github.com/diegosouzapw/OmniRoute#-documentation"
OMNIROUTE_ISSUES = "https://github.com/diegosouzapw/OmniRoute/issues"

#: A failure that came from OmniRoute, not from Claude. Deliberately *not* folded into
#: `_USAGE_LIMIT_RE`: a 503 `ALL_TARGETS_SKIPPED` means no provider matched the request (a wrong
#: `allowedModels` on the API key, a combo that resolves to nothing), which reads like a quota
#: error and is not one — retrying or waiting fixes nothing. Widening the limit pattern to cover
#: it would abort runs that a config fix would have saved.
_GATEWAY_RE = re.compile(
    r"ALL_TARGETS_SKIPPED|no targets|no provider matched|\bomniroute\b|\b50[23]\b"
    r"|socket hang up|keepAlive|pipelining|PROXY_FAST_FAIL|circuit.?breaker"
    r"|fallback exhausted|allowedModels|resolves to nothing"
    r"|ECONNREFUSED|unsupported_country_region_territory|unrecognized_model",
    re.IGNORECASE,
)

#: The subset of `_GATEWAY_RE` that outranks a limit match: the gateway itself ran out of
#: routes. Not the generic `omniroute` / 502 / 503 markers — OmniRoute prefixes relayed
#: upstream text with its own name, so those would swallow every limit and login failure.
_GATEWAY_EXHAUSTED_RE = re.compile(
    r"ALL_TARGETS_SKIPPED|no targets|no provider matched|fallback exhausted"
    r"|allowedModels|resolves to nothing|PROXY_FAST_FAIL|circuit.?breaker",
    re.IGNORECASE,
)

_EMPTY_MCP = '{"mcpServers":{}}'

#: ``backend=`` / ``CLAUDE_CLI_BACKEND`` values: HTTP first with CLI fallback, CLI only, HTTP only.
BACKENDS = ("auto", "cli", "api")


def _kill_tree(proc: subprocess.Popen | asyncio.subprocess.Process) -> None:
    """SIGKILL the child's whole process group (it was started with ``start_new_session``).

    ``omniroute run`` spawns the real ``claude`` underneath; killing only the wrapper
    orphans that grandchild, which keeps the pipes open (the read loop hangs until it
    exits) and keeps spending quota. Falls back to a plain kill if the group is gone.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # already exited and reaped


@dataclass(frozen=True)
class ClaudeResult:
    """One completed call: the answer text plus what the envelope reported.

    ``stdout`` is the raw CLI output (the full stream-json text for that format)
    so consumers that archive runs for inspection don't lose partial events the
    folded ``raw`` envelope drops.
    """

    text: str
    cost_usd: float | None = None
    duration_ms: int | None = None
    raw: dict = field(default_factory=dict)
    stdout: str = ""
    #: The ``tier`` the caller passed, echoed verbatim. It labels the call only: the
    #: route was chosen by ``--model``, not by the tier. None when no tier was given.
    tier: str | None = None


#: Claude Code retries 5xx/dropped requests up to ~10 times on its own; through a combo
#: each retry re-walks every target, so one wedged call multiplies gateway load.
#: Fallback across targets is the combo's job. A caller's own env value wins.
DEFAULT_MAX_RETRIES = "2"


# what would point a direct `claude` at a gateway or an API key instead of its own login
GATEWAY_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


def _child_env(direct: bool = False) -> dict[str, str]:
    """The child's environment: ours, with Claude Code's retry count capped by default.
    A direct call drops the gateway and API-key variables, so the local login pays."""
    env = {"CLAUDE_CODE_MAX_RETRIES": DEFAULT_MAX_RETRIES, **os.environ}
    return {k: v for k, v in env.items() if not (direct and k in GATEWAY_ENV)}


def claude_available(direct: bool = False) -> bool:
    """True if the binaries a call needs are on PATH: ``claude``, plus ``omniroute`` unless
    the caller only makes ``direct`` calls."""
    binaries = ("claude",) if direct else ("omniroute", "claude")
    return all(shutil.which(name) is not None for name in binaries)


def _flags(*pairs: tuple[str, str | None]) -> list[str]:
    """``[flag, value, …]`` for each pair whose value is set, in the order given."""
    return [part for flag, value in pairs if value for part in (flag, value)]


_OUTPUT_FORMATS = ("json", "stream-json")


def _check_output_format(output_format: str) -> None:
    # "text" would answer over HTTP but always fail on the CLI fallback (no JSON envelope)
    if output_format not in _OUTPUT_FORMATS:
        raise ValueError(f"output_format must be one of {_OUTPUT_FORMATS}, got {output_format!r}")


def _refuse_flag_like(values: dict[str, str | None]) -> None:
    """Every value is passed as ``--flag value``; one starting with '-' would parse as a flag."""
    for name, value in values.items():
        if value and value.startswith("-"):
            raise ValueError(f"{name}={value!r} starts with '-' and would be read as a flag")


def _check_direct_backend(backend: str) -> None:
    """A direct call never uses HTTP, so only the kwarg is checked: the env is a process-wide
    default for gateway calls, not something a direct call asked for."""
    if backend == "api":
        raise ValueError("backend='api' is HTTP only; direct calls run `claude -p` locally")
    if backend not in BACKENDS:
        raise ValueError(f"backend={backend!r}: expected one of {', '.join(BACKENDS)}")


def _check_routing(tier: str | None, direct: bool, *, gateway_set: bool) -> None:
    if tier is not None and tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}: expected one of {', '.join(TIERS)}")
    if direct and gateway_set:
        raise ValueError("direct calls take no gateway options (tier, profile, remote…)")


def build_args(
    *,
    model: str = "sonnet",
    effort: str | None = "medium",
    output_format: str = "json",
    tools: str = "",
    mcp_config: str,
    allowed_tools: str | None = None,
    slash_commands: bool = False,
    setting_sources: str = "user",
    permission_mode: str | None = None,
    tier: str | None = None,
    remote: str | None = None,
    base_url: str | None = None,
    context: str | None = None,
    provider: str | None = None,
    profile: str | None = None,
    direct: bool = False,
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
) -> list[str]:
    """Build argv for one Claude call through OmniRoute. Never includes ``--bare``.

    ``direct`` calls ``claude`` itself instead: the account the local Claude Code is
    logged in to pays, and ``model`` is a plain Claude model id. The gateway options
    mean nothing there and are refused.

    The combo is chosen by ``model`` alone: an alias goes through the gateway's
    model→combo mappings, a bare combo name (``"sub-first"``) selects that combo.
    ``tier`` (ultra/high/middle/low) and ``profile`` become the gateway-level
    ``--profile`` flag before ``--``, which for the ``claude`` target only sets
    ``CLAUDE_CONFIG_DIR=~/.claude/profiles/<name>`` (an isolated settings dir); they
    do NOT change the route. ``remote``/``base_url``/``context``/``provider`` are
    explicit remote-mode opt-ins; all default to off so plain calls keep the
    historical argv untouched.

    ``max_turns`` and ``max_budget_usd`` cap one agentic run (``--max-turns``,
    ``--max-budget-usd``): past either, the CLI stops and the call raises
    :class:`ClaudeCliError`. The budget is the CLI's own list-price count, so it
    also works on a subscription login.
    """
    _check_routing(
        tier, direct, gateway_set=any((tier, remote, base_url, context, provider, profile))
    )
    if allowed_tools and not tools:
        # it is only ever passed alongside --tools; alone it would be dropped and the run
        # would quietly have no tools at all
        raise ValueError("allowed_tools narrows tools; pass tools too (e.g. tools='Read')")
    _check_output_format(output_format)
    _refuse_flag_like(
        {
            "model": model,
            "effort": effort,
            "output_format": output_format,
            "tools": tools,
            "allowed_tools": allowed_tools,
            "setting_sources": setting_sources,
            "permission_mode": permission_mode,
            "remote": remote,
            "base_url": base_url,
            "context": context,
            "provider": provider,
            "profile": profile,
        }
    )
    gateway = _flags(
        ("--remote", remote),
        ("--base-url", base_url),
        ("--context", context),
        ("--provider", provider),
        ("--profile", profile or tier),
    )
    prefix = [] if direct else ["omniroute", "run", *gateway]
    args = [*prefix, "claude", *([] if direct else ["--"]), "-p", "--model", model]
    args += [*_flags(("--effort", effort)), "--output-format", output_format]
    if output_format == "stream-json":
        # stream-json requires --verbose in -p mode; partial messages keep the
        # stream flowing so a long run doesn't look wedged.
        args += ["--include-partial-messages", "--verbose"]
    args += ["--no-session-persistence", "--tools", tools]
    if tools:
        # allowed_tools narrows the allow-list, e.g. "Read(//abs/file.png)" — --tools
        # only takes bare names, so a path-scoped rule can only live here
        args += ["--allowed-tools", allowed_tools or tools]
    if not slash_commands:
        args += ["--disable-slash-commands"]
    args += _flags(
        ("--permission-mode", permission_mode),
        ("--max-turns", str(max_turns) if max_turns else None),
        ("--max-budget-usd", str(max_budget_usd) if max_budget_usd else None),
    )
    args += [
        "--setting-sources",
        setting_sources,
        "--strict-mcp-config",
        "--mcp-config",
        mcp_config,
    ]
    return args


def _spawn_failed(args: list[str], exc: OSError) -> ClaudeCliError:
    """A missing binary or cwd stays inside the ``RuntimeError`` contract callers degrade on."""
    return ClaudeCliError(f"cannot start {args[0]}: {exc}")


def _cli_budget(timeout: int, started: float) -> float:
    """What the CLI may still spend of the caller's ``timeout`` after the HTTP attempt.

    One budget per call: an auto call whose HTTP attempt stalled must not then get a
    fresh full timeout on the CLI. Nothing left → the call has already timed out.
    """
    left = timeout - (time.monotonic() - started)
    if left <= 0:
        raise ClaudeCliError(f"claude timed out after {timeout}s")
    return left


def _write_empty_mcp(work_dir: str) -> str:
    path = Path(work_dir) / "mcp-empty.json"
    path.write_text(_EMPTY_MCP, encoding="utf-8")
    return str(path)


def _gateway_hint(combined: str, tier: str | None = None) -> str:
    """A pointer to OmniRoute's own docs, appended when the failure looks like the gateway's.

    Diagnosis order, cheapest first (none of these spend quota):
    `omniroute health` → `omniroute doctor` → `omniroute run claude --dry-run --json`
    (shows the planned command without executing) → `omniroute logs` → `omniroute quota`.
    """
    if not _GATEWAY_RE.search(combined):
        return ""
    scope = f" (tier {tier})" if tier else ""
    return (
        f"\nThis looks like OmniRoute{scope}, not Claude. Cheapest checks first, none spend quota: "
        f"`omniroute health`, `omniroute doctor`, "
        f"`omniroute run claude --dry-run --json`, `omniroute logs`, `omniroute quota`. "
        f"For routing add `omniroute simulate [--combo <combo>]`, `omniroute status`, "
        f"`models`, `combo list`, `test <provider> <model>`; for spend add "
        f"`omniroute cost --group-by combo` and `omniroute usage`. "
        f"Docs: {OMNIROUTE_DOCS} — issues: {OMNIROUTE_ISSUES}"
    )


def _matched_line(combined: str, hit: re.Match) -> str:
    """The line that actually matched the limit pattern.

    Not `error_detail`: it prefers stderr, so an unrelated stderr warning (an untrusted-workspace
    notice, an omniroute banner) gets reported as the limit message while the real
    "You've hit your session limit" sits in stdout, unread.
    """
    start = combined.rfind("\n", 0, hit.start()) + 1
    end = combined.find("\n", hit.end())
    return combined[start : end if end != -1 else len(combined)].strip()[:500]


def _raise_classified(
    combined: str, detail: str, stdout: str, *, tier: str | None, via_gateway: bool
) -> None:
    """Raise the specific error a FAILED run's output points to; return if none matches.

    Only a failed run's output is evidence of a limit or a login problem: a
    successful answer may legitimately discuss "rate limits" or "not logged in"
    (ponytail: gate on failure, don't try to outsmart the regex).

    Gateway first, limit second — the reverse of the obvious order, and the
    reason is the whole point of routing through a combo: OmniRoute quotes the
    failing upstream's own words, so "combo 'hard': fallback exhausted (429)"
    matches BOTH patterns. Checking the limit first reported a gateway-level
    exhaustion as a personal-subscription limit and aborted a 187-item batch
    that a skip-and-continue would have finished. `_GATEWAY_RE`'s own docstring
    already says waiting fixes nothing for these; now the code agrees.
    """
    if "Not logged in" in combined:
        raise NotLoggedInError(
            "claude reports 'Not logged in' — run `claude` once interactively, "
            "complete /login, then retry.",
            stdout=stdout,
        )
    if via_gateway and _GATEWAY_EXHAUSTED_RE.search(combined):
        raise ClaudeCliError(
            f"omniroute gateway error: {detail}{_gateway_hint(combined, tier)}", stdout=stdout
        )
    if _AUTH_RE.search(combined):
        fix = (
            "reconnect that connection in the OmniRoute dashboard"
            if via_gateway
            else "run `claude` once interactively and complete /login"
        )
        raise NotLoggedInError(
            f"claude could not authenticate: {detail} — {fix}, then retry.", stdout=stdout
        )
    if limit_hit := _USAGE_LIMIT_RE.search(combined):
        # Through `omniroute run` a limit is ONE upstream in the chain, not the end of the
        # road; on a direct call the local login is the only route there is.
        raise UsageLimitError(
            f"claude hit a usage/rate limit: {_matched_line(combined, limit_hit)}",
            stdout=stdout,
            session_wide=not via_gateway,
        )


def _exit_error(
    returncode: int | None,
    detail: str,
    raw: str,
    combined: str,
    stdout: str,
    *,
    tier: str | None,
    via_gateway: bool,
) -> ClaudeCliError:
    """A failed run nothing classified. Only a gateway run can be OmniRoute's fault, so only
    it gets the OmniRoute diagnosis hint."""
    if detail == "(no output)" and raw.strip():
        stripped = strip_omniroute_noise(raw).strip()
        detail = (
            "(stderr held only omniroute warnings)"
            if not stripped
            else "(only JSON events, no error text)"
        )
    hint = _gateway_hint(combined, tier) if via_gateway else ""
    return ClaudeCliError(f"claude exited {returncode}: {detail}{hint}", stdout=stdout)


def _success(
    env: dict, stdout: str, *, output_format: str, elapsed_ms: int, tier: str | None
) -> ClaudeResult:
    if output_format != "stream-json":
        try:
            env = parse_envelope(stdout)
        except ValueError as exc:
            raise ClaudeCliError(str(exc), stdout=stdout) from exc
    if env.get("is_error"):
        raise ClaudeCliError(
            f"claude error: {clean_cli_text(str(env.get('result')))[-300:]}", stdout=stdout
        )
    text = env.get("result")
    if not isinstance(text, str) or not text:
        raise ClaudeCliError("claude produced no result", stdout=stdout)

    cost = env.get("total_cost_usd")
    duration = env.get("duration_ms")
    log.info("claude ok: %dms, cost=%s", duration or elapsed_ms, cost)
    return ClaudeResult(
        text=text,
        cost_usd=float(cost) if cost is not None else None,
        duration_ms=int(duration) if duration is not None else elapsed_ms,
        raw=env,
        stdout=stdout,
        tier=tier,
    )


def _finish(
    returncode: int | None,
    stdout: str,
    stderr: str,
    *,
    output_format: str,
    elapsed_ms: int,
    tier: str | None = None,
    via_gateway: bool = True,
) -> ClaudeResult:
    """Classify a finished run: raise on failure, else return the result.

    ``via_gateway`` is False for a direct call (``run_claude(direct=True)``, no
    ``omniroute run`` prefix). It decides whether a usage limit is session-wide and
    whether a failure may be the gateway's (gateway-exhausted error, OmniRoute hint).
    """
    try:  # a failed run's envelope carries the real error text in `result`
        env = parse_stream(stdout) if output_format == "stream-json" else parse_envelope(stdout)
    except ValueError:
        env = {}
    result = env.get("result") if isinstance(env.get("result"), str) else None
    if str(env.get("subtype", "")).startswith("error_max_"):
        # --max-turns / --max-budget-usd stopped the run: no `result`, the reason is in
        # `errors`. The caller's own cap, never a usage limit, whatever the envelope holds.
        why = "; ".join(map(str, env.get("errors") or [])) or env["subtype"]
        raise ClaudeCliError(f"claude stopped: {why}", stdout=stdout)
    stdout, stderr = stdout or "", stderr or ""
    clean_stdout, clean_stderr = clean_cli_text(stdout), clean_cli_text(stderr)
    combined = clean_stdout + "\n" + clean_stderr
    detail = error_detail(clean_stdout, clean_stderr, result)

    if returncode != 0 or env.get("is_error"):
        _raise_classified(combined, detail, stdout, tier=tier, via_gateway=via_gateway)
    if returncode != 0:
        raise _exit_error(
            returncode,
            detail,
            stdout + stderr,
            combined,
            stdout,
            tier=tier,
            via_gateway=via_gateway,
        )
    return _success(env, stdout, output_format=output_format, elapsed_ms=elapsed_ms, tier=tier)


def _http_first(
    prompt,
    backend,
    model,
    timeout,
    tools,
    allowed_tools,
    output_format,
    slash_commands,
    cwd,
    remote_opts,
    *,
    tier: str | None = None,
    effort: str | None = None,
) -> ClaudeResult | None:
    """The HTTP route's answer, or None. Calls needing tools, the raw stream-json events,
    a project dir (CLAUDE.md / .claude), slash commands or a remote override stay on the
    CLI. A neutral cwd (no project context) changes nothing over HTTP, so it doesn't count."""
    from .http_api import try_http  # late: http_api imports ClaudeResult from here

    _check_output_format(output_format)

    project = bool(cwd) and any((Path(cwd) / m).exists() for m in ("CLAUDE.md", ".claude"))
    # A `claude-*` id reaches its combo through the gateway's glob mappings, which only the
    # CLI path gets; HTTP would send the id verbatim and may land elsewhere. Aliases and bare
    # combo names map the same on both routes, so they stay on HTTP.
    cli_only = bool(
        model.startswith("claude-")
        or tools
        or allowed_tools
        or slash_commands
        or project
        or any(remote_opts)
        or output_format == "stream-json"
    )
    return try_http(
        prompt,
        backend=backend,
        cli_only=cli_only,
        model=model,
        timeout=timeout,
        tier=tier,
        effort=effort,
    )


def run_claude(
    prompt: str,
    *,
    model: str = "sonnet",
    effort: str | None = "medium",
    timeout: int = 300,
    tools: str = "",
    allowed_tools: str | None = None,
    output_format: str = "json",
    cwd: str | Path | None = None,
    slash_commands: bool = False,
    setting_sources: str = "user",
    permission_mode: str | None = None,
    tier: str | None = None,
    remote: str | None = None,
    base_url: str | None = None,
    context: str | None = None,
    provider: str | None = None,
    profile: str | None = None,
    backend: str = "auto",
    direct: bool = False,
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
) -> ClaudeResult:
    """Run one prompt through the local CLI (blocking).

    ``direct`` skips OmniRoute (see :func:`build_args`) and the HTTP backend; a usage
    limit is then the local account's and ends the session.

    ``backend``: "auto" tries the OmniRoute HTTP API first for tool-less calls and falls
    back to the CLI; "cli" never uses HTTP; "api" only HTTP (see :mod:`.http_api`); any
    other value, or "api" for a call that needs the CLI, raises ``ValueError``.
    ``CLAUDE_CLI_BACKEND`` in the env overrides it, except an explicit ``backend="cli"``.

    ``cwd`` runs inside a real project (its ``CLAUDE.md`` is discovered) instead of
    the throwaway dir; pair it with ``slash_commands=True`` and
    ``setting_sources="user,project"`` to invoke that project's own commands.

    ``model`` picks the combo (alias via mappings, or a bare combo name).
    ``tier``/``profile`` only set an isolated ``CLAUDE_CONFIG_DIR`` (see
    :func:`build_args`), not the route; ``tier`` is echoed on ``ClaudeResult.tier``
    and named in gateway failure messages. ``remote``/``base_url``/``context``/
    ``provider`` are explicit remote-mode overrides, all off by default.

    ``max_turns``/``max_budget_usd`` cap the CLI run (see :func:`build_args`); a call the
    HTTP API answers is one request and ignores them.

    Raises :class:`UsageLimitError`, :class:`NotLoggedInError` or
    :class:`ClaudeCliError` — all ``RuntimeError`` subclasses (a missing binary or
    ``cwd`` too). Bad kwargs raise ``ValueError`` before any route is tried.
    """
    argv = partial(
        build_args,
        model=model,
        effort=effort,
        output_format=output_format,
        tools=tools,
        allowed_tools=allowed_tools,
        slash_commands=slash_commands,
        setting_sources=setting_sources,
        permission_mode=permission_mode,
        tier=tier,
        remote=remote,
        base_url=base_url,
        context=context,
        provider=provider,
        profile=profile,
        direct=direct,
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
    )
    argv(mcp_config="")  # validate before HTTP, or a bad kwarg fails only on fallback days
    if direct:
        _check_direct_backend(backend)
    started = time.monotonic()  # the HTTP attempt and the CLI share one timeout
    if (
        not direct
        and (
            res := _http_first(
                prompt,
                backend,
                model,
                timeout,
                tools,
                allowed_tools,
                output_format,
                slash_commands,
                cwd,
                (remote, base_url, context, provider),
                tier=tier,
                effort=effort,
            )
        )
        is not None
    ):
        return res
    log.info(
        "claude call: model=%s effort=%s prompt=%d chars tools=%r cwd=%s tier=%s%s",
        model,
        effort,
        len(prompt),
        tools,
        cwd or "(temp)",
        tier,
        " direct" if direct else "",
    )
    budget = _cli_budget(timeout, started)
    with tempfile.TemporaryDirectory(prefix="claude-cli-") as work:
        args = argv(mcp_config=_write_empty_mcp(work))
        # Popen, not subprocess.run: run's timeout kills only the direct child, which
        # orphans the real `claude` under `omniroute run` (see _kill_tree).
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd) if cwd else work,
                text=True,
                start_new_session=True,
                env=_child_env(direct),
            )
        except OSError as exc:
            raise _spawn_failed(args, exc) from exc
        try:
            stdout, stderr = proc.communicate(prompt, timeout=budget)
        except subprocess.TimeoutExpired as exc:
            _kill_tree(proc)
            proc.communicate()
            raise ClaudeCliError(f"claude timed out after {timeout}s") from exc
        except BaseException:
            _kill_tree(proc)
            proc.wait()
            raise
    return _finish(
        proc.returncode,
        stdout or "",
        stderr or "",
        output_format=output_format,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        tier=tier,
        via_gateway=not direct,
    )


def stream_claude(
    prompt: str,
    on_event: Callable[[dict], None],
    *,
    model: str = "sonnet",
    effort: str | None = "medium",
    timeout: int = 300,
    tools: str = "",
    allowed_tools: str | None = None,
    cwd: str | Path | None = None,
    slash_commands: bool = False,
    setting_sources: str = "user",
    permission_mode: str | None = None,
    tier: str | None = None,
    remote: str | None = None,
    base_url: str | None = None,
    context: str | None = None,
    provider: str | None = None,
    profile: str | None = None,
    backend: str = "auto",
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
) -> ClaudeResult:
    """:func:`run_claude`, but ``on_event`` sees each stream-json event as it arrives.

    Same flags, same errors, same :class:`ClaudeResult`. The format is forced to
    ``stream-json`` — that is the only shape the CLI emits incrementally. A long agentic
    run (tool calls, file writes) reports progress instead of looking wedged for minutes.

    ``backend`` as in :func:`run_claude`: a tool-less call goes to the OmniRoute HTTP API
    first, and then ``on_event`` sees no events at all (the answer arrives whole).
    """
    argv = partial(
        build_args,
        model=model,
        effort=effort,
        output_format="stream-json",
        tools=tools,
        allowed_tools=allowed_tools,
        slash_commands=slash_commands,
        setting_sources=setting_sources,
        permission_mode=permission_mode,
        tier=tier,
        remote=remote,
        base_url=base_url,
        context=context,
        provider=provider,
        profile=profile,
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
    )
    argv(mcp_config="")  # validate before HTTP, or a bad kwarg fails only on fallback days
    started = time.monotonic()  # the HTTP attempt and the CLI share one timeout
    if (
        res := _http_first(
            prompt,
            backend,
            model,
            timeout,
            tools,
            allowed_tools,
            "json",
            slash_commands,
            cwd,
            (remote, base_url, context, provider),
            tier=tier,
            effort=effort,
        )
    ) is not None:
        return res
    log.info(
        "claude stream: model=%s effort=%s prompt=%d chars tools=%r cwd=%s tier=%s",
        model,
        effort,
        len(prompt),
        tools,
        cwd or "(temp)",
        tier,
    )
    budget = _cli_budget(timeout, started)
    deadline = started + timeout
    lines: list[str] = []
    with tempfile.TemporaryDirectory(prefix="claude-cli-") as work:
        args = argv(mcp_config=_write_empty_mcp(work))
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=str(cwd) if cwd else work,
                start_new_session=True,
                env=_child_env(),
            )
        except OSError as exc:
            raise _spawn_failed(args, exc) from exc
        # The per-line deadline check alone never fires on a child that prints nothing.
        timed_out = threading.Event()

        def _expire() -> None:
            timed_out.set()
            _kill_tree(proc)

        watchdog = threading.Timer(budget, _expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            stderr = _pump(proc, prompt, on_event, lines, deadline=deadline, timeout=timeout)
        except BaseException as exc:  # timeout, a raising callback, Ctrl-C — never leave it running
            _kill_tree(proc)
            proc.wait()
            if timed_out.is_set() and not isinstance(exc, ClaudeCliError):
                raise ClaudeCliError(f"claude timed out after {timeout}s") from exc
            raise
        finally:
            watchdog.cancel()
        if timed_out.is_set():
            raise ClaudeCliError(f"claude timed out after {timeout}s")
    return _finish(
        proc.returncode,
        "".join(lines),
        stderr,
        output_format="stream-json",
        elapsed_ms=int((time.monotonic() - started) * 1000),
        tier=tier,
    )


def _pump(
    proc: subprocess.Popen,
    prompt: str,
    on_event: Callable[[dict], None],
    lines: list[str],
    *,
    deadline: float,
    timeout: int,
) -> str:
    """Feed the prompt in, report every event out, collect the raw lines. Returns stderr.

    All three pipes exist: the caller opened the process with ``stdin/stdout/stderr=PIPE``.
    """
    # Drain stderr concurrently: read after stdout, a child that fills the stderr pipe
    # first blocks forever while we block on its stdout.
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    assert stdin and stdout and stderr  # narrows Optional for the type checker
    err: list[str] = []
    drain = threading.Thread(target=lambda: err.append(stderr.read()), daemon=True)
    drain.start()
    try:
        stdin.write(prompt)
        stdin.close()
    except BrokenPipeError:
        pass  # the child exited without reading; its own output says why
    for line in stdout:
        lines.append(line)
        if time.monotonic() > deadline:
            raise ClaudeCliError(f"claude timed out after {timeout}s")
        event = _as_event(line)
        if event is not None:
            on_event(event)
    proc.wait()  # bounded by the caller's watchdog, which kills at the deadline
    drain.join()
    return "".join(err)


def _as_event(line: str) -> dict | None:
    """One stream-json line as a dict, or None for the stream's non-JSON noise."""
    line = line.strip()
    if not line:
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


async def arun_claude(
    prompt: str,
    *,
    model: str = "sonnet",
    effort: str | None = "medium",
    timeout: int = 300,
    tools: str = "",
    allowed_tools: str | None = None,
    output_format: str = "json",
    cwd: str | Path | None = None,
    slash_commands: bool = False,
    setting_sources: str = "user",
    permission_mode: str | None = None,
    tier: str | None = None,
    remote: str | None = None,
    base_url: str | None = None,
    context: str | None = None,
    provider: str | None = None,
    profile: str | None = None,
    backend: str = "auto",
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
) -> ClaudeResult:
    """:func:`run_claude` on asyncio — same flags, same errors."""
    argv = partial(
        build_args,
        model=model,
        effort=effort,
        output_format=output_format,
        tools=tools,
        allowed_tools=allowed_tools,
        slash_commands=slash_commands,
        setting_sources=setting_sources,
        permission_mode=permission_mode,
        tier=tier,
        remote=remote,
        base_url=base_url,
        context=context,
        provider=provider,
        profile=profile,
        max_turns=max_turns,
        max_budget_usd=max_budget_usd,
    )
    argv(mcp_config="")  # validate before HTTP, or a bad kwarg fails only on fallback days
    started = time.monotonic()  # the HTTP attempt and the CLI share one timeout
    if (
        res := await asyncio.to_thread(
            _http_first,
            prompt,
            backend,
            model,
            timeout,
            tools,
            allowed_tools,
            output_format,
            slash_commands,
            cwd,
            (remote, base_url, context, provider),
            tier=tier,
            effort=effort,
        )
    ) is not None:
        return res
    log.info(
        "claude call (async): model=%s effort=%s prompt=%d chars tools=%r cwd=%s tier=%s",
        model,
        effort,
        len(prompt),
        tools,
        cwd or "(temp)",
        tier,
    )
    budget = _cli_budget(timeout, started)
    with tempfile.TemporaryDirectory(prefix="claude-cli-") as work:
        args = argv(mcp_config=_write_empty_mcp(work))
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd) if cwd else work,
                start_new_session=True,
                env=_child_env(),
            )
        except OSError as exc:
            raise _spawn_failed(args, exc) from exc
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(prompt.encode("utf-8")), timeout=budget
            )
        except TimeoutError as exc:
            _kill_tree(proc)
            await proc.wait()
            raise ClaudeCliError(f"claude timed out after {timeout}s") from exc
        except BaseException:  # task cancelled, Ctrl-C — never leave it running
            if proc.returncode is None:
                _kill_tree(proc)
                await asyncio.shield(proc.wait())
            raise
    return _finish(
        proc.returncode,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
        output_format=output_format,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        tier=tier,
    )


def ping(model: str = "haiku", timeout: float = 90) -> tuple[bool, str]:
    """Real end-to-end check through OmniRoute — never raises.

    For "doctor"-style startup checks that want proof the whole path works
    (omniroute reachable, a model answers) instead of :func:`claude_available`'s
    PATH-only check. The default ``haiku`` goes to the ``free-stack`` combo, which has no
    Claude-subscription target, so a pass does not prove the subscription works; use
    ``model="opus"`` for that (it spends quota).

    Returns ``(True, "pong via omniroute, <n>s")`` on success, or
    ``(False, <cleaned error, ≤200 chars>)`` on any exception or timeout.
    """
    started = time.monotonic()
    try:
        run_claude(
            "reply with the single word pong",
            model=model,
            timeout=int(timeout),
            backend="cli",
        )
    except Exception as exc:  # noqa: BLE001 - a doctor check must never raise
        return False, clean_cli_text(str(exc))[:200]
    elapsed = time.monotonic() - started
    return True, f"pong via omniroute, {elapsed:.1f}s"


@runtime_checkable
class LLMProvider(Protocol):
    """One-method LLM seam: send a prompt, get the model's text answer back.

    ``@runtime_checkable`` so callers can assert a backend satisfies it
    structurally; a future local-model provider implements the same signature.
    """

    def ask(self, prompt: str, *, model: str | None = None) -> str: ...


class ClaudeCliProvider:
    """:class:`LLMProvider` over ``claude -p`` — text in, ``.result`` text out.

    ``DEFAULT_MODEL``/``DEFAULT_TIMEOUT`` are class attributes so a consumer pins
    its own defaults by subclassing one line each (no ``__init__`` override).
    """

    DEFAULT_MODEL = "sonnet"
    DEFAULT_TIMEOUT = 300

    def __init__(self, *, model: str | None = None, timeout: int | None = None, **kwargs) -> None:
        self.model = model or self.DEFAULT_MODEL
        self.kwargs: dict[str, Any] = {"timeout": timeout or self.DEFAULT_TIMEOUT, **kwargs}

    def ask(self, prompt: str, *, model: str | None = None) -> str:
        return run_claude(prompt, model=model or self.model, **self.kwargs).text
