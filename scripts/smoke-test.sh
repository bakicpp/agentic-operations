#!/usr/bin/env bash
# Clean-install smoke test for the Docker Compose stack. Free: it forces heuristic mode and an empty
# API key, so no Claude API call is made even if .env contains a key.
#
#   ./scripts/smoke-test.sh              # build from scratch, run the checks, tear everything down
#   ./scripts/smoke-test.sh --no-docker  # only the HTTP checks, against a stack already running
#
# Uses its own compose project (aops-smoke) and deletes its volumes on exit, so it never touches
# data from `docker compose up`. Needs: docker (with compose v2), curl, python3.
set -euo pipefail
cd "$(dirname "$0")/.."

API=${API:-http://localhost:8000/api}
WEB=${WEB:-http://localhost:3000}
DOCKER=1; [[ "${1:-}" == "--no-docker" ]] && DOCKER=0
export COMPOSE_PROJECT_NAME=aops-smoke
export AOPS_AGENT_MODE=heuristic ANTHROPIC_API_KEY= ANTHROPIC_AUTH_TOKEN=

step() { printf '\n== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; [[ $DOCKER == 1 ]] && docker compose logs --tail=60 api >&2 || true; exit 1; }
json() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
get() { curl -fsS -H "X-Actor-Id: $1" "$API$2"; }
post() { curl -sS -o /tmp/aops-smoke-body -w '%{http_code}' -X POST -H "X-Actor-Id: $1" -H 'Content-Type: application/json' -d "$3" "$API$2"; }
wait_for() {  # wait_for <seconds> <description> <command...>
  local t=$1 what=$2; shift 2
  for _ in $(seq "$t"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done
  fail "timed out after ${t}s waiting for $what"
}

if [[ $DOCKER == 1 ]]; then
  cleanup() { docker compose down -v --remove-orphans >/dev/null 2>&1 || true; }
  trap cleanup EXIT
  for port in 8000 3000; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then fail "port $port is already in use; stop that service first"; fi
  done
  step "clean build (no cache)"
  cleanup
  docker compose build --pull --no-cache
  step "start"
  docker compose up -d
fi

step "services healthy"
wait_for 180 "API health" curl -fsS "$API/health"
wait_for 120 "dashboard" curl -fsS -o /dev/null "$WEB/"
mode=$(get dana.viewer /health | json 'd["agent_mode"]')
[[ $mode == heuristic ]] || fail "expected heuristic mode for a free smoke test, got '$mode'"
for page in / /approvals /audit; do
  code=$(curl -s -o /dev/null -w '%{http_code}' "$WEB$page"); [[ $code == 200 ]] || fail "GET $page -> $code"
done
echo "API and dashboard up (agent: $mode)"

step "RBAC: a viewer cannot open an incident"
code=$(post dana.viewer /incidents '{"scenario_key":"orders-db-pool-exhaustion"}')
[[ $code == 403 ]] || fail "viewer create incident -> $code (expected 403)"

step "open incident as operator"
code=$(post omar.operator /incidents '{"scenario_key":"orders-db-pool-exhaustion"}')
[[ $code == 201 ]] || fail "create incident -> $code: $(cat /tmp/aops-smoke-body)"
inc=$(json 'd["incident"]["id"]' </tmp/aops-smoke-body)
echo "opened $inc"

step "agent investigates, policy opens an approval"
pending() { get dana.viewer "/approvals?status=pending" | json 'len(d)' | grep -qx 1; }
wait_for 60 "a pending approval" pending
appr=$(get dana.viewer "/approvals?status=pending" | json 'd[0]["id"]')
echo "approval $appr: $(get dana.viewer "/approvals?status=pending" | json 'd[0]["action"], d[0]["params"], d[0]["risk"]')"

step "RBAC: operator cannot approve"
code=$(post omar.operator "/approvals/$appr/decision" '{"decision":"approve"}')
[[ $code == 403 ]] || fail "operator approve -> $code (expected 403)"

step "approve as sre_lead"
code=$(post sam.lead "/approvals/$appr/decision" '{"decision":"approve","reason":"smoke test"}')
[[ $code == 200 ]] || fail "approve -> $code: $(cat /tmp/aops-smoke-body)"
code=$(post sam.lead "/approvals/$appr/decision" '{"decision":"approve"}')
[[ $code == 409 ]] || fail "second decision -> $code (expected 409)"

step "execute, verify, resolve"
resolved() { get dana.viewer "/incidents/$inc" | json 'd["workflow"]["status"]' | grep -qx resolved; }
wait_for 60 "workflow resolved" resolved
get dana.viewer "/incidents/$inc" | json '"replicas now", d["incident"]["environment"]["replicas"]'

step "audit chain"
chain=$(get dana.viewer /audit/verify)
[[ $(json 'd["valid"]' <<<"$chain") == True ]] || fail "audit chain invalid: $chain"
echo "chain valid, $(json 'd["checked"]' <<<"$chain") events"

if [[ $DOCKER == 1 ]]; then
  step "audit log is append-only in PostgreSQL"
  if docker compose exec -T db psql -U postgres -d agentic_ops -v ON_ERROR_STOP=1 \
       -c "UPDATE audit_events SET summary='tampered' WHERE seq=1" >/dev/null 2>&1; then
    fail "UPDATE on audit_events succeeded"
  fi
  echo "UPDATE rejected"

  step "state survives an API restart"
  docker compose restart api >/dev/null
  wait_for 120 "API health after restart" curl -fsS "$API/health"
  get dana.viewer "/incidents/$inc" | json 'd["workflow"]["status"]' | grep -qx resolved || fail "incident lost after restart"
  echo "incident $inc still resolved"
fi

printf '\nSMOKE TEST PASSED\n'
