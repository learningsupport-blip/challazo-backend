"""Products: admin CRUD, the one-General rule, delete guard, and the public list."""

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_product_service
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.middleware.auth_middleware import get_admin_user
from app.models.product_model import ProductCreateRequest, ProductUpdateRequest
from app.models.user_model import CurrentUser
from app.services.access_service import permission_for_path
from app.services.product_service import ProductService
from tests.signup_v2_fakes import FakeFirebase, seed_products


def _service() -> tuple[ProductService, FakeFirebase]:
    firebase = FakeFirebase()
    return ProductService(firebase=firebase), firebase


def test_seed_creates_the_four_defaults_once():
    service, firebase = _service()
    assert sorted(service.seed_defaults()) == [
        "General",
        "NIAT",
        "NxtWave Academy",
        "NxtWave Launchpad",
    ]
    assert service.seed_defaults() == []
    products = {item["name"]: item for item in service.list_products()}
    assert products["NIAT"]["category"] == "NIAT"
    assert products["NIAT"]["associate_all_niat_campuses"] is True
    assert products["NxtWave Academy"]["category"] == "NON_NIAT"
    assert products["General"]["category"] == "GENERAL"
    assert len(firebase.get_collection("products")) == 4


def test_seed_skips_a_default_whose_name_already_exists():
    service, _ = _service()
    service.create_product(ProductCreateRequest(name="niat", category="NIAT"))
    created = service.seed_defaults()
    assert "NIAT" not in created
    assert len([p for p in service.list_products() if p["name"].casefold() == "niat"]) == 1


def test_public_list_hides_general_and_inactive():
    service, _ = _service()
    products = seed_products(service.firebase)
    service.update_product(
        products["NxtWave Launchpad"]["id"], ProductUpdateRequest(is_active=False)
    )
    names = [item["name"] for item in service.list_signup_products()]
    assert names == ["NIAT", "NxtWave Academy"]


def test_only_one_general_product():
    service, _ = _service()
    seed_products(service.firebase)
    with pytest.raises(ConflictError) as exc:
        service.create_product(ProductCreateRequest(name="Open", category="GENERAL"))
    assert exc.value.code == "GENERAL_PRODUCT_EXISTS"

    other = service.create_product(ProductCreateRequest(name="Bootcamp", category="NON_NIAT"))
    with pytest.raises(ConflictError) as exc:
        service.update_product(other["id"], ProductUpdateRequest(category="GENERAL"))
    assert exc.value.code == "GENERAL_PRODUCT_EXISTS"


def test_general_product_cannot_be_deactivated_or_deleted():
    service, _ = _service()
    general = seed_products(service.firebase)["General"]
    with pytest.raises(ConflictError) as exc:
        service.update_product(general["id"], ProductUpdateRequest(is_active=False))
    assert exc.value.code == "GENERAL_PRODUCT_LOCKED"
    with pytest.raises(ConflictError) as exc:
        service.delete_product(general["id"])
    assert exc.value.code == "GENERAL_PRODUCT_LOCKED"


def test_associate_all_campuses_only_for_niat():
    service, _ = _service()
    with pytest.raises(BadRequestError) as exc:
        service.create_product(
            ProductCreateRequest(
                name="Academy 2", category="NON_NIAT", associate_all_niat_campuses=True
            )
        )
    assert exc.value.code == "ASSOCIATE_ALL_NIAT_ONLY"

    niat = service.create_product(
        ProductCreateRequest(name="NIAT 2", category="NIAT", associate_all_niat_campuses=True)
    )
    moved = service.update_product(niat["id"], ProductUpdateRequest(category="NON_NIAT"))
    assert moved["associate_all_niat_campuses"] is False
    with pytest.raises(BadRequestError) as exc:
        service.update_product(niat["id"], ProductUpdateRequest(associate_all_niat_campuses=True))
    assert exc.value.code == "ASSOCIATE_ALL_NIAT_ONLY"


def test_duplicate_name_is_refused():
    service, _ = _service()
    service.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    with pytest.raises(ConflictError) as exc:
        service.create_product(ProductCreateRequest(name=" academy ", category="NON_NIAT"))
    assert exc.value.code == "PRODUCT_EXISTS"


def test_delete_refused_while_students_use_the_product():
    service, firebase = _service()
    product = service.create_product(ProductCreateRequest(name="Academy", category="NON_NIAT"))
    firebase.set_document("users", "s1", {"role": "student", "product_id": product["id"]})
    with pytest.raises(ConflictError) as exc:
        service.delete_product(product["id"])
    assert exc.value.code == "PRODUCT_HAS_USERS"
    with pytest.raises(ConflictError) as exc:
        service.update_product(product["id"], ProductUpdateRequest(category="NIAT"))
    assert exc.value.code == "PRODUCT_HAS_USERS"

    firebase.delete_document("users", "s1")
    service.delete_product(product["id"])
    with pytest.raises(NotFoundError) as exc:
        service.require_product(product["id"])
    assert exc.value.code == "PRODUCT_NOT_FOUND"


def test_signup_product_rules():
    service, _ = _service()
    products = seed_products(service.firebase)
    assert service.require_signup_product(products["NIAT"]["id"])["name"] == "NIAT"
    with pytest.raises(BadRequestError) as exc:
        service.require_signup_product(None)
    assert exc.value.code == "PRODUCT_ID_REQUIRED"
    with pytest.raises(BadRequestError) as exc:
        service.require_signup_product(products["General"]["id"])
    assert exc.value.code == "PRODUCT_NOT_SELECTABLE"
    service.update_product(products["NxtWave Academy"]["id"], ProductUpdateRequest(is_active=False))
    with pytest.raises(BadRequestError) as exc:
        service.require_signup_product(products["NxtWave Academy"]["id"])
    assert exc.value.code == "PRODUCT_INACTIVE"
    with pytest.raises(NotFoundError):
        service.require_signup_product("missing")


def test_product_routes_public_and_admin():
    from app.main import app

    firebase = FakeFirebase()
    service = ProductService(firebase=firebase)
    seed_products(firebase)
    admin = CurrentUser(user_id="admin-1", email="a@x.com", role="admin", name="Admin")
    app.dependency_overrides[get_product_service] = lambda: service
    app.dependency_overrides[get_admin_user] = lambda: admin
    try:
        client = TestClient(app)
        public = client.get("/products")
        assert public.status_code == 200
        assert {item["name"] for item in public.json()} == {
            "NIAT",
            "NxtWave Academy",
            "NxtWave Launchpad",
        }
        assert set(public.json()[0]) == {"id", "name", "category"}

        created = client.post("/products", json={"name": "Bootcamp", "category": "NON_NIAT"})
        assert created.status_code == 201
        product_id = created.json()["id"]

        patched = client.patch(f"/products/{product_id}", json={"is_active": False})
        assert patched.json()["is_active"] is False

        assert len(client.get("/products/admin").json()) == 5

        firebase.set_document("users", "s1", {"product_id": product_id})
        refused = client.delete(f"/products/{product_id}")
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "PRODUCT_HAS_USERS"
    finally:
        app.dependency_overrides.clear()


def test_custom_roles_need_product_management():
    assert permission_for_path("/products") == "product_management"
    assert permission_for_path("/products/abc") == "product_management"

