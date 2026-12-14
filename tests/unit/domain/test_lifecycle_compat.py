"""The lifecycle and paging primitives moved to ``domain.lifecycle``; old imports still work."""

from run_agentic.domain import agent_registry, lifecycle, prompts


def test_agent_registry_reexports_the_same_objects() -> None:
    for name in (
        "AgentLifecycleStatus",
        "Page",
        "utc_now",
        "fold_for_search",
        "MAX_PAGE_SIZE",
        "DEFAULT_PAGE_SIZE",
        "SORT_FIELDS",
        "ALLOWED_TRANSITIONS",
    ):
        assert getattr(agent_registry, name) is getattr(lifecycle, name), name


def test_the_enum_keeps_its_public_name_and_values() -> None:
    assert lifecycle.AgentLifecycleStatus.__name__ == "AgentLifecycleStatus"
    assert lifecycle.LifecycleStatus is lifecycle.AgentLifecycleStatus
    assert [s.value for s in lifecycle.AgentLifecycleStatus] == ["draft", "published", "archived"]


def test_prompts_and_agents_share_one_transition_table() -> None:
    assert prompts.AgentLifecycleStatus is agent_registry.AgentLifecycleStatus
    allowed = lifecycle.ALLOWED_TRANSITIONS
    assert allowed[lifecycle.LifecycleStatus.ARCHIVED] == frozenset()
    assert lifecycle.LifecycleStatus.DRAFT in {
        s for s in lifecycle.LifecycleStatus if s not in allowed[lifecycle.LifecycleStatus.DRAFT]
    }
