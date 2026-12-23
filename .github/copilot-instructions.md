# Project Instructions

## Stack & Rules
- Use **Python**, **FastAPI**, **`psycopg` 3 (async) with raw SQL (no ORM)**, **PostgreSQL**, and **dbmate** for migrations. Do not add SQLAlchemy or Alembic.
- **Money is never a float.** Always represent monetary amounts as integer paise (`int` in Python with Pydantic `strict=True`, `BIGINT` in PostgreSQL).
- **Every schema change has a migration.** Add a new numbered SQL file in `migrations/` with `-- migrate:up` and `-- migrate:down` sections (dbmate). Never edit a migration that has already been merged.
- **Every feature has tests.** Tag tests with `@pytest.mark.req("<ID>")` when proving requirements from `requirements.yaml`, and run against PostgreSQL (`paisa_test`).
- **No secrets in code.** Read credentials, tokens, and environment-specific config from environment variables / `.env` via `app/config.py` (never commit real secrets).
- **Propose a short plan and wait for user approval before editing code.**
