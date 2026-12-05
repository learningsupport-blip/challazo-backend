"""Product fields on user responses, the admin product filter, and the export column."""

import csv
import io

import pytest

from app.services.user_service import USER_EXPORT_HEADERS, UserService
from tests.signup_v2_fakes import FakeFirebase, seed_products


def _service() -> tuple[UserService, dict]:
    firebase = FakeFirebase()
    products = seed_products(firebase)
    niat, academy = products["NIAT"], products["NxtWave Academy"]
    for uid, product, created in (
        ("s1", niat, "2026-09-01T10:00:00+05:30"),
        ("s2", academy, "2026-09-02T10:00:00+05:30"),
        ("s3", None, "2026-09-03T10:00:00+05:30"),
    ):
        doc = {"role": "student", "name": uid, "email": f"{uid}@x.com", "created_at": created}
        if product:
            doc.update(
                product_id=product["id"],
                product_name=product["name"],
                product_category=product["category"],
                is_nxtwave_student=True,
            )
        firebase.set_document("users", uid, doc)
    return UserService(firebase=firebase), products


def test_user_response_has_product_fields_and_old_docs_default_safely():
    service, products = _service()
    with_product = service.to_user_response("s1", service.get_user("s1"))
    assert with_product.product_id == products["NIAT"]["id"]
    assert with_product.product_name == "NIAT"
    assert with_product.product_category == "NIAT"
    assert with_product.is_nxtwave_student is True
    old = service.to_user_response("s3", service.get_user("s3"))
    assert old.product_id is None
    assert old.product_category is None
    assert old.is_nxtwave_student is None
    assert old.profile_completed is True
    odd = service.to_user_response("x", {"role": "student", "product_category": "nonsense"})
    assert odd.product_category is None


def test_product_filter_keeps_only_that_product():
    service, products = _service()
    page = service.paginate_users(
        page=1, page_size=15, role="student", product_id=products["NxtWave Academy"]["id"]
    )
    assert [user["id"] for user in page["items"]] == ["s2"]
    assert page["total"] == 1


@pytest.mark.parametrize("bad", ["", "a/b", "missing"])
def test_unknown_product_filter_is_rejected(bad):
    service, _ = _service()
    with pytest.raises(ValueError):
        service.paginate_users(page=1, page_size=15, role="student", product_id=bad)


def test_export_has_a_product_column_last():
    service, products = _service()
    content, _ = service.export_users_csv(product_id=products["NIAT"]["id"])
    rows = list(csv.reader(io.StringIO(content.decode("utf-8").lstrip("﻿"))))
    assert rows[0] == list(USER_EXPORT_HEADERS)
    assert rows[0][-1] == "Product"
    assert len(rows) == 2
    assert rows[1][-1] == "NIAT"
