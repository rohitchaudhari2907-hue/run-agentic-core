"""Version 1 API router."""

from fastapi import APIRouter

from run_agentic.api.v1 import agents, executions, health, mock_agent, prompts, runtimes, tools

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(health.router)
# The static M1 mock route must be registered before the parametrised /agents/{agent_id} routes.
api_v1_router.include_router(mock_agent.router)
api_v1_router.include_router(agents.router)
api_v1_router.include_router(runtimes.router)
api_v1_router.include_router(executions.router)
api_v1_router.include_router(prompts.router)
api_v1_router.include_router(tools.router)
