"""
challazo-auth-service on this API.

    GET  /auth-mode        -> which login the frontend should use (public)
"""

from fastapi import APIRouter, Depends

from app.dependencies import get_app_settings_service
from app.models.settings_model import AuthModeResponse
from app.services.app_settings_service import AppSettingsService
from app.utils.async_io import run_sync


mode_router = APIRouter(tags=["auth-v2"])


@mode_router.get("/auth-mode", response_model=AuthModeResponse)
async def auth_mode(
    service: AppSettingsService = Depends(get_app_settings_service),
) -> AuthModeResponse:
    """
    Read on startup, no login needed.

    ``use_auth_service: true`` means sign-up and login go through ``/auth-v2/*``.
    Otherwise use the existing ``/auth/*`` routes.
    """
    return AuthModeResponse(use_auth_service=await run_sync(service.use_auth_service))
