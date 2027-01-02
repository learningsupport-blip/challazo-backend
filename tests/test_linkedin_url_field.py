"""The linkedin_url requirement field: the answer must link to a LinkedIn post."""

from unittest.mock import MagicMock, patch

import pytest

from app.exceptions import http_exception_from_value_error
from app.models.evaluation_requirement_model import RequirementField
from app.services.submission_service import SubmissionService
from app.utils.linkedin import LINKEDIN_POST_ERROR, is_linkedin_post_url

GOOD_LINKS = [
    "https://www.linkedin.com/posts/asha-rao_hackathon-demo-activity-7190000000000000000-AbCd",
    "https://linkedin.com/posts/asha-rao_hackathon-activity-7190000000000000000-AbCd",
    "http://www.linkedin.com/posts/asha-rao_hackathon-activity-7190000000000000000-AbCd",
    "https://in.linkedin.com/posts/asha-rao_hackathon-activity-7190000000000000000-AbCd",
    "https://www.linkedin.com/posts/asha-rao_hackathon-activity-719/",
    "https://www.linkedin.com/posts/asha-rao_hackathon-activity-719?utm_source=share",
    "https://www.linkedin.com/feed/update/urn:li:activity:7190000000000000000",
    "https://www.linkedin.com/feed/update/urn:li:activity:7190000000000000000/",
    "https://www.linkedin.com/feed/update/urn:li:share:7190000000000000000",
    "https://www.linkedin.com/feed/update/urn:li:ugcPost:7190000000000000000?utm_medium=x",
    "https://www.linkedin.com/feed/update/urn%3Ali%3Aactivity%3A7190000000000000000",
    "  https://www.linkedin.com/posts/asha-rao_demo-activity-719  ",
]

BAD_LINKS = [
    "https://www.linkedin.com/in/asha-rao",
    "https://www.linkedin.com/in/asha-rao/recent-activity/all/",
    "https://www.linkedin.com/company/nxtwave",
    "https://www.linkedin.com/",
    "https://www.linkedin.com/posts/",
    "https://www.linkedin.com/feed/",
    "https://www.linkedin.com/feed/update/urn:li:activity:abc",
    "https://www.linkedin.com/feed/update/urn:li:comment:7190000000000000000",
    "https://lnkd.in/gAbCdEf",
    "https://github.com/asha/demo",
    "https://www.linkedin.com.evil.com/posts/asha-rao_demo-activity-719",
    "https://notlinkedin.com/posts/asha-rao_demo-activity-719",
    "https://user@www.linkedin.com/posts/asha-rao_demo-activity-719",
    "ftp://www.linkedin.com/posts/asha-rao_demo-activity-719",
    "www.linkedin.com/posts/asha-rao_demo-activity-719",
    "linkedin",
    "",
    None,
]


@pytest.mark.parametrize("link", GOOD_LINKS)
def test_post_links_are_accepted(link):
    assert is_linkedin_post_url(link) is True


@pytest.mark.parametrize("link", BAD_LINKS)
def test_other_links_are_rejected(link):
    assert is_linkedin_post_url(link) is False


def test_admins_can_pick_the_linkedin_url_type():
    field = RequirementField(label="LinkedIn post", field_type="linkedin_url")
    assert (field.key, field.field_type) == ("linkedin_post", "linkedin_url")


# ----- student submission ------------------------------------------------------


def _service() -> SubmissionService:
    with patch.object(SubmissionService, "__init__", lambda self: None):
        service = SubmissionService()
    service.collection = "submissions"
    service.analysis_collection = "analysis"
    service.bucket_name = "test-bucket"
    service.firebase = MagicMock()
    service.firebase.query_collection.return_value = []
    service.firebase.get_document.return_value = None
    service.hackathon_service = MagicMock()
    service.hackathon_service.get_hackathon.return_value = {
        "id": "hack-1",
        "name": "H",
        "theme_ids": ["theme-1"],
        "timeline": [{"title": "Round 1", "working_demo_video_required": False}],
    }
    service.hackathon_service.round_evaluation_requirement.return_value = {
        "id": "req-1",
        "fields": [
            {"key": "problem_statement", "field_type": "textarea"},
            {"key": "linkedin_post", "field_type": "linkedin_url", "is_required": False},
        ],
    }
    service.theme_service = MagicMock()
    service.theme_service.get_theme.return_value = {"id": "theme-1", "name": "T"}
    service._validate_configuration = MagicMock()
    service._resolve_submission_team = MagicMock(return_value=("Team", None))
    service._persist_new_submission = MagicMock(side_effect=lambda sid, doc: {"id": sid, **doc})
    return service


def _submit(service, answers):
    return service.create_submission_from_upload(
        student=MagicMock(user_id="student-1"),
        problem_statement="Problem",
        solution_description="Solution",
        hackathon_id="hack-1",
        theme_id="theme-1",
        field_answers=answers,
    )


@pytest.mark.parametrize(
    "link",
    ["https://www.linkedin.com/in/asha-rao", "https://lnkd.in/gAbCdEf", "not a link"],
)
def test_submission_with_a_bad_linkedin_link_is_a_400(link):
    service = _service()

    with pytest.raises(ValueError) as exc:
        _submit(service, {"linkedin_post": link})

    assert str(exc.value) == LINKEDIN_POST_ERROR
    http = http_exception_from_value_error(exc.value)
    assert (http.status_code, http.detail) == (400, LINKEDIN_POST_ERROR)
    service._persist_new_submission.assert_not_called()


def test_multipart_submission_checks_the_link_before_any_upload():
    service = _service()
    service._upload_bytes = MagicMock()

    with pytest.raises(ValueError, match="LinkedIn post link"):
        service.create_submission(
            student=MagicMock(user_id="student-1"),
            problem_statement="Problem",
            solution_description="Solution",
            hackathon_id="hack-1",
            theme_id="theme-1",
            video=("demo.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
            field_answers={"linkedin_post": "https://www.linkedin.com/company/nxtwave"},
        )

    service._upload_bytes.assert_not_called()
    service._persist_new_submission.assert_not_called()


@pytest.mark.parametrize(
    "answers",
    [
        {"linkedin_post": "https://www.linkedin.com/posts/asha-rao_demo-activity-719"},
        {"linkedin_post": ""},
        {},
        None,
    ],
)
def test_submission_with_a_post_link_or_no_link_is_saved(answers):
    service = _service()

    saved = _submit(service, answers)

    service._persist_new_submission.assert_called_once()
    if answers and answers.get("linkedin_post"):
        assert saved["field_answers"]["linkedin_post"] == answers["linkedin_post"]


def test_a_url_field_is_not_checked_as_linkedin():
    service = _service()
    service.hackathon_service.round_evaluation_requirement.return_value = {
        "fields": [{"key": "mvp_link", "field_type": "url"}]
    }

    _submit(service, {"mvp_link": "https://example.com/demo"})

    service._persist_new_submission.assert_called_once()
