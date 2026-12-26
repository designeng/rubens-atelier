"""Migrations: sync tests, because Alembic's env.py runs its own event loop (asyncio.run)."""

import asyncio

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.db import Base
from app.migrate import PRE_ALEMBIC_REVISION, REVISION_0001_COLUMNS, _missing, alembic_config, migrate, wait


def _run(fn):
    """fn(sync connection) on the test database, in a transaction."""

    async def go():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(fn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _diff(conn):
    return compare_metadata(MigrationContext.configure(conn), Base.metadata)


def _revision(conn):
    return MigrationContext.configure(conn).get_current_revision()


def _head():
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def _create_pre_alembic(conn, *, drop: str | None = None) -> None:
    """The schema create_all + the old ad-hoc ALTERs left: blocked_by nullable, no alembic_version."""
    legacy = MetaData()
    for table in Base.metadata.sorted_tables:
        table.to_metadata(legacy)
    legacy.tables["work_items"].c.blocked_by.nullable = True
    for name in ("projects", "work_items"):
        legacy.tables[name]._columns.remove(legacy.tables[name].c.budget_usd)  # added by migration 0003
    legacy.tables["work_items"]._columns.remove(legacy.tables["work_items"].c.lean_context)  # migration 0004
    legacy.remove(legacy.tables["notes"])  # migration 0005
    items = legacy.tables["work_items"]  # migration 0013
    items.constraints -= {fk.constraint for fk in items.c.employee_id.foreign_keys}
    items.indexes -= {i for i in items.indexes if "employee_id" in i.columns}
    items._columns.remove(items.c.employee_id)
    runs = legacy.tables["runs"]  # migration 0022
    runs.constraints -= {fk.constraint for fk in runs.c.employee_id.foreign_keys}
    runs._columns.remove(runs.c.employee_id)
    legacy.remove(legacy.tables["stored_secrets"])  # migration 0018
    # migrations 0014 to 0017 and 0023
    for name in ("employee_reads", "effect_receipts", "schedules", "chat_messages", "employee_actions",
                 "conversations", "contacts"):
        legacy.remove(legacy.tables[name])
    legacy.remove(legacy.tables["employees"])
    legacy.tables["projects"].c.repo.nullable = False
    legacy.tables["runs"]._columns.remove(legacy.tables["runs"].c.model)  # migration 0006
    for column in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "context_tokens",
                   "failed_tools"):
        legacy.tables["runs"]._columns.remove(legacy.tables["runs"].c[column])  # migration 0007
    legacy.tables["work_items"]._columns.remove(legacy.tables["work_items"].c.auto_start)  # migration 0008
    for column in ("scope_check", "merge_without_ci"):  # migration 0010
        legacy.tables["projects"]._columns.remove(legacy.tables["projects"].c[column])
    for column in ("planned_files", "review_sha", "review_version"):  # migration 0010
        legacy.tables["work_items"]._columns.remove(legacy.tables["work_items"].c[column])
    legacy.tables["work_items"]._columns.remove(legacy.tables["work_items"].c.pr_conflicts)  # migration 0009
    legacy.remove(legacy.tables["webhook_deliveries"])  # migration 0011
    legacy.create_all(conn)
    if drop:
        conn.execute(text(f"ALTER TABLE work_items DROP COLUMN {drop}"))


def test_migrations_build_the_schema_of_the_models():
    migrate()

    assert _run(_revision) == _head()
    # A model change without a migration (or a migration the models disagree with) shows up here.
    assert _run(_diff) == []


def test_receipts_can_only_be_added():
    migrate()

    def add(conn):
        conn.execute(text("INSERT INTO projects (id, slug, auto_merge, merge_without_ci, scope_check, created_at)"
                          " VALUES ('p', 'p', false, false, true, '2026-01-01')"))
        conn.execute(text("INSERT INTO employees (id, project_id, slug, name, role, instructions, connectors, active,"
                          " created_at) VALUES ('e', 'p', 'e', 'E', 'sales', '', '[]', true, '2026-01-01')"))
        conn.execute(text("INSERT INTO employee_actions (id, project_id, employee_id, step, connector, tool, args,"
                          " digest, status, created_at, expires_at)"
                          " VALUES ('a', 'p', 'e', 1, 'mail', 'send', '{}', 'd', 'done', '2026-01-01', '2026-01-01')"))
        conn.execute(text("INSERT INTO effect_receipts (id, action_id, digest, source, exact, text, observed_at)"
                          " VALUES ('r', 'a', 'd', 'response', true, 'sent', '2026-01-01')"))

    _run(add)
    for change in ("UPDATE effect_receipts SET text = 'not sent'", "DELETE FROM effect_receipts"):
        with pytest.raises(DBAPIError, match="can only be added to"):
            _run(lambda c, change=change: c.execute(text(change)))
    assert _run(lambda c: c.execute(text("SELECT text FROM effect_receipts")).scalar()) == "sent"


def test_downgrade_to_base_drops_every_table():
    migrate()
    command.downgrade(alembic_config(), "base")

    assert set(_run(lambda c: inspect(c).get_table_names())) == {"alembic_version"}


def test_pre_alembic_database_is_stamped_and_upgraded():
    def setup(conn):
        _create_pre_alembic(conn)
        conn.execute(
            text(
                "INSERT INTO projects (id, slug, repo, auto_merge, created_at)"
                " VALUES ('p', 'p', 'o/r', false, '2026-01-01')"
            )
        )
        conn.execute(text(
            "INSERT INTO work_items (id, project_id, kind, title, body, workflow, version, priority, sessions, source,"
            " created_at, updated_at)"
            " VALUES ('old', 'p', 'story', 't', '', 'story', 0, 0, '{}', '{}', '2026-01-01', '2026-01-01')"
        ))

    _run(setup)
    migrate()

    assert _run(_revision) == _head()
    assert _run(lambda c: c.execute(text("SELECT blocked_by FROM work_items")).scalar()) == "[]"
    assert _run(_diff) == []


def test_pre_alembic_database_missing_a_column_is_not_stamped():
    _run(lambda c: _create_pre_alembic(c, drop="model"))

    with pytest.raises(SystemExit, match="work_items.model"):
        migrate()
    assert "alembic_version" not in _run(lambda c: inspect(c).get_table_names())


def test_revision_0001_columns_match_the_migration():
    command.upgrade(alembic_config(), PRE_ALEMBIC_REVISION)

    def reflect(conn):
        insp = inspect(conn)
        return {
            t: frozenset(c["name"] for c in insp.get_columns(t))
            for t in insp.get_table_names()
            if t != "alembic_version"
        }

    assert _run(reflect) == REVISION_0001_COLUMNS


def test_pre_alembic_check_ignores_columns_added_after_0001():
    schema = {t: set(cols) for t, cols in REVISION_0001_COLUMNS.items()}
    schema["work_items"].add("column_from_a_later_revision")
    assert _missing(schema) == []

    schema["work_items"].remove("model")
    assert _missing(schema) == ["work_items.model"]


def test_unreachable_database_is_reported_without_a_traceback(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://u:s3cret@127.0.0.1:1/harness")

    with pytest.raises(SystemExit, match="make infra") as exc:
        migrate()

    assert "127.0.0.1:1" in str(exc.value)
    assert "s3cret" not in str(exc.value)


def test_wait_returns_once_the_schema_is_at_head():
    migrate()
    wait(timeout=0)


def test_wait_gives_up_on_a_database_that_is_not_migrated():
    with pytest.raises(SystemExit, match="no revision"):
        wait(timeout=0)
    assert _run(lambda c: inspect(c).get_table_names()) == []


def test_wait_reports_an_unreachable_database_without_its_url(monkeypatch, capsys):
    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://u:s3cret@127.0.0.1:1/harness")
    with pytest.raises(SystemExit, match="not ready"):
        wait(timeout=0)
    assert "s3cret" not in capsys.readouterr().out
