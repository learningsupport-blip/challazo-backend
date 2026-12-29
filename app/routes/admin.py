"""
Admin routes for managing users.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response

from app.exceptions import (
    AppError,
    BadRequestError,
    InfrastructureError,
    http_exception_from_app_error,
    http_exception_from_value_error,
)
from app.dependencies import (
    get_access_service,
    get_product_service,
    get_university_service,
    get_user_service,
)
from app.middleware.auth_middleware import get_admin_user, get_super_admin_user
from app.models.user_model import (
    AdminOverviewResponse,
    CurrentUser,
    PaginatedUsersResponse,
    UserResponse,
    UserUpdate,
)
from app.services.access_service import AccessService
from app.services.auth_service_client import AuthServiceCallError, auth_service_enabled
from app.services.product_service import ProductService
from app.services.university_service import UniversityService
from app.services.user_service import UserService
from app.utils.async_io import run_sync


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/overview", response_model=AdminOverviewResponse, status_code=200)
async def get_admin_overview(
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> AdminOverviewResponse:
    """
    Overview counts and the newest pending evaluators.

    Replaces loading every user and every evaluator just to paint the dashboard.
    """
    _ = admin
    try:
        payload = await run_sync(user_service.overview)
    except AppError:
        raise
    except Exception as exc:
        logger.exception("Error building admin overview")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving overview",
        ) from exc
    return AdminOverviewResponse(**payload)


@router.get("/users/export")
async def export_users(
    role: str = Query(
        "student",
        description=(
            "student or evaluator. Defaults to student, so an unfiltered export is every student."
        ),
    ),
    q: Optional[str] = Query(
        None,
        max_length=200,
        description=(
            "Case-insensitive match on name, email, niat id, college id, "
            "employee id, user id, or mobile number."
        ),
    ),
    university_id: Optional[str] = Query(
        None,
        description="University document id. When set, the file contains only that college.",
    ),
    product_id: Optional[str] = Query(
        None,
        description="Product id from GET /products/admin. When set, only users on that product.",
    ),
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> Response:
    """
    CSV of every user matching the Student Management filters.

    ``role``, ``university_id``, and ``q`` match ``GET /admin/users``. The file
    is the full filtered list, not one page.
    """
    _ = admin
    try:
        content, filename = await run_sync(
            user_service.export_users_csv,
            role=role.strip().lower() if role else "student",
            q=q,
            university_id=university_id,
            product_id=product_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except AppError:
        raise
    except Exception as exc:
        logger.exception("Error exporting users")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error exporting users",
        ) from exc
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/users", status_code=200, response_model=PaginatedUsersResponse | list[UserResponse])
async def get_users(
    page: Optional[int] = Query(
        None,
        ge=1,
        description="1-based page. When set, the response is one page instead of the full list.",
    ),
    page_size: int = Query(
        15,
        ge=1,
        le=100,
        description="Rows in the page. Student Management uses 15. Maximum 100.",
    ),
    role: Optional[str] = Query(
        None,
        description="student or evaluator. Omit to include both. Student Management sends student.",
    ),
    q: Optional[str] = Query(
        None,
        max_length=200,
        description=(
            "Case-insensitive match on name, email, niat id, college id, "
            "employee id, user id, or mobile number. A digit query matches "
            "inside the stored mobile number."
        ),
    ),
    university_id: Optional[str] = Query(
        None,
        description=(
            "University document id. When set with page, only users with that "
            "university_id are returned. Options come from GET /universities."
        ),
    ),
    product_id: Optional[str] = Query(
        None,
        description=(
            "Product id. When set with page, only users on that product. "
            "Options come from GET /products/admin. An unknown id is 400."
        ),
    ),
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> PaginatedUsersResponse | list[UserResponse]:
    """
    Non-admin users.

    Without ``page``, returns every student and evaluator as a JSON array
    (dashboard counts). With ``page``, returns ``{ items, total, page, page_size }``.
    ``university_id`` (campus) and ``product_id`` limit that page and compose with
    ``role`` and ``q``.
    """
    _ = admin
    try:
        if page is None:
            users = await run_sync(user_service.get_non_admin_users)
            return [user_service.to_user_response(user["id"], user) for user in users]

        payload = await run_sync(
            user_service.paginate_users,
            page=page,
            page_size=page_size,
            role=role.strip().lower() if role else None,
            q=q,
            university_id=university_id,
            product_id=product_id,
        )
        return PaginatedUsersResponse(
            items=[user_service.to_user_response(user["id"], user) for user in payload["items"]],
            total=payload["total"],
            page=payload["page"],
            page_size=payload["page_size"],
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error getting users")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving users",
        ) from e


@router.get("/evaluators/pending", status_code=200)
async def get_pending_evaluators(
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> list[UserResponse]:
    """
    List evaluator registrations awaiting admin approval.
    """
    try:
        evaluators = await run_sync(
            user_service.get_evaluators,
            approval_status="pending",
        )
        return [user_service.to_user_response(user["id"], user) for user in evaluators]
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error getting pending evaluators")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving pending evaluators",
        ) from e


@router.get("/evaluators", status_code=200)
async def get_evaluators(
    approval_status: Optional[str] = Query(
        None,
        description="Filter by approval_status: pending | approved",
    ),
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> list[UserResponse]:
    """
    List evaluator accounts.

    Use ``?approval_status=approved`` for the Submissions "Assign evaluator" dropdown
    (active evaluators only).
    """
    try:
        status_filter = approval_status.strip().lower() if approval_status else None
        if status_filter and status_filter not in ("pending", "approved"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="approval_status must be pending or approved",
            )
        evaluators = await run_sync(
            user_service.get_evaluators,
            approval_status=status_filter,
        )
        return [user_service.to_user_response(user["id"], user) for user in evaluators]
    except HTTPException:
        raise
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error getting evaluators")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving evaluators",
        ) from e


@router.get("/evaluators/{user_id}", response_model=UserResponse, status_code=200)
async def get_evaluator(
    user_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Evaluator row opened from View details."""
    _ = admin
    evaluator = await run_sync(user_service.get_evaluator_account, user_id)
    return user_service.to_user_response(user_id, evaluator)


@router.delete("/evaluators/{user_id}", status_code=200)
async def delete_evaluator(
    user_id: str,
    super_admin: CurrentUser = Depends(get_super_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> dict:
    """
    Super Admin removes an evaluator from Evaluator Management.

    Deletes the Firestore profile and the Firebase Auth login. Assigned
    submissions are left in place and become unassigned. With the auth
    service on, the evaluator is deleted there first; if that fails nothing
    is deleted (502/504).
    """
    _ = super_admin
    try:
        await run_sync(user_service.delete_evaluator_account, user_id)
    except AuthServiceCallError as exc:
        raise http_exception_from_app_error(exc) from exc
    return {"message": "User deleted successfully"}


@router.post("/evaluators/{user_id}/approve", response_model=UserResponse, status_code=200)
async def approve_evaluator(
    user_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> UserResponse:
    """
    Approve a pending evaluator registration.

    The auth service gets the approval first: its login is what lets the
    evaluator in. If it refuses, nothing changes (502/504). Approving an
    approved evaluator is fine: it sends the approval again.
    """
    try:
        updated_user = await run_sync(user_service.approve_evaluator, user_id)
        return user_service.to_user_response(user_id, updated_user)
    except AuthServiceCallError as exc:
        raise http_exception_from_app_error(exc) from exc
    except AppError:
        raise
    except ValueError as e:
        # Keep admin approve ValueError → mapped status (already → 409, etc.)
        raise http_exception_from_value_error(e) from e
    except Exception as e:
        logger.exception("Error approving evaluator %s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error approving evaluator",
        ) from e


@router.get("/user/{user_id}", status_code=200)
async def get_user(
    user_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> UserResponse:
    """
    Get specific user details.
    """
    try:
        user_data = await run_sync(user_service.get_user, user_id)

        if not user_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        return user_service.to_user_response(user_id, user_data)

    except HTTPException:
        raise
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error getting user")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving user",
        ) from e


@router.patch("/user/{user_id}", status_code=200)
async def update_user(
    user_id: str,
    data: UserUpdate,
    admin: CurrentUser = Depends(get_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> UserResponse:
    """
    Update user profile.
    """
    try:
        user_data = await run_sync(user_service.get_user, user_id)

        if not user_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        if data.name is not None:
            await run_sync(user_service.update_name, user_id, data.name)

        updated_user = await run_sync(user_service.get_user, user_id)
        if not updated_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        return user_service.to_user_response(user_id, updated_user)

    except HTTPException:
        raise
    except AppError:
        raise
    except Exception as e:
        logger.exception("Error updating user")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error updating user",
        ) from e


@router.delete("/user/{user_id}", status_code=200)
async def delete_student(
    user_id: str,
    super_admin: CurrentUser = Depends(get_super_admin_user),
    user_service: UserService = Depends(get_user_service),
) -> dict:
    """
    Super Admin removes a student from Student Management.

    Deletes the Firestore profile and the Firebase Auth login. The student
    cannot sign in again with that account.

    A student from the auth service is deleted there first. When that fails
    nothing is deleted: 503 AUTH_SERVICE_DISABLED, 502 AUTH_SERVICE_UNAVAILABLE,
    504 AUTH_SERVICE_TIMEOUT or 502 AUTH_SERVICE_DELETE_FAILED.
    """
    _ = super_admin
    try:
        await run_sync(user_service.delete_student_account, user_id)
    except AuthServiceCallError as exc:
        raise http_exception_from_app_error(exc) from exc
    return {"message": "User deleted successfully"}


@router.post("/auth-service/sync-catalog", status_code=200)
async def sync_auth_service_catalog(
    super_admin: CurrentUser = Depends(get_super_admin_user),
    products: ProductService = Depends(get_product_service),
    universities: UniversityService = Depends(get_university_service),
) -> dict:
    """
    Send every product, university and batch to the auth service.

    Single edits are already sent one by one; use this to fill the auth service
    the first time or after a failed call. ``400 AUTH_SERVICE_NOT_CONFIGURED``
    when ``AUTH_SERVICE_URL`` is empty, ``502 AUTH_SERVICE_SYNC_FAILED`` when
    the auth service refuses or cannot be reached.
    """
    _ = super_admin
    if not auth_service_enabled():
        raise BadRequestError(
            "AUTH_SERVICE_URL is not set on this server",
            code="AUTH_SERVICE_NOT_CONFIGURED",
        )
    catalog = {
        "products": await run_sync(products.list_products),
        "universities": await run_sync(universities.list_universities),
        "batches": await run_sync(universities.list_batches),
    }
    try:
        await run_sync(products.catalog.sync_catalog, catalog)
    except InfrastructureError as exc:
        logger.warning("Catalog sync failed: %s", exc.detail)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "AUTH_SERVICE_SYNC_FAILED", "message": exc.detail},
        ) from exc
    return {
        "message": "Catalog sent to the auth service",
        "products": len(catalog["products"]),
        "universities": len(catalog["universities"]),
        "batches": len(catalog["batches"]),
    }


@router.post("/auth-service/sync-roles", status_code=200)
async def sync_auth_service_roles(
    super_admin: CurrentUser = Depends(get_super_admin_user),
    access: AccessService = Depends(get_access_service),
) -> dict:
    """
    Send every custom role to the auth service (``POST /internal/roles/sync``).

    Built-in roles are left out. Role edits are already sent one by one; use
    this the first time or after a failed call. The answer is the auth
    service's: ``total``, ``created``, ``updated``, ``skipped`` and
    ``problems``. ``400 AUTH_SERVICE_NOT_CONFIGURED`` when ``AUTH_SERVICE_URL``
    is empty, ``502 AUTH_SERVICE_SYNC_FAILED`` when the call fails.
    """
    _ = super_admin
    if not auth_service_enabled():
        raise BadRequestError(
            "AUTH_SERVICE_URL is not set on this server",
            code="AUTH_SERVICE_NOT_CONFIGURED",
        )
    roles = await run_sync(access.roles_for_sync)
    try:
        result = await run_sync(access.auth_service.sync_roles, roles)
    except InfrastructureError as exc:
        logger.warning("Role sync failed: %s", exc.detail)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "AUTH_SERVICE_SYNC_FAILED", "message": exc.detail},
        ) from exc
    return {"message": "Roles sent to the auth service", **result}
