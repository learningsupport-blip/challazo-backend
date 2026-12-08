"""
Hackathon registration routes.

    GET  /hackathons/{id}/registration-settings   -> admin: settings + form options
    PUT  /hackathons/{id}/registration-settings   -> admin: save settings
    POST /hackathons/{id}/register                -> student: register (idempotent)
    DELETE /hackathons/{id}/register              -> student: cancel own registration
    GET  /hackathons/{id}/registrations           -> admin: paginated list
    GET  /hackathons/{id}/registrations/export    -> admin: CSV
    DELETE /hackathons/{id}/registrations/{uid}   -> admin: remove a registration
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query, Response, status

from app.dependencies import get_hackathon_registration_service
from app.middleware.auth_middleware import get_admin_user, get_current_user
from app.models.hackathon_registration_model import (
    HackathonRegistrationPage,
    HackathonRegistrationResponse,
    RegistrationSettingsResponse,
    RegistrationSettingsUpdateRequest,
)
from app.models.user_model import CurrentUser
from app.services.hackathon_registration_service import HackathonRegistrationService
from app.utils.async_io import run_sync

router = APIRouter(prefix="/hackathons", tags=["hackathon registration"])


@router.get(
    "/{hackathon_id}/registration-settings",
    response_model=RegistrationSettingsResponse,
)
async def get_registration_settings(
    hackathon_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> RegistrationSettingsResponse:
    """
    Saved settings plus the form options: every product, and NIAT campuses with
    their batches. ``all_products`` / ``product_ids`` are the hackathon's
    visibility products.
    """
    _ = admin
    payload = await run_sync(service.get_settings, hackathon_id)
    return RegistrationSettingsResponse(**payload)


@router.put(
    "/{hackathon_id}/registration-settings",
    response_model=RegistrationSettingsResponse,
)
async def update_registration_settings(
    hackathon_id: str,
    request: RegistrationSettingsUpdateRequest,
    admin: CurrentUser = Depends(get_admin_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> RegistrationSettingsResponse:
    """
    Save who must register and who may.

    422 when a campus is not NIAT (``CAMPUS_NOT_NIAT``), a batch is unknown
    (``UNKNOWN_BATCH``), a batch is outside the selected campuses
    (``BATCH_NOT_IN_CAMPUSES``), or the products are invalid (``INVALID_PRODUCTS``).
    """
    _ = admin
    payload = await run_sync(service.save_settings, hackathon_id, request)
    return RegistrationSettingsResponse(**payload)


@router.post(
    "/{hackathon_id}/register",
    response_model=HackathonRegistrationResponse,
)
async def register_for_hackathon(
    hackathon_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> HackathonRegistrationResponse:
    """
    Register the signed-in student. Calling it again returns the same registration.

    403 ``NOT_ELIGIBLE`` with ``reason`` PRODUCT_NOT_ELIGIBLE, CAMPUS_NOT_ELIGIBLE
    or BATCH_NOT_ELIGIBLE. 403 ``STUDENTS_ONLY`` for staff.
    """
    registration = await run_sync(service.register, hackathon_id, current_user)
    return HackathonRegistrationResponse(**registration)


@router.delete("/{hackathon_id}/register", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_hackathon_registration(
    hackathon_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> Response:
    """
    Cancel the signed-in student's registration. They can register again later.

    404 ``NOT_REGISTERED``. 409 ``REGISTRATION_IN_USE`` once they enrolled in a
    round, joined or created a team, or submitted.
    """
    await run_sync(service.cancel, hackathon_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{hackathon_id}/registrations",
    response_model=HackathonRegistrationPage,
)
async def list_hackathon_registrations(
    hackathon_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    university_id: Optional[str] = Query(None, description="Campus id filter"),
    batch_id: Optional[str] = Query(None, description="Batch id filter"),
    admin: CurrentUser = Depends(get_admin_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> HackathonRegistrationPage:
    """Registered students, newest first."""
    _ = admin
    payload = await run_sync(
        service.list_registrations,
        hackathon_id,
        page=page,
        page_size=page_size,
        university_id=university_id,
        batch_id=batch_id,
    )
    return HackathonRegistrationPage(**payload)


@router.get("/{hackathon_id}/registrations/export")
async def export_hackathon_registrations(
    hackathon_id: str,
    university_id: Optional[str] = Query(None),
    batch_id: Optional[str] = Query(None),
    admin: CurrentUser = Depends(get_admin_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> Response:
    """CSV of the same rows and filters as the list: Name, Email, Product, Campus, Batch,
    Registered At."""
    _ = admin
    content, filename = await run_sync(
        service.export_csv,
        hackathon_id,
        university_id=university_id,
        batch_id=batch_id,
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete(
    "/{hackathon_id}/registrations/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_hackathon_registration(
    hackathon_id: str,
    user_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    service: HackathonRegistrationService = Depends(get_hackathon_registration_service),
) -> Response:
    """
    Remove a student's registration.

    404 ``NOT_REGISTERED``. 409 ``REGISTRATION_IN_USE`` when the student has a
    round enrollment, a team, or a submission in this hackathon.
    """
    _ = admin
    await run_sync(service.remove, hackathon_id, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
