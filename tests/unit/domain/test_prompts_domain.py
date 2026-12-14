"""Prompt template parsing, configuration validation and strict rendering."""

import pytest
from support.prompts import TEMPLATE_SENTINEL, VALUE_SENTINEL, make_prompt_config

from run_agentic.domain.errors import (
    InvalidPromptConfigurationError,
    PromptRenderTooLargeError,
    PromptVariableInvalidError,
    RunAgenticError,
)
from run_agentic.domain.prompts import (
    MAX_TEMPLATE_CHARS,
    MAX_VARIABLES,
    PromptConfig,
    PromptVariable,
    TemplateSyntaxError,
    VariableType,
    parse_template,
    placeholder_names,
    render_prompt,
    render_text,
)

V = VariableType


def _kinds(exc: RunAgenticError) -> list[tuple[tuple[str | int, ...], str]]:
    return [(i.loc, i.type) for i in exc.details]


def _dump(exc: RunAgenticError) -> str:
    return repr([(i.loc, i.msg, i.type) for i in exc.details]) + exc.message


# --- parsing -----------------------------------------------------------------------------


def test_parse_splits_literals_and_placeholders() -> None:
    assert placeholder_names("a {{x}} b {{y}} c {{x}}") == ("x", "y")
    assert render_text("a {{x}}-{{y}}!", {"x": "1", "y": "2"}) == "a 1-2!"


def test_text_without_placeholders_is_unchanged() -> None:
    assert render_text("plain } text }} {", {}) == "plain } text }} {"


@pytest.mark.parametrize(
    "text",
    [
        "{{",
        "{{x",
        "{{x}",
        "{{}}",
        "{{ x }}",
        "{{X}}",
        "{{1x}}",
        "{{x-y}}",
        "{{{x}}}",
        "ok {{x}} then {{",
        "{{x}} {{ y}}",
        "{{" + "a" * 33 + "}}",
    ],
)
def test_malformed_placeholders_are_rejected(text: str) -> None:
    with pytest.raises(TemplateSyntaxError):
        parse_template(text)


# --- configuration -----------------------------------------------------------------------


def test_valid_config_strips_display_name_and_freezes_variables() -> None:
    config = make_prompt_config("  Name  ")
    assert config.display_name == "Name"
    assert isinstance(config.variables, tuple)


def test_all_problems_are_reported_together() -> None:
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig(
            display_name="",
            description="d",
            system="{{missing}} and {{ bad",
            variables=(PromptVariable("Bad-Name"), PromptVariable("ok")),
        )
    assert len(caught.value.details) >= 2


def test_undeclared_placeholder_is_reported_without_its_name() -> None:
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig("n", "d", f"Hi {{{{{TEMPLATE_SENTINEL.lower().replace('-', '_')}}}}}")
    assert ("system",) in [i.loc for i in caught.value.details]
    assert "template_secret" not in _dump(caught.value)


def test_unused_declared_variable_is_rejected() -> None:
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig("n", "d", "static", variables=(PromptVariable("tone"),))
    assert (("variables", 0, "name"), "unused_variable") in _kinds(caught.value)


def test_duplicate_variable_names_are_rejected() -> None:
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig("n", "d", "{{a}}", variables=(PromptVariable("a"), PromptVariable("a")))
    assert (("variables", 1, "name"), "duplicate") in _kinds(caught.value)


@pytest.mark.parametrize(
    ("variable", "kind"),
    [
        (PromptVariable("a", required=True, default="x"), "invalid"),
        (PromptVariable("a", required=False), "missing"),
        (PromptVariable("a", V.INTEGER, required=False, default="x"), "type_error"),
        (PromptVariable("a", V.INTEGER, required=False, default=True), "type_error"),
        (PromptVariable("a", V.STRING, required=False, default="long", max_length=2), "limit"),
        (PromptVariable("a", V.STRING, required=False, default="a\x00b"), "value_error"),
        (PromptVariable("a", V.INTEGER, max_length=3), "invalid"),
        (PromptVariable("a", max_length=0), "limit"),
        (
            PromptVariable("a", required=False, default="sk-" + "A1" * 12),
            "credential_detected",
        ),
    ],
)
def test_invalid_variable_declarations(variable: PromptVariable, kind: str) -> None:
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig("n", "d", "{{a}}", variables=(variable,))
    assert kind in [t for _, t in _kinds(caught.value)]


def test_template_bounds_nul_blank_and_credentials() -> None:
    PromptConfig("n", "d", "x" * MAX_TEMPLATE_CHARS)  # exactly the limit is fine
    for text, kind in [
        ("x" * (MAX_TEMPLATE_CHARS + 1), "limit"),
        ("a\x00b", "value_error"),
        ("   ", "invalid"),
        ("Use key sk-" + "Ab1" * 8, "credential_detected"),
    ]:
        with pytest.raises(InvalidPromptConfigurationError) as caught:
            PromptConfig("n", "d", text)
        assert kind in [t for _, t in _kinds(caught.value)]


def test_variable_count_is_bounded() -> None:
    variables = tuple(PromptVariable(f"v{i}") for i in range(MAX_VARIABLES + 1))
    system = " ".join(f"{{{{v{i}}}}}" for i in range(MAX_VARIABLES + 1))
    with pytest.raises(InvalidPromptConfigurationError) as caught:
        PromptConfig("n", "d", system, variables=variables)
    assert (("variables",), "limit") in _kinds(caught.value)


def test_user_template_shares_the_declared_variables() -> None:
    config = PromptConfig(
        "n",
        "d",
        "S {{a}}",
        variables=(PromptVariable("a"), PromptVariable("b")),
        user_template="U {{b}}",
    )
    rendered = render_prompt(config, {"a": "1", "b": "2"})
    assert (rendered.system, rendered.user_text) == ("S 1", "U 2")
    assert rendered.variables_used == ("a", "b")


# --- rendering ---------------------------------------------------------------------------


def test_render_returns_the_intended_text() -> None:
    config = make_prompt_config(system="You are a {{tone}} refund assistant.")
    rendered = render_prompt(config, {"tone": "formal"})
    assert rendered.system == "You are a formal refund assistant."
    assert rendered.user_text is None
    assert rendered.variables_used == ("tone",)


def test_value_containing_a_placeholder_stays_literal() -> None:
    config = PromptConfig(
        "n", "d", "A={{a}} B={{b}}", variables=(PromptVariable("a"), PromptVariable("b"))
    )
    rendered = render_prompt(config, {"a": "{{b}}", "b": "{{a}}"})
    assert rendered.system == "A={{b}} B={{a}}"  # single pass: no second expansion


def test_defaults_and_all_types_render_canonically() -> None:
    config = PromptConfig(
        "n",
        "d",
        "{{s}}|{{i}}|{{n}}|{{b}}|{{d}}",
        variables=(
            PromptVariable("s", V.STRING),
            PromptVariable("i", V.INTEGER),
            PromptVariable("n", V.NUMBER),
            PromptVariable("b", V.BOOLEAN),
            PromptVariable("d", V.STRING, required=False, default="dflt"),
        ),
    )
    out = render_prompt(config, {"s": "x", "i": 7, "n": 1.5, "b": True}).system
    assert out == "x|7|1.5|true|dflt"
    assert render_prompt(config, {"s": "x", "i": 7, "n": 2, "b": False, "d": "o"}).system == (
        "x|7|2|false|o"
    )


@pytest.mark.parametrize(
    ("variables", "values", "kind"),
    [
        ((PromptVariable("a"),), {}, "missing"),
        ((PromptVariable("a"),), {"a": "x", "extra": "y"}, "extra_forbidden"),
        ((PromptVariable("a"),), {"a": 5}, "type_error"),
        ((PromptVariable("a", V.INTEGER),), {"a": "5"}, "type_error"),
        ((PromptVariable("a", V.INTEGER),), {"a": 5.0}, "type_error"),
        ((PromptVariable("a", V.INTEGER),), {"a": True}, "type_error"),
        ((PromptVariable("a", V.NUMBER),), {"a": float("nan")}, "type_error"),
        ((PromptVariable("a", V.BOOLEAN),), {"a": 1}, "type_error"),
        ((PromptVariable("a"),), {"a": None}, "type_error"),
        ((PromptVariable("a"),), {"a": {"k": "v"}}, "type_error"),
        ((PromptVariable("a"),), {"a": "a\x00b"}, "value_error"),
        ((PromptVariable("a", max_length=3),), {"a": "four"}, "limit"),
    ],
)
def test_invalid_values_are_rejected(
    variables: tuple[PromptVariable, ...], values: dict[str, object], kind: str
) -> None:
    config = PromptConfig("n", "d", "{{a}}", variables=variables)
    with pytest.raises(PromptVariableInvalidError) as caught:
        render_prompt(config, values)
    assert kind in [t for _, t in _kinds(caught.value)]


def test_errors_never_contain_submitted_values_or_template_text() -> None:
    config = PromptConfig(
        "n", "d", f"{TEMPLATE_SENTINEL} {{{{a}}}}", variables=(PromptVariable("a", max_length=3),)
    )
    for values in (
        {"a": VALUE_SENTINEL},
        {"a": "ok", VALUE_SENTINEL: VALUE_SENTINEL},
        {"a": 12345},
    ):
        with pytest.raises(PromptVariableInvalidError) as caught:
            render_prompt(config, values)
        text = _dump(caught.value)
        assert VALUE_SENTINEL not in text
        assert TEMPLATE_SENTINEL not in text
        assert "12345" not in text


def test_unknown_variable_is_reported_at_the_parent_location_only() -> None:
    config = make_prompt_config()
    with pytest.raises(PromptVariableInvalidError) as caught:
        render_prompt(config, {"tone": "x", "secret_name": "y"})
    assert [i.loc for i in caught.value.details] == [("variables",)]


def test_rendered_size_cap_is_exact() -> None:
    config = PromptConfig("n", "d", "{{a}}", variables=(PromptVariable("a"),))
    assert render_prompt(config, {"a": "x" * 100}, max_chars=100).system == "x" * 100
    with pytest.raises(PromptRenderTooLargeError):
        render_prompt(config, {"a": "x" * 101}, max_chars=100)


def test_cap_applies_to_user_text_and_to_text_with_literals() -> None:
    config = PromptConfig("n", "d", "S", variables=(PromptVariable("a"),), user_template="{{a}}!")
    assert render_prompt(config, {"a": "x" * 9}, max_chars=10).user_text == "x" * 9 + "!"
    with pytest.raises(PromptRenderTooLargeError) as caught:
        render_prompt(config, {"a": "x" * 10}, max_chars=10)
    assert caught.value.details == ()


def test_cap_counts_characters_not_bytes() -> None:
    config = PromptConfig("n", "d", "{{a}}", variables=(PromptVariable("a"),))
    assert render_prompt(config, {"a": "é" * 5}, max_chars=5).system == "é" * 5
