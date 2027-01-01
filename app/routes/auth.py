"""
Signed-in account routes: the user's own profile and the CSRF token.
Sign-up, login, logout, passwords, the "verify your account" popup and the
staff first-login profile are on challazo-auth-service (``/auth-v2/*``).
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.middleware.auth_middleware import get_current_user
from app.exceptions import AppError
from app.dependencies import get_access_service, get_user_service
from app.services.access_service import AccessService
from app.models.user_model import (
    CurrentUser,
    CsrfTokenResponse,
    ProfileUpdateRequest,
    UserResponse,
)
from app.services.user_service import UserService
from app.utils.async_io import run_sync
from app.utils.auth_cookies import CSRF_COOKIE_NAME, new_csrf_token, set_csrf_cookie


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/csrf", response_model=CsrfTokenResponse, status_code=200)
async def get_csrf_token(
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> JSONResponse:
    """
    Return the CSRF token for cross-origin SPAs (Vercel → Cloud Run).

    ``document.cookie`` on the frontend origin cannot read ``csrf_token`` (it
    is scoped to the API domain). Call after login or on app boot when the
    session cookie is present; store the value and send ``X-CSRF-Token`` on
    mutating requests.
    """
    _ = current_user
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    token = existing or new_csrf_token()
    response = JSONResponse(content=CsrfTokenResponse(csrf_token=token).model_dump())
    if not existing:
        set_csrf_cookie(response, token=token)
    return response


def _profile_response(
    user_id: str,
    user_data: dict,
    user_service: UserService,
    access_service: AccessService,
) -> UserResponse:
    profile = user_service.to_user_response(user_id, user_data)
    profile.custom_role_id = user_data.get("custom_role_id")
    profile.custom_role_name = access_service.custom_role_name(user_data)
    profile.permissions = access_service.permissions_for(user_data)
    return profile


@router.patch("/me", response_model=UserResponse, status_code=200)
async def update_current_user_profile(
    request: ProfileUpdateRequest,
    current_user: CurrentUser = Depends(get_current_user),
    user_service: UserService = Depends(get_user_service),
    access_service: AccessService = Depends(get_access_service),
) -> UserResponse:
    """
    Update the signed-in user's name, and employee ID for staff and evaluators.

    Email and mobile number are not accepted. Every role may call this.
    """
    try:
        user_data = await run_sync(
            user_service.update_own_profile,
            current_user.user_id,
            request.first_name,
            request.last_name,
            request.employee_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except AppError:
        raise
    except Exception as exc:
        logger.exception("Error updating user profile")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error updating user profile",
        ) from exc
    return _profile_response(current_user.user_id, user_data, user_service, access_service)


@router.get("/me", response_model=UserResponse, status_code=200)
async def get_current_user_profile(
    current_user: CurrentUser = Depends(get_current_user),
    user_service: UserService = Depends(get_user_service),
    access_service: AccessService = Depends(get_access_service),
) -> UserResponse:
    """
    Get current user profile.
    """
    try:
        user_data = user_service.get_user(current_user.user_id)

        if not user_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        return _profile_response(current_user.user_id, user_data, user_service, access_service)

    except HTTPException:
        raise
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error getting user profile")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving user profile",
        ) from e
