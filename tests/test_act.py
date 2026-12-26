"""Tests for ACT phase.

All tests use a mock Anthropic client — no real LLM calls, no anthropic
package required to run the suite.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from anthropic import AnthropicError

from ai_steward.config import AiStewardConfig, ModelAssignment
from ai_steward.pipeline import Finding
from ai_steward.pipeline.act import act
from conftest import write_grant

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_V1_MODELS = ModelAssignment(
    analyze="claude-haiku-4-5",
    propose="claude-haiku-4-5",
    act="claude-haiku-4-5",
    verify="claude-haiku-4-5",
    judge="claude-haiku-4-5",
)


def _make_config(tmp_path: Path) -> AiStewardConfig:
    write_grant(tmp_path)
    return AiStewardConfig(repo=tmp_path, models=_V1_MODELS)


def _make_finding(file: str = "utils.py") -> Finding:
    return Finding(
        file=file,
        description="Remove unused import os",
        proposed_change="import sys\n\nx = 1\n",
        rationale="os is not referenced",
        risk="low",
    )


def _mock_client(response_text: str, input_tokens: int = 0, output_tokens: int = 0) -> MagicMock:
    """Mock Anthropic client that returns a fixed text response."""
    block = MagicMock()
    block.text = response_text
    message = MagicMock()
    message.content = [block]
    message.usage.input_tokens = input_tokens
    message.usage.output_tokens = output_tokens
    client = MagicMock()
    client.messages.create.return_value = message
    return client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_act_writes_content_and_returns_true(tmp_path: Path) -> None:
    (tmp_path / "utils.py").write_text("import os\nimport sys\n\nx = 1\n")
    config = _make_config(tmp_path)
    new_content = "import sys\n\nx = 1\n"
    client = _mock_client(new_content)

    ok, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is True
    assert (tmp_path / "utils.py").read_text(encoding="utf-8") == new_content


def test_act_returns_original_size_bytes(tmp_path: Path) -> None:
    # Write bytes explicitly to avoid Windows CRLF expansion changing the size.
    original = b"import os\nimport sys\n\nx = 1\n"
    (tmp_path / "utils.py").write_bytes(original)
    config = _make_config(tmp_path)
    client = _mock_client("import sys\n\nx = 1\n")

    _, _, original_size, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert original_size == len(original)


def test_act_strips_markdown_fences(tmp_path: Path) -> None:
    (tmp_path / "utils.py").write_text("import os\nx = 1\n")
    config = _make_config(tmp_path)
    client = _mock_client("```python\nimport sys\nx = 1\n```")

    ok, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is True
    written = (tmp_path / "utils.py").read_text(encoding="utf-8")
    assert "```" not in written
    assert "import sys" in written


def test_act_returns_false_if_file_missing(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    finding = _make_finding(file="no_such_file.py")
    client = _mock_client("x = 1\n")

    ok, reason, size, *_ = act(tmp_path, config, finding, client=client)

    assert ok is False
    assert "not found" in reason
    assert size == 0


def test_act_returns_false_on_empty_response(tmp_path: Path) -> None:
    original = "x = 1\n"
    (tmp_path / "utils.py").write_text(original)
    config = _make_config(tmp_path)
    client = _mock_client("   ")

    ok, reason, size, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is False
    assert "empty" in reason
    assert size == 0
    assert (tmp_path / "utils.py").read_text(encoding="utf-8") == original


def test_act_returns_false_on_llm_exception(tmp_path: Path) -> None:
    original = "x = 1\n"
    (tmp_path / "utils.py").write_text(original)
    config = _make_config(tmp_path)
    client = MagicMock()
    client.messages.create.side_effect = AnthropicError("connection refused")

    ok, reason, size, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is False
    assert "LLM call failed" in reason
    assert size == 0
    assert (tmp_path / "utils.py").read_text(encoding="utf-8") == original


def test_act_returns_false_for_non_utf8_file(tmp_path: Path) -> None:
    (tmp_path / "data.bin").write_bytes(b"\xff\xfe\x00binary_data")
    config = _make_config(tmp_path)
    finding = _make_finding(file="data.bin")
    client = _mock_client("new content\n")

    ok, reason, size, *_ = act(tmp_path, config, finding, client=client)

    assert ok is False
    assert "UTF-8" in reason
    assert size == 0


# ---------------------------------------------------------------------------
# The write boundary: the grant is re-read just before the file changes
# ---------------------------------------------------------------------------


def test_act_refuses_a_file_outside_the_grant(tmp_path: Path) -> None:
    original = "import os\nimport sys\n\nx = 1\n"
    (tmp_path / "utils.py").write_text(original)
    config = _make_config(tmp_path)
    write_grant(tmp_path, allowed='["src/**"]')

    ok, reason, *_ = act(tmp_path, config, _make_finding(), client=_mock_client("x = 2\n"))

    assert ok is False
    assert "outside" in reason
    assert (tmp_path / "utils.py").read_text() == original


def test_act_honors_revocation_made_while_the_model_works(tmp_path: Path) -> None:
    original = "import os\nimport sys\n\nx = 1\n"
    (tmp_path / "utils.py").write_text(original)
    config = _make_config(tmp_path)
    client = _mock_client("x = 2\n")
    reply = client.messages.create.return_value

    def revoke_then_reply(**_kwargs: object) -> MagicMock:
        write_grant(tmp_path, extra="revoked: true\n")
        return reply

    client.messages.create.side_effect = revoke_then_reply

    ok, reason, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is False
    assert "revoked" in reason
    assert (tmp_path / "utils.py").read_text() == original


def test_act_refuses_the_write_when_the_grant_expires_during_the_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    import ai_steward.grant as grant_module

    original = "import os\nimport sys\n\nx = 1\n"
    (tmp_path / "utils.py").write_text(original)
    config = _make_config(tmp_path)
    client = _mock_client("x = 2\n")
    reply = client.messages.create.return_value

    def time_passes(**_kwargs: object) -> MagicMock:
        monkeypatch.setattr(grant_module, "_clock", lambda: datetime(3000, 1, 1, tzinfo=timezone.utc))
        return reply

    client.messages.create.side_effect = time_passes

    ok, reason, *_ = act(tmp_path, config, _make_finding(), client=client)

    assert ok is False
    assert "expired" in reason
    assert (tmp_path / "utils.py").read_text() == original


def test_act_refuses_out_of_grant_and_untracked_file_before_llm_call(tmp_path: Path) -> None:
    import subprocess
    from ai_steward.pipeline._types import Finding

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "untracked.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "blocked.py").write_text("y = 1\n", encoding="utf-8")
    config = _make_config(tmp_path)
    client = _mock_client("should not be called\n")

    # 1. Out-of-grant target is refused BEFORE calling the LLM.
    out_finding = Finding(
        file=".ai-steward.yaml",
        description="touch config",
        proposed_change="edit",
        rationale="test",
        risk="low",
    )
    (tmp_path / ".ai-steward.yaml").write_text("a: 1\n", encoding="utf-8")
    ok, reason, _, in_tok, out_tok = act(tmp_path, config, out_finding, client=client)
    assert ok is False
    assert "outside it" in reason
    assert in_tok == 0 and out_tok == 0
    client.messages.create.assert_not_called()

    # 2. Untracked file in a git repo is refused BEFORE calling the LLM.
    untracked_finding = Finding(
        file="untracked.py",
        description="edit untracked",
        proposed_change="edit",
        rationale="test",
        risk="low",
    )
    ok2, reason2, _, in_tok2, out_tok2 = act(tmp_path, config, untracked_finding, client=client)
    assert ok2 is False
    assert "not tracked by git" in reason2
    assert in_tok2 == 0 and out_tok2 == 0
    client.messages.create.assert_not_called()

    # 3. Tracked file with uncommitted edits is refused BEFORE calling the LLM.
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    (tmp_path / "dirty.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "dirty.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add dirty"], cwd=tmp_path, check=True)
    (tmp_path / "dirty.py").write_text("x = 2\n", encoding="utf-8")
    dirty_finding = Finding(
        file="dirty.py",
        description="edit dirty",
        proposed_change="edit",
        rationale="test",
        risk="low",
    )
    ok3, reason3, _, in_tok3, out_tok3 = act(tmp_path, config, dirty_finding, client=client)
    assert ok3 is False
    assert "uncommitted changes" in reason3
    assert in_tok3 == 0 and out_tok3 == 0
    client.messages.create.assert_not_called()
