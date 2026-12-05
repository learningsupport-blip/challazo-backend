"""Signup V2 migration: dry run reports, --apply writes, reruns change nothing."""

import pytest

from app.utils.signup_v2_migration import MigrationError, format_report, migrate_students
from tests.signup_v2_fakes import FakeFirebase, add_product, seed_campuses, seed_products


def _firebase(with_products: bool = True) -> FakeFirebase:
    firebase = FakeFirebase()
    if with_products:
        seed_products(firebase)
    seed_campuses(firebase)
    firebase.set_document("users", "niat-1", {"role": "student", "college_type": "NIAT"})
    firebase.set_document("users", "non-1", {"role": "student", "college_type": "Non NIAT"})
    # No college_type: taken from the university.
    firebase.set_document("users", "uni-2", {"role": "student", "university_id": "uni-other"})
    firebase.set_document("users", "lost", {"role": "student"})
    firebase.set_document("users", "done", {"role": "student", "product_id": "already"})
    firebase.set_document("users", "admin", {"role": "admin"})
    return firebase


def test_dry_run_counts_and_writes_nothing():
    firebase = _firebase()
    before = {key: dict(value) for key, value in firebase.store.items()}
    result = migrate_students(firebase)
    assert result["applied"] is False
    assert result["students"] == 5
    assert result["already_on_a_product"] == 1
    assert result["to_niat"] == 1
    assert result["to_non_niat"] == 2
    assert result["skipped"] == ["lost"]
    assert firebase.store == before
    report = format_report(result)
    assert "dry run" in report
    assert "Would update -> NxtWave Academy: 2" in report


def test_dry_run_works_before_products_are_seeded():
    firebase = _firebase(with_products=False)
    result = migrate_students(firebase)
    assert result["to_niat"] == 1
    assert firebase.get_collection("products") == []


def test_apply_writes_products_and_completes_profiles():
    firebase = _firebase(with_products=False)
    result = migrate_students(firebase, apply=True)
    assert result["to_non_niat"] == 2
    niat = firebase.get_document("users", "niat-1")
    assert niat["product_name"] == "NIAT"
    assert niat["product_category"] == "NIAT"
    assert niat["is_nxtwave_student"] is True
    assert niat["profile_completed"] is True
    assert firebase.get_document("users", "uni-2")["product_name"] == "NxtWave Academy"
    assert "product_id" not in firebase.get_document("users", "lost")
    assert firebase.get_document("users", "done")["product_id"] == "already"

    again = migrate_students(firebase, apply=True)
    assert again["to_niat"] == 0
    assert again["to_non_niat"] == 0
    assert again["already_on_a_product"] == 4


def test_non_niat_product_can_be_chosen_and_must_be_non_niat():
    firebase = _firebase()
    result = migrate_students(firebase, apply=True, non_niat_product="NxtWave Launchpad")
    assert result["non_niat_product"] == "NxtWave Launchpad"
    assert firebase.get_document("users", "non-1")["product_name"] == "NxtWave Launchpad"

    firebase = _firebase()
    with pytest.raises(MigrationError, match="expected NON_NIAT"):
        migrate_students(firebase, non_niat_product="NIAT")
    with pytest.raises(MigrationError, match="not found"):
        migrate_students(firebase, non_niat_product="Nope")
    add_product(firebase, "Bootcamp", "NON_NIAT")
    assert migrate_students(firebase, non_niat_product="bootcamp")["to_non_niat"] == 2


def test_script_dry_run_prints_the_report(monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "migrate_signup_v2.py"
    spec = importlib.util.spec_from_file_location("migrate_signup_v2_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    firebase = _firebase()
    monkeypatch.setattr("app.services.firebase.FirebaseService", lambda: firebase)
    assert module.main([]) == 0
    out = capsys.readouterr().out
    assert "(dry run)" in out
    assert "Students found:            5" in out
    assert "product_id" not in firebase.get_document("users", "niat-1")
