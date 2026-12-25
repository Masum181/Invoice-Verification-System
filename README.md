# Invoice-Verification-System

FastAPI accepts PDF, PNG and JPEG invoices. MinIO/Silo holds the originals
and processed pages. PostgreSQL holds the invoice records, validation results,
decisions, events and LangGraph checkpoints. The Cloudflare vision client
extracts fields. Deterministic checks decide whether an invoice can be approved.

## Install and verify

Run these PowerShell commands from the project root. The pinned environment
was tested with Windows x64, Python 3.11.9 and PostgreSQL 18. The constraints
file pins the direct and transitive packages for this platform.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c requirements-win-py311.lock
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe scripts/verify.py --pg-bin "C:\Program Files\PostgreSQL\18\bin"
```

The verification script starts a temporary password-protected PostgreSQL
cluster on loopback, sets a test URL for its child process, runs pytest,
then stops the server and removes the temporary cluster. It does not need
your application credentials. For unit tests alone, run
`python -m pytest -q tests/unit` in the virtual environment.
When calling pytest directly, set `TEST_DATABASE_URL` only to a dedicated
PostgreSQL test database using the `postgresql+asyncpg` driver. Tests create
and remove isolated schemas. Database tests skip without a test URL.

The acceptance test applies Alembic migrations, checks the resulting schema,
uploads a synthetic invoice through authenticated HTTP, restarts the application
lifespan and submits a correction. Tests use local protocol doubles for
MinIO and Redis and simulated model responses. They do not verify a live
bucket, broker, provider account, extraction accuracy or production database.

## Configure a deployment

Use `.env.example` as a template for a new `.env`. Preserve existing settings
when upgrading. Keep credentials out of source control.

- Set the PostgreSQL connection fields, a private random `SECRET_KEY`,
  `ALGORITHM=HS256` and a separate Fernet `ENCRYPTION_KEY`. Generate the
  latter with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- Configure `DOCUMENT_S3_ENDPOINT_URL`, `DOCUMENT_S3_BUCKET` and the
  `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` credentials. Supply a service
  origin without a bucket path. Bucket creation is off by default.
- Set `CF_ACCOUNT_ID` and `CF_AI_API_TOKEN` for the original
  `@cf/meta/llama-3.2-11b-vision-instruct` model. Keep `PROVIDER` blank
  to disable optional text inference. Enabling Groq requires its model and key.
  Enabling Ollama requires its model and a reachable Ollama endpoint.
- Configure `CURRENCY_DECIMALS` and `AUTO_APPROVAL_LIMITS` as JSON maps
  keyed by uppercase currency code. Set `VENDOR_TAX_RATES` by registered
  vendor UUID, using decimal strings for fractions. Use an explicit zero
  only for verified exemptions. Missing policy evidence requires review.

The next commands change the configured database. Review the target and
back up existing data before deploying. Run from the activated environment.

```powershell
python -m alembic current
python -m alembic upgrade head
python -m app.agents.checkpoints --setup
python -m alembic check
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Application and Uvicorn logs are written to `logger/app.log` in the project
root and remain visible in the terminal. The `logger` directory is created
automatically when the application starts. Cloudflare response structure is
logged with scalar values redacted to avoid recording invoice contents.

LangGraph manages its checkpoint tables separately. Startup does not run
migrations or initialize those tables.

## API workflow

Open [interactive API documentation](http://127.0.0.1:8000/docs) after startup.
All paths below are relative to `/api/v1`.

| Request | Use |
| --- | --- |
| `POST /users/register` | Register with full_name, email and password. New users are accounts officers. |
| `POST /auth/login` | Submit form fields username (email) and password. Use the returned access token as a Bearer token. |
| `POST /invoices` | Upload multipart field `file`. A successful response includes a Location header. |
| `GET /invoices?status=needs_review&page=1&per_page=25` | Read the review queue. Omit status for all accessible invoices. |
| `GET /invoices/{invoice_id}` | Inspect line items, status and checks. |
| `GET /invoices/{invoice_id}/review` | Obtain the current version and review cycle. |
| `POST /invoices/{invoice_id}/review` | Submit approve, reject or correct with the returned version and review_cycle. Only correct accepts corrections. |
| `GET /metrics` | Managers can view counts and mean time to the first decision. |

Officers can access their own uploads. Managers can access all invoices.
Use decimal strings for monetary corrections. A correction replaces the
supplied fields, including the entire item list if provided. The workflow
revalidates the result. A manager can override an exceeded approval limit
only when all other required checks pass. A conflicting or stale decision
returns HTTP 409.

## Processing and recovery

FastAPI awaits invoice processing and review resumption in the HTTP request.
`WORKFLOW_TIMEOUT_SECONDS` defaults to 300. Cancellation propagates to the
workflow. A storage write already running in a thread may finish during cleanup.
PostgreSQL checkpoints record completed steps. No Celery worker runs invoice jobs.

If an upload times out after it was saved, inspect the invoice at the response's
`Location` before retrying. A saved invoice can be recovered through the internal
`continue_invoice` service. Recovery is not automatic. For a saved review, retry
the identical submission with the same version and review cycle.

## Optional invoice event delivery

An invoice decision and its outbox event commit together in PostgreSQL.
With `OUTBOX_REDIS_URL` unset, events stay in PostgreSQL. To publish pending
events, configure a trusted Redis Streams destination and restart the API.
Use a `redis://` or `rediss://` URL with an optional database number.
`OUTBOX_STREAM` defaults to `invoice.events`. Restrict access to the stream
because review explanations and rejection reasons may contain invoice data.

Each API process starts one asynchronous publisher. A publisher claims one
row for 60 seconds and has 10 seconds to receive an XADD acknowledgement.
After a failed send it schedules a retry starting at one second, doubling up
to five minutes. The row's `max_retries` controls retries after the initial
attempt. Exhausted rows remain in `failed` for investigation. After an
interrupted send, another publisher can reclaim the expired lease.

Delivery is at least once. A crash between Redis acknowledgement and
PostgreSQL commit can cause a duplicate. Consumers should deduplicate on
`event_id` or `idempotency_key` before applying side effects and use the
invoice version in the JSON `payload` to handle out-of-order events.
The other fields are `invoice_id` and `event_type`. Configure persistence
and retention on the broker according to consumer requirements.
