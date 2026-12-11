"""The shared example-file secret check: exact exemption, everything else still detected."""

import pytest
from support.env_secrets import NON_SECRET_NAMES, has_credential_url, secret_field_names


def test_the_output_token_limit_is_the_only_exemption() -> None:
    assert {"RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS"} == NON_SECRET_NAMES
    assert secret_field_names("RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS=4096\n") == []


@pytest.mark.parametrize(
    "line",
    [
        "RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS_EXTRA=4096",  # similar names are not exempt
        "XRUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS=4096",
        "run_agentic_llm_max_output_tokens=4096",  # exemption is case-sensitive
        "OPENAI_API_KEY=value",
        "ANTHROPIC_API_KEY=value",
        "GH_TOKEN=value",
        "MY_TOKEN_VALUE=value",
        "RUN_AGENTIC_DATABASE_PASSWORD=value",
        "A_SECRET=value",
    ],
)
def test_populated_secret_fields_are_still_detected(line: str) -> None:
    assert secret_field_names(line)


def test_empty_placeholders_are_allowed() -> None:
    assert secret_field_names("OPENAI_API_KEY=\nRUN_AGENTIC_DATABASE_PASSWORD=   \n") == []


def test_a_mixed_file_reports_only_names() -> None:
    text = "RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS=4096\nOPENAI_API_KEY=abc\n"
    assert secret_field_names(text) == ["OPENAI_API_KEY"]


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:pw@localhost/db",
        "postgres://user:pw@host/db",
        "postgresql+psycopg://user:pw@host:5432/db",
    ],
)
def test_credential_bearing_urls_are_still_detected(url: str) -> None:
    assert has_credential_url(f"X={url}")


def test_urls_without_credentials_pass() -> None:
    assert not has_credential_url("X=postgresql://localhost/db")
