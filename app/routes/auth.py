"""
Signed-in account routes: profile, staff first-login profile, account
verification and email codes. Sign-up, login, logout and passwords are on
challazo-auth-service (``/auth-v2/*``).
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.middleware.auth_middleware import get_current_user
from app.exceptions import AppError, http_exception_from_app_error
from app.dependencies import (
    get_access_service,
    get_app_settings_service,
    get_user_service,
    get_verification_service,
)
from app.services.access_service import AccessService
from app.services.auth_service_client import AuthServiceCallError
from app.models.settings_model import PublicRegistrationConfigResponse
from app.models.user_model import (
    CurrentUser,
    CsrfTokenResponse,
    ProfileUpdateRequest,
    UserResponse,
    VerificationDue,
)
from app.models.verification_model import (
    AccountVerificationCompleteRequest,
    AccountVerificationStartResponse,
    EmailSendOtpRequest,
    EmailVerifyOtpRequest,
    StaffProfileCompleteRequest,
    StaffProfileCompleteResponse,
    StaffProfileStartRequest,
    StaffProfileStartResponse,
    VerificationOkResponse,
)
from app.services.app_settings_service import AppSettingsService, verification_due_for
from app.services.user_service import UserService
from app.services.verification_service import VerificationService
from app.utils.async_io import run_sync
from app.utils.auth_cookies import CSRF_COOKIE_NAME, new_csrf_token, set_csrf_cookie


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/profile/start", response_model=StaffProfileStartResponse, status_code=200)
async def start_staff_profile(
    payload: StaffProfileStartRequest,
    current_user: CurrentUser = Depends(get_current_user),
    verification: VerificationService = Depends(get_verification_service),
) -> StaffProfileStartResponse:
    """
    First login for a Super Admin-created account.

    Starts an email code session. Email must be the login email. Then call
    ``/auth/email/send-otp`` and ``/auth/email/verify-otp``, and
    ``/auth/profile/complete`` with the employee ID and the mobile number (a
    plain field, not verified).
    """
    session_id = await run_sync(verification.start_staff_profile, current_user.user_id, payload)
    return StaffProfileStartResponse(session_id=session_id)


@router.post(
    "/profile/complete",
    response_model=StaffProfileCompleteResponse,
    status_code=200,
)
async def complete_staff_profile(
    payload: StaffProfileCompleteRequest,
    current_user: CurrentUser = Depends(get_current_user),
    verification: VerificationService = Depends(get_verification_service),
) -> StaffProfileCompleteResponse:
    """
    Save employee ID after email and mobile are both verified.

    Works for staff from Firebase and from the auth service. The auth service
    gets the profile first (a user it doesn't have is skipped); if it refuses,
    nothing is saved: 409 ``PHONE_TAKEN`` / ``EMPLOYEE_ID_TAKEN`` when another
    account there has the number or ID, else 502 ``AUTH_SERVICE_SYNC_FAILED`` /
    ``AUTH_SERVICE_UNAVAILABLE`` or 504 ``AUTH_SERVICE_TIMEOUT``.
    """
    try:
        completed = await run_sync(
            verification.complete_staff_profile,
            current_user.user_id,
            payload,
        )
    except AuthServiceCallError as exc:
        raise http_exception_from_app_error(exc) from exc
    return StaffProfileCompleteResponse(**completed)


@router.get("/registration-config", response_model=PublicRegistrationConfigResponse)
async def registration_config(
    service: AppSettingsService = Depends(get_app_settings_service),
) -> PublicRegistrationConfigResponse:
    """
    Public flags for register and Application Access profile screens.

    Read ``student``, ``evaluator``, or ``application_access``. When a channel
    is false, hide its Verify button. The form still collects the email and
    mobile number. The two top-level booleans repeat the student flags.

    Student sign-up always needs the email OTP: ``student.email_verification_enabled``
    is always true here and ``student_signup_email_verification_required`` is true.
    """
    config = await run_sync(service.get_public_registration_config)
    return PublicRegistrationConfigResponse(**config)


@router.post("/verification/start", response_model=AccountVerificationStartResponse)
async def start_account_verification(
    current_user: CurrentUser = Depends(get_current_user),
    verification: VerificationService = Depends(get_verification_service),
) -> AccountVerificationStartResponse:
    """
    Start the email code for a signed-in account Super Admin has asked to verify.

    Email code only; the mobile number is not verified.
    """
    started = await run_sync(verification.start_account_verification, current_user.user_id)
    return AccountVerificationStartResponse(**started)


@router.post("/verification/complete", response_model=UserResponse)
async def finish_account_verification(
    payload: AccountVerificationCompleteRequest,
    current_user: CurrentUser = Depends(get_current_user),
    verification: VerificationService = Depends(get_verification_service),
    user_service: UserService = Depends(get_user_service),
    access_service: AccessService = Depends(get_access_service),
) -> UserResponse:
    """Save verified channels and clear the login popup for this account."""
    user_data = await run_sync(
        verification.finish_account_verification,
        current_user.user_id,
        payload.session_id,
    )
    return _profile_response(current_user.user_id, user_data, user_service, access_service)


@router.post("/email/send-otp", response_model=VerificationOkResponse, status_code=200)
async def send_email_otp(
    payload: EmailSendOtpRequest,
    request: Request,
    verification: VerificationService = Depends(get_verification_service),
) -> VerificationOkResponse:
    """Email a 6-digit OTP (hash stored, plaintext never returned)."""
    await run_sync(verification.send_email_otp, payload, _client_ip(request))
    return VerificationOkResponse(message="Verification code sent")


@router.post("/email/verify-otp", response_model=VerificationOkResponse, status_code=200)
async def verify_email_otp(
    payload: EmailVerifyOtpRequest,
    verification: VerificationService = Depends(get_verification_service),
) -> VerificationOkResponse:
    await run_sync(verification.verify_email_otp, payload)
    return VerificationOkResponse(email_verified=True, message="Email verified")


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
    profile.verification_due = _verification_due(user_data, user_service)
    return profile


def _verification_due(user_data: dict, user_service: UserService) -> VerificationDue:
    config = AppSettingsService(firebase=user_service.firebase).get_registration_config()
    return VerificationDue(**verification_due_for(user_data or {}, config))


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host or ""
    return ""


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
