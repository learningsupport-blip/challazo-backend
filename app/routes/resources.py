"""
Resources: uploaded hackathon-skill videos in the student sidebar.

Super Admin only:
    POST   /admin/resources/upload-url      -> signed PUT URL for a new video
    GET    /admin/resources                 -> every resource, in order
    POST   /admin/resources                 -> add one with its video_path (goes to the end)
    PATCH  /admin/resources/{id}            -> edit, hide or show
    DELETE /admin/resources/{id}
    PUT    /admin/resources/order           -> body {"ids": [...]}
    GET    /admin/resources/progress        -> opened / completed counts
    GET    /admin/resources/topics          -> the topic keys and names

Students:
    GET    /resources                       -> visible resources with own status
    POST   /resources/{id}/progress         -> body {"status": "opened" | "completed"}
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies import get_resource_service
from app.middleware.auth_middleware import get_student_user, get_super_admin_user
from app.models.resource_model import (
    RESOURCE_TOPICS,
    ResourceCreateRequest,
    ResourceOrderRequest,
    ResourceProgressRequest,
    ResourceProgressResponse,
    ResourceProgressSummary,
    ResourceResponse,
    ResourceTopicOption,
    ResourceUpdateRequest,
    ResourceUploadRequest,
    ResourceUploadResponse,
    StudentResourceResponse,
)
from app.models.user_model import CurrentUser
from app.services.resource_service import ResourceService
from app.utils.async_io import run_sync


admin_router = APIRouter(prefix="/admin/resources", tags=["resources"])
router = APIRouter(prefix="/resources", tags=["resources"])


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")


@admin_router.get("", response_model=list[ResourceResponse])
async def list_resources(
    _admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> list[ResourceResponse]:
    resources = await run_sync(service.list_resources)
    return [ResourceResponse(**item) for item in resources]


@admin_router.post("", response_model=ResourceResponse, status_code=201)
async def create_resource(
    request: ResourceCreateRequest,
    admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> ResourceResponse:
    resource = await run_sync(service.create_resource, request, created_by=admin.user_id)
    return ResourceResponse(**resource)


@admin_router.post("/upload-url", response_model=ResourceUploadResponse)
async def prepare_resource_upload(
    request: ResourceUploadRequest,
    _admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> ResourceUploadResponse:
    """PUT the file to upload_url, then send video_path to POST or PATCH."""
    payload = await run_sync(
        service.prepare_upload, request.filename, request.content_type, request.size
    )
    return ResourceUploadResponse(**payload)


@admin_router.get("/topics", response_model=list[ResourceTopicOption])
async def list_resource_topics(
    _admin: CurrentUser = Depends(get_super_admin_user),
) -> list[ResourceTopicOption]:
    return [ResourceTopicOption(key=key, name=name) for key, name in RESOURCE_TOPICS.items()]


@admin_router.get("/progress", response_model=list[ResourceProgressSummary])
async def resource_progress_summary(
    university_id: Optional[str] = Query(None),
    _admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> list[ResourceProgressSummary]:
    rows = await run_sync(service.progress_summary, (university_id or "").strip() or None)
    return [ResourceProgressSummary(**row) for row in rows]


@admin_router.put("/order", response_model=list[ResourceResponse])
async def reorder_resources(
    request: ResourceOrderRequest,
    admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> list[ResourceResponse]:
    resources = await run_sync(service.reorder_resources, request.ids, updated_by=admin.user_id)
    return [ResourceResponse(**item) for item in resources]


@admin_router.patch("/{resource_id}", response_model=ResourceResponse)
async def update_resource(
    resource_id: str,
    request: ResourceUpdateRequest,
    admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> ResourceResponse:
    resource = await run_sync(
        service.update_resource, resource_id, request, updated_by=admin.user_id
    )
    if not resource:
        raise _not_found()
    return ResourceResponse(**resource)


@admin_router.delete("/{resource_id}", status_code=200)
async def delete_resource(
    resource_id: str,
    _admin: CurrentUser = Depends(get_super_admin_user),
    service: ResourceService = Depends(get_resource_service),
) -> dict:
    deleted = await run_sync(service.delete_resource, resource_id)
    if not deleted:
        raise _not_found()
    return {"message": "Resource deleted successfully"}


@router.get("", response_model=list[StudentResourceResponse])
async def list_my_resources(
    student: CurrentUser = Depends(get_student_user),
    service: ResourceService = Depends(get_resource_service),
) -> list[StudentResourceResponse]:
    resources = await run_sync(service.list_for_student, student.user_id)
    return [StudentResourceResponse(**item) for item in resources]


@router.post("/{resource_id}/progress", response_model=ResourceProgressResponse)
async def record_resource_progress(
    resource_id: str,
    request: ResourceProgressRequest,
    student: CurrentUser = Depends(get_student_user),
    service: ResourceService = Depends(get_resource_service),
) -> ResourceProgressResponse:
    progress = await run_sync(
        service.record_progress,
        resource_id,
        student.user_id,
        student.university_id,
        request.status,
    )
    if not progress:
        raise _not_found()
    return ResourceProgressResponse(**progress)
