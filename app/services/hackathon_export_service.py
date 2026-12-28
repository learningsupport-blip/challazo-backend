"""
Export hackathon submission data for admins.

The workbook keeps one worksheet per timeline round. The CSV flattens every
round into one file and adds the scorecard columns. All submissions are
included (with or without video, evaluated or not).
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from app.exceptions import NotFoundError
from app.services.firebase import FirebaseService
from app.services.hackathon_service import HackathonService
from app.services.metric_scoring_service import MetricScoringService
from app.services.submission.base import SubmissionServiceBase
from app.services.team_service import TEAMS
from app.services.user_service import UserService
from app.utils.hackathon_round import requirement_id_on_round, resolve_team_bounds, round_title
from app.utils.phone import stored_mobile
from app.utils.time import now_ist, now_ist_iso


EXPORT_COLUMNS: tuple[str, ...] = (
    "Submission ID",
    "Round Index",
    "Round Title",
    "Participation Mode",
    "Team Name",
    "Hackathon Team ID",
    "Submitter Student ID",
    "Submitter Name",
    "Submitter Email",
    "Submitter NIAT ID",
    "Submitter College ID",
    "Submitter College Type",
    "Submitter Mobile",
    "Submitter University",
    "Member 1 Name",
    "Member 1 Email",
    "Member 1 Role",
    "Member 2 Name",
    "Member 2 Email",
    "Member 2 Role",
    "Member 3 Name",
    "Member 3 Email",
    "Member 3 Role",
    "Member 4 Name",
    "Member 4 Email",
    "Member 4 Role",
    "Member 5 Name",
    "Member 5 Email",
    "Member 5 Role",
    "Member 6 Name",
    "Member 6 Email",
    "Member 6 Role",
    "Additional Members",
    "Theme ID",
    "Theme Name",
    "Problem Statement",
    "Solution Description",
    "MVP Link",
    "GitHub Link",
    "Additional Field Answers (JSON)",
    "Demo Video Required",
    "Has Video",
    "Video GCS Path",
    "Video Source",
    "Video Filename",
    "Submission Status",
    "Review Status",
    "Final Score",
    "Report Published",
    "Assigned Evaluator",
    "Evaluator Notes",
    "Review Notes",
    "Auto AI Evaluation",
    "Submitted At",
    "Updated At",
)

_SHEET_BAD_CHARS = re.compile(r"[\[\]:*?/\\]")
_CSV_FORMULA_PREFIXES = "=+-@"
_SCORE_TAIL_COLUMNS = (
    "Scorecard Total",
    "Scorecard Max",
    "AI Scores Overridden",
    "AI Verdict",
    "AI Strengths",
    "AI Improvements",
    "GitHub AI Status",
    "GitHub AI Score",
    "GitHub AI Summary",
    "Evaluation Rationale (JSON)",
)


@dataclass(frozen=True)
class ExportSheetData:
    title: str
    headers: list[str]
    rows: list[list[Any]]


@dataclass(frozen=True)
class HackathonExportDataset:
    hackathon: dict[str, Any]
    submission_count: int
    sheets: list[ExportSheetData]


class HackathonExportService:
    def __init__(
        self,
        firebase: FirebaseService | None = None,
        hackathon_service: HackathonService | None = None,
        user_service: UserService | None = None,
        metric_scoring_service: MetricScoringService | None = None,
    ):
        self.firebase = firebase or FirebaseService()
        self.hackathon_service = hackathon_service or HackathonService(firebase=self.firebase)
        self.user_service = user_service or UserService(firebase=self.firebase)
        self.metric_scoring_service = metric_scoring_service or MetricScoringService(
            firebase=self.firebase
        )
        self.submissions_collection = SubmissionServiceBase.collection

    def build_export_workbook(self, hackathon_id: str) -> tuple[bytes, str]:
        """
        Build an ``.xlsx`` workbook for one hackathon.

        Returns ``(file_bytes, suggested_filename)``.
        """
        dataset = self.build_export_dataset(hackathon_id)
        hackathon = dataset.hackathon

        workbook = Workbook()
        workbook.remove(workbook.active)
        for sheet_data in dataset.sheets:
            sheet = workbook.create_sheet(title=sheet_data.title)
            if sheet_data.title == "Summary" and not sheet_data.headers:
                for row in sheet_data.rows:
                    sheet.append(row)
                sheet["A1"].font = Font(bold=True)
            else:
                self._write_sheet_values(sheet, sheet_data.headers, sheet_data.rows)

        buffer = io.BytesIO()
        workbook.save(buffer)
        safe_name = self._safe_filename_part(hackathon.get("name") or "hackathon")
        filename = f"{safe_name}_submissions_{now_ist_iso()[:10]}.xlsx"
        return buffer.getvalue(), filename

    def build_export_csv(self, hackathon_id: str) -> tuple[bytes, str]:
        """Every submission in the hackathon as one UTF-8 CSV, plus the filename.

        Round sheets are flattened into a single table. Score columns are the
        union of each round's metric-scoring config, then any extra metric that
        already appears on a submission. A metric that does not apply to a row
        is left blank.
        """
        dataset = self.build_export_dataset(hackathon_id)
        hackathon = dataset.hackathon
        submissions = self._submissions_for_hackathon(hackathon_id)
        ordered = self._ordered_submissions(hackathon, submissions)
        metrics = self._export_metrics(hackathon, [item[0] for item in ordered])
        metric_headers = self._metric_column_headers(metrics)
        headers = [
            *EXPORT_COLUMNS,
            _SCORE_TAIL_COLUMNS[0],
            _SCORE_TAIL_COLUMNS[1],
            *[header for triple in metric_headers for header in triple[1:]],
            *_SCORE_TAIL_COLUMNS[2:],
        ]

        buffer = io.StringIO()
        buffer.write("\ufeff")
        writer = csv.writer(buffer)
        writer.writerow(headers)
        for submission, round_index in ordered:
            base = self._build_row(submission, hackathon, round_index)
            analysis = self._analysis(submission)
            writer.writerow(
                [
                    *[self._csv_cell(value) for value in base],
                    *self._score_cells(submission, analysis, metrics, round_index),
                ]
            )

        slug = self._hackathon_slug(str(hackathon.get("name") or ""))
        filename = f"submissions-{slug}-{now_ist():%Y%m%d-%H%M}.csv"
        return buffer.getvalue().encode("utf-8"), filename

    def build_export_dataset(self, hackathon_id: str) -> HackathonExportDataset:
        hackathon = self.hackathon_service.get_hackathon(hackathon_id.strip())
        if not hackathon:
            raise NotFoundError("Hackathon not found", code="HACKATHON_NOT_FOUND")

        timeline = hackathon.get("timeline") or []
        submissions = self._submissions_for_hackathon(hackathon_id)
        by_round: dict[int, list[dict[str, Any]]] = {}
        for submission in submissions:
            round_index = int(submission.get("round_index") or 0)
            by_round.setdefault(round_index, []).append(submission)

        sheets: list[ExportSheetData] = [
            ExportSheetData(
                title="Summary",
                headers=[],
                rows=self._summary_rows(hackathon, len(submissions)),
            )
        ]

        if not timeline:
            rows = [
                self._build_row(submission, hackathon, 0)
                for submission in sorted(submissions, key=lambda item: item.get("created_at") or "")
            ]
            sheets.append(
                ExportSheetData(
                    title="Submissions",
                    headers=list(EXPORT_COLUMNS),
                    rows=rows,
                )
            )
        else:
            used_titles: set[str] = {"Summary"}
            for index, _round in enumerate(timeline):
                title = round_title(hackathon, index)
                sheet_name = self._unique_sheet_name(title, index, used_titles)
                round_submissions = sorted(
                    by_round.get(index, []),
                    key=lambda item: item.get("created_at") or "",
                )
                sheets.append(
                    ExportSheetData(
                        title=sheet_name,
                        headers=list(EXPORT_COLUMNS),
                        rows=[
                            self._build_row(submission, hackathon, index)
                            for submission in round_submissions
                        ],
                    )
                )

        return HackathonExportDataset(
            hackathon=hackathon,
            submission_count=len(submissions),
            sheets=sheets,
        )

    def _submissions_for_hackathon(self, hackathon_id: str) -> list[dict[str, Any]]:
        return self.firebase.query_collection(
            self.submissions_collection,
            "hackathon_id",
            "==",
            hackathon_id.strip(),
        )

    def _summary_rows(self, hackathon: dict[str, Any], export_count: int) -> list[list[Any]]:
        return [
            ["Hackathon", hackathon.get("name") or ""],
            ["Hackathon ID", hackathon.get("id") or ""],
            ["Start Date", hackathon.get("start_date") or ""],
            ["Start Time (IST)", hackathon.get("start_time") or "00:00"],
            ["End Date", hackathon.get("end_date") or ""],
            ["End Time (IST)", hackathon.get("end_time") or "23:59"],
            ["Exported At (IST)", now_ist_iso()],
            ["Total Submissions Exported", export_count],
            [
                "Note",
                "All submissions are included. Video GCS path is blank when no demo video.",
            ],
        ]

    def _write_sheet_values(
        self,
        sheet,
        headers: list[str],
        rows: list[list[Any]],
    ) -> None:
        if headers:
            sheet.append(headers)
            for cell in sheet[1]:
                cell.font = Font(bold=True)
        for row in rows:
            sheet.append(row)
        width_columns = headers or (rows[0] if rows else [])
        for index, _ in enumerate(width_columns, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = 18

    def _build_row(
        self,
        submission: dict[str, Any],
        hackathon: dict[str, Any],
        round_index: int,
    ) -> list[Any]:
        _, round_title_text, bounds = self._round_meta(hackathon, round_index)
        team_doc, team_id = self._load_team(submission.get("hackathon_team_id"))
        participation_mode = "Solo" if bounds.mode == "single" else "Team"

        submitter = self._profile(submission.get("student_id"))
        team_name = str(submission.get("team_name") or "").strip()
        if team_doc:
            team_name = str(team_doc.get("team_name") or team_name or "Team")
        elif not team_name and submitter:
            team_name = str(submitter.get("name") or "")

        members = self._team_members(team_doc, submitter, participation_mode)
        member_cells: list[str] = []
        for slot in range(6):
            if slot < len(members):
                member_cells.extend(
                    [
                        members[slot].get("name") or "",
                        members[slot].get("email") or "",
                        members[slot].get("role") or "",
                    ]
                )
            else:
                member_cells.extend(["", "", ""])
        extra_members = members[6:]
        member_cells.append(
            "; ".join(
                f"{member.get('name') or ''} <{member.get('email') or ''}>"
                for member in extra_members
            )
        )

        field_answers = submission.get("field_answers") or {}
        if not isinstance(field_answers, dict):
            field_answers = {}

        problem = self._submission_text(submission, field_answers, "problem_statement")
        solution = self._submission_text(submission, field_answers, "solution_description")
        mvp_link = self._submission_text(submission, field_answers, "mvp_link")
        github_link = self._submission_text(
            submission,
            field_answers,
            "github_link",
            fallback_keys=("project_github_link",),
        )
        extra_answers = self._extra_field_answers_json(
            field_answers,
            reserved={
                "problem_statement",
                "solution_description",
                "mvp_link",
                "github_link",
                "project_github_link",
            },
        )

        video_path = str(submission.get("video_path") or "").strip()
        has_video = bool(video_path.startswith("gs://"))

        return [
            submission.get("id") or "",
            submission.get("round_index", round_index),
            submission.get("round_title") or round_title_text,
            participation_mode,
            team_name,
            team_id or submission.get("hackathon_team_id") or "",
            submission.get("student_id") or "",
            submitter.get("name") if submitter else "",
            submitter.get("email") if submitter else "",
            submitter.get("niat_id") if submitter else "",
            submitter.get("college_id") if submitter else "",
            submitter.get("college_type") if submitter else "",
            stored_mobile(submitter) if submitter else "",
            submitter.get("university") if submitter else "",
            *member_cells,
            submission.get("theme_id") or "",
            submission.get("theme_name") or "",
            problem,
            solution,
            mvp_link,
            github_link,
            extra_answers,
            self._yes_no(submission.get("working_demo_video_required", True)),
            self._yes_no(has_video),
            video_path if has_video else "",
            submission.get("video_source") or "",
            submission.get("source_filename") or "",
            submission.get("status") or "",
            submission.get("review_status") or "",
            submission.get("final_score"),
            self._yes_no(submission.get("report_published")),
            submission.get("assigned_evaluator_name") or "",
            submission.get("evaluator_notes") or "",
            submission.get("review_notes") or "",
            self._yes_no(submission.get("auto_ai_evaluation")),
            submission.get("created_at") or "",
            submission.get("updated_at") or "",
        ]

    def _ordered_submissions(
        self,
        hackathon: dict[str, Any],
        submissions: list[dict[str, Any]],
    ) -> list[tuple[dict[str, Any], int]]:
        """Round order, oldest first inside a round. Rows outside the timeline stay."""
        timeline = hackathon.get("timeline") or []
        by_round: dict[int, list[dict[str, Any]]] = {}
        for submission in submissions:
            round_index = int(submission.get("round_index") or 0)
            by_round.setdefault(round_index, []).append(submission)

        def by_created(item: dict[str, Any]) -> str:
            return str(item.get("created_at") or "")

        if not timeline:
            return [
                (submission, int(submission.get("round_index") or 0))
                for submission in sorted(submissions, key=by_created)
            ]

        ordered: list[tuple[dict[str, Any], int]] = []
        seen: set[int] = set()
        for index, _round in enumerate(timeline):
            for submission in sorted(by_round.get(index, []), key=by_created):
                ordered.append((submission, index))
                seen.add(id(submission))
        for submission in sorted(submissions, key=by_created):
            if id(submission) not in seen:
                ordered.append((submission, int(submission.get("round_index") or 0)))
        return ordered

    def _export_metrics(
        self,
        hackathon: dict[str, Any],
        submissions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Union of scorecard metrics, definition order first.

        ``_round_indexes`` lists the rounds whose requirement defines the metric.
        A metric seen only on a submission has an empty set and is filled only
        on rows that actually store that score.
        """
        found: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def add(metric: dict[str, Any], round_index: int | None) -> None:
            key = str(metric.get("field_key") or "").strip()
            if not key:
                return
            if key not in found:
                found[key] = {**metric, "_round_indexes": set()}
                order.append(key)
            if round_index is not None:
                found[key]["_round_indexes"].add(round_index)

        for index, round_ in enumerate(hackathon.get("timeline") or []):
            requirement_id = requirement_id_on_round(round_)
            if not requirement_id:
                continue
            scoring = self.metric_scoring_service.get_scoring_for_requirement(requirement_id)
            for metric in (scoring or {}).get("metrics") or []:
                if isinstance(metric, dict):
                    add(metric, index)
        for submission in submissions:
            scorecard = (
                submission.get("scorecard") if isinstance(submission.get("scorecard"), dict) else {}
            )
            for metric in scorecard.get("metrics") or []:
                if isinstance(metric, dict):
                    add(metric, None)
            for metric in submission.get("field_scores") or []:
                if isinstance(metric, dict):
                    add(metric, None)
        return [found[key] for key in order]

    @staticmethod
    def _metric_column_headers(metrics: list[dict[str, Any]]) -> list[tuple[str, str, str, str]]:
        used: dict[str, str] = {}
        headers: list[tuple[str, str, str, str]] = []
        for metric in metrics:
            key = str(metric.get("field_key") or "").strip()
            label = str(metric.get("field_label") or key).strip() or key
            if label in used and used[label] != key:
                label = f"{label} ({key})"
            used[label] = key
            headers.append((key, f"{label} Score", f"{label} Max", f"{label} Source"))
        return headers

    def _score_cells(
        self,
        submission: dict[str, Any],
        analysis: dict[str, Any] | None,
        metrics: list[dict[str, Any]],
        round_index: int,
    ) -> list[str]:
        scorecard = submission.get("scorecard")
        if not isinstance(scorecard, dict):
            scorecard = (analysis or {}).get("scorecard") if isinstance(analysis, dict) else None
        if not isinstance(scorecard, dict):
            scorecard = {}
        field_scores = submission.get("field_scores")
        if not isinstance(field_scores, list):
            field_scores = (
                (analysis or {}).get("field_scores") if isinstance(analysis, dict) else None
            )
        if not isinstance(field_scores, list):
            field_scores = []

        by_key = self._scores_by_key(scorecard, field_scores)
        cells = [
            self._csv_cell(
                self._number_text(scorecard.get("computed_total", scorecard.get("total")))
            ),
            self._csv_cell(self._number_text(scorecard.get("max_total"))),
        ]
        for metric in metrics:
            key = str(metric.get("field_key") or "").strip()
            item = by_key.get(key) or {}
            defined_rounds = metric.get("_round_indexes") or set()
            applies = round_index in defined_rounds or key in by_key
            if not applies:
                cells.extend(["", "", ""])
                continue
            cells.extend(
                [
                    self._csv_cell(self._number_text(item.get("score"))),
                    self._csv_cell(
                        self._number_text(item.get("max_score", metric.get("max_score")))
                    ),
                    self._csv_cell(self._score_source(item)),
                ]
            )
        verdict, strengths, improvements = self._ai_narrative(analysis)
        github = submission.get("github_ai_result")
        if not isinstance(github, dict):
            github = {}
        overridden = ""
        if "override_ai_scores" in submission:
            overridden = self._yes_no(submission.get("override_ai_scores"))
        cells.extend(
            [
                self._csv_cell(overridden),
                self._csv_cell(verdict),
                self._csv_cell(strengths),
                self._csv_cell(improvements),
                self._csv_cell(submission.get("github_ai_status") or ""),
                self._csv_cell(self._number_text(github.get("score"))),
                self._csv_cell(github.get("summary") or github.get("rationale") or ""),
                self._csv_cell(self._rationale_json(scorecard, field_scores)),
            ]
        )
        return cells

    def _analysis(self, submission: dict[str, Any]) -> dict[str, Any] | None:
        analysis_id = str(submission.get("analysis_id") or "").strip()
        if not analysis_id:
            return None
        document = self.firebase.get_document(
            SubmissionServiceBase.analysis_collection, analysis_id
        )
        return document if isinstance(document, dict) else None

    @staticmethod
    def _scores_by_key(
        scorecard: dict[str, Any],
        field_scores: list[Any],
    ) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for item in field_scores:
            if isinstance(item, dict) and item.get("field_key"):
                found[str(item["field_key"])] = item
        for item in scorecard.get("metrics") or []:
            if isinstance(item, dict) and item.get("field_key"):
                found[str(item["field_key"])] = item
        return found

    @staticmethod
    def _score_source(item: dict[str, Any]) -> str:
        if item.get("score") is None and not item:
            return ""
        raw = str(item.get("source") or "").strip().lower()
        if raw in {"ai", "manual", "evaluator_override"}:
            return raw
        if raw == "evaluator":
            return "manual"
        if item.get("score") is None:
            return ""
        if item.get("scoring_mode") == "manual":
            return "manual"
        return "ai"

    @staticmethod
    def _rationale_json(scorecard: dict[str, Any], field_scores: list[Any]) -> str:
        rationales: dict[str, str] = {}
        for item in field_scores:
            if not isinstance(item, dict):
                continue
            key = str(item.get("field_key") or "").strip()
            text = str(item.get("rationale") or "").strip()
            if key and text:
                rationales[key] = text
        for item in scorecard.get("metrics") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("field_key") or "").strip()
            text = str(item.get("rationale") or "").strip()
            if key and text:
                rationales[key] = text
        if not rationales:
            return ""
        return json.dumps(rationales, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _ai_narrative(analysis: dict[str, Any] | None) -> tuple[str, str, str]:
        if not isinstance(analysis, dict):
            return "", "", ""
        verdict = HackathonExportService._first_text(
            analysis, "verdict", "overall_summary", "summary"
        )
        strengths = HackathonExportService._joined_text(analysis.get("strengths"))
        improvements = HackathonExportService._joined_text(analysis.get("improvements"))
        report = str(analysis.get("report") or "")
        if not verdict:
            verdict = HackathonExportService._markdown_section(report, "Video Summary")
        if not verdict:
            verdict = HackathonExportService._markdown_section(report, "Overall Assessment")
        if not improvements:
            improvements = HackathonExportService._markdown_section(
                report, "Discrepancies & Issues"
            )
        return verdict, strengths, improvements

    @staticmethod
    def _first_text(document: dict[str, Any], *keys: str) -> str:
        for key in keys:
            text = HackathonExportService._joined_text(document.get(key))
            if text:
                return text
        return ""

    @staticmethod
    def _joined_text(value: Any) -> str:
        if isinstance(value, list):
            parts = [str(item).strip() for item in value if str(item).strip()]
            return "; ".join(parts)
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _markdown_section(report: str, heading: str) -> str:
        marker = f"## {heading}"
        start = report.find(marker)
        if start < 0:
            return ""
        body = report[start + len(marker) :]
        next_heading = body.find("\n## ")
        if next_heading >= 0:
            body = body[:next_heading]
        lines: list[str] = []
        for line in body.splitlines():
            text = line.strip()
            if not text or text.startswith("Score:"):
                continue
            if text in {"- None noted.", "- No checklist comparison was returned."}:
                continue
            lines.append(text[2:].strip() if text.startswith("- ") else text)
        return "; ".join(line for line in lines if line)

    @staticmethod
    def _number_text(value: Any) -> str:
        if value is None or value == "":
            return ""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value).strip()
        if number.is_integer():
            return str(int(number))
        return str(number)

    @staticmethod
    def _csv_cell(value: Any) -> str:
        """Empty stays empty. A leading formula character is quoted for Excel."""
        if value is None:
            return ""
        text = str(value)
        if text.startswith(tuple(_CSV_FORMULA_PREFIXES)):
            return "'" + text
        return text

    @staticmethod
    def _hackathon_slug(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
        return slug or "hackathon"

    @staticmethod
    def _submission_text(
        submission: dict[str, Any],
        field_answers: dict[str, Any],
        key: str,
        *,
        fallback_keys: tuple[str, ...] = (),
    ) -> str:
        direct = submission.get(key)
        if direct is not None and str(direct).strip():
            return str(direct).strip()
        from_answers = field_answers.get(key)
        if from_answers is not None and str(from_answers).strip():
            return str(from_answers).strip()
        for alt in fallback_keys:
            alt_val = field_answers.get(alt)
            if alt_val is not None and str(alt_val).strip():
                return str(alt_val).strip()
        return ""

    @staticmethod
    def _extra_field_answers_json(
        field_answers: dict[str, Any],
        *,
        reserved: set[str],
    ) -> str:
        extra = {
            key: value
            for key, value in field_answers.items()
            if key not in reserved and value not in (None, "")
        }
        if not extra:
            return ""
        return json.dumps(extra, ensure_ascii=False)

    @staticmethod
    def _yes_no(value: Any) -> str:
        return "Yes" if bool(value) else "No"

    def _round_meta(self, hackathon: dict[str, Any], round_index: int):
        timeline = hackathon.get("timeline") or []
        if round_index < 0 or round_index >= len(timeline):
            return {}, f"Round {round_index + 1}", resolve_team_bounds({"max_team_size": 1})
        round_ = timeline[round_index]
        if not isinstance(round_, dict):
            round_ = dict(round_)
        title = str(round_.get("title") or f"Round {round_index + 1}")
        return round_, title, resolve_team_bounds(round_)

    def _load_team(self, team_id: str | None) -> tuple[dict[str, Any] | None, str | None]:
        if not team_id:
            return None, None
        doc = self.firebase.get_document(TEAMS, str(team_id))
        return (doc, str(team_id)) if doc else (None, str(team_id))

    def _profile(self, user_id: str | None) -> dict[str, Any]:
        if not user_id:
            return {}
        return self.user_service.get_user(str(user_id)) or {}

    def _team_members(
        self,
        team_doc: dict[str, Any] | None,
        submitter: dict[str, Any],
        participation_mode: str,
    ) -> list[dict[str, str]]:
        if participation_mode == "Solo":
            if not submitter:
                return []
            return [
                {
                    "name": str(submitter.get("name") or ""),
                    "email": str(submitter.get("email") or ""),
                    "role": "solo",
                }
            ]

        if team_doc:
            members = team_doc.get("members") or []
            return [
                {
                    "name": str(member.get("name") or ""),
                    "email": str(member.get("email") or ""),
                    "role": str(member.get("role") or "member"),
                }
                for member in members
            ]

        if submitter:
            return [
                {
                    "name": str(submitter.get("name") or ""),
                    "email": str(submitter.get("email") or ""),
                    "role": "leader",
                }
            ]
        return []

    @staticmethod
    def _unique_sheet_name(title: str, index: int, used: set[str]) -> str:
        base = _SHEET_BAD_CHARS.sub("", title).strip() or f"Round {index + 1}"
        base = base[:31]
        candidate = base
        suffix = 2
        while candidate in used:
            tail = f" {suffix}"
            candidate = f"{base[: 31 - len(tail)]}{tail}"
            suffix += 1
        used.add(candidate)
        return candidate

    @staticmethod
    def _safe_filename_part(value: str) -> str:
        cleaned = re.sub(r"[^\w\s-]", "", value).strip().replace(" ", "_")
        return cleaned[:60] or "hackathon"
