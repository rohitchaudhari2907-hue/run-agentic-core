"""Resolution of the exact prompt versions that agent versions pin (ADR-0018).

Two moments, two rules:

* **New pin** (publishing an agent version): the exact ``key`` and ``version`` must exist, be
  PUBLISHED (so not a draft and not archived), bind every user-template variable to a declared
  input field, and render with the bound constants under the *current* size cap.
* **Existing pin** (executing a published agent version): the pinned version is used *as it is*,
  whether it is still PUBLISHED or has been ARCHIVED since. A newer prompt version can never change
  the resolution, because the pin names an exact version number. The current rendered-size cap is
  applied at every render.

Nothing here logs template text, variable values or rendered text.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Final

from run_agentic.application.ports import PromptRepository
from run_agentic.domain.errors import (
    ErrorIssue,
    PromptPinUnresolvableError,
    PromptRegistryUnavailableError,
    PromptVariableInvalidError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import (
    DEFAULT_MAX_RENDERED_CHARS,
    PromptConfig,
    PromptRef,
    PromptVersion,
    RenderedPrompt,
    VariableType,
    input_variable_names,
    render_prompt,
    render_text,
    resolve_variable_values,
)


class PromptPinService:
    """``repository`` is ``None`` when the storage backend has no prompt storage yet (PostgreSQL
    before revision 0003): every operation then raises ``PromptRegistryUnavailableError``."""

    def __init__(
        self,
        repository: PromptRepository | None,
        *,
        max_rendered_chars: int = DEFAULT_MAX_RENDERED_CHARS,
    ) -> None:
        self._repository = repository
        self._max_rendered_chars = max_rendered_chars

    def _require_repository(self) -> PromptRepository:
        if self._repository is None:
            raise PromptRegistryUnavailableError
        return self._repository

    async def new_pin_issues(
        self, ref: PromptRef, input_schema: Mapping[str, object]
    ) -> list[ErrorIssue]:
        """Problems that forbid *newly* pinning ``ref`` (locations relative to ``runtime_config``).

        Empty list: the pin is eligible. Messages are fixed vocabulary; never prompt text or
        constant values.
        """
        repository = self._require_repository()
        found = await repository.find_version(ref.key, ref.version)
        if found is None:
            if await self._key_exists(ref.key):
                return [
                    ErrorIssue(
                        ("prompt", "version"), "The prompt has no such version.", "not_found"
                    )
                ]
            return [ErrorIssue(("prompt", "key"), "No prompt has this key.", "not_found")]
        prompt, version = found
        if prompt.is_archived or version.status is AgentLifecycleStatus.ARCHIVED:
            return [
                ErrorIssue(
                    ("prompt", "version"),
                    "The prompt version is archived and cannot be newly pinned.",
                    "archived",
                )
            ]
        if version.status is not AgentLifecycleStatus.PUBLISHED:
            return [
                ErrorIssue(
                    ("prompt", "version"), "The prompt version is not published.", "not_published"
                )
            ]
        config = version.config
        issues = _input_binding_issues(config, ref, input_schema)
        issues.extend(self._constant_issues(config, ref))
        return issues

    def _constant_issues(self, config: PromptConfig, ref: PromptRef) -> list[ErrorIssue]:
        """Validate the constants and everything that can be sized before execution."""
        from_input = frozenset(input_variable_names(config))
        constant_names = frozenset(v.name for v in config.variables) - from_input
        supplied = {k: v for k, v in ref.variables.items() if k not in from_input}
        try:
            values = resolve_variable_values(config, supplied, names=constant_names)
        except PromptVariableInvalidError as exc:
            return [replace(issue, loc=("prompt", *issue.loc)) for issue in exc.details]
        texts = [render_text(config.system, values)]
        if config.user_template is not None:
            # A lower bound: input values are unknown here and are checked at execution.
            texts.append(render_text(config.user_template, values | dict.fromkeys(from_input, "")))
        if any(len(text) > self._max_rendered_chars for text in texts):
            return [
                ErrorIssue(("prompt",), "The rendered prompt exceeds the allowed size.", "limit")
            ]
        return []

    async def _key_exists(self, key: str) -> bool:
        repository = self._require_repository()
        # Version 1 exists for every prompt, so this distinguishes "no such key" from "no such
        # version" without a second port method.
        return await repository.find_version(key, 1) is not None

    async def render_pinned(self, ref: PromptRef, data: Mapping[str, object]) -> RenderedPrompt:
        """Render the exact pinned version for one execution.

        System variables come from the pin's constants. Variables used only by the user template
        come from ``data``; nothing else in ``data`` is read, so input cannot override a constant.
        """
        repository = self._require_repository()
        found = await repository.find_version(ref.key, ref.version)
        version = None if found is None else found[1]
        if not _usable_for_execution(version):
            raise PromptPinUnresolvableError
        assert version is not None  # noqa: S101 - narrowed by _usable_for_execution
        config = version.config
        from_input = input_variable_names(config)
        values: dict[str, object] = {k: v for k, v in ref.variables.items() if k not in from_input}
        values.update({name: data[name] for name in from_input if name in data})
        return render_prompt(config, values, max_chars=self._max_rendered_chars)


_JSON_TYPES: Final = {
    VariableType.STRING: ("string",),
    VariableType.INTEGER: ("integer",),
    VariableType.NUMBER: ("number", "integer"),
    VariableType.BOOLEAN: ("boolean",),
}


def _input_binding_issues(
    config: PromptConfig, ref: PromptRef, input_schema: Mapping[str, object]
) -> list[ErrorIssue]:
    """Each user-template variable must be a declared, correctly typed input field (required
    when the variable is). Names reported here are declared by the prompt author."""
    properties = input_schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = input_schema.get("required")
    required_names = set(required) if isinstance(required, Sequence) else set()
    declared = {variable.name: variable for variable in config.variables}
    issues: list[ErrorIssue] = []
    for name in input_variable_names(config):
        variable = declared[name]
        loc = ("prompt", "variables", name)
        field_schema = properties.get(name)
        if name in ref.variables:
            issues.append(
                ErrorIssue(loc, "This variable is bound from execution input.", "invalid")
            )
        elif not isinstance(field_schema, Mapping):
            issues.append(
                ErrorIssue(loc, "The input schema declares no field for it.", "input_field_missing")
            )
        elif field_schema.get("type") not in _JSON_TYPES[variable.type]:
            issues.append(
                ErrorIssue(
                    loc,
                    f"The input field must have type {variable.type.value}.",
                    "input_type_mismatch",
                )
            )
        elif variable.required and name not in required_names:
            issues.append(
                ErrorIssue(loc, "The input field must be required.", "input_field_optional")
            )
    return issues


def _usable_for_execution(version: PromptVersion | None) -> bool:
    """A pinned version executes while PUBLISHED or ARCHIVED; a draft or missing one never."""
    return version is not None and version.status is not AgentLifecycleStatus.DRAFT
