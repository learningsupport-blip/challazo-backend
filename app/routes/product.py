"""
Product routes.

    GET    /products         -> public: active products for the sign-up page (no GENERAL)
    GET    /products/admin   -> admin: every product
    POST   /products         -> admin: create
    PATCH  /products/{id}    -> admin: partial update
    DELETE /products/{id}    -> admin: delete (refused while students use it)
"""

from fastapi import APIRouter, Depends

from app.dependencies import get_product_service
from app.middleware.auth_middleware import get_admin_user
from app.models.product_model import (
    ProductCreateRequest,
    ProductResponse,
    ProductUpdateRequest,
    PublicProductResponse,
)
from app.models.user_model import CurrentUser
from app.services.product_service import ProductService
from app.utils.async_io import run_sync


router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[PublicProductResponse])
async def list_signup_products(
    service: ProductService = Depends(get_product_service),
) -> list[PublicProductResponse]:
    """
    Products a NxtWave student can pick on sign-up.

    Public (no auth). Only active products, and never the General product.
    """
    items = await run_sync(service.list_signup_products)
    return [PublicProductResponse(**item) for item in items]


@router.get("/admin", response_model=list[ProductResponse])
async def list_all_products(
    admin: CurrentUser = Depends(get_admin_user),
    service: ProductService = Depends(get_product_service),
) -> list[ProductResponse]:
    """Every product, including inactive ones and General. Admin only."""
    _ = admin
    items = await run_sync(service.list_products)
    return [ProductResponse(**item) for item in items]


@router.post("", response_model=ProductResponse, status_code=201)
async def create_product(
    request: ProductCreateRequest,
    admin: CurrentUser = Depends(get_admin_user),
    service: ProductService = Depends(get_product_service),
) -> ProductResponse:
    """
    Create a product. Admin only.

    Errors: ``PRODUCT_EXISTS`` (name), ``GENERAL_PRODUCT_EXISTS`` (only one
    General), ``ASSOCIATE_ALL_NIAT_ONLY`` (flag on a non-NIAT product).
    """
    product = await run_sync(service.create_product, request, admin.user_id)
    return ProductResponse(**product)


@router.patch("/{product_id}", response_model=ProductResponse)
async def update_product(
    product_id: str,
    request: ProductUpdateRequest,
    admin: CurrentUser = Depends(get_admin_user),
    service: ProductService = Depends(get_product_service),
) -> ProductResponse:
    """
    Update a product. Admin only. Send ``is_active: false`` to hide it from sign-up.

    The category cannot change while students use the product
    (``PRODUCT_HAS_USERS``). The General product cannot be deactivated or
    change category (``GENERAL_PRODUCT_LOCKED``).
    """
    _ = admin
    product = await run_sync(service.update_product, product_id, request)
    return ProductResponse(**product)


@router.delete("/{product_id}", status_code=200)
async def delete_product(
    product_id: str,
    admin: CurrentUser = Depends(get_admin_user),
    service: ProductService = Depends(get_product_service),
) -> dict:
    """
    Delete a product. Admin only.

    Refused with ``409 PRODUCT_HAS_USERS`` while any student is on it:
    deactivate it instead.
    """
    _ = admin
    await run_sync(service.delete_product, product_id)
    return {"message": "Product deleted successfully"}
