.PHONY: up down dev-api dev-web test test-pg lint smoke

up:            ## Run the full stack (Postgres, API, dashboard)
	docker compose up --build

down:
	docker compose down

dev-api:       ## API with auto-reload (needs a local Postgres; see README)
	cd backend && uvicorn app.main:app --reload --port 8000

dev-web:
	cd frontend && npm run dev

test:          ## Backend tests on SQLite + frontend unit tests
	cd backend && python -m pytest -q
	cd frontend && npm test

test-pg:       ## Backend tests on SQLite and PostgreSQL
	cd backend && AOPS_TEST_DATABASE_URL=$${AOPS_TEST_DATABASE_URL:-postgresql+asyncpg://postgres:postgres@localhost:5432/agentic_ops_test} python -m pytest -q

lint:
	cd backend && ruff check app tests scripts
	cd frontend && npm run typecheck

smoke:         ## Clean-install Docker smoke test (free: heuristic mode, no API key)
	./scripts/smoke-test.sh
