"""Master verification gate for FolioWatch (invariants + ruff + pytest)."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
WATCHDOG_DIR = APP_DIR / "watchdog"
MIGRATIONS_DIR = ROOT / "supabase" / "migrations"
TESTS_DIR = ROOT / "tests"

FORBIDDEN_BROKER_METHODS = (
    "place_order",
    "modify_order",
    "cancel_order",
    "exit_order",
    "place_gtt",
    "modify_gtt",
    "delete_gtt",
    "convert_position",
    "place_mf_order",
    "cancel_mf_order",
)
FORBIDDEN_BROKER_RE = re.compile(r"\b(" + "|".join(FORBIDDEN_BROKER_METHODS) + r")\b")

SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
SQL_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
CREATE_TABLE_RE = re.compile(
    r"\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?([a-zA-Z_\"][a-zA-Z0-9_.\"]*)",
    re.IGNORECASE,
)
ENABLE_RLS_RE = re.compile(
    r"\balter\s+table\s+(?:if\s+exists\s+)?([a-zA-Z_\"][a-zA-Z0-9_.\"]*)\s+"
    r"enable\s+row\s+level\s+security\b",
    re.IGNORECASE,
)
MIGRATION_NAME_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google API key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("JWT / Supabase key", re.compile(r"eyJhbGci[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+")),
    ("Meta WhatsApp token", re.compile(r"EAAG[0-9A-Za-z]{20,}")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
)

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    ".mypy_cache",
}


def _iter_python_files(base: Path) -> list[Path]:
    if not base.exists():
        return []
    return sorted(p for p in base.rglob("*.py") if not any(part in SKIP_DIRS for part in p.parts))


def _normalize_sql_ident(raw: str) -> str:
    cleaned = raw.strip().replace('"', "").lower()
    if cleaned.startswith("public."):
        cleaned = cleaned[len("public.") :]
    return cleaned


def _strip_sql_comments(sql: str) -> str:
    no_block = SQL_BLOCK_COMMENT_RE.sub(" ", sql)
    return SQL_LINE_COMMENT_RE.sub(" ", no_block)


def check_invariant_1_readonly() -> list[str]:
    """Scan app/ for forbidden broker execution/mutation identifiers."""
    errors: list[str] = []
    for path in _iter_python_files(APP_DIR):
        rel = path.relative_to(ROOT)
        source = path.read_text(encoding="utf-8")

        for lineno, line in enumerate(source.splitlines(), start=1):
            match = FORBIDDEN_BROKER_RE.search(line)
            if match:
                errors.append(f"{rel}:{lineno}: forbidden broker identifier '{match.group(1)}'")

        try:
            tree = ast.parse(source, filename=str(rel))
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: syntax error during AST scan: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in FORBIDDEN_BROKER_METHODS:
                errors.append(f"{rel}:{node.lineno}: AST Name references '{node.id}'")
            elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_BROKER_METHODS:
                errors.append(f"{rel}:{node.lineno}: AST Attribute references '{node.attr}'")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in FORBIDDEN_BROKER_METHODS:
                    errors.append(f"{rel}:{node.lineno}: AST definition uses '{node.name}'")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = FORBIDDEN_BROKER_RE.search(node.value)
                if match:
                    errors.append(
                        f"{rel}:{node.lineno}: string constant references '{match.group(1)}'"
                    )
    return errors


def check_invariant_2_watchdog_isolation() -> list[str]:
    """Ensure app/watchdog/ never imports google.genai, genai, or app.analyst."""
    errors: list[str] = []
    for path in _iter_python_files(WATCHDOG_DIR):
        rel = path.relative_to(ROOT)
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(rel))
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: syntax error: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if (
                        name == "genai"
                        or name.startswith("genai.")
                        or name == "google.genai"
                        or name.startswith("google.genai.")
                        or name == "app.analyst"
                        or name.startswith("app.analyst.")
                    ):
                        errors.append(f"{rel}:{node.lineno}: forbidden import '{name}'")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                imported_names = [alias.name for alias in node.names]
                if node.level == 0:
                    forbidden_mod = (
                        mod == "genai"
                        or mod.startswith("genai.")
                        or mod == "google.genai"
                        or mod.startswith("google.genai.")
                        or mod == "app.analyst"
                        or mod.startswith("app.analyst.")
                    )
                    forbidden_child = (mod == "google" and "genai" in imported_names) or (
                        mod == "app" and "analyst" in imported_names
                    )
                    if forbidden_mod or forbidden_child:
                        errors.append(
                            f"{rel}:{node.lineno}: forbidden from-import '{mod}' ({imported_names})"
                        )
                elif node.level >= 2 and (
                    mod == "analyst"
                    or mod.startswith("analyst.")
                    or (mod == "" and "analyst" in imported_names)
                ):
                    errors.append(
                        f"{rel}:{node.lineno}: forbidden relative import of analyst module"
                    )
            elif isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    target = node.args[0].value
                    if target.startswith(("google.genai", "genai", "app.analyst")):
                        errors.append(
                            f"{rel}:{node.lineno}: forbidden dynamic import '{target}'"
                        )
    return errors


def check_invariant_3_migration_rls() -> list[str]:
    """Ensure every CREATE TABLE in supabase/migrations/*.sql enables RLS in the same file."""
    errors: list[str] = []
    if not MIGRATIONS_DIR.exists():
        return errors

    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        rel = sql_file.relative_to(ROOT)
        stripped = _strip_sql_comments(sql_file.read_text(encoding="utf-8"))
        created = [_normalize_sql_ident(m.group(1)) for m in CREATE_TABLE_RE.finditer(stripped)]
        rls_enabled = {_normalize_sql_ident(m.group(1)) for m in ENABLE_RLS_RE.finditer(stripped)}
        for table in created:
            if table not in rls_enabled:
                errors.append(
                    f"{rel}: table '{table}' missing "
                    f"'alter table {table} enable row level security'"
                )
    return errors


def check_invariant_4_migration_numbering() -> list[str]:
    """Ensure supabase/migrations/*.sql uses sequential 0001_, 0002_, ... prefixes."""
    errors: list[str] = []
    if not MIGRATIONS_DIR.exists():
        return errors

    sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    seen_numbers: dict[int, str] = {}
    for sql_file in sql_files:
        match = MIGRATION_NAME_RE.match(sql_file.name)
        if not match:
            errors.append(
                f"supabase/migrations/{sql_file.name}: invalid name (expected NNNN_description.sql)"
            )
            continue
        num = int(match.group(1))
        if num in seen_numbers:
            errors.append(
                f"supabase/migrations/{sql_file.name}: duplicate prefix {num:04d} "
                f"(already used by {seen_numbers[num]})"
            )
        else:
            seen_numbers[num] = sql_file.name

    if seen_numbers:
        expected = list(range(1, len(seen_numbers) + 1))
        actual = sorted(seen_numbers.keys())
        if actual != expected:
            errors.append(
                f"supabase/migrations: non-sequential prefixes {actual}; expected {expected}"
            )
    return errors


def check_invariant_5_single_db_client() -> list[str]:
    """Ensure only app/db/client.py imports supabase."""
    errors: list[str] = []
    allowed_path = (APP_DIR / "db" / "client.py").resolve()

    for path in _iter_python_files(APP_DIR):
        if path.resolve() == allowed_path:
            continue
        rel = path.relative_to(ROOT)
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(rel))
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: syntax error: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "supabase" or alias.name.startswith("supabase."):
                        errors.append(
                            f"{rel}:{node.lineno}: forbidden supabase import '{alias.name}' "
                            "(only app/db/client.py may import supabase)"
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "supabase" or mod.startswith("supabase."):
                    errors.append(
                        f"{rel}:{node.lineno}: forbidden supabase from-import '{mod}' "
                        "(only app/db/client.py may import supabase)"
                    )
            elif isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith("supabase")
                ):
                    errors.append(
                        f"{rel}:{node.lineno}: forbidden dynamic supabase import"
                    )
    return errors


def check_invariant_13_secret_leaks() -> list[str]:
    """Scan workspace text files for accidentally committed API keys or secrets."""
    errors: list[str] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        rel = path.relative_to(ROOT)
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    errors.append(f"{rel}:{lineno}: potential leaked {label}")
    return errors


def run_subprocess(name: str, cmd: list[str], allowed_exit_codes: tuple[int, ...] = (0,)) -> bool:
    """Run an external verification command and stream its output."""
    print(f"\n=== {name} ===")
    print(f"$ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=ROOT, text=True)
    if result.returncode in allowed_exit_codes:
        print(f"[PASS] {name} (exit={result.returncode})")
        return True
    print(f"[FAIL] {name} (exit={result.returncode})")
    return False


def main() -> int:
    """Run all FolioWatch invariant checks, linter, and test suite."""
    invariant_checks = [
        ("Invariant 1: Read-Only Broker Scan", check_invariant_1_readonly),
        ("Invariant 2: Watchdog Isolation Scan", check_invariant_2_watchdog_isolation),
        ("Invariant 3: Migration RLS Scan", check_invariant_3_migration_rls),
        ("Invariant 4: Migration Numbering Scan", check_invariant_4_migration_numbering),
        ("Invariant 5: Single DB Client Scan", check_invariant_5_single_db_client),
        ("Invariant 13: Secret Leak Scan", check_invariant_13_secret_leaks),
    ]

    all_ok = True
    print("=== FolioWatch Verification Gate ===")
    for label, fn in invariant_checks:
        findings = fn()
        if findings:
            all_ok = False
            print(f"[FAIL] {label}")
            for finding in findings:
                print(f"  - {finding}")
        else:
            print(f"[PASS] {label}")

    if not run_subprocess("Ruff Linter", [sys.executable, "-m", "ruff", "check", "."]):
        all_ok = False

    test_files = list(TESTS_DIR.rglob("test_*.py")) + list(TESTS_DIR.rglob("*_test.py"))
    if test_files:
        pytest_ok = run_subprocess("Pytest Suite", [sys.executable, "-m", "pytest", "-v"])
    else:
        print("\n[INFO] No test files in tests/ yet; accepting pytest exit code 5.")
        pytest_ok = run_subprocess(
            "Pytest Suite",
            [sys.executable, "-m", "pytest", "-v"],
            allowed_exit_codes=(0, 5),
        )
    if not pytest_ok:
        all_ok = False

    print("\n=== Verification Summary ===")
    if all_ok:
        print("ALL CHECKS PASSED")
        return 0
    print("VERIFICATION FAILED")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
