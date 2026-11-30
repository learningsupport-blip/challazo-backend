"""Admin hackathon submission Excel and CSV export."""

import csv
import io
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.exceptions import NotFoundError
from app.models.user_model import CurrentUser
from app.services.hackathon_export_service import (
    EXPORT_COLUMNS,
    HackathonExportService,
)
from app.utils.time import IST


class FakeFirebase:
    def __init__(
        self,
        submissions: list[dict],
        teams: dict[str, dict] | None = None,
        analyses: dict[str, dict] | None = None,
    ) -> None:
        self.submissions = submissions
        self.teams = teams or {}
        self.analyses = analyses or {}

    def query_collection(self, collection, field, operator, value):
        if collection != "submissions" or field != "hackathon_id":
            return []
        return [item for item in self.submissions if item.get("hackathon_id") == value]

    def get_document(self, collection, document_id):
        if collection == "hackathon_teams":
            doc = self.teams.get(document_id)
            return dict(doc) if doc else None
        if collection == "analysis":
            doc = self.analyses.get(document_id)
            return dict(doc) if doc else None
        return None


class FakeScoring:
    def __init__(self, configs: dict[str, dict]) -> None:
        self.configs = configs

    def get_scoring_for_requirement(self, requirement_id: str):
        return self.configs.get(requirement_id)


class FakeHackathonService:
    def __init__(self, hackathon: dict | None) -> None:
        self.hackathon = hackathon

    def get_hackathon(self, hackathon_id: str):
        if not self.hackathon or self.hackathon.get("id") != hackathon_id:
            return None
        return dict(self.hackathon)


class FakeUserService:
    def __init__(self, users: dict[str, dict]) -> None:
        self.users = users

    def get_user(self, user_id: str):
        return self.users.get(user_id)


def _service(
    *,
    hackathon: dict | None,
    submissions: list[dict],
    users: dict[str, dict] | None = None,
    teams: dict[str, dict] | None = None,
    analyses: dict[str, dict] | None = None,
    scoring: dict[str, dict] | None = None,
) -> HackathonExportService:
    return HackathonExportService(
        firebase=FakeFirebase(submissions, teams, analyses),
        hackathon_service=FakeHackathonService(hackathon),
        user_service=FakeUserService(users or {}),
        metric_scoring_service=FakeScoring(scoring or {}),
    )


def test_export_includes_all_submissions_and_full_fields():
    hackathon = {
        "id": "hack-1",
        "name": "Summer Hack",
        "start_date": "2026-09-01",
        "end_date": "2026-09-30",
        "timeline": [
            {"title": "Round 1", "max_team_size": 2},
            {"title": "Round 2", "max_team_size": 1},
        ],
    }
    submissions = [
        {
            "id": "sub-team",
            "hackathon_id": "hack-1",
            "round_index": 0,
            "round_title": "Round 1",
            "student_id": "leader-1",
            "hackathon_team_id": "team-1",
            "team_name": "Alpha",
            "theme_id": "theme-1",
            "theme_name": "AI",
            "problem_statement": "Problem A",
            "solution_description": "Solution A",
            "mvp_link": "https://demo.example.com",
            "github_link": "https://github.com/example/a",
            "field_answers": {"custom_metric": "High"},
            "video_path": "gs://bucket/videos/team.mp4",
            "video_source": "uploaded",
            "source_filename": "demo.mp4",
            "status": "uploaded",
            "review_status": "none",
            "working_demo_video_required": True,
            "created_at": "2026-09-10T10:00:00+05:30",
            "updated_at": "2026-09-10T10:00:00+05:30",
        },
        {
            "id": "sub-no-video",
            "hackathon_id": "hack-1",
            "round_index": 0,
            "round_title": "Round 1",
            "student_id": "solo-2",
            "theme_name": "Web",
            "problem_statement": "Text only problem",
            "solution_description": "Text only solution",
            "mvp_link": "https://mvp.example.com",
            "working_demo_video_required": False,
            "video_path": None,
            "status": "uploaded",
            "created_at": "2026-09-11T10:00:00+05:30",
            "updated_at": "2026-09-11T10:00:00+05:30",
        },
        {
            "id": "sub-solo",
            "hackathon_id": "hack-1",
            "round_index": 1,
            "round_title": "Round 2",
            "student_id": "solo-1",
            "team_name": "Solo Student",
            "theme_name": "Mobile",
            "problem_statement": "P2",
            "solution_description": "S2",
            "github_link": "https://github.com/example/solo",
            "video_path": "gs://bucket/videos/solo.mp4",
            "created_at": "2026-09-12T10:00:00+05:30",
            "updated_at": "2026-09-12T10:00:00+05:30",
        },
    ]
    users = {
        "leader-1": {
            "name": "Leader One",
            "email": "leader@example.com",
            "niat_id": "N1",
            "mobile_no": "+919999999999",
            "university": "NIAT",
        },
        "solo-1": {
            "name": "Solo Student",
            "email": "solo@example.com",
            "niat_id": "N2",
            "mobile_no": "+918888888888",
            "university": "NIAT",
        },
        "solo-2": {
            "name": "Text Only",
            "email": "text@example.com",
            "niat_id": "N3",
        },
    }
    teams = {
        "team-1": {
            "team_name": "Alpha Squad",
            "members": [
                {
                    "user_id": "leader-1",
                    "name": "Leader One",
                    "email": "leader@example.com",
                    "role": "leader",
                },
                {
                    "user_id": "member-1",
                    "name": "Member One",
                    "email": "member@example.com",
                    "role": "member",
                },
            ],
        }
    }
    svc = _service(
        hackathon=hackathon,
        submissions=submissions,
        users=users,
        teams=teams,
    )
    content, filename = svc.build_export_workbook("hack-1")
    assert filename.endswith(".xlsx")

    workbook = load_workbook(io.BytesIO(content))
    round1 = workbook["Round 1"]
    headers = [cell.value for cell in round1[1]]
    assert headers == list(EXPORT_COLUMNS)

    round1_rows = list(round1.iter_rows(min_row=2, values_only=True))
    assert len(round1_rows) == 2

    team_row = next(row for row in round1_rows if row[0] == "sub-team")
    assert team_row[headers.index("Problem Statement")] == "Problem A"
    assert team_row[headers.index("MVP Link")] == "https://demo.example.com"
    assert team_row[headers.index("GitHub Link")] == "https://github.com/example/a"
    assert team_row[headers.index("Has Video")] == "Yes"
    assert team_row[headers.index("Video GCS Path")] == "gs://bucket/videos/team.mp4"
    assert '"custom_metric"' in team_row[headers.index("Additional Field Answers (JSON)")]

    text_row = next(row for row in round1_rows if row[0] == "sub-no-video")
    assert text_row[headers.index("Has Video")] == "No"
    assert (text_row[headers.index("Video GCS Path")] or "") == ""
    assert text_row[headers.index("MVP Link")] == "https://mvp.example.com"


def test_export_missing_hackathon_raises():
    svc = _service(hackathon=None, submissions=[])
    with pytest.raises(NotFoundError) as exc:
        svc.build_export_workbook("missing")
    assert exc.value.code == "HACKATHON_NOT_FOUND"
    with pytest.raises(NotFoundError):
        svc.build_export_csv("missing")


def _csv_rows(content: bytes) -> list[list[str]]:
    assert content.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))


def test_csv_flattens_rounds_and_score_columns():
    hackathon = {
        "id": "hack-1",
        "name": "Summer Hack",
        "timeline": [
            {"title": "Round 1", "max_team_size": 2, "evaluation_requirement_id": "req-a"},
            {"title": "Round 2", "max_team_size": 1, "evaluation_requirement_id": "req-b"},
        ],
    }
    submissions = [
        {
            "id": "sub-team",
            "hackathon_id": "hack-1",
            "round_index": 0,
            "student_id": "leader-1",
            "hackathon_team_id": "team-1",
            "problem_statement": "=cmd",
            "video_path": "gs://bucket/videos/team.mp4",
            "final_score": 80,
            "override_ai_scores": True,
            "github_ai_status": "completed",
            "github_ai_result": {"score": 18, "rationale": "Public repo"},
            "analysis_id": "analysis-1",
            "scorecard": {
                "computed_total": 80,
                "max_total": 100,
                "metrics": [
                    {
                        "field_key": "problem_statement",
                        "field_label": "Problem Statement",
                        "score": 12,
                        "max_score": 15,
                        "source": "ai",
                        "rationale": "Clear problem",
                    }
                ],
            },
            "created_at": "2026-09-10T10:00:00+05:30",
        },
        {
            "id": "sub-no-video",
            "hackathon_id": "hack-1",
            "round_index": 0,
            "student_id": "solo-2",
            "video_path": None,
            "created_at": "2026-09-11T10:00:00+05:30",
        },
        {
            "id": "sub-solo",
            "hackathon_id": "hack-1",
            "round_index": 1,
            "student_id": "solo-1",
            "scorecard": {
                "metrics": [
                    {
                        "field_key": "video_explanation",
                        "field_label": "Video Explanation",
                        "score": 10,
                        "max_score": 20,
                        "source": "evaluator",
                    }
                ]
            },
            "created_at": "2026-09-12T10:00:00+05:30",
        },
    ]
    users = {
        "leader-1": {
            "name": "Leader One",
            "email": "leader@example.com",
            "mobile_no": "+919999999999",
        },
        "solo-1": {"name": "Solo Student", "email": "solo@example.com"},
        "solo-2": {"name": "Text Only", "email": "text@example.com"},
    }
    teams = {
        "team-1": {
            "team_name": "Alpha Squad",
            "members": [
                {"name": "Leader One", "email": "leader@example.com", "role": "leader"},
            ],
        }
    }
    scoring = {
        "req-a": {
            "metrics": [
                {
                    "field_key": "problem_statement",
                    "field_label": "Problem Statement",
                    "max_score": 15,
                }
            ]
        },
        "req-b": {
            "metrics": [
                {
                    "field_key": "video_explanation",
                    "field_label": "Video Explanation",
                    "max_score": 20,
                }
            ]
        },
    }
    analyses = {
        "analysis-1": {
            "strengths": ["Clear demo", "Working MVP"],
            "report": (
                "## Video Summary\nStudents explained the demo.\n\n"
                "## Discrepancies & Issues\n- Missed the edge case\n- None noted.\n"
            ),
        }
    }
    svc = _service(
        hackathon=hackathon,
        submissions=submissions,
        users=users,
        teams=teams,
        analyses=analyses,
        scoring=scoring,
    )
    frozen = datetime(2026, 11, 30, 11, 5, tzinfo=IST)
    with patch("app.services.hackathon_export_service.now_ist", return_value=frozen):
        content, filename = svc.build_export_csv("hack-1")

    assert filename == "submissions-summer-hack-20261130-1105.csv"
    rows = _csv_rows(content)
    headers = rows[0]
    assert headers[: len(EXPORT_COLUMNS)] == list(EXPORT_COLUMNS)
    assert headers[len(EXPORT_COLUMNS) : len(EXPORT_COLUMNS) + 2] == [
        "Scorecard Total",
        "Scorecard Max",
    ]
    assert "Problem Statement Score" in headers
    assert "Video Explanation Score" in headers
    assert headers[-1] == "Evaluation Rationale (JSON)"

    assert [row[0] for row in rows[1:]] == ["sub-team", "sub-no-video", "sub-solo"]
    team = dict(zip(headers, rows[1]))
    blank = dict(zip(headers, rows[2]))
    solo = dict(zip(headers, rows[3]))

    assert team["Problem Statement"] == "'=cmd"
    assert team["Submitter Mobile"].startswith("'+")
    assert team["Final Score"] == "80"
    assert team["Scorecard Total"] == "80"
    assert team["Scorecard Max"] == "100"
    assert team["Problem Statement Score"] == "12"
    assert team["Problem Statement Max"] == "15"
    assert team["Problem Statement Source"] == "ai"
    assert team["Video Explanation Score"] == ""
    assert team["AI Scores Overridden"] == "Yes"
    assert team["AI Verdict"] == "Students explained the demo."
    assert team["AI Strengths"] == "Clear demo; Working MVP"
    assert team["AI Improvements"] == "Missed the edge case"
    assert team["GitHub AI Status"] == "completed"
    assert team["GitHub AI Score"] == "18"
    assert team["GitHub AI Summary"] == "Public repo"
    assert "Clear problem" in team["Evaluation Rationale (JSON)"]

    assert blank["Has Video"] == "No"
    assert blank["Final Score"] == ""
    assert blank["Problem Statement Score"] == ""
    assert blank["Problem Statement Max"] == "15"
    assert blank["Video Explanation Score"] == ""
    assert blank["Video Explanation Max"] == ""
    assert blank["AI Scores Overridden"] == ""

    assert solo["Video Explanation Score"] == "10"
    assert solo["Video Explanation Source"] == "manual"
    assert solo["Problem Statement Score"] == ""
    assert solo["Problem Statement Max"] == ""


def test_csv_route_returns_the_file_and_rejects_unknown_hackathons():
    svc = _service(
        hackathon={"id": "hack-1", "name": "Summer Hack", "timeline": []},
        submissions=[],
    )
    missing = _service(hackathon=None, submissions=[])
    admin = CurrentUser(user_id="admin-1", email="admin@example.com", role="admin", name="Admin")
    student = CurrentUser(
        user_id="student-1",
        email="student@example.com",
        role="student",
        name="Student",
    )

    from app.dependencies import get_hackathon_export_service
    from app.main import app
    from app.middleware.auth_middleware import get_admin_user, get_current_user

    app.dependency_overrides[get_admin_user] = lambda: admin
    app.dependency_overrides[get_hackathon_export_service] = lambda: svc
    try:
        with (
            patch("app.main.DatabaseSeeder") as seeder_cls,
            patch("app.dependencies.init_app_container", return_value=MagicMock()),
        ):
            seeder_cls.return_value.seed_all.return_value = True
            client = TestClient(app)
            downloaded = client.get("/submissions/admin/hackathons/hack-1/export/csv")
            app.dependency_overrides[get_hackathon_export_service] = lambda: missing
            unknown = client.get("/submissions/admin/hackathons/missing/export/csv")
    finally:
        app.dependency_overrides.clear()

    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "text/csv; charset=utf-8"
    assert 'filename="submissions-summer-hack-' in downloaded.headers["content-disposition"]
    assert unknown.status_code == 404

    app.dependency_overrides[get_current_user] = lambda: student
    try:
        with (
            patch("app.main.DatabaseSeeder") as seeder_cls,
            patch("app.dependencies.init_app_container", return_value=MagicMock()),
        ):
            seeder_cls.return_value.seed_all.return_value = True
            client = TestClient(app)
            forbidden = client.get("/submissions/admin/hackathons/hack-1/export/csv")
    finally:
        app.dependency_overrides.clear()
    assert forbidden.status_code == 403
