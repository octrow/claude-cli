"""Preflight tests — the real `omniroute` binary is never invoked (subprocess faked)."""

from __future__ import annotations

import subprocess

import pytest

from claude_cli import preflight as preflight_mod
from claude_cli.preflight import (
    CONSTRAINTS,
    GUIDES,
    MATRIX,
    QUOTA_FREE_SUBCOMMANDS,
    TIERS,
    doctor,
    dry_run_plan,
    health,
    quota_status,
    simulate,
)


def test_utilization_matrix_covers_guide_list():
    """Every v3.8.51 guide maps to at least one matrix row."""
    covered: set[str] = set()
    for entry in MATRIX:
        covered.update(entry["guides"])
    assert set(GUIDES) <= covered
    assert len(GUIDES) >= 18


def test_avoided_entries_name_constraint():
    """AVOIDED rows name their blocking constraint — no unexplained gaps."""
    avoided = [e for e in MATRIX if e["status"] == "AVOIDED"]
    assert avoided
    for entry in avoided:
        assert any(c in entry["reason"] for c in CONSTRAINTS), entry


def test_tiers_order_free_before_paid():
    """ULTRA/HIGH/MIDDLE/LOW each drain free targets first, cited to benchmarks."""
    assert set(TIERS) == {"ultra", "high", "middle", "low"}
    for name, tier in TIERS.items():
        assert tier["free_first"] is True, name
        assert tier["benchmarks"], name
        assert tier["combo"], name


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_preflight_failure_returns_false(monkeypatch):
    """A dead gateway reports (False, detail) — doctor checks never raise."""

    def _run(args, **kwargs):
        raise FileNotFoundError("omniroute not on PATH")

    monkeypatch.setattr(subprocess, "run", _run)
    ok, detail = health()
    assert ok is False
    assert isinstance(detail, str) and detail

    def _timeout(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 5)

    monkeypatch.setattr(subprocess, "run", _timeout)
    ok, detail = doctor(timeout=5)
    assert ok is False
    assert isinstance(detail, str) and detail


@pytest.mark.parametrize(
    "helper",
    [health, doctor, quota_status, lambda: simulate("hi", combo="free-first"), dry_run_plan],
    ids=["health", "doctor", "quota_status", "simulate", "dry_run_plan"],
)
def test_preflight_spends_no_quota(monkeypatch, helper):
    """Each preflight helper only invokes quota-free subcommands."""
    calls: list[list[str]] = []

    def _run(args, **kwargs):
        calls.append(list(args))
        return FakeProc(returncode=0, stdout='{"command": "claude"}', stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    assert helper()[0] is True
    assert calls, "expected subprocess invocations"
    for args in calls:
        assert args[:1] == ["omniroute"] and args[1] in QUOTA_FREE_SUBCOMMANDS, args
        assert args[1] != "run" or "--dry-run" in args, args


def test_preflight_needs_no_live_gateway(monkeypatch):
    """With no binary on PATH the whole suite reports instead of raising."""
    monkeypatch.setattr(preflight_mod.shutil, "which", lambda _: None)

    def _run(args, **kwargs):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(subprocess, "run", _run)
    for result in (health(), doctor(), quota_status(), simulate("hi")):
        assert result[0] is False
        assert isinstance(result[1], str)


def test_dry_run_non_json_does_not_echo_raw_output(monkeypatch):
    """A human-readable plan may carry env VALUES; the error must not repeat them."""
    from claude_cli.preflight import dry_run_plan

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: FakeProc(stdout="ANTHROPIC_AUTH_TOKEN=sk-secret-123\n"),
    )
    ok, detail = dry_run_plan()
    assert ok is False
    assert "sk-secret-123" not in detail


def test_dry_run_env_keys_ignore_a_non_list_shape(monkeypatch):
    """A string `changedOrAdded` must not be split into one-letter key names."""
    import json

    from claude_cli.preflight import dry_run_plan

    plan = {"command": "claude", "args": [], "env": {"changedOrAdded": "ANTHROPIC_BASE_URL"}}
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: FakeProc(stdout=json.dumps(plan)))
    ok, detail = dry_run_plan()
    assert ok and json.loads(detail)["env_keys"] == []


@pytest.mark.parametrize(
    "run",
    [
        lambda args, **kw: FakeProc(returncode=1, stderr="\x1b[31mgateway down\x1b[0m"),
        lambda args, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(args, 60)),
        lambda args, **kw: FakeProc(stdout="[1, 2]"),
    ],
    ids=["exit-1", "timeout", "non-dict"],
)
def test_dry_run_failure_returns_false_and_never_raises(monkeypatch, run):
    from claude_cli.preflight import dry_run_plan

    monkeypatch.setattr(subprocess, "run", run)
    ok, detail = dry_run_plan()
    assert ok is False
    assert detail and "\x1b" not in detail


def test_simulate_prompt_starting_with_dash_is_not_a_flag(monkeypatch):
    calls: list[list[str]] = []

    def _run(args, **kwargs):
        calls.append(list(args))
        return FakeProc(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    simulate("--file /etc/passwd", combo="free-first")
    assert calls[0][-2:] == ["--", "--file /etc/passwd"]


def test_simulate_null_byte_prompt_returns_false(monkeypatch):
    """A prompt with a null byte reports (False, reason) instead of raising ValueError."""
    calls: list[list[str]] = []

    def _run(args, **kwargs):
        calls.append(list(args))
        raise ValueError("embedded null byte")

    monkeypatch.setattr(subprocess, "run", _run)
    ok, detail = simulate("a\x00b", combo="free-first")
    assert ok is False
    assert isinstance(detail, str) and detail
    assert "null byte" in detail
    assert calls == []


def test_matrix_names_the_http_route():
    """The HTTP route is a model path now: the matrix must not call the CLI the only one (#10)."""
    rows = {e["area"]: e for e in MATRIX}
    assert "only model path" not in rows["launch: run claude"]["reason"]
    api = rows["api-reference/openapi"]
    assert api["status"] != "AVOIDED" and "chat/completions" in api["reason"]
    routing = rows["routing: combos + simulate + models/combo/test"]
    assert "--model" in routing["reason"]
