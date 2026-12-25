import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sophos import migrate_schema
from sophos.file_store import InvalidImageError


class SchemaMigrationDDLTests(unittest.TestCase):
    def test_create_table_and_index_rewrites_are_idempotent(self) -> None:
        self.assertEqual(
            migrate_schema._create_if_not_exists("CREATE TABLE foo (id BIGINT);"),
            "CREATE TABLE IF NOT EXISTS foo (id BIGINT);",
        )
        already_safe = "CREATE TABLE IF NOT EXISTS foo (id BIGINT);"
        self.assertEqual(migrate_schema._create_if_not_exists(already_safe), already_safe)

        self.assertEqual(
            migrate_schema._index_if_not_exists("CREATE UNIQUE INDEX idx_foo ON foo (id);"),
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_foo ON foo (id);",
        )
        self.assertEqual(
            migrate_schema._index_if_not_exists("CREATE INDEX idx_bar ON foo (id);"),
            "CREATE INDEX IF NOT EXISTS idx_bar ON foo (id);",
        )


class SchemaMigrationStepTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_binding_migration_keeps_namespace_and_swaps_unique_key(self) -> None:
        conn = AsyncMock()
        conn.fetchval.return_value = True
        conn.fetch.return_value = [
            {
                "conname": "adapter_bindings_account_id_name_key",
                "columns": ["account_id", "name"],
            }
        ]

        await migrate_schema._migrate_adapter_bindings(conn)

        statements = [call.args[0] for call in conn.execute.await_args_list]
        self.assertTrue(any("legacy_external_id_namespace" in sql for sql in statements))
        self.assertTrue(any("DROP COLUMN external_id_namespace" in sql for sql in statements))
        self.assertTrue(any('DROP CONSTRAINT "adapter_bindings_account_id_name_key"' in sql for sql in statements))
        self.assertTrue(
            any("UNIQUE (account_id, adapter_kind, name)" in sql for sql in statements)
        )

    async def test_adapter_binding_migration_does_not_drop_namespace_when_absent(self) -> None:
        conn = AsyncMock()
        conn.fetchval.return_value = False
        conn.fetch.return_value = [
            {
                "conname": "adapter_bindings_account_id_adapter_kind_name_key",
                "columns": ["account_id", "adapter_kind", "name"],
            }
        ]

        await migrate_schema._migrate_adapter_bindings(conn)

        statements = [call.args[0] for call in conn.execute.await_args_list]
        self.assertFalse(any("DROP COLUMN external_id_namespace" in sql for sql in statements))
        self.assertFalse(any("ADD CONSTRAINT" in sql for sql in statements))

    async def test_existing_tables_receive_new_upstream_columns(self) -> None:
        conn = AsyncMock()

        await migrate_schema._migrate_existing_table_columns(conn)

        statements = [call.args[0] for call in conn.execute.await_args_list]
        for expected in (
            "attachments ADD COLUMN IF NOT EXISTS segment_index",
            "attachments ADD COLUMN IF NOT EXISTS filename",
            "attachments\n        ADD COLUMN IF NOT EXISTS file_id",
            "tool_usage\n        ADD COLUMN IF NOT EXISTS key_id",
            "llm_providers ADD COLUMN IF NOT EXISTS enabled",
            "search_providers ADD COLUMN IF NOT EXISTS enabled",
        ):
            self.assertTrue(any(expected in sql for sql in statements), expected)

    async def test_legacy_media_import_keeps_old_code_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp)
            (legacy / "a1b2c3d4.jpg").write_bytes(b"legacy image")
            conn = AsyncMock()
            file_store = AsyncMock()
            file_store.put_bytes.return_value = SimpleNamespace(id=42)

            with patch.object(
                migrate_schema,
                "_legacy_media_dir",
                AsyncMock(return_value=legacy),
            ):
                imported, skipped, removable = await migrate_schema._import_legacy_media(
                    conn, file_store
                )

            self.assertEqual((imported, skipped), (1, 0))
            self.assertEqual(removable, [legacy / "a1b2c3d4.jpg"])
            file_store.put_bytes.assert_awaited_once_with(
                b"legacy image", kind="image", filename="a1b2c3d4.jpg"
            )
            insert_args = conn.execute.await_args.args
            self.assertEqual(insert_args[1:], ("a1b2c3d4", 42, "a1b2c3d4.jpg"))

    async def test_legacy_media_falls_back_to_generic_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp)
            (legacy / "deadbeef.png").write_bytes(b"not an image")
            conn = AsyncMock()
            file_store = AsyncMock()
            file_store.put_bytes.side_effect = [
                InvalidImageError("not an image"),
                SimpleNamespace(id=7),
            ]

            with patch.object(
                migrate_schema,
                "_legacy_media_dir",
                AsyncMock(return_value=legacy),
            ):
                imported, skipped, _ = await migrate_schema._import_legacy_media(conn, file_store)

            self.assertEqual((imported, skipped), (1, 0))
            self.assertEqual(file_store.put_bytes.await_args_list[1].kwargs["kind"], "file")
            self.assertEqual(conn.execute.await_args.args[1:], ("deadbeef", 7, "deadbeef.png"))


if __name__ == "__main__":
    unittest.main()
