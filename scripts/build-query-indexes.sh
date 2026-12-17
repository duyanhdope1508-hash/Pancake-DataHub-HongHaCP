#!/bin/sh
# Build the order indexes of migrations 025 and 026 without blocking the website.
# CREATE INDEX CONCURRENTLY lets reads and sync writes continue while it runs.
# Run it on the server before deploying a version that adds these migrations;
# the migrations then find the indexes already built and start instantly.
# Indexes that already exist are skipped, so running it again is safe.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
ENV_FILE=${ENV_FILE:-$PROJECT_DIR/.env.production}
COMPOSE_FILE=${COMPOSE_FILE:-$PROJECT_DIR/compose.production.yaml}

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing production environment file: $ENV_FILE" >&2
  exit 2
fi

compose() {
  docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

if ! compose ps --status running --services | grep -qx db; then
  echo "PostgreSQL container is not running." >&2
  exit 1
fi

echo "Building order-summary indexes online. This can take several minutes; the site stays up."

# Each statement runs on its own (no transaction), as CONCURRENTLY requires.
# A build that was interrupted earlier leaves an INVALID index behind; drop it first
# so CREATE INDEX IF NOT EXISTS does not mistake it for a finished one.
compose exec -T db sh -c \
  'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
\timing on
SET maintenance_work_mem = '128MB';
SET statement_timeout = 0;
SELECT format('DROP INDEX CONCURRENTLY IF EXISTS %I', c.relname)
FROM pg_index AS i
JOIN pg_class AS c ON c.oid = i.indexrelid
WHERE NOT i.indisvalid
  AND c.relname IN ('ix_core_orders_summary', 'ix_core_orders_returned',
                    'ix_core_orders_recent_keys')
\gexec
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_core_orders_summary
  ON core_orders (inserted_at) INCLUDE (shop_id, business_status, total_price);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_core_orders_returned
  ON core_orders (inserted_at) INCLUDE (shop_id, business_status, total_price)
  WHERE returned_reason IS NOT NULL AND returned_reason != ''
     OR coalesce(return_fee, 0) > 0
     OR coalesce(status_name, '') ILIKE '%hoàn%'
     OR coalesce(delivery_status, '') ILIKE '%hoàn%';
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_core_orders_recent_keys
  ON core_orders (source_updated_at DESC NULLS LAST, shop_id, source_order_id);
SELECT c.relname AS index_name,
       pg_size_pretty(pg_relation_size(c.oid)) AS size,
       i.indisvalid AS valid
FROM pg_index AS i
JOIN pg_class AS c ON c.oid = i.indexrelid
WHERE c.relname IN ('ix_core_orders_summary', 'ix_core_orders_returned',
                    'ix_core_orders_recent_keys');
SQL

echo "Indexes are ready. Deploy with: sh scripts/deploy-production.sh"
