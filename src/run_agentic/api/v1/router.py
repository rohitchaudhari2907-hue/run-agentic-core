"""Version 1 API router."""

from fastapi import APIRouter

from run_agentic.api.v1 import health, mock_agent

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(health.router)
api_v1_router.include_router(mock_agent.router)
