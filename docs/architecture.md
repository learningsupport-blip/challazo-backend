# Architecture — Challazo Backend

This document describes the **current** backend: a FastAPI API that runs hackathons (rounds, teams, submissions), AI-assisted video evaluation, optional GitHub repository analysis, admin review, and per-round leaderboards.

API contracts and frontend handoff live in the [README](../README.md). This file is the system design.

---

## 1. What the system is

Students enroll in a published hackathon round (solo or team), submit a demo (video and/or form answers), and wait for evaluation. Admins assign **approved evaluators**. Evaluators score with a rubric, optionally run **Gemini** on the demo video and an external **GitHub analyser** on a repo URL, then submit for review. Admins approve (or request changes). Students see scores and ranking only after the admin publishes.

| Concern | Choice |
|---------|--------|
| Runtime | FastAPI (Python ≥ 3.11) on Cloud Run |
| Auth | Firebase Auth (Identity Toolkit login + Admin SDK verify) |
| Database | Cloud Firestore (schemaless; collection names are conventions) |
| Object storage | GCS (`EVALUATION_BUCKET_NAME`) |
| Video AI | Vertex / Gemini (`google-genai`, multimodal `gs://` URI) |
| Repo AI | External Cloud Run analyser (`GITHUB_AI_EVALUATION_URL`) |
| Email | Brevo SMTP (OTP + leaderboard notify); optional Firestore `mail` |
| Long jobs | Cloud Tasks → `POST /internal/jobs/evaluate-submission` (local: FastAPI `BackgroundTasks`) |
| Timezone | Asia/Kolkata (IST) for dates, windows, and timestamps |

There is **no Postgres**. Firestore is the system of record. Cloud Tasks delivers AI evaluation to the `challazo-evaluator` Cloud Run service (same image, up to four instances). The public API only enqueues that job. Locally, the same `evaluate_submission` path runs inside this process.

---

## 2. Design principles

1. **Routes → services → I/O.** Handlers parse HTTP, call a service, map errors. They do not talk to Firestore or Gemini directly.
2. **`FirebaseService` is the only Firebase Admin client.** Never import `firebase_admin` in routes or domain services.
3. **One process-scoped container.** `AppContainer` in `app/dependencies.py` is built in lifespan and injected with `Depends`. Constructors still work without the container (tests, scripts).
4. **Sync I/O off the event loop.** Route handlers are `async def`; Firestore, GCS, SMTP, and Identity Toolkit run through `app.utils.async_io.run_sync` (`asyncio.to_thread`).
5. **Roles live on the Firestore user document**, not Firebase custom claims: `student` | `evaluator` | `admin`. Evaluators also have `approval_status`.
6. **Clients poll.** Video AI and GitHub AI return `202` and persist status on the submission; the SPA polls `GET /submissions/{id}`.

---

## 3. System context

```mermaid
flowchart LR
  SPA["SPA\nChallazo / Vercel"]
  CR["Cloud Run\nchallazo-backend\nasia-south1"]
  AUTH["Firebase Auth\nIdentity Toolkit"]
  FS["Cloud Firestore"]
  GCS["GCS\nhackathon-evaluations"]
  GEM["Vertex AI / Gemini"]
  BREVO["Brevo SMTP"]
  GHA["GitHub Analyser\nCloud Run"]
  TASKS["Cloud Tasks\nevaluation-jobs"]
  PHONE["Firebase Phone Auth"]

  SPA -->|"HTTPS, cookie + CSRF"| CR
  SPA --> PHONE
  CR --> AUTH
  CR --> FS
  CR --> GCS
  CR --> GEM
  CR --> BREVO
  CR --> GHA
  CR --> TASKS
  CR --> PHONE
  TASKS -->|"POST /internal/jobs/…"| CR
```

The SPA never calls Gemini or the GitHub analyser. Signed GCS PUT URLs let the browser upload video straight to the bucket.

---

## 4. Process layers

```mermaid
flowchart TB
  subgraph http [HTTP]
    MAIN["app/main.py\nCORS, lifespan, routers, /health"]
    R["app/routes/*"]
    MW["auth_middleware\nFastAPI dependencies, not ASGI"]
    ERR["AppError / ValueError / Exception handlers"]
  end
  subgraph di [Process]
    C["AppContainer\napp/dependencies.py"]
  end
  subgraph svc [Services]
    S["Domain services + SubmissionService mixins"]
  end
  subgraph io [I/O]
    FB["FirebaseService singleton"]
    ST["GCS Client"]
    AI["genai.Client"]
    SMTP["EmailService"]
  end
  MAIN --> R
  R --> MW
  R --> C
  R --> ERR
  C --> S
  S --> FB
  S --> ST
  S --> AI
  S --> SMTP
```

| Layer | Path | Responsibility |
|-------|------|----------------|
| App factory | `app/main.py` | CORS allow-list + credentials, lifespan, routers, error handlers, `/` and `/health` |
| Routes | `app/routes/` | HTTP surface; `Depends` + `run_sync` |
| Auth | `app/middleware/auth_middleware.py` | Cookie/Bearer token, CSRF, role gates |
| Models | `app/models/` | Pydantic request/response (not Firestore schemas) |
| Services | `app/services/` | Business rules |
| Utils | `app/utils/` | IST time, GCS signed URLs, OTP, round helpers, CORS |
| Errors | `app/exceptions.py` | `AppError` hierarchy (`BadRequest`, `Unauthorized`, `Forbidden`, `NotFound`, `Conflict`, `TooManyRequests`, `InfrastructureError`) |

Startup (`lifespan`):

1. `init_app_container(app)` — Firebase, GCS client, all domain services.
2. Optional `DatabaseSeeder` when `SEED_ON_STARTUP` is true (default locally; false in production Cloud Build). Seed failures are logged and **do not** abort startup.

---

## 5. HTTP surface

| Router | Prefix | Audience |
|--------|--------|----------|
| `auth` | `/auth` | Login, cookies, CSRF, register + email OTP + phone verify |
| `admin` | `/admin` | Users, evaluator approve/list |
| `access` | `/admin/access` | Super Admin roles, permissions, and staff logins |
| `settings` | `/super-admin/settings` | Super Admin only: profile-password change, registration OTP toggles, deleting one hackathon and its submissions, and Reset Database. A wrong Profile Password is 400, so the login session stays. Admin and custom roles get 403. |
| `hackathon` | `/hackathons` | CRUD, drafts, round publish, **catalog**, leaderboard |
| `hackathon_registration` | `/hackathons` | Registration settings, student register, admin registrations list and CSV |
| `teams` | `/hackathons` | Round enrollment, create/join team, join codes |
| `submissions` | `/submissions` | Upload, assign, evaluate, GitHub AI, review, Sheets export |
| `theme` | `/themes` | Reusable problem themes |
| `university` | `/universities` | Admin catalogue of campuses; public list for student register and profile |
| `product` | `/products` | Admin product catalogue; public list for the sign-up dropdown |
| `evaluation_requirement` | `/evaluation-requirements` | Rubric / form field definitions |
| `evaluation_prompt` | `/ai-evaluation-prompts` | Gemini prompt templates |
| `metric_scoring` | `/ai-evaluation-metric-scoring` | Per-field scoring config |
| `performance_analysis` | `/admin/analysis` | Hackathon and evaluator performance for the Analysis screen |
| `internal_jobs` | `/internal/jobs` | Cloud Tasks worker (`X-Internal-Job-Secret`) — not the SPA |

Swagger (`/docs`, `/redoc`, `/openapi.json`) is on in development and off in production unless `ENABLE_API_DOCS=true`.

---

## 6. Service graph

Built once in `build_app_container()`:

```mermaid
flowchart TB
  FB[FirebaseService]
  ST[GCS Client]
  US[UserService]
  VS[VerificationService]
  HS[HackathonService]
  HD[HackathonDraftService]
  TS[TeamService]
  SS[SubmissionService]
  LS[LeaderboardService]
  EJ[EvaluationJobService]
  TH[ThemeService]
  UN[UniversityService]
  ER[EvaluationRequirementService]
  EP[EvaluationPromptService]
  MS[MetricScoringService]
  RS[RegistrationService]
  AS[AppSettingsService]
  PS[ProductService]

  US --> FB
  VS --> FB
  VS --> US
  TH --> FB
  UN --> FB
  VS --> UN
  PS --> FB
  VS --> PS
  ER --> FB
  EP --> FB
  MS --> FB
  MS --> ER
  HS --> FB
  HS --> ER
  HS --> TH
  HS --> ST
  HD --> FB
  HD --> HS
  LS --> FB
  LS --> HS
  LS --> US
  TS --> FB
  TS --> HS
  TS --> US
  RS --> FB
  RS --> US
  SS --> FB
  SS --> US
  SS --> HS
  SS --> TH
  SS --> ST
  SS --> EP
  SS --> MS
  SS --> TS
  EJ --> SS
  AS --> FB
  AS --> ST
```

`HackathonExportService` is constructed per request from the same container (not stored as a container field). `GET /submissions/admin/hackathons/{id}/export/csv` downloads every submission in that hackathon as one UTF-8 CSV.

### SubmissionService mixins

`app/services/submission_service.py` re-exports a façade composed in `app/services/submission/service.py`:

| Mixin | File | Responsibility |
|-------|------|----------------|
| `CreateMixin` | `create.py` | Multipart and signed-URL create; uniqueness |
| `QueryMixin` | `query.py` | ACL, enrichment, lists |
| `AssignmentMixin` | `assignment.py` | Assign evaluators; optional auto-AI enqueue |
| `AnalysisMixin` | `analysis.py` | Gemini video analysis → `analysis` + scorecard |
| `GithubAiMixin` | `github_ai.py` | Gemini context + external analyser |
| `ReviewMixin` | `review.py` | Submit-for-review / approve / request-changes / publish |

Shared collections and Gemini/GCS clients live on `SubmissionServiceBase`.

---

## 7. Authentication and authorization

### Login

`POST /auth/login` does **not** mint tokens with the Admin SDK. It calls Firebase Identity Toolkit `signInWithPassword` (`FIREBASE_WEB_API_KEY`), checks `aud` / `uid` against the Firestore user, then sets:

- HttpOnly `access_token` cookie
- `csrf_token` cookie
- JSON body includes `csrf_token` (required for cross-origin SPAs; `document.cookie` cannot read the API cookie)

`Authorization: Bearer` still works for Swagger and non-browser clients.

### Request auth

`get_current_user`:

1. Cookie first, then Bearer header.
2. If the token came from the cookie and the method is mutating, require `X-CSRF-Token` matching the CSRF cookie (`CSRF_PROTECTION`).
3. Verify JWT (shape + project `aud`, then Admin SDK).
4. Load `users/{uid}`. A valid Firebase token **without** a Firestore user → 404.

A token whose `iss` is `AUTH_SERVICE_ISSUER` comes from challazo-auth-service instead. It is checked as RS256 against the auth service JWKS (cached, reloaded on an unknown `kid`), then the user is read from the Firestore mirror `users/{id}`, filled from `GET /internal/users/{id}` when missing or older than the token. Students and staff are accepted; a staff user's role, permissions, approval and profile come from Firestore, not the token (the mirror writes them only when it creates the doc). A staff token without `legacy_uid` whose email belongs to a Firebase account's doc gets `409 AUTH_SERVICE_NOT_LINKED`. When the token has a `legacy_uid` claim (a user migrated from Firebase), that is the user id instead of `sub`, so `users/{legacy_uid}` and everything keyed by it still belong to them. Both kinds are accepted whatever the switch says. `CurrentUser` has the same fields for both.

| Dependency | Rule |
|------------|------|
| `get_current_user` | Authenticated |
| `get_active_user` | Evaluators must be `approved` |
| `get_student_user` | `role == student` |
| `get_evaluator_user` | `role == evaluator` and approved |
| `get_admin_user` | `role == admin` |

Pending evaluators may call `/auth/me`; other app routes return 403 until approved.

### Registration

Student and evaluator share one registration flow (`VerificationService`). Super Admin turns email OTP and mobile OTP on or off together for both roles (`app_settings/registration`, default both on):

1. `POST /auth/register/start` → `verification_sessions` doc
2. Email OTP via `EmailService` (Brevo in prod)
3. Firebase Phone Auth in the browser → `POST /auth/verify-phone-token`
4. `POST /auth/register/complete` creates Auth + Firestore user and sets the login cookies.
   Student complete requires `university_id` from `GET /universities` (public) and
   `batch_id` from `GET /universities/{id}/batches` for that same university. A batch
   from another university is `409 BATCH_UNIVERSITY_MISMATCH`. The user doc stores
   `university`, `university_id`, `university_location`, `batch_id`, `batch_name`,
   and `college_type` (`NIAT` or `Non NIAT`, copied from the university). A NIAT
   university requires `niat_id` (`400 NIAT_ID_REQUIRED`, `409 NIAT_ID_TAKEN`).
   A Non NIAT university requires `college_id` (`400 COLLEGE_ID_REQUIRED`).
   That college id is unique only within the same university
   (`409 COLLEGE_ID_TAKEN`).

#### Sign-up V2 (short form) and the student first-login profile

`POST /auth/register/complete` picks its shape in one place,
`RegisterCompleteRequest.is_v2`: a body with `is_nxtwave_student` is V2, anything else
is the V1 body above (kept unchanged; it can be removed with that property and
`VerificationService._complete_v1`).

1. `POST /auth/register/start` with only the email, then `POST /auth/email/send-otp`
   and `/email/verify-otp`. The email OTP is **always required** for V2, even when the
   Super Admin student email toggle is off: `register/complete` answers
   `403 NOT_VERIFIED` for an unverified session and `403 EMAIL_MISMATCH` when the body's
   email is not the verified one. Changing the email on the session (`register/start`
   with the same `session_id`) clears the verification, so the new email needs a new
   OTP. The usual OTP rules apply (6 digits, 10-minute expiry, 60-second resend
   cooldown, 5 attempts, hourly send caps). Mobile is not asked, so it is not checked.
2. `POST /auth/register/complete` with name, email, password, `confirm_password`,
   `session_id`, `is_nxtwave_student`, and `product_id` (required when Yes; must be an
   active, non-General product). No → the backend uses the General product. The user
   doc stores `product_id`, `product_name`, `product_category`, `is_nxtwave_student`,
   `role: student`, `approval_status: approved`, `profile_completed: false`,
   `mobile_no: null`, `phone_verified: false`.
3. Like Super Admin-created staff, a user with `profile_completed: false` gets
   `403 PROFILE_INCOMPLETE` from `get_current_user` on every route except `/auth/me`,
   `/auth/csrf`, and the profile routes. Public routes (products, campuses, batches,
   logout, phone token) need no login and are not blocked.
4. `POST /auth/student-profile/start` with the portal linked mobile number opens a
   `verification_sessions` doc with `purpose: student_profile` bound to the user
   (`409 MOBILE_TAKEN` if another account has it). The browser runs Firebase Phone
   Auth and calls `POST /auth/verify-phone-token`. The NxtWave portal OTP check
   replaces this in a later phase (`products.profile_verification_enabled` is stored
   for it, with no effect yet).
5. `POST /auth/student-profile/complete`. Every category needs the verified mobile
   (required only while the student mobile channel is on, same as staff profiles).
   NIAT also needs `university_id` (a NIAT campus, `CAMPUS_NOT_NIAT` otherwise),
   `batch_id` of that campus (`BATCH_UNIVERSITY_MISMATCH`), and a unique `niat_id`
   (`NIAT_ID_TAKEN`); `college_type: NIAT` is set so Analysis still counts them.
   NON_NIAT and GENERAL need only the mobile. Then `profile_completed: true`.

`associate_all_niat_campuses: false` currently allows any NIAT campus too, because
products do not store a campus list yet (TODO in `_niat_profile_fields`).

`scripts/migrate_signup_v2.py` puts existing students on a product: `college_type`
NIAT → NIAT, Non NIAT → `--non-niat-product` (default NxtWave Academy), with
`is_nxtwave_student` and `profile_completed` true. Dry run unless `--apply`.

`GET /auth/registration-config` is public. It returns a checkbox pair for `student`, `evaluator`, and `application_access` (admin and custom accounts). The two top-level booleans repeat the student pair. Because V2 student sign-up always needs the email OTP, this public response always reports `student.email_verification_enabled` and the top-level `email_verification_enabled` as true and adds `student_signup_email_verification_required: true`; the stored toggle (Super Admin page, V1 body, login popup) is unchanged. The register page reads the pair for the role it is creating, hides Verify for a channel that is off, still collects the email and mobile, and `register/complete` stores that channel as `email_verified` / `phone_verified: false` with `verification_required: false`. Application Access first login (`POST /auth/profile/start` then `/profile/complete`) uses only the email checkbox of the `application_access` pair; the mobile is saved as a plain field. Turning a channel back on does not popup anyone by itself. `PUT /super-admin/settings/registration` saves all three pairs. `POST /super-admin/settings/registration/release` with `{ "batch_size": 20 }` marks the next oldest waiting students, evaluators, and Application Access accounts whose role still has email verification on (`verification_required: true`). It does not send OTP mail. On the next `POST /auth/login` or `GET /auth/me`, `verification_due.email` is true only for a released account whose email is not verified while email verification is on for that role. There is no mobile code: `verification_due` has no `mobile`, and the mobile checkboxes no longer make anyone due. The popup calls `POST /auth/verification/start`, the email OTP routes, then `POST /auth/verification/complete`. Older accounts with a missing verified flag are treated as already verified. A registration document saved before per-role checkboxes (only the two top-level booleans) still applies those two values to every role until it is saved again.

OTP rate limits (Firestore `otp_rate_limits`): **5 sends/hour per email**, **2000/hour per IP** (campus NAT), 60s resend cooldown. Codes are hashed (SHA-256 + pepper).

### Forgot password

Unauthenticated. Same `verification_sessions` collection with `purpose: "password_reset"`:

1. `POST /auth/forgot-password/start` — **email only**. If the address is registered, email OTP is sent immediately; response includes `mobile_last4` (UI) and `mobile_number` (Firebase Phone Auth). Unknown email, or a user doc with `auth_source: auth_service` (their password is in the auth service) → `ACCOUNT_NOT_FOUND`. `POST /auth/login` answers the same for such a doc.
2. Reuse `POST /auth/email/send-otp`, `/email/verify-otp`, `/verify-phone-token`.
3. `POST /auth/forgot-password/reset` updates Firebase Auth password, revokes refresh tokens, deletes the session. **No login cookies** — user signs in again.

Register complete endpoints reject reset sessions (`PURPOSE_MISMATCH`).

### Auth service (dev)

Super Admin switch `app_settings/auth_service.use_auth_service` (default false; refused while `AUTH_SERVICE_URL` is empty). The SPA reads `GET /auth-mode` and, when true, signs students and staff up and in through `/auth-v2/{path}`, which `routes/auth_v2.py` forwards to `AUTH_SERVICE_URL/auth/{path}`. The refresh cookie is re-issued under `Path=/` (the deployed SPA calls the backend through `/api/*`, so a narrower path would never be sent back; logout also clears the old `Path=/auth-v2` cookie); a forwarded `access_token` also sets the normal `access_token` and `csrf_token` cookies, so the rest of the SPA is unchanged. After login, register complete and profile complete the student is mirrored to `users/{id}` (`auth_source: "auth_service"`). Evaluator sign-up has no token: the pending evaluator is mirrored from the answer's `user_id` (`502 EVALUATOR_NOT_SAVED` if that fails; a retry's `409 EMAIL_TAKEN` for a pending evaluator already in Firestore is a success). Products, universities and batches stay owned here; `ProductService` and `UniversityService` send each change to the auth service `/internal/catalog/*` (best effort), and `POST /admin/auth-service/sync-catalog` sends the full lists. Deleting a student, an evaluator or a staff user calls `DELETE /internal/users/{id}` first with the Firestore id (`404 USER_NOT_FOUND` = not there, go on); if that fails, Firestore is left untouched and the route answers with the error (see the README).

Staff and roles are owned here too. `AccessService` and `UserService` write Firestore, then call the auth service's internal API through `AuthServiceClient`: role create/update/rename/delete, staff name or role changes and an Admin's name change are best effort (`push_role`, `rename_role`, `remove_role`, `try_update_user`: logged on failure). Approving an evaluator (`PATCH /internal/users/{id}`, before Firestore), creating a staff user (`POST /internal/users`, with the password and no `legacy_uid`, before Firestore; `users/{id}` uses the id it returns and no Firebase login is made), deleting a staff user or an evaluator (`DELETE /internal/users/{id}`, before Firestore), password changes and the forgot-password reset (`PUT /internal/users/{id}/password`, before Firebase) and the staff first-login profile (`PATCH /internal/users/{id}`, before Firestore) must go through: they raise `AuthServiceCallError` (502/504) and nothing changes. A user the auth service doesn't have (`404 USER_NOT_FOUND`) is skipped. The staff first-login profile stays on `/auth/profile/*` for staff from either system. `POST /admin/auth-service/sync-roles` sends every custom role to `POST /internal/roles/sync`; the user migration script sends the catalog, then the roles, then the users.

---

## 8. Data stores

### Firestore collections

| Collection | Document | Purpose |
|------------|----------|---------|
| `users` | Firebase uid, or the auth service id for `auth_source: "auth_service"` | Profile, `role` (`super_admin`, `admin`, `evaluator`, `student`, `custom`), `custom_role_id`, `approval_status`. Student Management pages with `GET /admin/users?page=1&page_size=15&role=student&q=`. An optional `university_id` keeps only that college, an optional `product_id` keeps only that product, and `total` is the filtered count. An unknown or malformed id is 400. `GET /admin/users/export` downloads that same filtered list as one UTF-8 CSV. Omitting `page` still returns the full non-admin array. `GET /admin/overview` returns the Overview counts and the newest five pending evaluators. |
| `roles` | role slug (`admin`, `student`, `theme-editor`) | Named roles and their permission keys. The built-in Admin and Student roles are seeded and cannot be edited. A custom role's document id is its name slug. Custom users store `role=custom` and `custom_role_id`. Assigning the Admin role stores `role=admin`. |

`DELETE /admin/access/users/{id}` removes an Admin or custom-role login from the auth service, then Firestore. A Super Admin account cannot be deleted.
| `application_logs` | generated id | Signed-in actions for Super Admin Application Logs. Each row has the user, operation, status, duration, and an IST `created_at`. Rows older than 7 days are removed. `GET /admin/access/logs` pages that window with search and filters. |
| `verification_sessions` | session id | Registration or password-reset OTP/phone state |
| `otp_rate_limits` | `email:…` / `ip:…` | Sliding-window OTP counters |
| `hackathons` | hackathon id | Timeline rounds, themes, export sheet ids, `hackathon_url` and `documents_url` (optional links, `null` on older docs) |
| `hackathon_drafts` | draft id | Admin wizard drafts before publish |
| `hackathon_enrollments` | `{hackathonId}_{roundIndex}_{userId}` | One enrollment per user per round |
| `hackathon_teams` | team id | Round-scoped team + member ids |
| `team_join_codes` | code | 6-digit codes, ~5 minute TTL |
| `hackathon_registrations` | `{hackathonId}_{userId}` | One registration per student per hackathon: name, email, product, campus, batch (copied at registration), `registered_at` |
| `hackathon_registration_counts` | hackathon id | `{count, updated_at}`: registrations for the hackathon, changed only in a transaction |
| `submissions` | submission id | Student work, scorecard, review, GitHub AI |
| `analysis` | submission id | Gemini video result (report, checklist, scores) |
| `themes` | theme id | Problem catalogue |
| `universities` | university id | Admin-created university, shown as "campus" in the API docs (name, location, `college_type` `NIAT` or `Non NIAT`). A missing type is treated as NIAT |
| `products` | product id | NxtWave programme a student belongs to: `name` (unique), `category` (`NIAT`, `NON_NIAT`, `GENERAL`), `associate_all_niat_campuses` (NIAT only), `profile_verification_enabled` (stored for the future portal check), `is_active`. Exactly one GENERAL product, which cannot be deactivated or deleted. A product students use cannot be deleted or change category (`PRODUCT_HAS_USERS`). Seeded by name on startup: NIAT, NxtWave Academy, NxtWave Launchpad, General. Users snapshot `product_name` and `product_category` |
| `batches` | batch id | Batch name scoped to one `university_id`. Register only lists that university's batches. |
| `evaluation_requirements` | requirement id | Rubric / form fields |
| `ai_evaluation_prompts` | prompt key | Gemini prompt templates |
| `ai_evaluation_metric_scoring` | scoring id | Metric scoring config |
| `app_settings` | `security`, `registration`, `auth_service` | Profile Password, email/mobile OTP toggles, and the auth service switch |
| `mail` | message id | Optional Trigger Email queue |

Firestore is not schema-enforced. Pydantic models validate **API** payloads; stored docs are dicts.

### GCS object layout

| Object | Use |
|--------|-----|
| `submissions/{student_id}/{submission_id}/video.{ext}` | Demo video |
| `hackathons/{hackathon_id}/banners/{id}.webp` | Card banner (resized WebP, `Cache-Control` ~5 days). List/catalog reuse a stored signed URL for up to ~6 days so the browser can cache it. |

The API issues **signed PUT** URLs for browser upload and **signed GET** URLs (or a streaming proxy) for playback. Gemini is given the `gs://` URI — the video is not re-downloaded into Cloud Run.

### Round flags (`hackathons.timeline[i]`)

Stored on `TimelineRound`:

| Field | Meaning |
|-------|---------|
| `published` | Students can see and enroll |
| `team_size_mode` | `single` (one student), `multi` (`min_team_size` and `max_team_size`, each 2–6, equal allowed), or `open` (any size, including 1). Rounds saved before this field stay Solo (`max_team_size` 1) or a flexible 2–5 team (`max_team_size` 5). |
| `working_demo_video_required` | Video required vs form-only |
| `auto_ai_evaluation` | Queue Gemini on evaluator assign |
| `github_ai_evaluation` | Show GitHub AI button for evaluators |
| `leaderboard_published` | Students may `GET` the ranked board |

Super Admin can approve every evaluator-submitted review for one hackathon from Settings: `POST /hackathons/{id}/evaluation-approvals/approve-all`. Only `status=completed` and `review_status=pending_review` are approved, using the score already stored. Those rows become eligible for the leaderboard. The student-facing board still needs the existing per-round publish. Built-in Admin cannot call this route.

Hackathon visibility (`hackathons.visibility`) is set from Hackathon Settings, not at create time. `all_products`, `all_universities`, and `all_batches` default to true, so existing hackathons stay on every student dashboard. For a student the product rule comes first: `all_products`, or their `product_id` in `product_ids`. Only NIAT-category students (and older students without a product) are then checked against the campus rule, where a specific list is the intersection: the student's `university_id` and `batch_id` must both match. NON_NIAT and GENERAL students skip the campus rule. A stored rule without `all_products` (saved before Signup V2) is checked the old way, campus rule for every student, until visibility is saved again. Select-all stays open to products, universities, and batches created later. Students who do not match are omitted from `GET /hackathons` and the catalog, and `GET /hackathons/{id}`, enrollment, and submit return as if the hackathon does not exist (`404` or `NOT_VISIBLE`). Staff are not filtered. Anonymous catalog visitors only see hackathons with all three select-all flags on.

Computed `round_status`: `draft` | `scheduled` | `open` | `closed` from the IST start and end clock. `start_time` and `end_time` are `HH:MM`. A missing time is `00:00` and `23:59`, so older hackathons stay open for the whole day. Submissions open at the start minute and stay open through the end minute, for both the hackathon and the round.

---

## 9. Domain flows

### 9.1 Hackathon lifecycle

```text
Admin draft  →  POST /hackathons

`POST /hackathons/{id}/duplicate` (admin or super admin) opens a draft filled from that hackathon: name with ` (copy)`, description, dates, guidelines, themes, prizes, rounds, and the banner. Rounds are unpublished and leaderboards are not published. Visibility, submission limit, report auto-publish, the evaluator roster, and video-analysis prompt overrides are stored on the draft and written onto the new hackathon when the draft is published. Submissions, teams, and scores stay on the original.
             →  Settings → Visibility (universities and batches; default is everyone)
             →  Settings → Registration (required by default; eligible campuses/batches)
             →  publish round (matching students can enroll)
             →  students register (POST /hackathons/{id}/register)
             →  students enroll (solo or team)
             →  up to max_submissions per student/team per round (default 1, max 3)
             →  admin assigns evaluator(s)
             →  optional auto Gemini + optional GitHub AI
             →  evaluator submit-for-review
             →  admin approve (optional publish now / auto-publish)
             →  admin publish leaderboard (ranks + email)
```

### 9.1a Registration and eligibility

Products are picked when the hackathon (or draft) is created and stored in `visibility.all_products` / `product_ids`. Registration reads the same fields, so there is one product list.

Hackathon fields: `registration_required`, `eligible_university_ids`, `eligible_batch_ids`. `create_hackathon` writes `true, [], []` unless the request carries them (draft publish does). A document without them (created before this feature) reads as not required, so it behaves as before.

Registration limit: `max_registrations` (positive number, or `null` for no limit; missing reads as `null`). The count lives in `hackathon_registration_counts/{hackathonId}`, not on the hackathon document, so other writes to the hackathon cannot overwrite it. Register reads the hackathon (for the limit), the registration doc, and the counter in one Firestore transaction, then writes the registration and `count + 1`, or refuses with `409 REGISTRATIONS_FULL`. Cancel and admin removal delete the doc and write `count - 1` in a transaction. Saving the settings reads the counter in a transaction and refuses a limit below it (`422 MAX_BELOW_CURRENT`). Because each transaction reads what the other writes, Firestore retries one of them when they overlap, so the count cannot pass the limit. A hackathon with registrations but no counter yet starts from a count of its registration docs. Every registration writes the counter, even without a limit, so the count is right if a limit is added later. One counter document takes roughly one sustained write per second; bursts retry, and a very large rush can fail a request after Firestore's retries (the student sees a 500 and can try again).

Drafts hold the same fields, `max_registrations` included (wizard step `who_can_join`, before `review`). An explicit `null` in a draft `PATCH` removes the limit. Draft `PATCH` and publish run the same campus/batch checks as the settings PUT. A draft saved without them reads as `true, [], []`. Duplicating a hackathon puts the source's settings on the draft, where the admin can edit them.

`GET/PUT /hackathons/{id}/registration-settings` (admin, or a custom role with Hackathons) edits them. The GET also returns every product and the NIAT campuses with their batches. The PUT may also send `all_products` / `product_ids`, which update `visibility` (the stored campus rule is kept). Validation (`422`): campuses must be NIAT (`CAMPUS_NOT_NIAT`), batches must exist (`UNKNOWN_BATCH`) and belong to a selected campus, or to any NIAT campus when none is selected (`BATCH_NOT_IN_CAMPUSES`), products as in visibility (`INVALID_PRODUCTS`).

Eligibility (`app/utils/hackathon_registration.py`):

1. Product: `all_products`, or the student's `product_id` in `product_ids` → else `PRODUCT_NOT_ELIGIBLE`.
2. NIAT student and `eligible_university_ids` set → `university_id` must be in it → else `CAMPUS_NOT_ELIGIBLE`.
3. NIAT student and `eligible_batch_ids` set → `batch_id` must be in it → else `BATCH_NOT_ELIGIBLE`.

NON_NIAT and GENERAL skip 2 and 3. A student with no product yet is checked like NIAT (same as visibility).

`POST /hackathons/{id}/register` (students only, profile complete): returns the existing registration when there is one; otherwise checks eligibility (`403 NOT_ELIGIBLE` with `reason`), then visibility (`403 NOT_VISIBLE`), and writes `hackathon_registrations/{hackathonId}_{userId}`. There is no deadline. A registration is not re-checked when the admin later narrows eligibility.

Cancel and remove: `DELETE /hackathons/{id}/register` (the student's own) and `DELETE /hackathons/{id}/registrations/{user_id}` (admin, same access as the list) delete the doc and answer `204`. No doc → `404 NOT_REGISTERED`. The registration is in use, `409 REGISTRATION_IN_USE`, when the student has any `hackathon_enrollments` doc in the hackathon (solo, leader, or member; any round) or any `submissions` doc in it, by `student_id` or through a team they belong to (`hackathon_team_id`). The list rows add `has_team`, `has_enrollment`, `has_submission`, and `can_remove` (all three false) from the same two queries, run once per page. `HackathonRegistrationService._usage` computes them and is also what the delete endpoints check, so `can_remove` always matches the delete result. The activity log labels these calls "Registered for a hackathon", "Cancelled a registration", and "Removed a registration".

While `registration_required` is true, `HackathonRegistrationService.require_registered` is the one check used by `TeamService.enroll_solo`, `create_team`, `join_team`, and `assert_submission_allowed` (both submit routes). It raises `403 REGISTRATION_REQUIRED`. Participation, revert, and join-code refresh are not blocked.

Student `GET /hackathons`, `/hackathons/{id}`, and `/hackathons/catalog` add `is_registered`, `is_eligible`, and `not_eligible_reason`. `GET /hackathons/{id}/registrations` (paginated, newest first, `university_id` / `batch_id` filters) and `/registrations/export` (CSV) are the admin views. Students also get `registration_full` and `spots_left` (`null` without a limit); the settings GET and the admin list return `registered_count` and `max_registrations`. Hackathon purge and Reset Database delete the registrations and the counter too.

### 9.2 Enrollment and teams

Per **hackathon + round index** (not per hackathon overall):

- Single (`team_size_mode` `single`, or legacy `max_team_size == 1`): `POST …/enroll/solo`
- Open (`team_size_mode` `open`): the same solo enroll, or a team of any size. The leader may submit with one or more members.
- Team: leader `POST …/teams/create` (name + 6-digit join code) → members `POST …/teams/join`
- `GET …/participation` drives the SPA (`can_submit`, `already_submitted`, `pending_action`, `can_revert`, team completeness)
- `POST …/enroll/revert` deletes that round's choice and returns participation in the pre-choice state. A solo student, a team member, or a leader who is still alone can call it before anyone on that choice has submitted. A leader who already has teammates gets `409 TEAM_HAS_MEMBERS`. A submission gets `409 ALREADY_SUBMITTED`.

A leftover `role: solo` enrollment on a team round blocks `choose_role` until that enrollment is removed. Revert is how the student removes it.

### 9.3 Submit once per round

Enforced in `app/services/submission/uniqueness.py` on `POST /submissions` and `POST /submissions/from-upload`:

- Same student + hackathon + round → `409 SUBMISSION_LIMIT_REACHED` once `max_submissions` is used (default 1, max 3, set on the hackathon)
- Same team (leader already submitted) → `409` with team message
- Other rounds remain independent
- Admin `POST /submissions/{id}/withdraw` deletes that submission, its analysis document, and its GCS video. The round slot is free again. Allowed only before an evaluator is assigned; AI analysis may already be done. Once `assigned_evaluator_id` is set, the call returns `409 SUBMISSION_ASSIGNED` and nothing is deleted. Students and evaluators cannot call it. A closed round still rejects a new submit.
- Super Admin `POST /super-admin/settings/hackathons/{id}/delete` removes that hackathon and every submission, analysis document, video, banner, team, enrollment, and join code stored for it. The body needs the Profile Password and `confirm_name` equal to the hackathon name. Student accounts stay. `GET /super-admin/settings/hackathons` and `GET /super-admin/settings/hackathons/{id}` fill the settings list and the confirm counts.

`GET /submissions/admin/hackathons/{id}?page=1&page_size=10` returns one page of that queue (`items`, `total`, `page`, `page_size`, `round_summary`). Optional filters are `round_index`, `status` (`uploaded` | `processing` | `completed` | `failed`), and `q` (team name, theme name, or submission id). `round_summary` counts every round and ignores status and search. `page_size` is at most 100. Omitting `page` still returns the full JSON array.

### Analysis screen

`GET /admin/analysis/options` lists hackathons and evaluators for the filters. `POST /admin/analysis/hackathons` with `hackathon_ids` (1–12) and `top_n` (1–20, the screen offers 3, 5, and 10) returns campus headcount, batch strength, enrollment, submissions, NIAT counts, and project quality. A score of 82 is `rating_10` 8.2. The average uses the latest round that has an approved score, and ties at the cutoff are included. `POST /admin/analysis/evaluators` returns day-wise assigned versus completed counts and hours from `assigned_at` to `submitted_for_review_at`. Admin and Super Admin can call these. A custom role needs the `analysis` permission.

### 9.4 Video upload and Gemini evaluation

```mermaid
sequenceDiagram
  participant S as Student
  participant API as FastAPI
  participant GCS as GCS
  participant CT as Cloud Tasks
  participant W as challazo-evaluator
  participant G as Gemini

  S->>API: POST /submissions/upload-url
  API-->>S: signed PUT URL
  S->>GCS: PUT video
  S->>API: POST /submissions/from-upload
  API->>API: uniqueness + Firestore submission
  Note over API: Admin assigns evaluator
  API->>CT: enqueue evaluate-submission
  CT->>W: POST /internal/jobs/evaluate-submission
  W->>G: gs:// video + rubric / prompts
  G-->>W: JSON scores + report
  W->>W: analysis doc + scorecard on submission
```

Status on the submission: `uploaded` → `processing` → `completed` | `failed`. The SPA polls `GET /submissions/{id}` (and `/analysis`, `/report` when allowed).

AI scorecard prompts may include `{problem_statement}`, `{solution_description}`, `{theme}` (selected theme **description**), and `{theme_name}`. Tokens are interpolated from the submission at evaluation time. `{theme}` / `{Theme}` chips come from `GET /evaluation-requirements/{id}/scoring-setup`. Submissions snapshot `theme_description` on create.

Locally (`EVALUATION_JOB_MODE=auto` without queue config) the same `evaluate_submission` runs as a FastAPI `BackgroundTask`. That path **does not survive process restart**. Production uses Cloud Tasks and Cloud Run `--timeout=3600`.

### 9.5 Scoring, review, leaderboard

1. Evaluator fills the scorecard → `review_status=pending_review` and `final_score`.
2. Admin `approve-evaluation` → `approved`. The report stays hidden unless `publish_now` is true or the hackathon `auto_publish_reports` setting is on. `POST /submissions/{id}/publish` releases one approved report later.
3. `PUT /hackathons/{id}/report-publishing` with `auto_publish_reports: true` publishes every already-approved hidden report in the same request (Firestore batches, no Cloud Tasks) and auto-publishes later approvals.
4. Admin may `request-changes` back to the evaluator.
5. Leaderboard ranks **approved** submissions by `final_score` using competition ranking (100, 90, 90, 80 → 1st, 2nd, 2nd, 4th).
6. Students get `403 LEADERBOARD_NOT_PUBLISHED` until `POST …/leaderboard/publish`. Admins and evaluators can preview earlier.
7. Publishing the leaderboard does not send email. Students see the Leaderboard section on the hackathon after they sign in.
8. Super Admin `POST /hackathons/{id}/rounds/{index}/winners/announce` with `{ "top_n": 5 }` emails that many places. Rank 1 is Winner (1st prize), rank 2 is 1st runner-up (2nd prize), rank 3 is 2nd runner-up, and the rest are 4th, 5th, and so on. Ties at the cutoff are included. The board must already be published.

Each hackathon stores `evaluator_ids`. Create copies every currently approved evaluator. `GET/PUT /hackathons/{id}/evaluators` is the Settings roster. Submission assign and divide-equally only accept ids on that roster. Hackathons saved before this field still allow any approved evaluator until an admin saves the roster.

### 9.6 GitHub AI (optional)

When the round has `github_ai_evaluation` and the submission has a GitHub URL:

1. Evaluator `POST /submissions/{id}/evaluate-github-ai` → `202`
2. Gemini builds `{ provided_context, rubrics[] }` from problem/solution
3. Backend `POST`s the analyser `/analyze`, then polls `GET /analyze/{job_id}` (wait up to 120s per poll)
4. `result.scoring.total_score` is stored on the GitHub scorecard metric (`github_ai_status`)

The SPA never calls the analyser. Manual GitHub scoring still works if the flag is off.

---

## 10. Asynchronous evaluation jobs

`EvaluationJobService` (`EVALUATION_JOB_MODE`):

| Mode | When | Behaviour |
|------|------|-----------|
| `cloud_tasks` | Explicit, or `auto` when queue + target URL + secret + project are set | Enqueue HTTP task |
| `background` | Explicit, or `auto` when Cloud Tasks is not configured | FastAPI `BackgroundTasks` |

Worker: `POST /internal/jobs/evaluate-submission` on `challazo-evaluator`, with `X-Internal-Job-Secret`. The queue runs at most four of these at once. Non-2xx responses make Cloud Tasks retry (transient Gemini/GCS failures). Invalid secret → 401 (no retry storm of unauthorized tasks if the secret is wrong — Tasks will still retry; keep the secret aligned).

GitHub AI currently runs as an in-process background task on the evaluate-github-ai request (same 202 + poll pattern), not via Cloud Tasks.

---

## 11. External integrations

| System | Role | Config |
|--------|------|--------|
| Firebase Auth | Login, phone verify, Admin token verify, user CRUD | `FIREBASE_*` |
| Firestore | All metadata | same service account |
| GCS | Videos, banners, signed URLs | `EVALUATION_BUCKET_NAME` |
| Gemini | Checklist, video scores, GitHub context | `GEMINI_MODEL`, `GOOGLE_CLOUD_LOCATION`, `GEMINI_ENTERPRISE` |
| GitHub analyser | Repo score | `GITHUB_AI_EVALUATION_URL` |
| Brevo SMTP | OTP + leaderboard email | `EMAIL_PROVIDER=smtp`, `SMTP_*` |
| Cloud Tasks | Durable video jobs | `CLOUD_TASKS_*`, `INTERNAL_JOB_SECRET` |

---

## 12. Errors, CORS, and concurrency

- `AppError` → status + `{ detail }` or `{ detail: { code, message } }` when `code` is set (`ALREADY_SUBMITTED`, `RATE_LIMITED`, `LEADERBOARD_NOT_PUBLISHED`, …).
- Uncaught `ValueError` → 400 / 404 / 409 / 413 from message text.
- Unhandled `Exception` → 500 `"Internal server error"` (stack logged).
- `InfrastructureError` → 503 with a generic client body.

CORS: explicit `ALLOWED_ORIGINS`, `allow_credentials=True`. Cross-origin production (`COOKIE_SAMESITE=none`) requires HTTPS and CSRF via login JSON or `GET /auth/csrf`.

Cloud Run: **1 GiB / 1 CPU / 3600s timeout**, `--allow-unauthenticated` (auth is application-level). Scale and concurrency are ops concerns (campus OTP bursts: raise `--max-instances` / `--concurrency` rather than tightening per-IP OTP).

---

## 13. Deployment

```text
Cloud Build (cloudbuild.yaml)
  → Artifact Registry asia-south1
  → ensure GCS bucket + CORS
  → ensure Cloud Tasks queue evaluation-jobs
  → Cloud Run service challazo-backend
```

| Environment | Entry |
|-------------|--------|
| Local | `uvicorn app.main:app --reload` on **8000**; `.env` |
| Container / Cloud Run | Dockerfile uvicorn **0.0.0.0:8080**; secrets from Secret Manager |

Production substitutions, secrets, and local configuration: [README — Deployment](../README.md#deployment) and [Configuration](../README.md#configuration).

---

## 14. Project layout

```
app/
├── main.py                 # factory, CORS, lifespan, routers, handlers
├── dependencies.py         # AppContainer + Depends providers
├── exceptions.py           # AppError hierarchy
├── middleware/
│   └── auth_middleware.py  # cookie/Bearer, CSRF, role deps
├── models/                 # Pydantic API schemas
├── routes/                 # HTTP only
├── services/
│   ├── firebase.py         # Admin SDK singleton
│   ├── submission/         # mixins (create, analysis, github_ai, review, …)
│   ├── evaluation_job_service.py
│   ├── github_ai_evaluation_service.py
│   ├── leaderboard_service.py
│   ├── team_service.py
│   ├── verification_service.py
│   ├── email_service.py
│   └── …
└── utils/                  # IST, GCS, OTP, seeder, CORS, cookies
docs/
└── architecture.md         # this file
tests/                      # pytest characterization + feature tests
scripts/                    # one-off data migrations (dry run by default)
cloudbuild.yaml
Dockerfile
```

---

## 15. What this is not

- The old prototype paths `/upload-video`, `/analyze-video`, and `evaluation_sessions` are **not** the product. Live evaluation is **hackathon submissions**.
- `CLAUDE.md` may still describe that prototype; prefer this document and `app/main.py`.
- No in-app notification inbox — email is OTP and leaderboard publish.
- In-process `BackgroundTasks` (local video AI, GitHub AI) are lost on Cloud Run instance restart.

For endpoint-level frontend contracts, see the README “Frontend handoff” sections (rounds/teams, GitHub AI, leaderboard, drafts, export, CSRF).
