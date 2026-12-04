"""Explicit unittest profiles and conservative, file-level dependency routing.

This helper only parses test ASTs: listing never imports Qt or application code.
New test files must be classified here; unclassified tests are an error, not a skip.
"""
from __future__ import annotations

import ast
from pathlib import Path

# Keep complete backend modules, including security, rollback and capacity bugs.
QUICK_MODULES = (
    "test_background_sync", "test_chunked", "test_chunked_sync",
    "test_config_sync", "test_core", "test_fs_helpers", "test_network_proxy",
    "test_preferences_sync", "test_reconcile", "test_settings_transfer",
    "test_storage_capacity", "test_store_bulk", "test_store_efficiency",
    "test_store_v2", "test_sync_lifecycle", "test_manual_versions", "test_backup_policy", "test_folders", "test_maintenance",
)
UI_MODULES = (
    "test_dark_layout", "test_editor_dark", "test_large_editor",
    "test_markdown_layout", "test_theme_switch", "test_toolbar_theme",
    "test_ui", "test_ui_settings_save", "test_ui_sync_lifecycle",
    "test_ui_v11", "test_ui_v12", "test_note_list", "test_assistant_chat", "test_ui_maintenance",
    "test_editor_modes", "test_submit_focus", "test_folder_manager", "test_change_review", "test_math_render", "test_math_preview_pdf",
)
PERFORMANCE_MODULE = "test_chunked_performance"
# These four cancellation/concurrency regressions must also run in quick.
QUICK_PERFORMANCE_METHODS = (
    "test_cancel_blocked_upload_returns_without_join_or_publish",
    "test_cancel_blocked_download_returns_without_join_or_assembly",
    "test_error_does_not_wait_for_other_blocked_worker_or_publish",
    "test_blocked_daemon_request_does_not_delay_process_exit",
)
# Reserved explicit classifications for the account/startup feature. Absent
# files do not inflate counts; other new filenames must be added deliberately.
ACCOUNT_MODULES = (
    "test_accounts", "test_account_profiles", "test_profiles", "test_startup",
    "test_account_startup",
)
ACCOUNT_UI_MODULES = ("test_ui_accounts", "test_ui_account_profiles")
CONFIG_MODULES = (
    "test_core", "test_config_sync", "test_network_proxy",
    "test_preferences_sync", "test_settings_transfer",
)
STORE_MODULES = (
    "test_core", "test_store_v2", "test_store_bulk", "test_store_efficiency",
    "test_reconcile", "test_storage_capacity", "test_chunked_sync",
    "test_background_sync", "test_sync_lifecycle", "test_settings_transfer", "test_manual_versions",
    "test_backup_policy", "test_folders", "test_maintenance", "test_submit_focus", "test_assistant_chat", "test_folder_manager", "test_change_review",
)
EDITOR_MODULES = (
    "test_editor_dark", "test_large_editor", "test_markdown_layout",
    "test_theme_switch", "test_ui_v11", "test_ui_v12", "test_toolbar_theme", "test_editor_modes", "test_submit_focus", "test_math_preview_pdf", "test_math_render",
)


class ManifestError(ValueError):
    """The test inventory or a changed path cannot be classified safely."""


def inventory(root: Path) -> dict[str, tuple[str, ...]]:
    """Enumerate actual TestCase methods without importing tests or dependencies."""
    known = set(QUICK_MODULES + UI_MODULES + ACCOUNT_MODULES + ACCOUNT_UI_MODULES)
    known.add(PERFORMANCE_MODULE)
    paths = sorted((root / "tests").glob("test*.py"))
    unknown = [path.name for path in paths if path.stem not in known]
    if unknown:
        raise ManifestError("Classify new test files in scripts/test_manifest.py: " + ", ".join(unknown))
    missing = set(QUICK_MODULES + UI_MODULES + (PERFORMANCE_MODULE,)) - {path.stem for path in paths}
    if missing:
        raise ManifestError("Required test modules are missing: " + ", ".join(sorted(missing)))
    found = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "load_tests" for node in tree.body):
            raise ManifestError(f"{path.name}: load_tests requires explicit manifest support")

        def methods(name: str, seen: frozenset[str] = frozenset()) -> set[str]:
            if name in seen:
                raise ManifestError(f"{path.name}: cyclic test class inheritance")
            node = classes[name]
            result = {method.name for method in node.body
                      if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test")}
            for base in node.bases:
                if isinstance(base, ast.Name) and base.id in classes:
                    result.update(methods(base.id, seen | {name}))
            return result

        ids = tuple(f"tests.{path.stem}.{name}.{method}"
                    for name in sorted(classes) for method in sorted(methods(name)))
        if not ids:
            raise ManifestError(f"{path.name}: no statically enumerable test methods")
        if path.stem in QUICK_MODULES + ACCOUNT_MODULES + (PERFORMANCE_MODULE,):
            imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
            if any((isinstance(node, ast.ImportFrom) and
                    (node.module or "").startswith(("PySide6.QtWidgets", "shiye.ui_", "shiye.editor")))
                   or (isinstance(node, ast.Import) and any(alias.name.startswith(("PySide6.QtWidgets", "shiye.ui_", "shiye.editor")) for alias in node.names))
                   for node in imports) or any(isinstance(node, ast.Name) and node.id == "QApplication" for node in ast.walk(tree)):
                raise ManifestError(f"{path.name}: GUI dependency in a backend classification; reclassify it")
        found[path.stem] = ids
    performance_methods = {identity.rsplit(".", 1)[1] for identity in found[PERFORMANCE_MODULE]}
    if not set(QUICK_PERFORMANCE_METHODS) <= performance_methods:
        raise ManifestError("A required quick cancellation regression disappeared")
    return found


def normalize_changed(root: Path, value: str) -> str:
    value = value.replace("\\", "/")
    path = Path(value)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ManifestError(f"Changed path is outside the project: {value}") from exc
    elif ".." in path.parts:
        raise ManifestError(f"Use a project-relative path without '..': {value}")
    return path.as_posix().removeprefix("./")


def select(root: Path, mode: str, paths: list[str]) -> tuple[list[str], list[str], dict[str, tuple[str, ...]]]:
    found = inventory(root)
    backend = set(QUICK_MODULES + ACCOUNT_MODULES) & found.keys()
    ui = set(UI_MODULES + ACCOUNT_UI_MODULES) & found.keys()
    full_backend = backend | {PERFORMANCE_MODULE}
    quick_ids = {identity for module in backend for identity in found[module]}
    quick_ids.update(identity for identity in found[PERFORMANCE_MODULE]
                     if identity.rsplit(".", 1)[1] in QUICK_PERFORMANCE_METHODS)
    reasons = []
    if mode == "quick":
        selected = quick_ids
        reasons.append("Complete backend/security/capacity modules + 4 critical cancellation/exit regressions; no QApplication; RTT benchmarks deferred to full.")
    elif mode == "ui":
        selected = {identity for module in ui for identity in found[module]}
        reasons.append("All Qt/editor/layout/theme/window regressions, including pixel and long-text checks.")
    elif mode == "full":
        selected = {identity for ids in found.values() for identity in ids}
        reasons.append("Every classified test method, including GUI, capacity and timing tests; no profile-driven skips.")
    else:
        if not paths:
            raise ManifestError("changed requires one or more project-relative or absolute paths")
        modules = set()
        for raw in paths:
            path = normalize_changed(root, raw)
            name = Path(path).name
            if path == "tests" or path == "shiye" or path == "scripts" or path in {"requirements.txt", "shiye/__init__.py", "scripts/run_tests.py", "scripts/test_manifest.py"}:
                targets = set(found)
                rule = "shared package/test infrastructure -> full"
            elif path.startswith("tests/") and name.startswith("test") and name.endswith(".py"):
                module = Path(name).stem
                if module not in found:
                    raise ManifestError(f"Unknown changed test module: {path}")
                targets = {module}
                if module == "test_chunked":
                    targets |= full_backend  # Shared fake GitHub transport/fixtures.
                elif module in {"test_chunked_sync", "test_config_sync", "test_store_v2"}:
                    targets |= backend
                rule = "test file and known shared-fixture consumers"
            elif path == "tests/fs_helpers.py" or path == "tests/__init__.py":
                targets, rule = set(found), "shared test helpers -> full"
            elif path == "main.py" or path in {"shiye/accounts.py", "shiye/profiles.py", "shiye/profile.py", "shiye/startup.py", "shiye/ui_login.py"}:
                targets = set(ACCOUNT_MODULES + ACCOUNT_UI_MODULES + CONFIG_MODULES + ("test_ui_settings_save", "test_ui_sync_lifecycle", "test_ui")) & found.keys()
                rule = "account/profile/startup -> account + config/network + startup/settings UI regressions"
            elif path in {"shiye/sync.py", "shiye/chunked.py", "shiye/network.py", "shiye/reconcile.py"}:
                targets, rule = full_backend, "sync/chunk/network/reconcile -> full backend (including timings)"
            elif path == "shiye/store.py":
                targets = set(STORE_MODULES) & found.keys()
                rule = "store -> core/store/merge/sync/capacity"
            elif path == "shiye/storage_usage.py":
                targets = {"test_storage_capacity", "test_dark_layout", "test_toolbar_theme"}
                rule = "storage accounting -> capacity + storage UI/theme"
            elif path == "shiye/config.py":
                targets = backend | (set(ACCOUNT_UI_MODULES + ("test_ui_settings_save", "test_toolbar_theme", "test_ui")) & found.keys())
                rule = "config -> backend/account + settings UI"
            elif path == "shiye/ai.py":
                targets = {"test_core", "test_store_bulk", "test_ui_v11", "test_ui_v12", "test_ui", "test_submit_focus", "test_assistant_chat"}
                rule = "AI -> validation/apply + deferred UI write regressions"
            elif path == "shiye/editor.py":
                targets = set(EDITOR_MODULES)
                rule = "editor -> editor/theme/markdown/large-text + integration"
            elif path in {"shiye/math_render.py", "shiye/math_markdown.py", "shiye/pdf_export.py"}:
                targets = {"test_math_render", "test_math_preview_pdf", "test_editor_modes", "test_large_editor", "test_theme_switch"}
                rule = "math/PDF -> formula bounds, complete export and editor security/performance"
            elif path == "shiye/backup_policy.py":
                targets = {"test_backup_policy", "test_manual_versions", "test_store_bulk", "test_maintenance"}
                rule = "backup retention -> streaming/dedup/migration/purge/restore"
            elif path == "shiye/maintenance.py":
                targets = {"test_maintenance", "test_ui_maintenance", "test_ui_sync_lifecycle"}
                rule = "maintenance -> cache/cloud rollback + UI scheduling"
            elif path == "shiye/ui_diff.py":
                targets = {"test_assistant_chat", "test_change_review"}
                rule = "review UI -> full editable drafts, hunk undo and expected confirmation"
            elif path in {"shiye/ui_folders.py", "shiye/ui_note_tree.py"}:
                targets = {"test_folder_manager", "test_change_review", "test_assistant_chat", "test_folders", "test_reconcile"}
                rule = "folder browser/scope tree -> lifecycle, grouping and sync regression"
            elif path == "shiye/note_list.py":
                targets = {"test_note_list", "test_ui_v12", "test_toolbar_theme"}
                rule = "note list -> compact/sort/scroll + selection and layout regressions"
            elif path in {"shiye/ui_main.py", "shiye/ui_settings.py", "shiye/ui_common.py", "shiye/ui_assistant.py", "shiye/theme.py"}:
                targets = ui | (set(CONFIG_MODULES) & found.keys())
                rule = "UI/theme/settings -> all UI + settings/network backend"
            else:
                targets, rule = set(found), "unmapped path -> conservative full (never silently no tests)"
            modules.update(targets)
            reasons.append(f"{path}: {rule}")
        selected = {identity for module in modules for identity in found[module]}
    return sorted(selected), reasons, found
