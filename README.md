# UrbanFix

UrbanFix is a community civic-issue reporting and tracking app. The existing single-page frontend is served by a FastAPI backend that stores issue reports, audit events, and photo metadata in SQLite.

## Stack and features

- FastAPI, SQLAlchemy 2, Pydantic 2, SQLite
- Argon2 password hashing and JWT bearer authentication
- Database-backed role checks for citizens, officers, and admins
- Public issue discovery and ticket tracking with privacy-filtered activity
- Issue reporting, search, filters, pagination, duplicate detection, and maps
- Officer verification, crew assignment, admin reassignment/escalation, and citizen confirmation/reopen
- Validated before/after image uploads, analytics, and CSV/GeoJSON export

## Backend setup (Windows PowerShell)

From the project root:

```powershell
Set-Location .\backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

If PowerShell blocks activation, use `.\venv\Scripts\python.exe` directly or activate from Command Prompt with `.\venv\Scripts\activate.bat`.

## Configure environment

Authentication requires a strong secret in `URBANFIX_SECRET_KEY`. Generate one locally:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Either set it in the current PowerShell session:

```powershell
$env:URBANFIX_SECRET_KEY = "<generated-secret>"
```

Or create `backend\.env` from the example and set the variables there:

```powershell
Copy-Item .\.env.example .\.env
```

`URBANFIX_ACCESS_TOKEN_EXPIRE_MINUTES` is optional (defaults to 60). Never commit or share `.env`; it is gitignored. The application does not fall back to a hardcoded signing key.

Public registration creates citizen accounts only. Officer/admin accounts must be provisioned by a trusted administrator; no public role-selection or staff signup API is provided.

## Existing database migrations

Stop the API before migrating an existing database. The migrations create timestamped SQLite backups before changing the schema, use additive/repeatable operations, and verify data preservation and SQLite integrity. Run from `backend/`:

```powershell
.\venv\Scripts\python.exe .\migrations\add_phase_2i_issue_fields.py
.\venv\Scripts\python.exe .\migrations\add_phase_2j_interaction_support.py
```

Phase 2I adds verification/assignment fields. Phase 2J adds issue vote counts, resolution/escalation timestamps, and the persistent citizen vote table. Both migrations preserve existing records, including ticket `UF-20261213-JNJS`, and do not drop or recreate the database. Keep the generated `.bak` files until the migrated app has been checked.

For a new database, the API creates its tables on first startup. For an existing database, startup validates the schema and fails with migration instructions instead of trying to migrate it with `create_all()`.

## Start the application

From `backend/`:

```powershell
.\venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open the existing frontend at **http://127.0.0.1:8000/**. The page uses the same API origin and the API serves uploaded photos from `/uploads/`. If you open `community-project-\frontend.html` through a separate local web server, it defaults to `http://127.0.0.1:8000`; CORS is enabled for local development.

- API health: http://127.0.0.1:8000/api/health
- Interactive API docs: http://127.0.0.1:8000/docs
- OpenAPI schema: http://127.0.0.1:8000/openapi.json

The JWT is kept in browser memory and is cleared on reload. Public tracking/reporting does not require sign-in; guest-submitted reports are stored anonymously. Authentication and role checks are enforced by the API, not by the frontend.

## API overview

| Route | Access | Purpose |
|---|---|---|
| `POST /api/auth/register` | Public | Register a citizen |
| `POST /api/auth/login` | Public | Obtain a bearer token |
| `GET /api/auth/me` | Authenticated | Read the database-backed identity |
| `POST /api/issues` | Public/authenticated | Submit an issue; guests are anonymous |
| `GET /api/issues/public` | Public | Filtered, paginated public issue feed |
| `GET /api/issues/public/{ticket_id}` | Public | Public ticket status, photos, and sanitized activity |
| `GET /api/issues/public/nearby` | Public | Find open issues within a map radius |
| `GET /api/issues` | Authenticated | Citizen-owned reports or staff issue listing |
| `PATCH /api/issues/{ticket_id}/verify` | Officer/admin | Verify a reported issue |
| `PATCH /api/issues/{ticket_id}/assign` | Officer/admin | Assign a verified issue |
| `PATCH /api/issues/{ticket_id}/reassign` | Admin | Reassign an assigned issue |
| `PATCH /api/issues/{ticket_id}/status` | Officer/admin | Advance allowed staff workflow states |
| `PATCH /api/issues/{ticket_id}/escalate` | Admin | Record explicit escalation |
| `PATCH /api/issues/{ticket_id}/confirm` or `/reopen` | Citizen | Confirm a repair or request reinspection |
| `PUT/DELETE /api/issues/{ticket_id}/vote` | Citizen | Add/remove a persistent upvote |
| `POST /api/issues/{ticket_id}/photos` | Public for anonymous before photos; otherwise role/ownership checked | Upload validated photo evidence |
| `GET /api/issues/analytics` | Public | Aggregate issue and SLA metrics |
| `GET /api/issues/export.csv` or `/export.geojson` | Public | Privacy-safe data export |

Photo uploads are limited to JPEG, PNG, or WEBP, 5 MB, and 20 megapixels. An after-fix photo is required before an officer/admin can transition an issue to resolved. Public responses omit reporter IDs and private verification/assignment notes.

## Run tests

From `backend/`:

```powershell
.\venv\Scripts\python.exe -m compileall -q app migrations tests
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```
