"""D3: U+0000 is rejected in agent configuration (PostgreSQL text/jsonb cannot store it)."""

import pytest
from support.builders import make_config

from run_agentic.domain.agent_registry import fold_for_search
from run_agentic.domain.errors import InvalidAgentConfigurationError


@pytest.mark.parametrize(
    ("overrides", "location"),
    [
        ({"display_name": "bad\x00name"}, ("display_name",)),
        ({"description": "bad\x00text"}, ("description",)),
        ({"input_schema": {"type": "obj\x00ect"}}, ("input_schema",)),
        ({"output_schema": {"a\x00": 1}}, ("output_schema",)),
        ({"runtime_config": {"deep": [{"x": ["\x00"]}]}}, ("runtime_config",)),
    ],
)
def test_nul_is_rejected_with_the_offending_field_only(
    overrides: dict[str, object], location: tuple[str, ...]
) -> None:
    with pytest.raises(InvalidAgentConfigurationError) as excinfo:
        make_config(**overrides)
    assert [issue.loc for issue in excinfo.value.details] == [location]
    assert "\x00" not in repr(excinfo.value.details)


def test_other_control_characters_and_unicode_remain_valid() -> None:
    config = make_config(
        "Tab\there", description="ünï\ncode ✓ \u2028", runtime_config={"k": "\x01"}
    )
    assert config.display_name == "Tab\there"


def test_fold_for_search_is_casefold() -> None:
    assert fold_for_search("Straße") == "strasse" == fold_for_search("STRASSE")
