# Challazo Backend

FastAPI service for the Challazo hackathon platform. Students enroll in a published round, submit a demo, and wait for review. Admins assign approved evaluators. Evaluators score with a rubric and can run Gemini on the demo video and an external analyser on a GitHub URL. A super admin approves evaluations. Students see scores and the round leaderboard only after those results are published.

Data lives in **Cloud Firestore**. Videos live in **Google Cloud Storage**. Login uses **Firebase Authentication**. There is no Realtime Database and no Postgres.

System design (layers, collections, job flow) is in [docs/architecture.md](docs/architecture.md). Field-level request and response schemas are the OpenAPI document at `/docs` when the API is running in development.

## Stack

| Concern | Choice |
|---|---|
| API | FastAPI, Python ≥ 3.11, Pydantic v2 |
| Auth | Firebase Identity Toolkit login, Admin SDK token verification, Firestore roles |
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
  utils/seeder.py      # startup Super Admin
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

`SEED_ON_STARTUP=true` (the local default) creates one Super Admin if that account is missing:

| Field | Value |
|---|---|
| Email | `superadmin@challazo.in` |
| Role | `super_admin` |
| Password | `password` on that user in `app/utils/seeder.py` |

It also creates the default products when no product with that name exists: `NIAT` (NIAT, all NIAT campuses), `NxtWave Academy` and `NxtWave Launchpad` (NON_NIAT), and `General` (GENERAL).

The seed does not create sample students, evaluators, or AI prompts. Admins are created later from Application Access. A previous bootstrap login `admin@nxtwave.co.in` is deleted on startup if it still exists. Set `SEED_ON_STARTUP=false` in production after the Super Admin exists. A seed failure is logged and does not stop the process.

This process writes to the Firebase project in `.env`. A local run against a shared project creates that Super Admin there.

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

`POST /auth/login` calls Firebase Identity Toolkit with `FIREBASE_WEB_API_KEY`. It does not mint tokens with the Admin SDK. A successful login sets an HttpOnly `access_token` cookie. The JSON body includes `csrf_token` for the SPA. Swagger and scripts can send `Authorization: Bearer <id_token>` instead of the cookie.

A token that Firebase accepts but that has no Firestore user document returns `404`.

Mutating requests must send header `X-CSRF-Token` equal to the `csrf_token` cookie when `CSRF_PROTECTION=true`. On a cross-origin frontend, read the token from the login JSON or from `GET /auth/csrf`. The API cookie is not visible to `document.cookie` on the frontend origin. `POST /auth/change-password` also requires the current password when `REQUIRE_CURRENT_PASSWORD_ON_CHANGE=true`.

Local cookie default is `COOKIE_SAMESITE=lax`. A cross-origin production frontend uses `none` (Secure, HTTPS).

```bash
curl -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -c cookies.txt \
  -d '{"email":"superadmin@challazo.in","password":"<password-from-seeder>"}'
```

### Registration

Students and evaluators share one verification sequence. Team formation happens later, per hackathon round.

1. `POST /auth/register/start` — `{ "email", "mobile_number" }`, or `{ "role": "evaluator", "email" }`. Evaluator email must be `@nxtwave.co.in`. Returns `session_id`.
2. `POST /auth/email/send-otp` — `{ "session_id", "email" }`.
3. `POST /auth/email/verify-otp` — `{ "session_id", "code" }`.
4. Firebase Phone Auth in the browser, then `POST /auth/verify-phone-token` — `{ "session_id", "firebase_id_token", "mobile_number" }`.
5. `POST /auth/register/complete` for a student, or `POST /auth/register/evaluator/complete` for an evaluator.

Evaluator accounts start as `pending`. `POST /auth/register/evaluator` returns `410`; use the sequence above.

In development, email OTP is printed in the server log unless `EMAIL_PROVIDER=smtp`. Phone Auth must be enabled in the Firebase console. Use `http://127.0.0.1:5173` for local phone testing; Firebase rejects `localhost` as an authorized domain.

Staff invited by a super admin finish their own profile with `POST /auth/profile/start` and `POST /auth/profile/complete`.

### Student sign-up V2 (short form)

`POST /auth/register/complete` accepts two bodies. Sending `is_nxtwave_student` selects V2. The old body (V1: `university_id`, `batch_id`, `niat_id` or `college_id`, `mobile_number`) still works unchanged and can be removed later.

1. `POST /auth/register/start` with `{ "email" }` only, then the email OTP steps above. The email OTP is always required for V2, even when the Super Admin student email toggle is off (`403 NOT_VERIFIED`), and `register/complete` must use the verified email (`403 EMAIL_MISMATCH`). Changing the email clears the verification. No mobile at sign-up.
2. `GET /products` (public) fills the product dropdown.
3. `POST /auth/register/complete` with `first_name`, `last_name`, `email`, `password`, `confirm_password`, `session_id`, `is_nxtwave_student`, and `product_id` when `is_nxtwave_student` is true. A student who answers No is put on the General product. The response has `profile_completed: false`, and the session cookie is set.
4. Until the profile is done, every signed-in route except `/auth/me`, `/auth/csrf`, and the two student-profile routes answers `403 PROFILE_INCOMPLETE`. Public routes (`/products`, `/universities`, batches, logout, phone OTP) keep working.
5. `POST /auth/student-profile/start` with `{ "mobile_number" }` (the portal linked mobile number). Then Firebase Phone Auth and `POST /auth/verify-phone-token` with the returned `session_id`. Skip the phone step when `mobile_verification_required` is false.
6. `POST /auth/student-profile/complete` with `session_id` and `mobile_number`. A NIAT-product student also sends `university_id` (campus), `batch_id`, and `niat_id`. The response is the updated profile with `profile_completed: true`.

Field errors: `PRODUCT_ID_REQUIRED`, `PRODUCT_INACTIVE`, `PRODUCT_NOT_SELECTABLE`, `PRODUCT_NOT_FOUND`, `MOBILE_TAKEN`, `CAMPUS_REQUIRED`, `CAMPUS_NOT_NIAT`, `BATCH_REQUIRED`, `BATCH_UNIVERSITY_MISMATCH`, `NIAT_ID_REQUIRED`, `NIAT_ID_TAKEN`, `NOT_VERIFIED`, `IDENTIFIER_MISMATCH`, `PROFILE_ALREADY_COMPLETE`.

Existing students are put on a product with `python scripts/migrate_signup_v2.py` (dry run; add `--apply` to write).

### Auth service (dev only for now)

The separate challazo-auth-service can run next to the login above. Nothing is removed: every `/auth/*` route works as before.

- **Switch.** Super Admin `PUT /super-admin/settings/auth-service` with `{ "use_auth_service": true }`. The frontend reads `GET /auth-mode` on startup (no login) and uses `/auth-v2/*` when it is true, `/auth/*` otherwise. The switch cannot be turned on while `AUTH_SERVICE_URL` is empty (`400 AUTH_SERVICE_NOT_CONFIGURED`), and `GET /auth-mode` reports false whenever the URL is empty.
- **Forwarding.** `/auth-v2/{path}` is sent to `AUTH_SERVICE_URL/auth/{path}` with the method, query, body, `Authorization` header and `refresh_token` cookie. The answer comes back with its status and body. The auth service's `refresh_token` cookie is re-issued on this domain with `Path=/` (so it still reaches the backend when the frontend calls it through a prefix such as `/api/auth-v2/refresh`), HttpOnly, and the same SameSite/Secure rules as the session cookie. `/auth-v2/logout` clears it under `Path=/` and the old `Path=/auth-v2`. A cookie-only browser gets its `access_token` cookie sent on as `Authorization: Bearer` when it holds an auth service token. Errors: `503 AUTH_SERVICE_DISABLED` (no URL), `502 AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT`. Timeouts: 3 s to connect, 15 s to answer.
- **Session cookie.** When a forwarded answer contains `access_token` (login, register complete, refresh, profile complete), the usual `access_token` and `csrf_token` cookies are set and `csrf_token` is added to the JSON body, like `POST /auth/login`. `/auth-v2/logout` clears them. The auth service token lasts 15 minutes: on a `401`, call `POST /auth-v2/refresh` and retry.
- **Tokens.** `get_current_user` accepts only auth service tokens, whatever the switch says. A token whose `iss` is `AUTH_SERVICE_ISSUER` is checked as RS256 against `AUTH_SERVICE_URL/.well-known/jwks.json` (cached; reloaded when the key id is unknown, at most every 30 s), with `exp` and `iss`. `iat`/`exp` get 60 s of leeway, so a small clock difference between the auth service and this server (for example WSL running a few seconds behind Windows) is accepted. Anything else, a Firebase token included, is `401` (sign in again). Students and staff (Super Admin, Admin, custom roles, evaluators) are accepted. A staff user's role, permissions and approval still come from Firestore (`users/{id}` and the `roles` collection), never from the token. A token with a `legacy_uid` claim (a user migrated from Firebase) is that user's Firebase uid: it is used as the user id everywhere (`CurrentUser`, `users/{id}`, the mirror), so the user keeps all their data. A staff token without `legacy_uid` whose email already belongs to a Firebase account's `users` doc gets `409 AUTH_SERVICE_NOT_LINKED` (link the account with the migration first, so it isn't split in two). A pending evaluator is refused by the auth service itself at login (`403 EVALUATOR_PENDING`, passed through), and the evaluator screens still check `approval_status` in Firestore.
- **Firestore mirror.** An auth service student gets `users/{id}` with the same id: `email`, `name`, `first_name`, `last_name`, `role`, `product_id`, `product_category`, `university_id`, `batch_id`, `niat_id`, `mobile_no` (+91 form; docs mirrored earlier have `mobile_number`, still read as a fallback), `profile_completed`, `approval_status`, plus `auth_source: "auth_service"` and `auth_synced_at`. It is written after login, register complete and profile complete, and on any request where the document is missing or a newer token disagrees with it (read from `GET /internal/users/{id}`). A staff user's doc is written only when it is created, in the shape of a staff user made here (`role`, `custom_role_id` for custom roles, `approval_status` for evaluators, `employee_id`, `mobile_no`, `email_verified`, `phone_verified`, `profile_completed`); after that Firestore owns it, and a token with another role or `profile_completed` does not change it. A document that belongs to a Firebase account is never overwritten. Evaluator sign-up (`/auth-v2/register/evaluator/complete`) answers without a token, so the new pending evaluator is mirrored from the answer's `user_id` (read from `GET /internal/users/{id}`, or from the answer itself if that fails) and shows in Pending evaluators. When nothing can be saved the answer is `502 EVALUATOR_NOT_SAVED` ("try again"); a retry that gets `409 EMAIL_TAKEN` is answered as a success when Firestore already has that email as a pending evaluator.
- **Staff and roles.** Firestore owns staff data and the `roles` collection; each change is sent to the auth service after Firestore, with the Firestore id (the auth service also finds users by `legacy_uid`). Best effort (logged, the change still succeeds): create, update, rename (`POST /internal/roles/{id}/rename`) and delete a role (`PUT` / `DELETE /internal/roles/{id}`); a staff user's name or role and an Admin's name change (`PATCH /internal/users/{id}` with `first_name` / `last_name`, `role`, `custom_role_id` only for `custom`). Must go through, or nothing changes (`502 AUTH_SERVICE_SYNC_FAILED` / `AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT`): approving an evaluator (`PATCH` with `approval_status` before Firestore; approving an approved evaluator sends it again), creating a staff user (`POST /internal/users` with the password and no `legacy_uid`, before Firestore: `users/{id}` is written under the id it returns, with `auth_source: "auth_service"`; no Firebase login is made. An email already in Firestore is `409 EMAIL_TAKEN` before the call, and the auth service's own `409 EMAIL_TAKEN` is passed on. `503 AUTH_SERVICE_DISABLED` without `AUTH_SERVICE_URL`. If the Firestore write fails, the new auth service user is deleted again), deleting a staff user or an evaluator (`DELETE` first; `404 USER_NOT_FOUND` = not there, go on), changing a password and the forgot-password reset (`PUT /internal/users/{id}/password` before Firebase; 404 = go on), and the staff first-login profile. On the staff first-login profile, another auth service account with the same mobile or employee ID is a `409 PHONE_TAKEN` / `EMPLOYEE_ID_TAKEN` ("This mobile number is already used by another account"), and nothing is saved. Any other refusal names the reason in the 502 message, e.g. `(422 VALIDATION_ERROR: password: ...)`. New passwords (staff create, change password, forgot-password reset) follow the auth service rule, at least 8 characters with a letter and a number, and are checked first: `400 WEAK_PASSWORD` with the rule, before the auth service is touched. Super Admin `POST /admin/auth-service/sync-roles` sends every custom role (built-in ones are left out) to `POST /internal/roles/sync` and returns its answer (`total`, `created`, `updated`, `skipped`, `problems`).
- **Staff first-login profile.** It stays here, on `/auth/profile/start` and `/auth/profile/complete`, for staff from either system. Email code only: `profile/start` takes `{ "email" }` (the login email), then the email OTP routes, then `profile/complete` with `session_id`, `email`, `employee_id` and `mobile_number`. The mobile is stored as a plain field (`phone_verified: false`); there is no mobile code. On complete, the auth service gets `PATCH /internal/users/{id}` with `profile_completed: true`, `employee_id`, `mobile_number` (10 digits), `email_verified` and `phone_verified: false` before Firestore is updated. Only Admin and custom-role staff do it; Super Admins and evaluators never have `profile_completed: false`.
- **Catalog.** Products, universities and batches stay managed here. Every create, update and delete is sent to the auth service with `X-Internal-Secret`: `PUT /internal/catalog/{products|universities|batches}/{id}` with the item, `DELETE` for removals. A failed call is logged and the change still succeeds. Super Admin `POST /admin/auth-service/sync-catalog` sends `{ "products", "universities", "batches" }` (full lists) to `POST /internal/catalog/sync`.
- **Deleting a student or an evaluator.** `DELETE /admin/user/{id}` and `DELETE /admin/evaluators/{id}` first call `DELETE /internal/users/{id}` on the auth service, with the Firestore id (the `legacy_uid` of a migrated user); there is no Firebase Auth login to remove. `404 USER_NOT_FOUND` there means the user isn't in the auth service, and the delete goes on. If that fails, nothing is deleted here and the route answers `503 AUTH_SERVICE_DISABLED` (no `AUTH_SERVICE_URL`), `502 AUTH_SERVICE_UNAVAILABLE`, `504 AUTH_SERVICE_TIMEOUT` or `502 AUTH_SERVICE_DELETE_FAILED` (the auth service answered with an error; its status and code are in the message).

### Moving users to the auth service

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

### Password reset

1. `POST /auth/forgot-password/start` — `{ "email" }`. A user who signed up through the auth service (`auth_source: auth_service`) gets 404 `ACCOUNT_NOT_FOUND` here and from `POST /auth/login`, so the frontend uses the auth service login and reset.
2. Email OTP, then Firebase Phone Auth on the registered mobile.
3. `POST /auth/forgot-password/reset` — sets the new password and revokes refresh tokens. It does not log the user in.

Errors from verification use `{ "detail": { "code", "message" } }` (`EMAIL_TAKEN`, `INVALID_CODE`, `NOT_VERIFIED`, `RATE_LIMITED`, and others).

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
| `GET` | `/auth/registration-config` | Per-role email and mobile verification flags (student email always true; `student_signup_email_verification_required: true`) |
| `POST` | `/auth/login` | Session cookie |
| `GET` | `/auth/csrf` | CSRF token for an existing session |
| `POST` | `/auth/logout` | Clear the cookie |
| `POST` | `/auth/register/start` | Begin student or evaluator registration |
| `POST` | `/auth/email/send-otp` | Send email OTP |
| `POST` | `/auth/email/verify-otp` | Check email OTP |
| `POST` | `/auth/verify-phone-token` | Check Firebase phone token |
| `POST` | `/auth/register/complete` | Create the student (V2 short body, or the V1 body) |
| `POST` | `/auth/register/evaluator/complete` | Create a pending evaluator |
| `POST` | `/auth/forgot-password/start` | Start password reset |
| `POST` | `/auth/forgot-password/reset` | Set a new password |
| `GET` | `/products` | Active products for the sign-up dropdown (never General) |
| `GET` | `/auth-mode` | `{ "use_auth_service": bool }`: which login the frontend uses |
| any | `/auth-v2/{path}` | Forwarded to the auth service (see Auth service above) |

### Signed-in user — `/auth`

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/auth/me` | Current profile, role, approval |
| `PATCH` | `/auth/me` | Update own profile |
| `POST` | `/auth/change-password` | Change password (current password required) |
| `POST` | `/auth/profile/start` | Start staff email code verification |
| `POST` | `/auth/profile/complete` | Save staff employee id and mobile (not verified) |
| `POST` | `/auth/student-profile/start` | V2 student first login: start portal linked mobile verification |
| `POST` | `/auth/student-profile/complete` | V2 student first login: save mobile (and campus, batch, NIAT ID for NIAT) |
| `POST` | `/auth/verification/start` | Account verification session (email code only) |
| `POST` | `/auth/verification/complete` | Finish account verification |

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
| `/super-admin/settings` | super admin | App settings, profile password, per-role verification, auth service switch (`/auth-service`), hackathon delete, database reset |
| `/admin/auth-service/sync-catalog` | super admin | Send all products, universities and batches to the auth service |
| `/admin/auth-service/sync-roles` | super admin | Send all custom roles to the auth service |

`POST /super-admin/settings/reset-database` and hackathon delete remove Firestore data for that action. Treat them as production-destructive.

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
| `FIREBASE_WEB_API_KEY` | Identity Toolkit key used by `POST /auth/login`. Firebase console → Project settings → General → Web API key |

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
| `SEED_ON_STARTUP` | `true` | Create the Super Admin |
| `EVALUATION_JOB_MODE` | `auto` | Cloud Tasks when queue, target, and secret are set; otherwise in-process |
| `EMAIL_PROVIDER` | console in development | `smtp` (Brevo) or `firestore` |
| `GITHUB_AI_EVALUATION_URL` | analyser Cloud Run URL | GitHub scoring service |
| `OTP_PEPPER` | `FIREBASE_PROJECT_ID` | Hash pepper for email OTPs |
| `OTP_MAX_SENDS_PER_EMAIL_PER_HOUR` | `5` | Per inbox |
| `OTP_MAX_SENDS_PER_IP_PER_HOUR` | `2000` | Shared campus NAT. `0` disables the IP cap |
| `AUTH_SERVICE_URL` | empty (off) | challazo-auth-service base URL. Empty turns `/auth-v2`, auth service tokens and catalog sync off |
| `AUTH_SERVICE_INTERNAL_SECRET` | — | Sent as `X-Internal-Secret`. Same value as the auth service's `INTERNAL_API_SECRET` |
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
| `_OTP_MAX_SENDS_PER_IP_PER_HOUR` | `2000` |
| `_OTP_MAX_SENDS_PER_EMAIL_PER_HOUR` | `5` |
| `_AUTH_SERVICE_URL` | empty, so production stays off. Set it on the dev trigger |

Secret Manager names mounted on the service: `FIREBASE_PROJECT_ID`, `FIREBASE_PRIVATE_KEY`, `FIREBASE_CLIENT_EMAIL`, `FIREBASE_WEB_API_KEY`, `INTERNAL_JOB_SECRET`, `SMTP_USERNAME`, `SMTP_PASSWORD`. When `_AUTH_SERVICE_URL` is set, `INTERNAL_API_SECRET` is also mounted as `AUTH_SERVICE_INTERNAL_SECRET`, so that secret must exist in the project.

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

Route handlers are `async`. Firestore, GCS, SMTP, and Identity Toolkit run through `app.utils.async_io.run_sync` so they do not block the event loop.
