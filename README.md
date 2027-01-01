# Challazo Backend

FastAPI service for the Challazo hackathon platform. Students enroll in a published round, submit a demo, and wait for review. Admins assign approved evaluators. Evaluators score with a rubric and can run Gemini on the demo video and an external analyser on a GitHub URL. A super admin approves evaluations. Students see scores and the round leaderboard only after those results are published.

Data lives in **Cloud Firestore**. Videos live in **Google Cloud Storage**. Login is on **challazo-auth-service**; this backend forwards to it and keeps roles in Firestore. There is no Realtime Database and no Postgres.

System design (layers, collections, job flow) is in [docs/architecture.md](docs/architecture.md). Field-level request and response schemas are the OpenAPI document at `/docs` when the API is running in development.

## Stack

| Concern | Choice |
|---|---|
| API | FastAPI, Python ≥ 3.11, Pydantic v2 |
| Auth | challazo-auth-service login (forwarded at `/auth-v2`), RS256 token check against its JWKS, Firestore roles |
| Database | Cloud Firestore |
| Files | GCS bucket `EVALUATION_BUCKET_NAME` |
| Video AI | Vertex / Gemini (`GEMINI_MODEL`, default `gemini-3.5-flash`) |
| Repo AI | External analyser at `GITHUB_AI_EVALUATION_URL` |
| Email | Console log in development; Brevo SMTP or Firestore `mail` when configured |
| Long jobs | Cloud Tasks in production; in-process `BackgroundTasks` locally |
| Time | Asia/Kolkata (IST) for windows and timestamps |
| Package | `challazo-backend` (`pyproject.toml`); import path is `app` |

## Repository layout

```text
app/
  main.py              # app, CORS, lifespan, /health, /
  dependencies.py      # process-scoped service container
  exceptions.py        # AppError → HTTP status
  middleware/          # cookie/Bearer auth, CSRF, activity log
  models/              # request and response schemas
  routes/              # HTTP handlers
  services/            # business logic; FirebaseService is the only Admin SDK client
  utils/seeder.py      # startup roles and products
docs/architecture.md   # system design
tests/                 # pytest
Dockerfile             # Cloud Run, port 8080
cloudbuild.yaml        # Artifact Registry, GCS, Cloud Tasks, Cloud Run
docker-compose.yml     # local container on port 8000
```

Routes call services. Services call `FirebaseService`. Do not import `firebase_admin` from a route.

## Local setup

Requirements: Python 3.11 or newer, a Firebase project with Firestore and Authentication, and a GCS bucket for videos.

```bash
cd challazo-backend
python3 -m venv .venv
source .venv/bin/activate          # Windows Git Bash: source .venv/Scripts/activate
pip install -e ".[dev]"
cp .env.example .env               # then fill the values in Configuration
```

Start the API with reload. This command is the local default and listens on port **8000**:

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

`python -m app.main` also binds `0.0.0.0:8000`. To use another port, pass it explicitly:

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8080
```

The Docker image and Cloud Run listen on **8080** (`PORT` in the `Dockerfile`). `docker-compose` maps host port 8000.

```bash
docker-compose --profile dev up    # hot reload, http://localhost:8000
```

When `ENVIRONMENT` is not `production`, interactive docs are on:

- http://localhost:8000/docs
- http://localhost:8000/health — `{ "status": "healthy", "message": "Challazo Backend is running" }`
- http://localhost:8000/ — welcome payload, plus `/docs` and `/openapi.json` links

`GET /health` and `GET /` do not require a login.

### Startup seed

`SEED_ON_STARTUP=true` (the local default) makes sure the built-in Admin and Student roles and the default products exist (the Profile Password is on the auth service): `NIAT` (NIAT, all NIAT campuses), `NxtWave Academy` and `NxtWave Launchpad` (NON_NIAT), and `General` (GENERAL), each only when no product with that name exists.

No logins are seeded here. The auth service seeds the Super Admin (`SUPER_ADMIN_EMAIL` / `SUPER_ADMIN_PASSWORD` in its own settings), and the Firestore `users` doc is created on that account's first login. Set `SEED_ON_STARTUP=false` in production. A seed failure is logged and does not stop the process.

This process writes to the Firebase project in `.env`.

## Roles

Roles are stored on the Firestore user document, not on Firebase custom claims.

| Role | What they can do |
|---|---|
| `super_admin` | Every admin route, plus staff roles, registration settings, database reset, bulk evaluation approval, and winner email |
| `admin` | Hackathons, themes, rubrics, assignment, round publish, leaderboard publish |
| `custom` | Admin routes whose area is listed on that role's permissions (`/admin/access`) |
| `evaluator` | Assigned submissions only, after `approval_status` is `approved`. Email must end with `@nxtwave.co.in` |
| `student` | Catalog, enrollment, own submissions. Scores and leaderboard after publish |

A pending evaluator can call `GET /auth/me`. Other app routes return `403` until an admin approves them.

## Authentication

challazo-auth-service is the only login. Sign-up, login, refresh, logout, change password and forgot password all go through `/auth-v2/*`, which this backend forwards to the auth service (see **Auth service** below). A successful login sets the HttpOnly `access_token` cookie (the auth service token) and the `csrf_token` cookie; the JSON body has `csrf_token` too. Swagger and scripts can send `Authorization: Bearer <access_token>` instead of the cookie. Firebase tokens are refused (`401`). Firestore is still the database: the user's role, approval and profile live on `users/{id}`.

Mutating requests must send header `X-CSRF-Token` equal to the `csrf_token` cookie when `CSRF_PROTECTION=true`. On a cross-origin frontend, read the token from the login JSON or from `GET /auth/csrf`. The API cookie is not visible to `document.cookie` on the frontend origin.

Local cookie default is `COOKIE_SAMESITE=lax`. A cross-origin production frontend uses `none` (Secure, HTTPS).

```bash
curl -X POST http://localhost:8000/auth-v2/login \
  -H "Content-Type: application/json" \
  -c cookies.txt \
  -d '{"email":"superadmin@challazo.in","password":"<password>"}'
```

### Sign-up

Students and evaluators sign up on the auth service: `/auth-v2/register/*` for students (then `/auth-v2/student-profile/*` on first login) and `/auth-v2/register/evaluator/complete` for evaluators. A new evaluator is `pending` until an admin approves them. Until a student or a new staff user finishes their profile, every signed-in route here except `/auth/me` and `/auth/csrf` answers `403 PROFILE_INCOMPLETE` (`/auth-v2/*` is never blocked).

Staff invited by a super admin finish their own profile on the auth service with `/auth-v2/profile/start` and `/auth-v2/profile/complete` (see **Staff first-login profile** below).

Existing students are put on a product with `python scripts/migrate_signup_v2.py` (dry run; add `--apply` to write).

### Auth service

challazo-auth-service is the only login (see **Authentication** above).

- **Forwarding.** `/auth-v2/{path}` is sent to `AUTH_SERVICE_URL/auth/{path}` with the method, query, body, `Authorization` header and `refresh_token` cookie. The answer comes back with its status and body. The auth service's `refresh_token` cookie is re-issued on this domain with `Path=/` (so it still reaches the backend when the frontend calls it through a prefix such as `/api/auth-v2/refresh`), HttpOnly, and the same SameSite/Secure rules as the session cookie. `/auth-v2/logout` clears it under `Path=/` and the old `Path=/auth-v2`. A cookie-only browser gets its `access_token` cookie sent on as `Authorization: Bearer` when it holds an auth service token. Errors: `502 AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT`. Timeouts: 3 s to connect, 15 s to answer.
- **Session cookie.** When a forwarded answer contains `access_token` (login, register complete, refresh), the `access_token` and `csrf_token` cookies are set and `csrf_token` is added to the JSON body. A login is written to the application log ("Signed in"). `/auth-v2/logout` clears them. The auth service token lasts 15 minutes: on a `401`, call `POST /auth-v2/refresh` and retry.
- **Tokens.** `get_current_user` accepts only auth service tokens. A token whose `iss` is `AUTH_SERVICE_ISSUER` is checked as RS256 against `AUTH_SERVICE_URL/.well-known/jwks.json` (cached; reloaded when the key id is unknown, at most every 30 s), with `exp` and `iss`. `iat`/`exp` get 60 s of leeway, so a small clock difference between the auth service and this server (for example WSL running a few seconds behind Windows) is accepted. Anything else, a Firebase token included, is `401` (sign in again). Students and staff (Super Admin, Admin, custom roles, evaluators) are accepted. A staff user's role, permissions and approval still come from Firestore (`users/{id}` and the `roles` collection), never from the token. A token with a `legacy_uid` claim (a user migrated from Firebase) is that user's Firebase uid: it is used as the user id everywhere (`CurrentUser`, `users/{id}`, the mirror), so the user keeps all their data. A pending evaluator is refused by the auth service itself at login (`403 EVALUATOR_PENDING`, passed through), and the evaluator screens still check `approval_status` in Firestore.
- **Firestore mirror.** An auth service student gets `users/{id}` with the same id: `email`, `name`, `first_name`, `last_name`, `role`, `product_id`, `product_category`, `university_id`, `batch_id`, `niat_id`, `mobile_no` (+91 form; docs mirrored earlier have `mobile_number`, still read as a fallback), `profile_completed`, `approval_status`, plus `auth_synced_at`. It is written after login, register complete and student profile complete, and on any request where the document is missing or a newer token disagrees with it (read from `GET /internal/users/{id}`). A staff user's doc is written only when it is created, in the shape of a staff user made here (`role`, `custom_role_id` for custom roles, `approval_status` for evaluators, `employee_id`, `mobile_no`, `email_verified`, `phone_verified`, `profile_completed`); after that Firestore owns it, and a token with another role or `profile_completed` does not change it. The one exception is the staff first-login profile (below). A doc made before the auth service (a user migrated from Firebase, found by `legacy_uid`) is treated the same way: a student's is updated, a staff user's keeps its fields. Fields the auth service doesn't have (team, campus names) are left alone. Old docs may still have an `auth_source` field; nothing reads it. Evaluator sign-up (`/auth-v2/register/evaluator/complete`) answers without a token, so the new pending evaluator is mirrored from the answer's `user_id` (read from `GET /internal/users/{id}`, or from the answer itself if that fails) and shows in Pending evaluators. When nothing can be saved the answer is `502 EVALUATOR_NOT_SAVED` ("try again"); a retry that gets `409 EMAIL_TAKEN` is answered as a success when that email belongs to a pending evaluator: in Firestore, or found with `GET /internal/users/by-email` and mirrored then. Any other `409 EMAIL_TAKEN` is passed on.
- **Staff and roles.** Firestore owns staff data and the `roles` collection; each change is sent to the auth service after Firestore, with the Firestore id (the auth service also finds users by `legacy_uid`). Best effort (logged, the change still succeeds): create, update, rename (`POST /internal/roles/{id}/rename`) and delete a role (`PUT` / `DELETE /internal/roles/{id}`); a staff user's name or role and an Admin's name change (`PATCH /internal/users/{id}` with `first_name` / `last_name`, `role`, `custom_role_id` only for `custom`). Must go through, or nothing changes (`502 AUTH_SERVICE_SYNC_FAILED` / `AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT`): approving an evaluator (`PATCH` with `approval_status` before Firestore; approving an approved evaluator sends it again), creating a staff user (`POST /internal/users` with the password and no `legacy_uid`, before Firestore: `users/{id}` is written under the id it returns; no Firebase login is made. An email already in Firestore is `409 EMAIL_TAKEN` before the call, and the auth service's own `409 EMAIL_TAKEN` is passed on. If the Firestore write fails, the new auth service user is deleted again), deleting a staff user or an evaluator (`DELETE` first; `404 USER_NOT_FOUND` = not there, go on), and the email code switches (below). Any other refusal names the reason in the 502 message, e.g. `(422 VALIDATION_ERROR: password: ...)`. A new staff user's password follows the auth service rule, at least 8 characters with a letter and a number, and are checked first: `400 WEAK_PASSWORD` with the rule, before the auth service is touched. Super Admin `POST /admin/auth-service/sync-roles` sends every custom role (built-in ones are left out) to `POST /internal/roles/sync` and returns its answer (`total`, `created`, `updated`, `skipped`, `problems`).
- **Registration switches and the verify popup.** The auth service owns the email code switches and the "Verify your account" popup; nothing about them is kept in Firestore any more. The Super Admin Application config routes only forward, with `X-Internal-Secret`, and answer the same `RegistrationStatusResponse`: `GET /super-admin/settings/registration` → `GET /internal/settings/registration`, `PUT` → `PUT /internal/settings/registration` (each of `student`, `evaluator`, `application_access` with `email_verification_enabled` and `mobile_verification_enabled: false`: there is no mobile code, and the auth service turns a missing flag on), and `POST /super-admin/settings/registration/release` (`{ "batch_size": 1-500 }`) → `POST /internal/settings/registration/release` with `batch_size` and `released_by` (the Super Admin's email). A `400` from the auth service is passed on with its message (e.g. "Turn email verification on before sending it to users"). If it is down or answers another error, the route answers `502 AUTH_SERVICE_SYNC_FAILED` / `AUTH_SERVICE_UNAVAILABLE` or `504 AUTH_SERVICE_TIMEOUT` and nothing is saved.
- **Staff first-login profile.** Admin and custom-role staff with `profile_completed: false` fill in the email code, mobile and employee ID on the auth service (`/auth-v2/profile/start` and `/auth-v2/profile/complete`, forwarded like any `/auth-v2` path). The backend has no profile or email code routes. While the Firestore doc still has `profile_completed: false`, each signed-in request reads the user from `GET /internal/users/{id}`; once the auth service says `profile_completed: true`, `employee_id`, `mobile_no` (+91 form), `email_verified`, `phone_verified` and `profile_completed: true` are copied into `users/{id}` once, before the route runs, so the next `/auth/me` already shows the profile as done. A Firestore doc with `profile_completed: true` is never overwritten. If the auth service can't be reached, the Firestore doc is used as it is. Super Admins and evaluators never have `profile_completed: false`; students follow the student mirror.
- **Catalog.** Products, universities and batches stay managed here. Every create, update and delete is sent to the auth service with `X-Internal-Secret`: `PUT /internal/catalog/{products|universities|batches}/{id}` with the item, `DELETE` for removals. A failed call is logged and the change still succeeds. Super Admin `POST /admin/auth-service/sync-catalog` sends `{ "products", "universities", "batches" }` (full lists) to `POST /internal/catalog/sync`.
- **Deleting a student or an evaluator.** `DELETE /admin/user/{id}` and `DELETE /admin/evaluators/{id}` first call `DELETE /internal/users/{id}` on the auth service, with the Firestore id (the `legacy_uid` of a migrated user); there is no Firebase Auth login to remove. `404 USER_NOT_FOUND` there means the user isn't in the auth service, and the delete goes on. If that fails, nothing is deleted here and the route answers `502 AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT` or `502 AUTH_SERVICE_DELETE_FAILED` (the auth service answered with an error; its status and code are in the message).

### Moving users to the auth service

A one-time move from the old Firebase logins. It has been run on dev; run it on production before production gets this code.

`scripts/migrate_users_to_auth_service.py` copies every Firebase login to the auth service through `POST /internal/users/import` (`X-Internal-Secret`, at most 500 users per request). It joins the Firebase Auth export and the Firestore `users` collection by uid (`localId` = document id):

- A login with a profile is sent with `legacy_uid` (the uid), `email`, `first_name`, `last_name`, `role` (a custom staff user as `role: "custom"` plus `custom_role_id`), `product_id`, `university_id`, `batch_id`, `niat_id`, `mobile_number` (Firestore `mobile_no`, as 10 digits), `profile_completed`, `approval_status`, `is_active` (false when the Firebase account is disabled), `created_at`, `firebase_password_hash` and `firebase_salt`. Staff and evaluators also send `employee_id` and `phone_verified`.
- A login without a profile is sent with only `legacy_uid`, `email`, the name if Firebase has one, and the hash and salt. The auth service imports it as a student with `profile_completed = false`.
- A profile without a login is listed in the report and not sent. So are logins with no email, an unknown role, or an email another login also uses.

```bash
# 1. Export the logins (the file holds password hashes: keep it out of the repo, delete it after)
firebase auth:export users.json --format=JSON --project <project-id>

# 2. Dry run: prints a summary and writes auth_service_migration_report.csv, sends nothing
python scripts/migrate_users_to_auth_service.py users.json --env-file .env.development.local

# 3. Import: syncs the catalog, then the custom roles, then sends the users in batches of 500
python scripts/migrate_users_to_auth_service.py users.json --apply --env-file .env.development.local
```

`--apply` needs `AUTH_SERVICE_URL` and `AUTH_SERVICE_INTERNAL_SECRET` (plus the usual `FIREBASE_*` settings). Use `--report <path>` to write the report elsewhere. The report has one row per user (`legacy_uid`, `email`, `role`, `action`, `has_password`, `problems`) and no hashes; it does hold emails, so don't commit or share it. Password hashes are never printed or written. If a batch fails, the script stops and says how many users were already sent. After the import it prints the auth service's own answer, summed over the batches: `total`, `created`, `updated`, `matched_existing` (an account the auth service already had, such as its Super Admin, now linked by `legacy_uid`) and `skipped`, then one line per problem (`result legacy_uid email: reason`). Running it again is safe: the auth service finds users by `legacy_uid`, then email, and updates them.

After the import, the auth service's tokens carry `legacy_uid`, which this backend uses as the user id (see **Tokens** above), so migrated users keep all their data.

### Copying the "verify your account" list

A one-time copy for accounts the backend had already asked to verify. `app/utils/copy_released_verification.py` reads Firestore users with `verification_required: true` whose `email_verified` is not true, and sends their emails, 500 per request, to `POST /internal/users/verification-required` on the auth service. It only reads Firestore.

```bash
# Dry run: prints how many users and their emails, sends nothing
python -m app.utils.copy_released_verification --env-file .env.development.local

# Send them; prints the auth service's totals (updated, not_found)
python -m app.utils.copy_released_verification --apply --env-file .env.development.local
```

`--apply` needs `AUTH_SERVICE_URL` and `AUTH_SERVICE_INTERNAL_SECRET`. Running it again sends the same emails again.

### Passwords

Change password and forgot password are on the auth service: `/auth-v2/change-password` and `/auth-v2/forgot-password/*`. This backend keeps no passwords.

### Profile Password

The Super Admin Profile Password (asked for by Reset Database and Delete hackathon) is kept by the auth service. The Application Settings routes and their answers are unchanged; behind them, with `X-Internal-Secret`:

- `GET /super-admin/settings` reads `GET /internal/settings/profile-password` (`configured`, `is_default`). `default_profile_password_hint` is `12345678` only while `is_default` is true. If the auth service can't be reached the page still loads, with no hint.
- Reset Database and Delete hackathon check the password with `POST /internal/settings/profile-password/verify` (`{ "password" }`, answers `{ "valid" }`). It fails closed: if the auth service is down or answers an error, nothing is deleted and the route answers `502 AUTH_SERVICE_UNAVAILABLE` / `AUTH_SERVICE_SYNC_FAILED` or `504 AUTH_SERVICE_TIMEOUT` ("The Profile Password could not be checked, so nothing was changed"). A wrong password is still `400 "Profile password is incorrect"`. Too many wrong tries is `429 PROFILE_PASSWORD_LOCKED` with the auth service's message.
- `POST /super-admin/settings/change-profile-password` sends `PUT /internal/settings/profile-password` with `current_password`, `new_password` and `changed_by` (the Super Admin's id). A wrong current password (`PROFILE_PASSWORD_INCORRECT`) is still `400 "Current profile password is incorrect"`; a new password under 6 characters or over 72 bytes (`PROFILE_PASSWORD_INVALID`) or any other `400` is passed on as a `400` with the auth service's message; a lock is `429 PROFILE_PASSWORD_LOCKED`.

The auth service's errors are read from `detail.code` (`{"detail": {"code", "message"}}`), like its other errors.

Nothing about it is written to Firestore any more, and the startup seeder no longer creates it. The old `app_settings/security` doc is left in place.

### Copying the Profile Password

A one-time copy, so a Profile Password changed before the move keeps working. `app/utils/copy_profile_password.py` reads `app_settings/security` (`profile_password_salt`, `profile_password_hash`, `is_default_profile_password`) and the iterations (`PROFILE_PASSWORD_PBKDF2_ITERATIONS`, default `120000`), and sends `{ "salt", "hash", "iterations", "is_default" }` to `POST /internal/settings/profile-password/import`. The hash is PBKDF2-HMAC-SHA256 as hex; the salt is a hex string that was hashed as its UTF-8 text. It only reads Firestore, and it never prints the salt or the hash.

```bash
# Dry run: says whether a password was found, whether it is the default, and the iterations
python -m app.utils.copy_profile_password --env-file .env.development.local

# Send it; prints the auth service's answer
python -m app.utils.copy_profile_password --apply --env-file .env.development.local
```

If Firestore still has the default password, there is nothing to copy and nothing is sent. If the auth service answers `409 PROFILE_PASSWORD_ALREADY_SET` (it was already changed there), the script prints "The auth service already has a changed Profile Password, nothing copied." and exits normally. `--apply` needs `AUTH_SERVICE_URL` and `AUTH_SERVICE_INTERNAL_SECRET`.

## How a submission is evaluated

1. Student `POST /submissions/upload-url`, uploads the file with HTTP `PUT` to the signed GCS URL, then `POST /submissions/from-upload`. A legacy multipart `POST /submissions` still exists. One student or team is limited per round (`submission-limit`, default 1, maximum 3).
2. Admin assigns an evaluator with `POST /submissions/{id}/assign`, or splits a hackathon with `POST /submissions/admin/hackathons/{id}/assign-equally`. The dropdown is the hackathon roster from `PUT /hackathons/{id}/evaluators`.
3. `POST /submissions/{id}/evaluate` returns **202**. Gemini reads the `gs://` URI. Locally the work runs in the API process. In production Cloud Tasks calls `POST /internal/jobs/evaluate-submission` with header `X-Internal-Job-Secret`. Optional GitHub analysis is `POST /submissions/{id}/evaluate-github-ai` (also 202).
4. The client polls `GET /submissions/{id}`. `status` moves `uploaded` → `processing` → `completed` or `failed`.
5. Evaluator `POST /submissions/{id}/submit-for-review`. Super admin `POST /submissions/{id}/approve-evaluation` or `POST /submissions/{id}/request-changes`. Bulk approval is `POST /hackathons/{id}/evaluation-approvals/approve-all`.
6. Students see the report after publish (`POST /submissions/{id}/publish`, or hackathon auto-publish). They see the round ranking after `POST /hackathons/{id}/rounds/{round_index}/leaderboard/publish`.

Videos are stored at `submissions/{student_id}/{submission_id}/video.<ext>`.

## HTTP API

Paths below are the live routers. Request bodies and response fields are the Pydantic models exposed at `/docs`.

### Public

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Process health and IST server time |
| `GET` | `/` | Welcome payload |
| `GET` | `/auth/csrf` | CSRF token for an existing session |
| `GET` | `/products` | Active products for the sign-up dropdown (never General) |
| any | `/auth-v2/{path}` | Forwarded to the auth service: sign-up, login, refresh, logout, passwords, the staff first-login profile |

### Signed-in user — `/auth`

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/auth/me` | Current profile, role, approval |
| `PATCH` | `/auth/me` | Update own profile |

### Hackathons — `/hackathons`

Admin creates a hackathon directly (`POST /hackathons`, multipart form) or through a draft wizard.

| Method | Path | Who | Purpose |
|---|---|---|---|
| `GET` | `/hackathons` | signed in | Hackathons visible to the caller |
| `GET` | `/hackathons/catalog` | public | Home catalog. Signed-in students only see hackathons open to them |
| `GET` | `/hackathons/{id}` | signed in | One hackathon, including themes |
| `POST` | `/hackathons` | admin | Create |
| `PATCH` | `/hackathons/{id}` | admin | Update |
| `DELETE` | `/hackathons/{id}` | admin | Delete |
| `POST` | `/hackathons/drafts` | admin | Start a draft |
| `GET` | `/hackathons/drafts` | admin | Draft inbox |
| `GET` | `/hackathons/drafts/{draft_id}` | admin | One draft |
| `PATCH` | `/hackathons/drafts/{draft_id}` | admin | Save a wizard section |
| `POST` | `/hackathons/drafts/{draft_id}/banner` | admin | Upload banner |
| `POST` | `/hackathons/drafts/{draft_id}/publish` | admin | Create the hackathon and drop the draft |
| `DELETE` | `/hackathons/drafts/{draft_id}` | admin | Discard a draft |
| `POST` | `/hackathons/{id}/duplicate` | admin | Copy into a new draft (no submissions) |
| `POST` | `/hackathons/{id}/rounds/{round_index}/publish` | admin | Publish a round to students |
| `GET` | `/hackathons/{id}/themes` | signed in | Themes for the submission form |
| `GET`/`PUT` | `/hackathons/{id}/evaluators` | admin | Roster allowed on the assign dropdown |
| `GET`/`PUT` | `/hackathons/{id}/visibility` | admin | Products, then campuses (universities) and batches, that can see it |
| `GET`/`PUT` | `/hackathons/{id}/registration-settings` | admin | `registration_required`, eligible campuses and batches, `max_registrations`, products; GET also returns `registered_count` and the form options |
| `POST` | `/hackathons/{id}/register` | student | Register for the hackathon (calling again returns the same registration) |
| `DELETE` | `/hackathons/{id}/register` | student | Cancel own registration (`204`). Refused once enrolled, in a team, or submitted |
| `GET` | `/hackathons/{id}/registrations` | admin | Registered students, newest first. `page`, `page_size`, `university_id`, `batch_id`. Rows carry `has_team`, `has_enrollment`, `has_submission`, and `can_remove` |
| `GET` | `/hackathons/{id}/registrations/export` | admin | Same rows as CSV: Name, Email, Product, Campus, Batch, Registered At |
| `DELETE` | `/hackathons/{id}/registrations/{user_id}` | admin | Remove a student's registration (`204`), same refusal rule |
| `GET`/`PUT` | `/hackathons/{id}/submission-limit` | admin | 1, 2, or 3 submissions per round |
| `GET`/`PUT` | `/hackathons/{id}/report-publishing` | admin | Auto-publish approved reports |
| `GET`/`PUT`/`DELETE` | `/hackathons/{id}/video-analysis-prompts` | admin | Hackathon prompt overrides |
| `DELETE` | `/hackathons/{id}/video-analysis-prompts/{prompt_key}` | admin | Clear one override (`checklist` or `analyze_video`) |
| `GET` | `/hackathons/{id}/evaluation-approvals` | super admin | Count of reviews waiting |
| `POST` | `/hackathons/{id}/evaluation-approvals/approve-all` | super admin | Approve every submitted review |
| `GET` | `/hackathons/{id}/rounds/{round_index}/leaderboard` | signed in | Ranking; students only after publish |
| `POST` | `/hackathons/{id}/rounds/{round_index}/leaderboard/publish` | admin | Publish or unpublish the board |
| `GET` | `/hackathons/{id}/rounds/{round_index}/winners` | super admin | Preview top-N emails |
| `POST` | `/hackathons/{id}/rounds/{round_index}/winners/announce` | super admin | Email winners |

Round index is 0-based. Publish is rejected after the round's end minute in IST. Students see a round only after it is published. Submissions are open from `start_time` through `end_time` (missing times are 00:00 and 23:59).

Visibility order for a student: the product rule first (`all_products`, or the student's `product_id` in `product_ids`). Only NIAT-product students are then checked against the campus and batch rule. A hackathon saved before the product fields existed keeps the old campus and batch check for every student until visibility is saved again.

Products are chosen when the hackathon is created: `all_products` (form bool, default true) and `product_ids` (JSON array) on `POST /hackathons`, or the same two fields on a draft. They are stored in `visibility`, so there is one product list.

Registration: a hackathon created now has `registration_required: true`. Older hackathons have no field and behave as before. While it is required, a student who has not called `POST /hackathons/{id}/register` gets `403 REGISTRATION_REQUIRED` from solo enroll, create team, join team, and both submit routes. Eligibility for registering: the student's product must be listed (or `all_products`); a NIAT student must also be on one of `eligible_university_ids` and `eligible_batch_ids` when those lists are set. Academy and General students skip the campus and batch lists. A refusal is `403 {"detail": {"code": "NOT_ELIGIBLE", "reason": "PRODUCT_NOT_ELIGIBLE" | "CAMPUS_NOT_ELIGIBLE" | "BATCH_NOT_ELIGIBLE", "message": ...}}`. Saving a batch outside the selected campuses, or a campus that is not NIAT, is `422`. For a signed-in student, `GET /hackathons`, `GET /hackathons/{id}`, and `GET /hackathons/catalog` add `is_registered`, `is_eligible`, and `not_eligible_reason`; everyone gets `registration_required`.

Cancelling (`DELETE /hackathons/{id}/register`) and admin removal (`DELETE /hackathons/{id}/registrations/{user_id}`) answer `404 NOT_REGISTERED` when there is no registration, and `409 REGISTRATION_IN_USE` when the student has a round enrollment (solo, team leader, or member) or a submission in the hackathon, counting a team submission for every member. After cancelling, the student can register again if still eligible.

Registration limit: `max_registrations` is a positive number, or `null` for no limit (older hackathons are `null`). Set it on `PUT /hackathons/{id}/registration-settings` (left out keeps the saved value, `null` removes it) or on a draft, where publish and duplicate carry it. A limit below the current number of registrations is `422 MAX_BELOW_CURRENT`. When the hackathon is full, `POST /register` is `409 REGISTRATIONS_FULL`; a student who is already registered still gets the registration back. Cancel and admin removal free a spot. The settings GET and the admin list page return `registered_count` and `max_registrations`; for a student, the hackathon list, detail, and catalog add `registration_full` and `spots_left` (`null` when there is no limit).

`documents_url` is an optional documents link (Google Docs / Drive), handled like `hackathon_url`: a form field on `POST /hackathons` and `PATCH /hackathons/{id}` (omit to keep, empty to clear), a JSON field on drafts, copied by duplicate, and returned by the hackathon, catalog, and draft responses (`null` when unset). It must be an http(s) URL: `400` on the create and edit forms, `422` on a draft `PATCH`.

Leaderboard rank uses `final_score` on submissions whose `review_status` is `approved`. Students on a hackathon they cannot see receive `404`.

### Teams — same `/hackathons` prefix

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/hackathons/{id}/rounds/{round_index}/participation` | This student's enrollment |
| `POST` | `/hackathons/{id}/rounds/{round_index}/enroll/solo` | Solo round |
| `POST` | `/hackathons/{id}/rounds/{round_index}/enroll/revert` | Undo Solo, leader, or member before a submission |
| `POST` | `/hackathons/{id}/rounds/{round_index}/teams/create` | Create a team; 6-digit join code, 5 minutes |
| `POST` | `/hackathons/{id}/rounds/{round_index}/teams/join` | Join with that code |
| `POST` | `/hackathons/{id}/rounds/{round_index}/teams/join-code` | Leader refreshes the code |

### Submissions — `/submissions`

| Method | Path | Who | Purpose |
|---|---|---|---|
| `GET` | `/submissions/accepted-video-types` | student | Allowed video MIME types and max size |
| `POST` | `/submissions/upload-url` | student | Signed GCS upload |
| `POST` | `/submissions/from-upload` | student | Finalize after PUT |
| `POST` | `/submissions` | student | Legacy multipart create |
| `GET` | `/submissions` | signed in | Caller's submissions |
| `GET` | `/submissions/{id}` | signed in | One submission; poll this |
| `GET` | `/submissions/{id}/video` | signed in | Video access |
| `GET` | `/submissions/{id}/analysis` | signed in | AI analysis |
| `GET` | `/submissions/{id}/report` | signed in | Report (student after publish) |
| `GET` | `/submissions/{id}/team` | signed in | Team on the submission |
| `POST` | `/submissions/{id}/withdraw` | student | Withdraw |
| `POST` | `/submissions/{id}/evaluate` | evaluator, admin | Queue Gemini; **202** |
| `POST` | `/submissions/{id}/evaluate-github-ai` | evaluator, admin | Queue GitHub analysis; **202** |
| `POST` | `/submissions/{id}/submit-for-review` | evaluator | Hand to super admin |
| `POST` | `/submissions/{id}/approve-evaluation` | admin | Approve score |
| `POST` | `/submissions/{id}/request-changes` | admin | Send back |
| `POST` | `/submissions/{id}/publish` | admin | Show report to the student |
| `POST` | `/submissions/{id}/assign` | admin | Assign, reassign, or unassign. A remark is required only when one evaluator replaces another |
| `GET` | `/submissions/assigned-to-me` | evaluator | Flat assigned list |
| `GET` | `/submissions/evaluator/hackathons` | evaluator | Hackathons that have their work |
| `GET` | `/submissions/evaluator/hackathons/{id}` | evaluator | Their rows for one hackathon |
| `GET` | `/submissions/admin/hackathons` | admin | Hackathons with counts |
| `GET` | `/submissions/admin/all` | admin | Every submission |
| `GET` | `/submissions/admin/hackathons/{id}` | admin | Queue. `page` switches the body to `{ items, total, page, page_size, round_summary }` |
| `POST` | `/submissions/admin/hackathons/{id}/assign-equally` | admin | Split unassigned work across evaluators |
| `GET` | `/submissions/admin/hackathons/{id}/export/csv` | admin | Download every submission as CSV |

Admin list filters: `page`, `page_size` (default 10, max 100), `round_index`, `status` (`uploaded`, `processing`, `completed`, `failed`), `review_status` (`none`, `pending_review`, `changes_requested`, `approved`), `q` (team name, theme name, or submission id).

Signed upload:

```bash
# 1. Prepare
curl -X POST http://localhost:8000/submissions/upload-url \
  -b cookies.txt -H "X-CSRF-Token: $CSRF" \
  -H "Content-Type: application/json" \
  -d '{"content_type":"video/mp4","filename":"demo.mp4"}'

# 2. PUT the file to upload_url with the same Content-Type

# 3. Finalize with the returned video_path
curl -X POST http://localhost:8000/submissions/from-upload \
  -b cookies.txt -H "X-CSRF-Token: $CSRF" \
  -H "Content-Type: application/json" \
  -d '{"video_path":"<from step 1>"}'
```

Direct browser upload needs GCS CORS that includes the frontend origin. The bucket must already exist.

### Setup data

| Prefix | Operations |
|---|---|
| `/themes` | Create, list, get, patch, delete |
| `/universities` | Campuses. `GET /universities` is public (registration and profile dropdown). Create, update, and delete, plus `/{id}/batches`, are admin |
| `/products` | `GET /products` is public (sign-up dropdown). `GET /products/admin`, `POST /products`, `PATCH /products/{id}`, `DELETE /products/{id}` are admin (custom roles need Product Management). Delete is refused with `409 PRODUCT_HAS_USERS` while students use the product: deactivate it with `is_active: false`. Only one General product exists, and it cannot be deactivated or deleted |
| `/evaluation-requirements` | CRUD, plus `/{id}/scoring-setup`, `/{id}/metric-scoring` get, put, delete |
| `/ai-evaluation-metric-scoring` | Scorecard CRUD by scoring id |
| `/ai-evaluation-prompts` | List, get, and replace a prompt by key |

### People and settings

| Prefix | Who | Operations |
|---|---|---|
| `/admin/overview` | admin | Counts for the dashboard |
| `/admin/analysis` | admin | Hackathon and evaluator performance. Custom roles need the Analysis permission |
| `/admin/users` | admin | Paginated user list. Filters: `role`, `q`, `university_id`, `product_id`. `/admin/users/export` takes the same filters; the CSV ends with a Product column |
| `/admin/user/{user_id}` | admin | Get, patch, delete |
| `/admin/evaluators` | admin | Approved and all evaluator lists |
| `/admin/evaluators/pending` | admin | Waiting for approval |
| `/admin/evaluators/{user_id}` | admin | Get, delete |
| `/admin/evaluators/{user_id}/approve` | admin | Set `approval_status` to `approved` and send it to the auth service. Repeating it resends it |
| `/admin/access/permissions` | super admin | Permission catalog |
| `/admin/access/roles` | super admin | Custom roles: list, create, patch, delete |
| `/admin/access/users` | super admin | Staff logins: list, create, patch, delete |
| `/admin/access/logs` | super admin | Activity log, paginated |
| `/admin/access/observation` | super admin | Observation summary |
| `/super-admin/settings` | super admin | App settings, profile password, per-role verification, hackathon delete, database reset |
| `/admin/auth-service/sync-catalog` | super admin | Send all products, universities and batches to the auth service |
| `/admin/auth-service/sync-roles` | super admin | Send all custom roles to the auth service |

`POST /super-admin/settings/reset-database` and hackathon delete remove Firestore data for that action. Reset also deletes every login except Super Admin from the auth service (`DELETE /internal/users/{id}` per user; a failure is logged and the reset goes on). Treat them as production-destructive.

### Internal jobs

`POST /internal/jobs/evaluate-submission` is for Cloud Tasks, not the SPA. The caller sends `X-Internal-Job-Secret`. Leave `CLOUD_TASKS_*` unset locally; `EVALUATION_JOB_MODE=auto` then uses `BackgroundTasks`.

## Errors

| Source | Client sees |
|---|---|
| `AppError` | Its status and `{ "detail" }`, or `{ "detail": { "code", "message" } }` when a code is set |
| Uncaught `ValueError` | 400, 404, 409, or 413 from the message text |
| `InfrastructureError` | 503 and a generic body |
| Any other exception | 500 `{ "detail": "Internal server error" }` (stack is logged) |

## Configuration

Copy `.env.example` to `.env`. The process reads environment variables. `.env` is gitignored.

Required before startup:

| Variable | Purpose |
|---|---|
| `FIREBASE_PROJECT_ID` | Firebase / GCP project |
| `FIREBASE_PRIVATE_KEY` | Service account private key. Keep `\n` escapes; the app turns them into newlines |
| `FIREBASE_CLIENT_EMAIL` | Service account email |
| `AUTH_SERVICE_URL` | challazo-auth-service base URL (local: `http://localhost:8090`) |
| `AUTH_SERVICE_INTERNAL_SECRET` | Sent as `X-Internal-Secret`. Same value as the auth service's `INTERNAL_API_SECRET` |

The app does not start while `AUTH_SERVICE_URL` or `AUTH_SERVICE_INTERNAL_SECRET` is empty (`Missing required settings: ...`).

`FIREBASE_PRIVATE_KEY_ID` and `FIREBASE_CLIENT_ID` are optional and match the service account JSON. Firestore does not use a Realtime Database URL.

| Variable | Local default | Purpose |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | falls back to `FIREBASE_PROJECT_ID` | GCS and Gemini project |
| `GOOGLE_CLOUD_LOCATION` | `global` | Gemini location |
| `EVALUATION_BUCKET_NAME` | — | Existing GCS bucket for videos and banners |
| `GEMINI_MODEL` | `gemini-3.5-flash` | Video model |
| `GEMINI_ENTERPRISE` | `true` | Enterprise Gemini client |
| `ENVIRONMENT` | `development` | `production` hides `/docs` unless `ENABLE_API_DOCS=true` |
| `ALLOWED_ORIGINS` | localhost and the Vercel app | CORS allow-list, credentials on |
| `COOKIE_SAMESITE` | `lax` | `none` for cross-origin HTTPS |
| `CSRF_PROTECTION` | `true` | Require `X-CSRF-Token` on mutations |
| `SEED_ON_STARTUP` | `true` | Seed the built-in roles and products |
| `EVALUATION_JOB_MODE` | `auto` | Cloud Tasks when queue, target, and secret are set; otherwise in-process |
| `EMAIL_PROVIDER` | console in development | `smtp` (Brevo) or `firestore` |
| `GITHUB_AI_EVALUATION_URL` | analyser Cloud Run URL | GitHub scoring service |
| `OTP_PEPPER` | `FIREBASE_PROJECT_ID` | Hash pepper for team join codes |
| `AUTH_SERVICE_ISSUER` | `challazo-auth-service` | Expected `iss` of auth service tokens |

Brevo (production email): `SMTP_HOST=smtp-relay.brevo.com`, `SMTP_PORT=587`, `SMTP_USERNAME`, `SMTP_PASSWORD` (the SMTP key), and `SMTP_FROM` set to a verified sender. `SMTP_FROM_NAME` defaults to `Challazo`.

## Deployment

A push to the Git branch **`production`** is what the Cloud Build trigger should build. `cloudbuild.yaml` runs in **asia-south1** and deploys Cloud Run service **`challazo-backend`** from Artifact Registry repo `challazo-backend`. The same image is also deployed as **`challazo-evaluator`**, which runs AI evaluation jobs (one request per instance, at most four instances). The API enqueues those jobs; the site does not call the evaluator. Both services run as `challazo-backend-deploy@$PROJECT_ID.iam.gserviceaccount.com`. The container listens on port 8080. The API is `--allow-unauthenticated`; authorization is the application cookie and Bearer check. Memory 1 GiB, 1 CPU, timeout 3600s.

`_ALLOWED_ORIGINS` and `_GCS_CORS_ORIGINS` include `https://challazo.in`, `https://www.challazo.in`, and local `localhost` / `127.0.0.1` on ports 3000 and 5173. The storage list is what lets the browser PUT a demo video. When the production hostname changes, keep those local origins.

Cloud Build substitutions (override per trigger):

| Substitution | Default |
|---|---|
| `_SERVICE_NAME` | `challazo-backend` |
| `_AR_REPO` | `challazo-backend` |
| `_ALLOWED_ORIGINS` | `https://challazo.in`, `https://www.challazo.in`, localhost and `127.0.0.1` on ports 3000 and 5173 |
| `_GCS_CORS_ORIGINS` | same list as `_ALLOWED_ORIGINS` |
| `_ENVIRONMENT` | `production` |
| `_SEED_ON_STARTUP` | `false` |
| `_SMTP_HOST` / `_SMTP_PORT` / `_SMTP_FROM` | Brevo relay, 587, `noreply@mail.challazo.nxtlab.tech` |
| `_GITHUB_AI_EVALUATION_URL` | GitHub analyser URL |
| `_OTP_MAX_SENDS_PER_IP_PER_HOUR` | `2000` (no longer read) |
| `_OTP_MAX_SENDS_PER_EMAIL_PER_HOUR` | `5` (no longer read) |
| `_AUTH_SERVICE_URL` | empty. Required: the build stops at its first step until the trigger sets it |

Secret Manager names mounted on the service: `FIREBASE_PROJECT_ID`, `FIREBASE_PRIVATE_KEY`, `FIREBASE_CLIENT_EMAIL`, `INTERNAL_JOB_SECRET`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `INTERNAL_API_SECRET` (mounted as `AUTH_SERVICE_INTERNAL_SECRET`, same value as on the auth service). `FIREBASE_WEB_API_KEY` is no longer used and can be deleted once production runs this code.

The image does not contain `.env`. Production config is Secret Manager plus `--set-env-vars` in `cloudbuild.yaml`.

```bash
gcloud builds submit --config=cloudbuild.yaml
```

## Development commands

```bash
pytest
pytest tests/test_ids.py::test_new_id_is_version_5_and_unique
black .          # line length 100
flake8 app
mypy app
```

Route handlers are `async`. Firestore, GCS, SMTP, and auth service calls run through `app.utils.async_io.run_sync` so they do not block the event loop.
