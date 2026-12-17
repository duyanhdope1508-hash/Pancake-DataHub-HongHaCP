from pathlib import Path
from unittest.mock import Mock

from sqlalchemy.dialects import postgresql

from app import migrations
from app.models import CoreOrder, CoreOrderItem
from app.search import (
    filtered_orders_statement,
    resolve_exact_name_match,
    returned_condition,
    search_orders,
)

ROOT = Path(__file__).resolve().parents[1]


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_exact_name_match_runs_only_the_exact_lookup() -> None:
    sql = _sql(filtered_orders_statement(query="Lê Lăng", exact_name_match=True))

    assert "customer_name_search =" in sql
    assert "ILIKE" not in sql
    assert "EXISTS" not in sql


def test_missing_exact_name_runs_only_the_broad_search() -> None:
    sql = _sql(filtered_orders_statement(query="0912", exact_name_match=False))

    assert "ILIKE" in sql
    assert "customer_name_search =" not in sql


def test_unknown_exact_match_keeps_the_combined_query() -> None:
    sql = _sql(filtered_orders_statement(query="0912"))

    assert "EXISTS" in sql
    assert "ILIKE" in sql


def test_exact_name_lookup_is_skipped_without_search_text() -> None:
    session = Mock()

    assert resolve_exact_name_match(session, "   ") is None
    session.scalar.assert_not_called()


def test_exact_name_lookup_respects_shop_scope() -> None:
    session = Mock()
    session.scalar.return_value = "order-1"

    assert resolve_exact_name_match(session, "Lê Lăng", ["shop-1"]) is True
    sql = _sql(session.scalar.call_args.args[0])
    assert "core_orders.shop_id IN" in sql
    assert "LIMIT" in sql


def test_order_page_is_chosen_before_customers_are_joined() -> None:
    session = Mock()
    session.execute.side_effect = [
        Mock(all=Mock(return_value=[])),
        Mock(all=Mock(return_value=[])),
    ]

    search_orders(session, include_summary=False, known_summary={"total_orders": 0},
                  page_number=1000)

    sql = _sql(session.execute.call_args_list[0].args[0])
    inner = sql.split("JOIN (", 1)[1].split(") AS anon_1", 1)[0]
    outer_joins = sql.split(") AS anon_1", 1)[1]
    assert "core_customers" not in inner
    assert "OFFSET" in inner
    assert "LEFT OUTER JOIN core_customers" in outer_joins
    assert "core_orders.shop_id ASC, core_orders.source_order_id ASC" in sql


def test_returned_index_predicate_matches_the_query_filter() -> None:
    query_sql = str(
        returned_condition().compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    ).replace("%%", "%")
    index_sql = migrations.QUERY_SPEED_INDEX_STATEMENTS[1]
    predicate = index_sql.split(" WHERE ", 1)[1]

    def normalize(value: str) -> str:
        return " ".join(value.replace("core_orders.", "").lower().split())

    assert normalize(predicate) == normalize(query_sql)


def test_migration_025_adds_summary_indexes_and_drops_unused_ones() -> None:
    statements = dict(migrations.MIGRATIONS)["20261217_025_speed_up_order_summaries"]
    joined = "\n".join(statements)

    assert "ix_core_orders_summary" in joined
    assert "INCLUDE (shop_id, business_status, total_price)" in joined
    for dropped in (
        "ix_core_orders_inserted_at",
        "ix_core_orders_total_price",
        "ix_core_orders_tracking_code",
        "ix_core_order_items_order",
    ):
        assert f"DROP INDEX IF EXISTS {dropped}" in joined


def test_models_no_longer_declare_dropped_indexes() -> None:
    names = {index.name for index in CoreOrder.__table__.indexes}
    names |= {index.name for index in CoreOrderItem.__table__.indexes}

    assert "ix_core_orders_inserted_at" not in names
    assert "ix_core_orders_total_price" not in names
    assert "ix_core_order_items_order" not in names


def test_online_index_script_matches_the_migration() -> None:
    script = (ROOT / "scripts/build-query-indexes.sh").read_text(encoding="utf-8")

    assert script.count("CREATE INDEX CONCURRENTLY IF NOT EXISTS") == 3
    assert "NOT i.indisvalid" in script
    for statement in migrations.QUERY_SPEED_INDEX_STATEMENTS:
        predicate_or_columns = statement.split(" ON core_orders ", 1)[1]
        for fragment in predicate_or_columns.split(" OR "):
            assert " ".join(fragment.split()) in " ".join(script.split())


def test_postgres_is_tuned_for_the_2_gb_server() -> None:
    compose = (ROOT / "compose.production.yaml").read_text(encoding="utf-8")
    db_section, rest = compose.split("  api:", 1)
    api_section = rest.split("  worker:", 1)[0]

    for setting in (
        "shared_buffers=256MB",
        "effective_cache_size=1GB",
        "work_mem=8MB",
        "random_page_cost=1.1",
        "jit=off",
    ):
        assert setting in db_section
    assert "mem_limit: 768m" in db_section
    assert "mem_limit: 512m" in api_section


def test_migration_026_replaces_recent_index_and_tunes_autovacuum() -> None:
    statements = dict(migrations.MIGRATIONS)[
        "20261217_026_index_recent_order_keys_and_tune_autovacuum"
    ]
    joined = " ".join(statements)
    assert (
        "ix_core_orders_recent_keys ON core_orders "
        "(source_updated_at DESC NULLS LAST, shop_id, source_order_id)" in joined
    )
    assert "DROP INDEX IF EXISTS ix_core_orders_source_updated_desc" in statements
    assert "autovacuum_vacuum_scale_factor = 0.02" in joined
    assert "autovacuum_vacuum_insert_scale_factor = 0.02" in joined
    assert "autovacuum_analyze_scale_factor = 0.02" in joined
    # The new index is created before the old one is dropped.
    assert statements.index(migrations.RECENT_ORDER_KEYS_INDEX_STATEMENT) < statements.index(
        "DROP INDEX IF EXISTS ix_core_orders_source_updated_desc"
    )


def test_recent_keys_index_matches_the_default_page_order() -> None:
    session = Mock()
    session.execute.side_effect = [
        Mock(all=Mock(return_value=[])),
        Mock(all=Mock(return_value=[])),
    ]
    search_orders(session, include_summary=False, known_summary={"total_orders": 0})
    sql = str(session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect()))
    assert (
        "ORDER BY core_orders.source_updated_at DESC NULLS LAST, "
        "core_orders.shop_id ASC, core_orders.source_order_id ASC"
    ) in sql


def test_online_index_script_builds_the_recent_keys_index() -> None:
    script = Path("scripts/build-query-indexes.sh").read_text(encoding="utf-8")
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_core_orders_recent_keys\n"
        "  ON core_orders (source_updated_at DESC NULLS LAST, shop_id, source_order_id);"
    ) in script
    assert script.count("'ix_core_orders_recent_keys'") == 2
