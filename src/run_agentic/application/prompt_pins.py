"""Resolution of the exact prompt versions that agent versions pin (ADR-0018).

Two moments, two rules:

* **New pin** (publishing an agent version): the exact ``key`` and ``version`` must exist, be
  PUBLISHED (so not a draft and not archived), have no user template (delivery is Phase 3) and
  render successfully with the bound constants under the *current* size cap.
* **Existing pin** (executing a published agent version): the pinned version is used *as it is*,
  whether it is still PUBLISHED or has been ARCHIVED since. A newer prompt version can never change
  the resolution, because the pin names an exact version number. The current rendered-size cap is
  applied at every render.

Nothing here logs template text, variable values or rendered text.
"""

from dataclasses import replace

from run_agentic.application.ports import PromptRepository
from run_agentic.domain.errors import (
    ErrorIssue,
    PromptPinUnresolvableError,
    PromptRegistryUnavailableError,
    PromptRenderTooLargeError,
    PromptVariableInvalidError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import (
    DEFAULT_MAX_RENDERED_CHARS,
    PromptRef,
    PromptVersion,
    render_prompt,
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

    async def new_pin_issues(self, ref: PromptRef) -> list[ErrorIssue]:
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
        if version.config.user_template is not None:
            return [
                ErrorIssue(
                    ("prompt", "version"),
                    "Prompts with a user template cannot be pinned yet.",
                    "unsupported",
                )
            ]
        try:
            render_prompt(version.config, ref.variables, max_chars=self._max_rendered_chars)
        except PromptVariableInvalidError as exc:
            return [replace(issue, loc=("prompt", *issue.loc)) for issue in exc.details]
        except PromptRenderTooLargeError:
            return [
                ErrorIssue(("prompt",), "The rendered prompt exceeds the allowed size.", "limit")
            ]
        return []

    async def _key_exists(self, key: str) -> bool:
        repository = self._require_repository()
        # Version 1 exists for every prompt, so this distinguishes "no such key" from "no such
        # version" without a second port method.
        return await repository.find_version(key, 1) is not None

    async def render_pinned(self, ref: PromptRef) -> str:
        """The rendered system text of the exact pinned version, for one execution."""
        repository = self._require_repository()
        found = await repository.find_version(ref.key, ref.version)
        version = None if found is None else found[1]
        if not _usable_for_execution(version):
            raise PromptPinUnresolvableError
        assert version is not None  # noqa: S101 - narrowed by _usable_for_execution
        rendered = render_prompt(version.config, ref.variables, max_chars=self._max_rendered_chars)
        return rendered.system


def _usable_for_execution(version: PromptVersion | None) -> bool:
    """A pinned version executes while PUBLISHED or ARCHIVED; a draft or missing one never."""
    return (
        version is not None
        and version.status is not AgentLifecycleStatus.DRAFT
        and version.config.user_template is None
    )
