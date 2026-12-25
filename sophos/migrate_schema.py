"""Offline migration from any schema v5-v12 database to the merged schema.

The plugin branch and main added independent schema changes on top of v5 and
collided on the version numbers 6 and 7.  This migration upgrades either
lineage (and any intermediate main schema) to the combined canonical schema.
Stop Sophos before running this module, then restart it.
"""

from __future__ import annotations

import asyncio
import re

import asyncpg

from sophos import db
from sophos.config import settings

# Keep the same creation order as db._init_schema so foreign keys are available.
_TABLE_DDL_NAMES = (
    "_CREATE_USERS_TABLE",
    "_CREATE_USER_IDENTITIES_TABLE",
    "_CREATE_USER_ROLES_TABLE",
    "_CREATE_IDENTITY_AUTH_AUDIT_TABLE",
    "_CREATE_PLATFORM_ACCOUNTS_TABLE",
    "_CREATE_ADAPTER_BINDINGS_TABLE",
    "_CREATE_CONVERSATIONS_TABLE",
    "_CREATE_MESSAGES_TABLE",
    "_CREATE_FILES_TABLE",
    "_CREATE_ATTACHMENTS_TABLE",
    "_CREATE_IMAGE_ASSETS_TABLE",
    "_CREATE_AVATARS_TABLE",
    "_CREATE_STICKERS_TABLE",
    "_CREATE_STICKER_VARIANTS_TABLE",
    "_CREATE_STICKER_SIGHTINGS_TABLE",
    "_CREATE_SANDBOX_WORKSPACES_TABLE",
    "_CREATE_SANDBOX_TASKS_TABLE",
    "_CREATE_WAKEUP_EVENTS_TABLE",
    "_CREATE_IMAGE_GENERATIONS_TABLE",
    "_CREATE_LLM_PROVIDERS_TABLE",
    "_CREATE_SEARCH_PROVIDERS_TABLE",
    "_CREATE_LLM_ACTIVE_TABLE",
    "_CREATE_TRIGGER_CONFIG_TABLE",
    "_CREATE_IMAGE_CACHE_TABLE",
    "_CREATE_EMBEDDING_CONFIG_TABLE",
    "_CREATE_BOT_CONFIG_TABLE",
    "_CREATE_MEMORY_PROFILE_CONTEXT_TABLE",
    "_CREATE_MEMORY_PROFILE_USER_TABLE",
    "_CREATE_MEMORY_PROFILE_SELF_TABLE",
    "_CREATE_MEMORIES_TABLE",
    "_CREATE_PERM_SCOPE_TABLE",
    "_CREATE_PERM_GRANT_TABLE",
    "_CREATE_PERM_TOOL_TABLE",
    "_CREATE_USER_TRIGGER_POLICY_TABLE",
    "_CREATE_CUSTOM_TOOLS_TABLE",
    "_CREATE_TOOL_DESCRIPTION_OVERRIDES_TABLE",
    "_CREATE_PLUGINS_TABLE",
    "_CREATE_ONEBOT_CONNECTIONS_TABLE",
    "_CREATE_CUSTOM_PROMPTS_TABLE",
    "_CREATE_PROMPT_VERSIONS_TABLE",
    "_CREATE_TOOL_USAGE_TABLE",
    "_CREATE_STATS_TABLES",
)

_SEED_DDL_NAMES = (
    "_SEED_TRIGGER_CONFIG",
    "_SEED_EMBEDDING_CONFIG",
    "_SEED_MEMORY_PROFILE_SELF",
)


def _create_if_not_exists(sql: str) -> str:
    return re.sub(r"CREATE TABLE (?!IF NOT EXISTS\b)", "CREATE TABLE IF NOT EXISTS ", sql)


def _index_if_not_exists(sql: str) -> str:
    return re.sub(
        r"CREATE (UNIQUE )?INDEX (?!IF NOT EXISTS\b)",
        lambda match: f"CREATE {match.group(1) or ''}INDEX IF NOT EXISTS ",
        sql,
    )


async def _migrate_adapter_bindings(conn: asyncpg.Connection) -> None:
    """Keep the old external namespace as metadata, then adopt main's binding key."""
    has_namespace = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'adapter_bindings'
              AND column_name = 'external_id_namespace'
        )
        """
    )
    if has_namespace:
        await conn.execute(
            """
            UPDATE adapter_bindings
            SET metadata = metadata || jsonb_build_object(
                'legacy_external_id_namespace', external_id_namespace
            )
            WHERE external_id_namespace IS NOT NULL
              AND NOT (metadata ? 'legacy_external_id_namespace')
            """
        )
        await conn.execute("ALTER TABLE adapter_bindings DROP COLUMN external_id_namespace")

    rows = await conn.fetch(
        """
        SELECT c.conname, array_agg(a.attname ORDER BY k.ord) AS columns
        FROM pg_constraint c
        JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) ON TRUE
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid AND a.attnum = k.attnum
        WHERE c.conrelid = 'adapter_bindings'::regclass
          AND c.contype = 'u'
        GROUP BY c.conname
        """
    )
    has_new_key = False
    for row in rows:
        columns = list(row["columns"])
        if columns == ["account_id", "name"]:
            await conn.execute(f'ALTER TABLE adapter_bindings DROP CONSTRAINT "{row["conname"]}"')
        elif columns == ["account_id", "adapter_kind", "name"]:
            has_new_key = True

    if not has_new_key:
        await conn.execute(
            """
            ALTER TABLE adapter_bindings
            ADD CONSTRAINT adapter_bindings_account_id_adapter_kind_name_key
            UNIQUE (account_id, adapter_kind, name)
            """
        )


async def _migrate_existing_table_columns(conn: asyncpg.Connection) -> None:
    # Legacy storage_ref is intentionally retained so old attachment rows are not
    # rewritten destructively.  New code uses file_id and leaves it NULL.
    await conn.execute("ALTER TABLE attachments ADD COLUMN IF NOT EXISTS segment_index INTEGER")
    await conn.execute("ALTER TABLE attachments ADD COLUMN IF NOT EXISTS filename TEXT")
    await conn.execute(
        """
        ALTER TABLE attachments
        ADD COLUMN IF NOT EXISTS file_id BIGINT
        REFERENCES files(id) ON DELETE RESTRICT
        """
    )
    await conn.execute(
        """
        ALTER TABLE tool_usage
        ADD COLUMN IF NOT EXISTS key_id INTEGER
        REFERENCES search_provider_keys(id) ON DELETE SET NULL
        """
    )


async def migrate() -> None:
    conn = await asyncpg.connect(settings.database_url)
    try:
        async with conn.transaction():
            version = await conn.fetchval("SELECT version FROM schema_meta WHERE singleton FOR UPDATE")
            if version == db.SCHEMA_VERSION:
                print(f"Schema v{version} already ready.")
                return
            if version is None or version < 5 or version > db.SCHEMA_VERSION:
                raise RuntimeError(
                    f"Expected schema v5-v{db.SCHEMA_VERSION - 1}, found v{version}"
                )

            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            for name in _TABLE_DDL_NAMES:
                await conn.execute(_create_if_not_exists(getattr(db, name)))

            await _migrate_adapter_bindings(conn)
            await _migrate_existing_table_columns(conn)

            for name in _SEED_DDL_NAMES:
                await conn.execute(getattr(db, name))
            for ddl in db._CREATE_INDEXES:
                await conn.execute(_index_if_not_exists(ddl))

            await conn.execute(
                "UPDATE schema_meta SET version = $1 WHERE singleton",
                db.SCHEMA_VERSION,
            )
        print(f"Schema v{db.SCHEMA_VERSION} ready.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(migrate())
