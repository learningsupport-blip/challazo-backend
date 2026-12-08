"""documents_url: an optional documents link handled like hackathon_url."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.middleware.auth_middleware import get_admin_user
from app.models.hackathon_draft_model import HackathonDraftUpdateRequest
from app.models.hackathon_model import HackathonUpdateRequest
from app.models.user_model import CurrentUser
from app.services.hackathon_draft_service import HackathonDraftService
from tests.test_hackathon_registration import _complete_draft, _create, _world

DOCS = "https://docs.google.com/document/d/abc123/edit"


def test_create_with_and_without_documents_url():
    firebase, _, hackathons, _ = _world()
    with_link = _create(hackathons, documents_url=f"  {DOCS}  ")
    without = _create(hackathons)
    assert firebase.get_document("hackathons", with_link["id"])["documents_url"] == DOCS
    assert firebase.get_document("hackathons", without["id"])["documents_url"] is None
    assert _create(hackathons, documents_url="")["documents_url"] is None


def test_update_sets_and_clears_documents_url():
    firebase, _, hackathons, _ = _world()
    created = _create(hackathons, hackathon_url="https://example.com")
    hackathons.update_hackathon(created["id"], HackathonUpdateRequest(documents_url=DOCS))
    stored = firebase.get_document("hackathons", created["id"])
    assert stored["documents_url"] == DOCS
    assert stored["hackathon_url"] == "https://example.com"

    # Leaving it out keeps it; "" clears it.
    hackathons.update_hackathon(created["id"], HackathonUpdateRequest(name="Renamed"))
    assert firebase.get_document("hackathons", created["id"])["documents_url"] == DOCS
    hackathons.update_hackathon(created["id"], HackathonUpdateRequest(documents_url=""))
    assert firebase.get_document("hackathons", created["id"])["documents_url"] is None


@pytest.mark.parametrize("bad", ["docs.google.com/document/d/x", "ftp://x.com/f", "not a url"])
def test_invalid_documents_url_is_rejected(bad):
    with pytest.raises(ValidationError, match="documents_url must be a valid http"):
        HackathonUpdateRequest(documents_url=bad)
    with pytest.raises(ValidationError, match="documents_url must be a valid http"):
        HackathonDraftUpdateRequest(documents_url=bad)


def test_old_hackathon_reads_null():
    firebase, _, hackathons, _ = _world()
    created = _create(hackathons)
    stored = firebase.get_document("hackathons", created["id"])
    stored.pop("documents_url")
    firebase.set_document("hackathons", created["id"], stored)
    old = hackathons.get_hackathon(created["id"])
    assert hackathons.enrich_hackathon_for_response(old)["documents_url"] is None


def test_draft_saves_publishes_and_duplicates_documents_url():
    firebase, _, hackathons, service = _world()
    drafts = HackathonDraftService(
        firebase=firebase, hackathon_service=hackathons, registrations=service
    )
    draft = drafts.create_draft("admin-1", _complete_draft())
    assert draft["documents_url"] is None
    drafts.update_draft(draft["id"], HackathonDraftUpdateRequest(documents_url=DOCS))
    assert drafts.get_draft(draft["id"])["documents_url"] == DOCS

    published = drafts.publish_draft(draft["id"], "admin-1")
    assert firebase.get_document("hackathons", published["id"])["documents_url"] == DOCS

    copy = drafts.duplicate_hackathon(published["id"], "admin-1")
    assert copy["documents_url"] == DOCS


def _admin_client(overrides):
    from app.main import app

    app.dependency_overrides[get_admin_user] = lambda: CurrentUser(
        user_id="admin-1", email="a@x.com", role="admin", name="Admin"
    )
    app.dependency_overrides.update(overrides)
    return app, TestClient(app)


def test_routes_validate_documents_url():
    from app.dependencies import get_hackathon_draft_service, get_hackathon_service

    firebase, _, hackathons, service = _world()
    drafts = HackathonDraftService(
        firebase=firebase, hackathon_service=hackathons, registrations=service
    )
    created = _create(hackathons)
    draft = drafts.create_draft("admin-1", _complete_draft())
    app, client = _admin_client(
        {
            get_hackathon_service: lambda: hackathons,
            get_hackathon_draft_service: lambda: drafts,
        }
    )
    try:
        # Draft PATCH is a JSON body: a bad link is a 422.
        bad_draft = client.patch(f"/hackathons/drafts/{draft['id']}", json={"documents_url": "x"})
        assert bad_draft.status_code == 422
        good_draft = client.patch(f"/hackathons/drafts/{draft['id']}", json={"documents_url": DOCS})
        assert good_draft.json()["documents_url"] == DOCS

        # The edit form answers 400, the same as hackathon_url.
        bad_edit = client.patch(f"/hackathons/{created['id']}", data={"documents_url": "x"})
        assert bad_edit.status_code == 400
        edited = client.patch(f"/hackathons/{created['id']}", data={"documents_url": DOCS})
        assert edited.status_code == 200, edited.text
        assert edited.json()["documents_url"] == DOCS
    finally:
        app.dependency_overrides.clear()
