"""Tests for agent-evidence-proxy integration.

All tests run without a live harness proxy — testing the integration
contract, not the proxy itself.
"""

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ai_steward.config import HarnessConfig
from ai_steward.harness import (
    BudgetExceeded,
    anthropic_base_url,
    anthropic_client,
    harness_session,
    is_reachable,
    spend_guard,
)


def test_is_reachable_returns_false_when_nothing_listening() -> None:
    # Port 19999 is almost certainly unused; connection must fail cleanly.
    config = HarnessConfig(endpoint="http://127.0.0.1:19999")
    assert is_reachable(config) is False


def test_anthropic_base_url_returns_endpoint() -> None:
    config = HarnessConfig(endpoint="http://localhost:8474")
    assert anthropic_base_url(config) == "http://localhost:8474"


def test_anthropic_base_url_strips_trailing_slash() -> None:
    # HarnessConfig validator strips the slash; base_url must be clean.
    config = HarnessConfig(endpoint="http://localhost:8474/")
    assert anthropic_base_url(config) == "http://localhost:8474"


def test_anthropic_client_raises_outside_harness_session() -> None:
    """anthropic_client() MUST raise if called outside a harness_session() context.

    This is the explicit boundary enforcement: all LLM API calls must be
    harness-captured, no exceptions. The guard fires before any network
    activity — the error is immediate, not after a failed API call.
    """
    os.environ.pop("HARNESS_SESSION_ID", None)
    config = HarnessConfig()
    with pytest.raises(RuntimeError, match="outside a harness_session"):
        anthropic_client(config)


def test_anthropic_client_does_not_raise_inside_harness_session(tmp_path: Path) -> None:
    """anthropic_client() must not raise when HARNESS_SESSION_ID is set."""
    config = HarnessConfig()
    with spend_guard(lambda: 1.0), harness_session(tmp_path, config):
        # We only assert no RuntimeError is raised — not that a live client works.
        try:
            anthropic_client(config)
        except RuntimeError as exc:
            raise AssertionError(f"anthropic_client raised inside harness_session: {exc}") from exc
        except Exception:
            pass  # ImportError, network error, etc — not a boundary violation


def test_harness_session_sets_harness_session_id(tmp_path: Path) -> None:
    config = HarnessConfig()
    os.environ.pop("HARNESS_SESSION_ID", None)
    with harness_session(tmp_path, config) as result:
        sid = os.environ.get("HARNESS_SESSION_ID")
        assert sid is not None, "HARNESS_SESSION_ID must be set during context"
        assert len(sid) == 26, "run_id must be a 26-char ULID"
        assert sid == result["run_id"], "env var and result run_id must match"
    assert "HARNESS_SESSION_ID" not in os.environ


def test_harness_session_restores_session_id_on_exit(tmp_path: Path) -> None:
    config = HarnessConfig()
    os.environ["HARNESS_SESSION_ID"] = "PREVIOUSSESSIONIDFORTEST00"
    with harness_session(tmp_path, config):
        assert os.environ["HARNESS_SESSION_ID"] != "PREVIOUSSESSIONIDFORTEST00"
    assert os.environ["HARNESS_SESSION_ID"] == "PREVIOUSSESSIONIDFORTEST00"
    del os.environ["HARNESS_SESSION_ID"]


def test_harness_session_restores_on_exception(tmp_path: Path) -> None:
    config = HarnessConfig()
    os.environ.pop("HARNESS_SESSION_ID", None)
    with pytest.raises(RuntimeError):
        with harness_session(tmp_path, config):
            raise RuntimeError("pipeline failed")
    assert "HARNESS_SESSION_ID" not in os.environ


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


def test_harness_session_discovers_new_session(tmp_path: Path) -> None:
    """All .jsonl files created during the context are returned in session_paths."""
    config = HarnessConfig()
    session_id = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    with harness_session(tmp_path, config) as result:
        evidence_dir = tmp_path / ".acm" / "evidence"
        evidence_dir.mkdir(parents=True)
        (evidence_dir / f"{session_id}.jsonl").write_bytes(b'{"v":1}\n')
    assert result["session_paths"] == [f".acm/evidence/{session_id}.jsonl"]


def test_harness_session_captures_all_when_multiple_created(tmp_path: Path) -> None:
    """All new session files are captured in chronological (ULID sort) order."""
    config = HarnessConfig()
    earlier = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    later   = "01BX5ZZKBKACTAV9WEVGEMMVS0"
    with harness_session(tmp_path, config) as result:
        evidence = tmp_path / ".acm" / "evidence"
        evidence.mkdir(parents=True)
        (evidence / f"{earlier}.jsonl").write_bytes(b'{"v":1}\n')
        (evidence / f"{later}.jsonl").write_bytes(b'{"v":1}\n')
    assert result["session_paths"] == [
        f".acm/evidence/{earlier}.jsonl",
        f".acm/evidence/{later}.jsonl",
    ]


def test_harness_session_returns_empty_list_when_no_session_created(tmp_path: Path) -> None:
    """session_paths is an empty list when no new .jsonl files appear."""
    config = HarnessConfig()
    with harness_session(tmp_path, config) as result:
        pass  # harness not running — no session directory created
    assert result["session_paths"] == []


# ---------------------------------------------------------------------------
# X-Harness-Session grouping — one iteration = one file
#
# The proxy routes all calls that share an X-Harness-Session header value to
# the same <evidence>/<sid>.jsonl file.  ai-steward's side of the contract: every
# anthropic_client() call within one harness_session() context must send the
# context's run_id as X-Harness-Session.  The capture location itself is the
# proxy's configuration; the client sends no root or upstream header.
# ---------------------------------------------------------------------------


def test_anthropic_client_sends_run_id_as_x_harness_session(tmp_path: Path) -> None:
    """anthropic_client() must send X-Harness-Session equal to the context run_id."""
    config = HarnessConfig()
    with patch("anthropic.Anthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        with spend_guard(lambda: 1.0), harness_session(tmp_path, config) as ctx:
            run_id = ctx["run_id"]
            anthropic_client(config)

    http_client = mock_cls.call_args.kwargs["http_client"]
    assert http_client.headers.get("x-harness-session") == run_id
    assert http_client.headers.get("x-harness-root") is None
    assert http_client.headers.get("x-harness-upstream") is None


def test_all_lm_calls_in_one_iteration_share_x_harness_session(tmp_path: Path) -> None:
    """All anthropic_client() calls within one harness_session() send the same
    X-Harness-Session — the client precondition for one iteration = one file.

    SCAN, IMPLEMENT, and REFLECT each call anthropic_client().  They must all
    send the same grouping token so the proxy can route them into one file.
    """
    config = HarnessConfig()
    with patch("anthropic.Anthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        with spend_guard(lambda: 1.0), harness_session(tmp_path, config) as ctx:
            run_id = ctx["run_id"]
            anthropic_client(config)  # SCAN
            anthropic_client(config)  # IMPLEMENT
            anthropic_client(config)  # REFLECT

    assert mock_cls.call_count == 3
    session_ids = [
        call.kwargs["http_client"].headers.get("x-harness-session")
        for call in mock_cls.call_args_list
    ]
    assert session_ids == [run_id, run_id, run_id], (
        f"All LLM calls in one iteration must share X-Harness-Session={run_id!r}. "
        f"Got: {session_ids!r}"
    )


def test_one_session_file_per_iteration_when_proxy_groups_by_run_id(tmp_path: Path) -> None:
    """When the proxy honours X-Harness-Session, one harness_session() = one .jsonl file.

    The proxy writes all calls sharing the same X-Harness-Session to
    <evidence>/<run_id>.jsonl.  harness_session() must report exactly one
    session_path for the iteration, not one per LLM call.

    All entries in that file share the same sid (SPEC §8.2: one file per session).
    """
    config = HarnessConfig()
    with harness_session(tmp_path, config) as ctx:
        run_id = ctx["run_id"]
        evidence_dir = tmp_path / ".acm" / "evidence"
        evidence_dir.mkdir(parents=True)
        # Simulate proxy grouping all 3 calls (SCAN+IMPLEMENT+REFLECT) into one file.
        entries = [{"sid": run_id, "seq": i, "v": 1} for i in range(3)]
        (evidence_dir / f"{run_id}.jsonl").write_text(
            "\n".join(json.dumps(e) for e in entries) + "\n",
            encoding="utf-8",
        )

    assert len(ctx["session_paths"]) == 1, (
        f"One iteration must produce exactly one session file. "
        f"Got {len(ctx['session_paths'])}: {ctx['session_paths']!r}"
    )
    assert ctx["session_paths"][0] == f".acm/evidence/{run_id}.jsonl"

    # All entries in the file share the same sid — SPEC §8.2 conformance.
    lines = (tmp_path / ".acm" / "evidence" / f"{run_id}.jsonl").read_text("utf-8").splitlines()
    unique_sids = {json.loads(l)["sid"] for l in lines if l.strip()}
    assert unique_sids == {run_id}, (
        f"Session file must contain only entries with sid={run_id!r}. Found: {unique_sids!r}"
    )


# ---------------------------------------------------------------------------
# Spend guard: spending is checked before every model call
# ---------------------------------------------------------------------------


def _raw_client(input_tokens: int = 1000, output_tokens: int = 100) -> MagicMock:
    """A mock SDK client; anthropic_client() puts the real spend guard around it."""
    raw = MagicMock()
    raw.messages.create.return_value.usage.input_tokens = input_tokens
    raw.messages.create.return_value.usage.output_tokens = output_tokens
    raw.messages.create.return_value.usage.cache_creation_input_tokens = 0
    raw.messages.create.return_value.usage.cache_read_input_tokens = 0
    return raw


def test_anthropic_client_requires_a_spend_guard(tmp_path: Path) -> None:
    config = HarnessConfig()
    with harness_session(tmp_path, config):
        with pytest.raises(RuntimeError, match="spend_guard"):
            anthropic_client(config)


def test_spend_guard_refuses_a_call_that_could_pass_the_limit_and_charges_actual_use(tmp_path: Path) -> None:
    """Checked before the call, against the worst case; charged after, from usage."""
    config = HarnessConfig()
    raw = _raw_client()
    inner = raw.messages.create  # the real call, which the guard wraps
    limit: list[float | None] = [1.0]
    with patch("anthropic.Anthropic", return_value=raw):
        with spend_guard(lambda: limit[0]) as guard, harness_session(tmp_path, config):
            client = anthropic_client(config)
            kwargs = {"model": "claude-haiku-4-5", "max_tokens": 1000, "system": "s",
                      "messages": [{"role": "user", "content": "hi"}]}
            client.messages.create(**kwargs)
            assert inner.call_count == 1
            # 1000 in at $1/M + 100 out at $5/M
            assert abs(guard.spent - (1000 * 1.00 + 100 * 5.00) / 1_000_000) < 1e-12

            limit[0] = guard.spent + 0.001  # narrowed: the next call's worst case no longer fits
            with pytest.raises(BudgetExceeded):
                client.messages.create(**kwargs)
            assert inner.call_count == 1  # refused before the call

            limit[0] = None  # grant revoked
            with pytest.raises(BudgetExceeded, match="no current grant"):
                client.messages.create(**{**kwargs, "max_tokens": 1})
            assert inner.call_count == 1


def test_spend_guard_prices_unknown_models_at_the_dearest_tier() -> None:
    from ai_steward.harness import SpendGuard

    guard = SpendGuard(lambda: 1.0)
    cheap = guard.admit("claude-haiku-4-5", 1000, 0)
    unknown = guard.admit("some-new-model", 1000, 0)
    assert unknown > cheap


def test_a_failed_call_is_charged_its_worst_case_and_the_client_does_not_retry(tmp_path: Path) -> None:
    """A call that raises may still have been billed; SDK retries would bypass the guard."""
    config = HarnessConfig()
    raw = _raw_client()
    raw.messages.create.side_effect = TimeoutError("upstream timed out")
    with patch("anthropic.Anthropic", return_value=raw) as mock_cls:
        with spend_guard(lambda: 1.0) as guard, harness_session(tmp_path, config):
            client = anthropic_client(config)
            with pytest.raises(TimeoutError):
                client.messages.create(model="claude-haiku-4-5", max_tokens=100, messages=[])
            assert guard.spent > 0
    assert mock_cls.call_args.kwargs["max_retries"] == 0
