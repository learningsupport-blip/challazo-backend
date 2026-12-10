"""Submission fetch, list, ACL, enrich, and video streaming."""

from __future__ import annotations

from typing import Any

from app.models.user_model import CurrentUser
from app.services.team_service import ENROLLMENTS, TEAMS
from app.utils.gcs_video import (
    build_video_streaming_response,
    generate_signed_video_url,
    parse_gs_uri,
)
from app.services.scorecard import build_scorecard_skeleton
from app.services.submission.analysis import AnalysisMixin
from app.utils.hackathon_round import (
    round_leaderboard_published,
    submission_auto_ai_enabled,
    submission_github_ai_enabled,
    submission_round_index,
)


ADMIN_SUBMISSION_STATUSES = frozenset({"uploaded", "processing", "completed", "failed"})
ADMIN_REVIEW_STATUSES = frozenset({"none", "pending_review", "changes_requested", "approved"})
EVALUATOR_HANDED_IN = frozenset({"pending_review", "approved"})


def _evaluator_handed_in(submission: dict[str, Any]) -> bool:
    """True once this evaluator has submitted the review and is not waiting on a redo."""
    return (submission.get("review_status") or "none") in EVALUATOR_HANDED_IN


DEFAULT_SUBMISSION_PAGE_SIZE = 10
MAX_SUBMISSION_PAGE_SIZE = 100


def admin_queue_round_index(submission: dict[str, Any]) -> int:
    """Same round key the admin table uses: missing or 0 stays on round 0."""
    raw = submission.get("round_index")
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value or 0


def submission_counts_as_evaluated(submission: dict[str, Any]) -> bool:
    """Match the admin round card: published, scored, or AI status completed."""
    if submission.get("report_published"):
        return True
    if submission.get("final_score") is not None:
        return True
    if submission.get("review_score") is not None:
        return True
    return submission.get("status") == "completed"


class QueryMixin:
    def get_submission(
        self,
        submission_id: str,
        current_user: CurrentUser,
    ) -> dict[str, Any] | None:
        """
        Fetch a submission for the owner, a teammate, assigned evaluator, or admin.

        Evaluators may only access submissions assigned to them. Students may
        read their own docs and team submissions they are enrolled in.
        """
        submission = self.firebase.get_document(self.collection, submission_id)
        if not submission:
            return None

        if current_user.role in ("admin", "super_admin") or (
            "submissions" in (current_user.permissions or [])
        ):
            return {"id": submission_id, **submission}

        if submission.get("student_id") == current_user.user_id:
            return {"id": submission_id, **submission}

        if current_user.role == "student" and self._student_on_submission_team(
            submission, current_user.user_id
        ):
            return {"id": submission_id, **submission}

        if current_user.role == "evaluator":
            if submission.get("assigned_evaluator_id") == current_user.user_id:
                return {"id": submission_id, **submission}
            return None

        return None

    def get_submission_team(
        self,
        submission_id: str,
        current_user: CurrentUser,
    ) -> dict[str, Any] | None:
        """
        Roster for the team behind a submission.

        Access matches ``get_submission`` (admin, assignee, owner, teammate).
        Solo submissions (no ``hackathon_team_id``) return the submitter as the
        only member with ``is_solo=true`` rather than 404.
        """
        submission = self.get_submission(submission_id, current_user)
        if not submission:
            return None

        team_id = str(submission.get("hackathon_team_id") or "").strip() or None
        team_name = str(submission.get("team_name") or "").strip()
        if team_id:
            team_doc = self.firebase.get_document(TEAMS, team_id)
            if team_doc:
                members = self._project_submission_team_members(team_doc.get("members"))
                if members:
                    return {
                        "team_id": team_id,
                        "team_name": str(team_doc.get("team_name") or team_name or "Team"),
                        "is_solo": False,
                        "members": members,
                    }

        student_id = str(submission.get("student_id") or "").strip()
        return {
            "team_id": team_id,
            "team_name": team_name,
            "is_solo": team_id is None,
            "members": [self._solo_member_from_student(student_id, team_name)],
        }

    def _project_submission_team_members(self, raw: Any) -> list[dict[str, str]]:
        if isinstance(raw, dict):
            rows = [raw]
        elif isinstance(raw, list):
            rows = raw
        else:
            rows = []
        members: list[dict[str, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            user_id = str(item.get("user_id") or "").strip()
            if not user_id:
                continue
            role = str(item.get("role") or "member").strip().lower()
            if role not in ("leader", "member"):
                role = "member"
            # The roster does not store niat_id; read it from the user's profile.
            profile = self.user_service.get_user(user_id)
            profile = profile if isinstance(profile, dict) else {}
            members.append(
                {
                    "user_id": user_id,
                    "name": str(item.get("name") or "").strip() or user_id,
                    "email": str(item.get("email") or "").strip(),
                    "role": role,
                    "niat_id": str(profile.get("niat_id") or "").strip(),
                }
            )
        return members

    def _solo_member_from_student(self, student_id: str, fallback_name: str = "") -> dict[str, str]:
        profile = self.user_service.get_user(student_id) if student_id else None
        profile = profile if isinstance(profile, dict) else {}
        name = str(profile.get("name") or "").strip() or fallback_name or student_id
        email = str(profile.get("email") or "").strip()
        return {
            "user_id": student_id,
            "name": name,
            "email": email,
            "role": "leader",
            "niat_id": str(profile.get("niat_id") or "").strip(),
        }

    def assert_can_evaluate(
        self,
        submission: dict[str, Any],
        current_user: CurrentUser,
    ) -> None:
        """Admin, or the assigned evaluator, may start AI analysis."""
        if current_user.role in ("admin", "super_admin") or (
            "submissions" in (current_user.permissions or [])
        ):
            return
        if (
            current_user.role == "evaluator"
            and submission.get("assigned_evaluator_id") == current_user.user_id
        ):
            return
        raise ValueError("Only the assigned evaluator or an admin can evaluate this submission")

    def list_submissions_for_hackathon(
        self,
        hackathon_id: str,
        evaluator_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List submissions for a hackathon. Newest first. Optionally filter by assignee."""
        submissions = self.firebase.query_collection(
            self.collection,
            "hackathon_id",
            "==",
            hackathon_id.strip(),
        )
        if evaluator_id:
            submissions = [
                item for item in submissions if item.get("assigned_evaluator_id") == evaluator_id
            ]
        submissions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return submissions

    def paginate_hackathon_submissions(
        self,
        hackathon_id: str,
        *,
        page: int,
        page_size: int,
        round_index: int | None = None,
        status: str | None = None,
        review_status: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        """
        One page of a hackathon's submissions for the admin queue.

        ``round_summary`` counts every submission in the hackathon. ``total``
        and ``items`` honor round, AI status, review status, and search.
        Newest ``created_at`` first. A missing ``review_status`` matches ``none``.
        """
        if status is not None and status not in ADMIN_SUBMISSION_STATUSES:
            raise ValueError("status must be uploaded, processing, completed, or failed")
        if review_status is not None and review_status not in ADMIN_REVIEW_STATUSES:
            raise ValueError(
                "review_status must be none, pending_review, changes_requested, or approved"
            )

        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), MAX_SUBMISSION_PAGE_SIZE)
        needle = (q or "").strip().lower()

        submissions = self.list_submissions_for_hackathon(hackathon_id)
        summary_counts: dict[int, dict[str, int]] = {}
        for submission in submissions:
            index = admin_queue_round_index(submission)
            bucket = summary_counts.setdefault(index, {"total": 0, "evaluated": 0})
            bucket["total"] += 1
            if submission_counts_as_evaluated(submission):
                bucket["evaluated"] += 1

        filtered = [
            submission
            for submission in submissions
            if self._matches_admin_queue_filters(
                submission,
                round_index=round_index,
                status=status,
                review_status=review_status,
                needle=needle,
            )
        ]
        start = (page - 1) * page_size
        return {
            "items": filtered[start : start + page_size],
            "total": len(filtered),
            "page": page,
            "page_size": page_size,
            "round_summary": [
                {"round_index": index, "total": counts["total"], "evaluated": counts["evaluated"]}
                for index, counts in sorted(summary_counts.items())
            ],
        }

    @staticmethod
    def _matches_admin_queue_filters(
        submission: dict[str, Any],
        *,
        round_index: int | None,
        status: str | None,
        review_status: str | None,
        needle: str,
    ) -> bool:
        if round_index is not None and admin_queue_round_index(submission) != round_index:
            return False
        if status is not None and submission.get("status") != status:
            return False
        if (
            review_status is not None
            and (submission.get("review_status") or "none") != review_status
        ):
            return False
        if not needle:
            return True
        team_name = str(submission.get("team_name") or "").strip()
        if not team_name:
            team_name = str(submission.get("title") or "")
        theme_name = str(submission.get("theme_name") or submission.get("theme_chosen") or "")
        haystacks = (team_name, theme_name, str(submission.get("id") or ""))
        return any(needle in value.lower() for value in haystacks)

    def list_hackathons_with_submission_counts(
        self,
        evaluator_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Submissions tab: hackathons plus submission counts.

        When ``evaluator_id`` is set, only include hackathons that have at least
        one submission assigned to that evaluator, and count only those.
        """
        hackathons = self.hackathon_service.list_hackathons()

        # Phase 7: scoped query for evaluators; avoid loading themes on summary rows.
        if evaluator_id:
            submissions = self.firebase.query_collection(
                self.collection,
                "assigned_evaluator_id",
                "==",
                evaluator_id,
            )
        else:
            submissions = self.firebase.get_collection(self.collection)

        counts: dict[str, int] = {}
        completed_counts: dict[str, int] = {}
        for submission in submissions:
            hid = submission.get("hackathon_id")
            if not hid:
                continue
            counts[hid] = counts.get(hid, 0) + 1
            if evaluator_id and _evaluator_handed_in(submission):
                completed_counts[hid] = completed_counts.get(hid, 0) + 1

        summaries: list[dict[str, Any]] = []
        for hackathon in hackathons:
            enriched = self.hackathon_service.enrich_hackathon_for_submission_summary(hackathon)
            count = counts.get(enriched["id"], 0)
            if evaluator_id and count == 0:
                continue
            summaries.append(
                {
                    "hackathon_id": enriched["id"],
                    "name": enriched["name"],
                    "start_date": enriched["start_date"],
                    "end_date": enriched["end_date"],
                    "start_time": enriched.get("start_time") or "00:00",
                    "end_time": enriched.get("end_time") or "23:59",
                    "submission_count": count,
                    "banner_url": enriched.get("banner_url"),
                    "auto_ai_evaluation": bool(enriched.get("auto_ai_evaluation", False)),
                }
            )
            if evaluator_id:
                completed = completed_counts.get(enriched["id"], 0)
                summaries[-1]["completed_count"] = completed
                summaries[-1]["pending_count"] = count - completed
        return summaries

    def list_student_submissions(self, student_id: str) -> list[dict[str, Any]]:
        """
        List submissions this student may see: own docs (solo / leader) plus
        team submissions for every enrollment they belong to.
        """
        by_id: dict[str, dict[str, Any]] = {}
        for doc in self.firebase.query_collection(
            self.collection,
            "student_id",
            "==",
            student_id,
        ):
            sid = str(doc.get("id") or "").strip()
            if sid:
                by_id[sid] = doc

        for team_id in self._team_ids_for_student(student_id):
            for doc in self.firebase.query_collection(
                self.collection,
                "hackathon_team_id",
                "==",
                team_id,
            ):
                sid = str(doc.get("id") or "").strip()
                if sid:
                    by_id[sid] = doc

        submissions = list(by_id.values())
        submissions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return submissions

    def _team_ids_for_student(self, student_id: str) -> list[str]:
        """Team ids from ``hackathon_enrollments`` for this user (all rounds)."""
        uid = (student_id or "").strip()
        if not uid:
            return []
        enrollments = self.firebase.query_collection(ENROLLMENTS, "user_id", "==", uid)
        team_ids: list[str] = []
        seen: set[str] = set()
        for doc in enrollments or []:
            if not isinstance(doc, dict):
                continue
            team_id = str(doc.get("team_id") or "").strip()
            if not team_id or team_id in seen:
                continue
            seen.add(team_id)
            team_ids.append(team_id)
        return team_ids

    def _student_on_submission_team(self, submission: dict[str, Any], student_id: str) -> bool:
        """True when the submission belongs to a team this student enrolled in."""
        team_id = str(submission.get("hackathon_team_id") or "").strip()
        if not team_id:
            return False
        return team_id in set(self._team_ids_for_student(student_id))

    def list_all_submissions(self) -> list[dict[str, Any]]:
        """List every submission (admin review queue). Newest first."""
        submissions = self.firebase.get_collection(self.collection)
        submissions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return submissions

    def list_submissions_for_evaluator(self, evaluator_id: str) -> list[dict[str, Any]]:
        """List submissions assigned to a given evaluator. Newest first."""
        submissions = self.firebase.query_collection(
            self.collection,
            "assigned_evaluator_id",
            "==",
            evaluator_id,
        )
        submissions.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return submissions

    def enrich_submission_for_response(
        self,
        submission: dict[str, Any],
        current_user: CurrentUser | None = None,
        *,
        analysis_by_id: dict[str, dict[str, Any]] | None = None,
        hackathon_by_id: dict[str, dict[str, Any]] | None = None,
        storage_client: Any | None = None,
        check_video_exists: bool = False,
        scorecard_cache: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Attach a browser-playable HTTPS URL alongside the internal gs:// path."""
        enriched = dict(submission)
        enriched.setdefault("report_published", False)
        enriched.setdefault("assigned_evaluator_id", None)
        enriched.setdefault("assigned_evaluator_name", None)
        enriched.setdefault("assigned_at", None)
        enriched.setdefault("assigned_by", None)
        enriched.setdefault("assignment_history", [])
        enriched.setdefault("analyzed_by", None)
        enriched.setdefault("review_status", "none")
        enriched.setdefault("final_score", None)
        enriched.setdefault("evaluator_notes", None)
        enriched.setdefault("override_ai_scores", False)
        enriched.setdefault("evaluator_ai_overrides", None)
        enriched.setdefault("submitted_for_review_at", None)
        enriched.setdefault("submitted_for_review_by", None)
        enriched.setdefault("reviewed_at", None)
        enriched.setdefault("reviewed_by", None)
        enriched.setdefault("review_notes", None)
        enriched.setdefault("video_source", None)
        enriched.setdefault("mvp_link", None)
        enriched.setdefault("github_link", None)
        enriched.setdefault("field_answers", None)
        enriched.setdefault("scorecard", None)
        enriched.setdefault("manual_scores", None)
        enriched.setdefault("evaluation_source", "ai")
        if enriched.get("evaluation_source") not in ("ai", "manual"):
            enriched["evaluation_source"] = "ai"

        # Backfill hackathon fields for older submissions that predate the link.
        if not enriched.get("hackathon_id"):
            enriched["hackathon_id"] = ""
        hackathon: dict[str, Any] | None = None
        if enriched["hackathon_id"]:
            if hackathon_by_id is not None:
                hackathon = hackathon_by_id.get(enriched["hackathon_id"])
            else:
                hackathon = self.hackathon_service.get_hackathon(enriched["hackathon_id"])
        if not enriched.get("hackathon_name"):
            enriched["hackathon_name"] = "Unknown hackathon"
            if hackathon:
                enriched["hackathon_name"] = hackathon.get("name", "Unknown hackathon")

        auto_ai = submission_auto_ai_enabled(hackathon or {}, enriched)
        enriched["auto_ai_evaluation"] = auto_ai
        github_ai = submission_github_ai_enabled(hackathon or {}, enriched)
        enriched["github_ai_evaluation"] = github_ai
        enriched.setdefault("github_ai_status", "none")
        enriched.setdefault("github_ai_result", None)
        enriched.setdefault("github_ai_error", None)
        enriched.setdefault("round_index", 0)
        enriched.setdefault("round_title", "")
        enriched.setdefault("working_demo_video_required", True)

        # Migrate legacy theme_chosen → theme_name for older submissions.
        # Fill theme_description from the live theme when the snapshot is missing.
        if not enriched.get("theme_id"):
            enriched["theme_id"] = ""
        theme = None
        need_theme_lookup = (
            not enriched.get("theme_name") or not (enriched.get("theme_description") or "").strip()
        )
        if need_theme_lookup and enriched["theme_id"]:
            looked_up = self.theme_service.get_theme(enriched["theme_id"])
            if isinstance(looked_up, dict):
                theme = looked_up
        if not enriched.get("theme_name"):
            enriched["theme_name"] = enriched.get("theme_chosen") or "Unknown theme"
            if theme:
                enriched["theme_name"] = theme.get("name", "Unknown theme")
        if not (enriched.get("theme_description") or "").strip():
            enriched["theme_description"] = (
                (theme.get("description") or "").strip() if theme else ""
            )

        if not enriched.get("team_name"):
            enriched["team_name"] = enriched.get("title")
        if not enriched.get("team_name"):
            profile = self.user_service.get_user(enriched.get("student_id", ""))
            if profile:
                enriched["team_name"] = profile.get("team_name")

        video_path = enriched.get("video_path")
        if video_path:
            client = storage_client or self._storage_client()
            enriched["video_url"] = generate_signed_video_url(
                client,
                video_path,
                check_exists=check_video_exists,
            )
        else:
            enriched["video_url"] = None

        is_staff = bool(
            current_user
            and (
                current_user.role in ("admin", "super_admin", "evaluator")
                or "submissions" in (current_user.permissions or [])
            )
        )
        can_see_analysis = is_staff or self.student_can_view_report(enriched)

        analysis_id = enriched.get("analysis_id")
        if can_see_analysis and analysis_id:
            if analysis_by_id is not None:
                analysis_doc = analysis_by_id.get(analysis_id)
            else:
                analysis_doc = self.firebase.get_document(self.analysis_collection, analysis_id)
            if analysis_doc and analysis_doc.get("status") == "completed":
                enriched["analysis"] = {
                    "id": analysis_id,
                    "checklist": analysis_doc.get("checklist") or "",
                    "report": analysis_doc.get("report") or "",
                    "field_scores": analysis_doc.get("field_scores"),
                    "scorecard": analysis_doc.get("scorecard") or enriched.get("scorecard"),
                    "analyzed_at": analysis_doc["analyzed_at"],
                }
                if analysis_doc.get("scorecard") and not enriched.get("scorecard"):
                    enriched["scorecard"] = analysis_doc["scorecard"]
        elif (
            can_see_analysis and enriched.get("analysis") and isinstance(enriched["analysis"], dict)
        ):
            legacy = enriched["analysis"]
            if "id" not in legacy:
                enriched["analysis"] = {
                    **legacy,
                    "id": enriched.get("analysis_id") or enriched["id"],
                }
        else:
            # Hide analysis content from students until the admin publishes.
            enriched["analysis"] = None

        if not can_see_analysis:
            enriched["final_score"] = None
            enriched["evaluator_notes"] = None
            enriched["review_notes"] = None
            enriched["assignment_history"] = []

        can_start = False
        if current_user and (
            current_user.role in ("admin", "super_admin", "evaluator")
            or "submissions" in (current_user.permissions or [])
        ):
            try:
                self.assert_can_evaluate(enriched, current_user)
                can_start = True
            except ValueError:
                can_start = False
        enriched["show_ai_evaluation_button"] = (
            can_start and not auto_ai and enriched.get("status") != "processing"
        )
        github_url = AnalysisMixin._resolve_field_answer(enriched, "github_link")
        enriched["show_github_ai_evaluation_button"] = (
            can_start
            and github_ai
            and bool(github_url)
            and enriched.get("github_ai_status") != "processing"
        )
        if not is_staff:
            enriched["github_ai_result"] = None
            enriched["github_ai_error"] = None

        review_status = enriched.get("review_status") or "none"
        enriched["manual_evaluation_allowed"] = False
        if (
            is_staff
            and enriched.get("status") in ("failed", "uploaded")
            and review_status in ("none", "changes_requested")
        ):
            if not enriched.get("scorecard"):
                blank = self._blank_scorecard(hackathon, scorecard_cache)
                if blank:
                    enriched["scorecard"] = blank
                    enriched["manual_evaluation_allowed"] = True
            else:
                enriched["manual_evaluation_allowed"] = True

        round_index = submission_round_index(enriched)
        published_board = round_leaderboard_published(hackathon or {}, round_index)
        enriched["leaderboard_published"] = published_board
        enriched.setdefault("leaderboard_rank", None)
        enriched.setdefault("leaderboard_rank_label", None)

        return enriched

    def _blank_scorecard(
        self,
        hackathon: dict[str, Any] | None,
        cache: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Empty rubric so an evaluator can score every field without an AI report."""
        if not isinstance(hackathon, dict):
            return None
        key = str(hackathon.get("id") or "")
        if cache is not None and key in cache:
            return cache[key]
        skeleton = None
        loader = getattr(self, "_load_scoring_config", None)
        if callable(loader):
            _scoring, metrics = loader(hackathon)
            if metrics:
                skeleton = build_scorecard_skeleton(metrics)
        if cache is not None and key:
            cache[key] = skeleton
        return skeleton

    def attach_leaderboard_rank(
        self,
        enriched: dict[str, Any],
        current_user: CurrentUser | None = None,
    ) -> dict[str, Any]:
        """Attach competition rank for a single submission detail view."""
        from app.services.leaderboard_service import LeaderboardService

        is_staff = bool(
            current_user
            and (
                current_user.role in ("admin", "super_admin", "evaluator")
                or "submissions" in (current_user.permissions or [])
            )
        )
        rank_info = LeaderboardService(
            firebase=self.firebase,
            hackathon_service=self.hackathon_service,
            user_service=self.user_service,
        ).rank_for_submission(enriched, is_staff=is_staff)
        enriched.update(rank_info)
        return enriched

    def enrich_submissions_for_response(
        self,
        submissions: list[dict[str, Any]],
        current_user: CurrentUser | None = None,
    ) -> list[dict[str, Any]]:
        """
        Batch-enrich a submission list (Phase 7).

        Same JSON as calling ``enrich_submission_for_response`` per item, but
        analysis docs are fetched in one Firestore batch and one GCS client is
        reused for signed URLs.
        """
        if not submissions:
            return []

        is_staff = bool(
            current_user
            and (
                current_user.role in ("admin", "super_admin", "evaluator")
                or "submissions" in (current_user.permissions or [])
            )
        )
        analysis_ids: list[str] = []
        for submission in submissions:
            analysis_id = submission.get("analysis_id")
            if not analysis_id:
                continue
            if is_staff or self.student_can_view_report(submission):
                analysis_ids.append(analysis_id)

        analysis_by_id = self.firebase.get_documents(self.analysis_collection, analysis_ids)
        storage_client = self._storage_client()

        hackathon_ids = {sid for sid in (s.get("hackathon_id") for s in submissions) if sid}
        hackathon_by_id: dict[str, dict[str, Any]] = {}
        for hid in hackathon_ids:
            hackathon = self.hackathon_service.get_hackathon(hid)
            if hackathon:
                hackathon_by_id[hid] = hackathon

        scorecard_cache: dict[str, Any] = {}
        return [
            self.enrich_submission_for_response(
                submission,
                current_user=current_user,
                analysis_by_id=analysis_by_id,
                hackathon_by_id=hackathon_by_id,
                storage_client=storage_client,
                check_video_exists=False,
                scorecard_cache=scorecard_cache,
            )
            for submission in submissions
        ]

    def build_video_stream_response(
        self,
        submission: dict[str, Any],
        range_header: str | None,
    ):
        """Stream the submission video from GCS with optional Range support."""
        video_path = submission.get("video_path")
        if not video_path:
            raise ValueError("Submission has no stored video")

        bucket_name, object_name = parse_gs_uri(video_path)
        blob = self._storage_client().bucket(bucket_name).blob(object_name)
        if not blob.exists():
            raise ValueError("Video file not found in storage")

        content_type = submission.get("content_type", "video/mp4")
        return build_video_streaming_response(blob, content_type, range_header)
