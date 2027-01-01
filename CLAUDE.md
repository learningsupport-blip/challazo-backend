# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Challazo Backend is a FastAPI service whose core feature is **AI-assisted video evaluation**: a participant uploads their hackathon submission video, and the backend uses Vertex AI **Gemini** (multimodal) to watch the video and produce a structured evaluation (per-criterion scores, strengths, improvements, and an overall verdict). Videos are stored in Google Cloud Storage and data in Firestore.

Login is on **challazo-auth-service**: `/auth-v2/*` forwards to it, protected routes accept only its RS256 tokens, and roles stay on the Firestore user documents. Firebase is used for Firestore only; there is no Firebase Auth.

## Commands

```bash
# Install (editable, with dev tools)
pip install -e ".[dev]"

# Run locally with hot reload (serves on :8000; also `python -m app.main`)
uvicorn app.main:app --reload

# Run all tests / a single test
pytest
pytest path/to/test_file.py::test_name

# Format, lint, type-check
black .            # line-length 100
flake8 app
mypy app

# Docker
docker-compose up                 # production-style service on :8000
docker-compose --profile dev up   # hot-reload dev service
```

Tests live in `tests/` (pytest, with in-memory fake Firebase classes per suite; no live Firebase needed). On Windows machines where Smart App Control blocks gRPC, run them from WSL.

```bash
# Signup V2 data migration (dry run; add --apply to write)
python scripts/migrate_signup_v2.py --env-file .env.development.local

# Copy Firebase users to the auth service (dry run; add --apply to send)
python scripts/migrate_users_to_auth_service.py users.json --env-file .env.development.local
```

## Architecture

**Current system design:** [docs/architecture.md](docs/architecture.md) (layers, Firestore collections, evaluation jobs, rounds/teams/leaderboard). Do not follow the old `/upload-video` / `evaluation_sessions` prototype.

Layered, with a strict dependency direction: **routes → services → `FirebaseService`**. Models are Pydantic schemas; middleware supplies auth dependencies.

- **`app/main.py`** — app factory, CORS allow-list, global `AppError` / `ValueError`→400 / `Exception`→500 handlers, and a `lifespan` that builds `AppContainer` and optionally runs `DatabaseSeeder`.
- **`app/routes/`** — `auth`, `admin`, `hackathon`, `teams`, `submissions`, `theme`, `university`, `product`, `evaluation_requirement`, `evaluation_prompt`, `metric_scoring`, `settings`, `internal_jobs`.
- **`app/services/`** — business logic. `FirebaseService` is the only thing that touches Firestore directly; all other services depend on it. It has no Firebase Auth helpers.
- **`app/models/`** — Pydantic request/response schemas.
- **`app/middleware/auth_middleware.py`** — FastAPI dependencies, not ASGI middleware.
- **`app/dependencies.py`** — process-scoped `AppContainer` injected via `Depends`.

### Firebase access pattern

`FirebaseService` (`app/services/firebase.py`) is a **singleton** (`__new__` + `_initialized` guard) that initializes the Firebase Admin SDK from env vars (credentials assembled from `FIREBASE_*` env vars; `FIREBASE_PRIVATE_KEY` has its `\n` escapes un-escaped at runtime). It exposes generic Firestore helpers (`set/get/update/delete_document`, `get_collection`, `query_collection`, `batch_write`) (no Auth helpers: logins are on the auth service). **Never import `firebase_admin` directly in routes/services — go through `FirebaseService`.** Firestore is schemaless; collection names (`users`, `hackathons`, `submissions`, …) are conventions. Full list: [docs/architecture.md](docs/architecture.md).

### Authentication & authorization

- Login, sign-up, logout and passwords are on challazo-auth-service: `/auth-v2/*` forwards to it, and a returned `access_token` is set as the HttpOnly `access_token` cookie plus `csrf_token` (Bearer still works for Swagger). There are no `/auth/login`, `/auth/register/*` or password routes here.
- Protected routes depend on `get_current_user`, which accepts only challazo-auth-service tokens (cookie or Bearer, RS256 against its JWKS; a Firebase token is 401) and loads the Firestore mirror `users/{id}` to attach `role`.
- Admin-only routes depend on `get_admin_user` (`role == "admin"`). Roles live on the Firestore user document, not Firebase custom claims. Evaluators also need `approval_status == approved`.
- `profile_completed: false` (Super Admin-created staff, and students from the short V2 sign-up) makes `get_current_user` answer `403 PROFILE_INCOMPLETE` everywhere except `/auth/me` and `/auth/csrf` (`_PROFILE_SETUP_PATHS`). Student sign-up, the student profile and the staff first-login profile (email code, mobile, employee ID) are on the auth service; the backend has no email code routes. While an admin/custom staff doc has `profile_completed: false`, `AuthMirrorService.ensure_user` reads the auth service user on each request and copies the finished profile into Firestore once.
- challazo-auth-service (`/auth-v2/*`) signs in everyone. Its tokens are mapped to the Firestore mirror `users/{id}` (`auth_mirror_service.py`; `legacy_uid` is the id when present). **Firestore owns staff data** (role, `custom_role_id`, approval, profile, the `roles` collection): the mirror writes a staff doc only when it creates it, and every change made here is pushed to the auth service through `AuthServiceClient` after Firestore (staff create goes first: the Firestore doc uses the auth service id). Pushes are best effort except staff create/delete, evaluator approve/delete and passwords, which must succeed (502/504, nothing changes). The registration email switches and the "Verify your account" popup live in the auth service: `/super-admin/settings/registration*` only forwards to its `/internal/settings/registration*`, and nothing about them is kept in Firestore. See "Auth service" in the README.

### Video evaluation flow (async, polling-based)

Live path is **submissions**, not `evaluation_sessions`:

1. Student `POST /submissions/upload-url` then `POST /submissions/from-upload` (or legacy multipart `POST /submissions`). One submission per student/team per round.
2. Admin assigns an evaluator. `POST /submissions/{id}/evaluate` returns **202** and schedules Gemini via **Cloud Tasks** in production (`POST /internal/jobs/evaluate-submission`) or FastAPI `BackgroundTasks` locally.
3. The SPA **polls** `GET /submissions/{id}` (`status`: uploaded → processing → completed/failed). Report/score are visible to students only after admin approval.

Gemini receives the GCS `gs://` URI (no re-download). GCS layout: `submissions/{student_id}/{submission_id}/video.<ext>`.

### Startup seeding

`DatabaseSeeder` (`app/utils/seeder.py`) runs in lifespan when `SEED_ON_STARTUP` is true and idempotently ensures the built-in roles and default products. It seeds no logins and no Profile Password: the auth service seeds the Super Admin and keeps the Profile Password (`/internal/settings/profile-password`; the backend asks it for every check, and a failed check counts as wrong). Failures are logged and **do not** abort startup. Extend this seeder; do not add standalone seed scripts.

## Configuration

All config is env-driven (`.env` locally, Cloud Run secrets/env in prod — see `.env.example`). Key vars:
- **Firestore:** `FIREBASE_PROJECT_ID`, `FIREBASE_PRIVATE_KEY`, `FIREBASE_CLIENT_EMAIL`.
- **Auth service (required, checked at startup):** `AUTH_SERVICE_URL`, `AUTH_SERVICE_INTERNAL_SECRET`; `AUTH_SERVICE_ISSUER` (default `challazo-auth-service`). Cloud Build stops when `_AUTH_SERVICE_URL` is empty.
- **Evaluation:** `GOOGLE_CLOUD_PROJECT` (falls back to `FIREBASE_PROJECT_ID`), `GOOGLE_CLOUD_LOCATION`, `EVALUATION_BUCKET_NAME` (falls back to `VIDEO_BUCKET_NAME`), `GEMINI_MODEL` (default `gemini-3.5-flash`).

## Deployment

`cloudbuild.yaml` builds the image to Artifact Registry (`asia-south1`), ensures the `gs://$PROJECT_ID-hackathon-evaluations` bucket exists, and deploys to **Cloud Run** (`asia-south1`, `--allow-unauthenticated`, 1Gi/1cpu, 3600s timeout). Firebase secrets come from Secret Manager; non-secret config via `--set-env-vars`. The `Dockerfile` listens on `8080` (Cloud Run convention); local/compose use `8000`.
