"""Static security invariants for Supabase SQL migrations."""
import re
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parents[2] / "supabase" / "migrations"


def _migrations() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def test_migrations_are_sequentially_numbered():
    files = _migrations()
    assert files, "no SQL migrations found"
    nums = [int(f.name.split("_", 1)[0]) for f in files]
    assert nums == list(range(1, len(files) + 1))


def test_every_table_enables_row_level_security():
    sql = "\n".join(f.read_text(encoding="utf-8") for f in _migrations())
    created = set(re.findall(r"create table(?:\s+if not exists)?\s+(?:public\.)?([a-z_][a-z0-9_]*)", sql, re.I))
    rls_enabled = set(re.findall(r"alter table\s+(?:public\.)?([a-z_][a-z0-9_]*)\s+enable row level security", sql, re.I))
    assert created and created <= rls_enabled, f"tables missing RLS: {sorted(created - rls_enabled)}"


def test_hardening_migration_locks_down_functions_and_privileges():
    text = (MIGRATIONS_DIR / "0023_security_rls_hardening.sql").read_text(encoding="utf-8")
    # Every function in 0023 must pin search_path = '' and revoke public/anon execution
    defs = re.findall(r"create(?:\s+or\s+replace)?\s+function\s+public\.([a-z_][a-z0-9_]*)\s*\(", text, re.I)
    assert set(defs) == {
        "register_push_token",
        "fetch_url",
        "fetch_url_post",
        "acquire_collector_lock",
        "release_collector_lock",
        "sync_events_batch",
        "cleanup_operational_data",
    }
    for fn in defs:
        block_match = re.search(
            rf"create(?:\s+or\s+replace)?\s+function\s+public\.{fn}\s*\([\s\S]*?\$\$;([\s\S]*?)(?=--\s*\d+\.|\Z)",
            text,
            re.I,
        )
        assert block_match, f"missing end block for {fn}"
        full_fn = block_match.group(0)
        assert "set search_path = ''" in full_fn.lower(), f"{fn} must set search_path = ''"
        assert re.search(rf"revoke all on function public\.{fn}\([^)]*\) from public,\s*anon", full_fn, re.I), (
            f"{fn} must revoke execute from public, anon"
        )
